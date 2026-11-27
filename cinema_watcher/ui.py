from __future__ import annotations

import copy
import logging
import queue
import tempfile
import threading
import tkinter as tk
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any
from urllib.parse import urlparse

from . import __version__
from .config import data_dir, load_config, save_config
from .edge_cdp import BrowserUnavailableError, open_edge_window
from .models import (
    AlertRecord,
    AppConfig,
    Cinema,
    NotificationSettings,
    QuietHours,
    Show,
    WatchRule,
    extract_maoyan_cinema_id,
    normalize_cinema_url,
    validate_iso_date,
    validate_regex_pattern,
)
from .monitor import MonitorEngine
from .notifier import NotificationError, send_notification
from .performance import flash_window_handle
from .source import MaoyanSource, SourceError

logger = logging.getLogger("cinema_watcher.ui")

MODE_LABELS = {"contains": "包含关键词", "exact": "完全相同", "regex": "正则表达式"}
LABEL_MODES = {value: key for key, value in MODE_LABELS.items()}

PROVIDER_LABELS = {
    "none": "不推送（仅电脑提醒）",
    "bark": "Bark（iPhone 推荐，支持自建）",
    "pushplus": "PushPlus（微信/多渠道）",
    "serverchan": "Server酱（Turbo / Server酱³）",
    "wecom": "企业微信群机器人 Webhook",
    "feishu": "飞书群机器人 Webhook",
    "dingtalk": "钉钉群机器人 Webhook",
    "webhook": "自定义 HTTPS Webhook",
}
LABEL_PROVIDERS = {value: key for key, value in PROVIDER_LABELS.items()}

TOKEN_PROVIDERS = {"bark", "pushplus", "serverchan"}
WEBHOOK_PROVIDERS = {"wecom", "feishu", "dingtalk", "webhook"}

MAOYAN_CINEMA_DIRECTORY_URL = "https://www.maoyan.com/cinemas"
MAX_LOG_LINES = 1000
MAX_ALERT_MESSAGES = 30
MAX_EVENTS_PER_TICK = 50


class _CinemaScopeDialog(tk.Toplevel):
    """Dialog to choose whether a rule applies to all enabled cinemas or specific cinemas."""

    def __init__(self, parent: tk.Misc, cinemas: list[Cinema], scope_mode: str, selected_ids: list[str]):
        super().__init__(parent)
        self.title("选择限定影院")
        self.resizable(False, False)
        self.transient(parent)
        self.result: tuple[str, list[str]] | None = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        self.all_var = tk.BooleanVar(value=(scope_mode == "all"))
        ttk.Checkbutton(
            body,
            text="全部已启用影院（默认，新增影院也会自动生效）",
            variable=self.all_var,
            command=self._toggle_all,
        ).pack(anchor="w", pady=(0, 8))

        ttk.Separator(body, orient="horizontal").pack(fill="x", pady=6)
        ttk.Label(body, text="或仅监控以下指定影院：", style="Subtitle.TLabel").pack(anchor="w", pady=(2, 6))

        self._checks: list[tuple[str, tk.BooleanVar, ttk.Checkbutton]] = []
        list_frame = ttk.Frame(body)
        list_frame.pack(fill="both", expand=True)
        for cinema in cinemas:
            checked = (scope_mode == "selected") and (cinema.id in selected_ids)
            var = tk.BooleanVar(value=checked)
            label = cinema.name + ("" if cinema.enabled else "（已停用）")
            cb = ttk.Checkbutton(list_frame, text=label, variable=var)
            cb.pack(anchor="w", pady=2)
            self._checks.append((cinema.id, var, cb))

        if not cinemas:
            ttk.Label(list_frame, text="暂无影院，请先添加影院。", style="Subtitle.TLabel").pack(anchor="w")

        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(14, 0))
        ttk.Button(actions, text="确定", style="Accent.TButton", command=self._confirm).pack(side="right")
        ttk.Button(actions, text="取消", command=self.destroy).pack(side="right", padx=(0, 8))

        self._sync_states()
        self.grab_set()
        self.wait_visibility()
        self.focus_set()

    def _toggle_all(self) -> None:
        if self.all_var.get():
            for _, var, _ in self._checks:
                var.set(False)
        self._sync_states()

    def _sync_states(self) -> None:
        state = "disabled" if self.all_var.get() else "normal"
        for _, _, cb in self._checks:
            cb.configure(state=state)

    def _confirm(self) -> None:
        if self.all_var.get():
            self.result = ("all", [])
        else:
            picked = [cid for cid, var, _ in self._checks if var.get()]
            if not picked:
                messagebox.showwarning("请至少选择一家影院", "取消“全部已启用影院”时，请至少勾选一家目标影院。", parent=self)
                return
            self.result = ("selected", picked)
        self.destroy()


class _MoviePickerDialog(tk.Toplevel):
    """Dialog to pick currently scheduled movies discovered from scanned cinemas."""

    def __init__(self, parent: tk.Misc, movie_catalog: list[tuple[str, list[str]]]):
        super().__init__(parent)
        self.title("从当前排片快选影片")
        self.geometry("500x440")
        self.transient(parent)
        self.selected_titles: list[str] = []

        title_to_cinemas: dict[str, list[str]] = {}
        for cinema_label, titles in movie_catalog:
            for title in titles:
                entry = title_to_cinemas.setdefault(title, [])
                if cinema_label not in entry:
                    entry.append(cinema_label)
        self._all_items = [(title, " / ".join(cinemas)) for title, cinemas in sorted(title_to_cinemas.items())]

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        search_row = ttk.Frame(body)
        search_row.pack(fill="x", pady=(0, 8))
        ttk.Label(search_row, text="筛选：").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh())
        entry = ttk.Entry(search_row, textvariable=self.search_var)
        entry.pack(side="left", fill="x", expand=True, padx=(4, 0))

        tree_frame = ttk.Frame(body)
        tree_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(tree_frame, columns=("title", "cinemas"), show="headings", selectmode="extended")
        self.tree.heading("title", text="影片名称")
        self.tree.heading("cinemas", text="所在影院")
        self.tree.column("title", width=210)
        self.tree.column("cinemas", width=230)
        sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _: self._confirm())

        ttk.Label(
            body,
            text="提示：可按住 Ctrl/Shift 多选，或双击直接加入监控列表。",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(8, 0))

        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="加入监控列表", style="Accent.TButton", command=self._confirm).pack(side="right")
        ttk.Button(actions, text="取消", command=self.destroy).pack(side="right", padx=(0, 8))

        self._refresh()
        self.grab_set()
        entry.focus_set()

    def _refresh(self) -> None:
        keyword = self.search_var.get().strip().casefold()
        self.tree.delete(*self.tree.get_children())
        for title, cinemas in self._all_items:
            if keyword and keyword not in title.casefold() and keyword not in cinemas.casefold():
                continue
            self.tree.insert("", "end", values=(title, cinemas))

    def _confirm(self) -> None:
        selected = self.tree.selection()
        self.selected_titles = [str(self.tree.item(item, "values")[0]) for item in selected]
        self.destroy()


class CinemaWatcherApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"影院排片监测 v{__version__}")
        self.geometry("1160x760")
        self.minsize(980, 640)

        self.config_data = load_config()
        self.event_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.engine = MonitorEngine(self.config_data, data_dir(), self.event_queue)

        # Authoritative runtime state
        self._closing = False
        self._active_run_id = 0
        self._cinema_shows: dict[str, list[Show]] = {}
        self._cinema_matched_keys: dict[str, set[str]] = {}
        self._cinema_new_keys: dict[str, set[str]] = {}
        self._cinema_movie_titles: dict[str, list[str]] = {}
        self._show_row_urls: dict[str, str] = {}
        self._show_row_titles: dict[str, str] = {}
        self._history_row_urls: dict[str, str] = {}
        self._filter_cinema_map: dict[str, str] = {}
        self._sort_column: str = "date"
        self._sort_reverse: bool = False
        self._selected_rule_scope_mode: str = "all"
        self._selected_rule_cinema_ids: list[str] = []
        self._alert_popup: tk.Toplevel | None = None
        self._alert_messages: deque[tuple[str, str, str]] = deque(maxlen=MAX_ALERT_MESSAGES)
        self._alert_total_count = 0
        self._is_probing = False
        self._probe_seq = 0
        self._probe_target_maoyan_id = ""
        self._is_testing_push = False

        self._configure_style()
        self._build_ui()
        self._load_config_into_ui()
        self._refresh_history_tree()
        if self.config_data.notification.secret_load_error:
            self._log(
                f"警告：已有推送密钥未能自动解密（{self.config_data.notification.secret_load_error}）。"
                "原密文已安全保留，不会自动覆盖；如需继续使用推送，请在“推送与设置”重新填写并保存。"
            )
        self.after(200, self._drain_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def report_callback_exception(self, exc: Any, val: Any, tb: Any) -> None:
        logger.error("Tkinter callback exception", exc_info=(exc, val, tb))
        try:
            self._log(f"界面回调异常（{getattr(exc, '__name__', exc)}）：{val}")
        except tk.TclError:
            pass

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 17, "bold"))
        style.configure("Subtitle.TLabel", font=("Microsoft YaHei UI", 9), foreground="#59636e")
        style.configure("StatusIdle.TLabel", font=("Microsoft YaHei UI", 10, "bold"), foreground="#57606a")
        style.configure("StatusActive.TLabel", font=("Microsoft YaHei UI", 10, "bold"), foreground="#137333")
        style.configure("StatusWarn.TLabel", font=("Microsoft YaHei UI", 10, "bold"), foreground="#b45309")
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Treeview", rowheight=25, font=("Microsoft YaHei UI", 9))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))

    def _build_ui(self) -> None:
        header = ttk.Frame(self, padding=(20, 14, 20, 6))
        header.pack(fill="x")

        title_block = ttk.Frame(header)
        title_block.pack(side="left")
        ttk.Label(title_block, text="影院排片监测", style="Title.TLabel").pack(side="left")
        self.summary_var = tk.StringVar()
        ttk.Label(title_block, textvariable=self.summary_var, style="Subtitle.TLabel").pack(
            side="left", padx=(14, 0), pady=(5, 0)
        )

        self.status_var = tk.StringVar(value="已停止")
        self.status_label = ttk.Label(header, textvariable=self.status_var, style="StatusIdle.TLabel")
        self.status_label.pack(side="right", padx=6)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=16, pady=(4, 14))

        self.monitor_tab = ttk.Frame(self.notebook, padding=14)
        self.targets_tab = ttk.Frame(self.notebook, padding=14)
        self.history_tab = ttk.Frame(self.notebook, padding=14)
        self.settings_tab = ttk.Frame(self.notebook, padding=14)

        self.notebook.add(self.monitor_tab, text="实时监测")
        self.notebook.add(self.targets_tab, text="影院与影片")
        self.notebook.add(self.history_tab, text="新增记录")
        self.notebook.add(self.settings_tab, text="推送与设置")

        self._build_monitor_tab()
        self._build_targets_tab()
        self._build_history_tab()
        self._build_settings_tab()

    # ------------------------------------------------------------------
    # Tab 1: Live Monitor
    # ------------------------------------------------------------------
    def _build_monitor_tab(self) -> None:
        controls = ttk.Frame(self.monitor_tab)
        controls.pack(fill="x", pady=(0, 10))

        self.start_button = ttk.Button(
            controls, text="开始实时监测", style="Accent.TButton", command=self._toggle_monitor
        )
        self.start_button.pack(side="left")
        self.check_button = ttk.Button(controls, text="立即检查一次", command=self._check_once)
        self.check_button.pack(side="left", padx=(8, 0))
        ttk.Button(controls, text="打开猫眼页面", command=self._open_selected_cinema).pack(side="left", padx=(8, 0))
        ttk.Button(controls, text="重置基线", command=self._reset_all_baselines).pack(side="left", padx=(8, 0))

        self.last_check_var = tk.StringVar(value="尚未检查")
        ttk.Label(controls, textvariable=self.last_check_var, style="Subtitle.TLabel").pack(side="right")

        # Filter bar
        filters = ttk.Frame(self.monitor_tab)
        filters.pack(fill="x", pady=(0, 8))
        ttk.Label(filters, text="影院：").pack(side="left")
        self.filter_cinema_var = tk.StringVar(value="全部影院")
        self.filter_cinema_combo = ttk.Combobox(
            filters, textvariable=self.filter_cinema_var, state="readonly", width=26
        )
        self.filter_cinema_combo.pack(side="left", padx=(2, 12))
        self.filter_cinema_combo.bind("<<ComboboxSelected>>", lambda _: self._render_show_table())

        ttk.Label(filters, text="筛选片名：").pack(side="left")
        self.filter_keyword_var = tk.StringVar()
        self.filter_keyword_var.trace_add("write", lambda *_: self._render_show_table())
        ttk.Entry(filters, textvariable=self.filter_keyword_var, width=22).pack(side="left", padx=(2, 12))

        self.only_matched_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            filters, text="仅显示命中监控规则", variable=self.only_matched_var, command=self._render_show_table
        ).pack(side="left")

        self.show_count_var = tk.StringVar(value="显示 0 场（双击可打开选座页）")
        ttk.Label(filters, textvariable=self.show_count_var, style="Subtitle.TLabel").pack(side="right")

        # Showtimes table
        table_frame = ttk.LabelFrame(self.monitor_tab, text="排片一览", padding=8)
        table_frame.pack(fill="both", expand=True)

        columns = ("state", "cinema", "movie", "date", "time", "language", "hall")
        headings = {
            "state": "状态",
            "cinema": "电影院",
            "movie": "影片",
            "date": "日期",
            "time": "时间",
            "language": "版本/语言",
            "hall": "影厅",
        }
        widths = {
            "state": 74,
            "cinema": 225,
            "movie": 210,
            "date": 98,
            "time": 100,
            "language": 115,
            "hall": 145,
        }
        self.show_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=13)
        for col in columns:
            self.show_tree.heading(col, text=headings[col], command=lambda c=col: self._sort_shows_by(c))
            self.show_tree.column(col, width=widths[col], anchor="w")
        self.show_tree.tag_configure("new_show", background="#e6f7ed", foreground="#0f6b32")
        self.show_tree.tag_configure("other_show", foreground="#6e7781")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.show_tree.yview)
        self.show_tree.configure(yscrollcommand=scrollbar.set)
        self.show_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.show_tree.bind("<Double-1>", self._open_selected_show)
        self.show_tree.bind("<Button-3>", self._show_table_context_menu)
        self._show_menu = tk.Menu(self, tearoff=0)
        self._show_menu.add_command(label="打开猫眼选座页", command=self._open_selected_show)
        self._show_menu.add_command(label="将该影片加入监控列表", command=self._add_selected_show_to_rules)

        # Log panel
        log_frame = ttk.LabelFrame(self.monitor_tab, text="运行日志", padding=8)
        log_frame.pack(fill="both", expand=False, pady=(10, 0))
        log_top = ttk.Frame(log_frame)
        log_top.pack(fill="x", pady=(0, 4))
        ttk.Label(
            log_top,
            text="首次检查仅建立基线，不误报已有场次；后续出现新增排片将立即提醒并支持推送自动重试。",
            style="Subtitle.TLabel",
        ).pack(side="left")
        ttk.Button(log_top, text="清空日志", command=self._clear_log).pack(side="right")

        log_inner = ttk.Frame(log_frame)
        log_inner.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            log_inner, height=8, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9)
        )
        log_sb = ttk.Scrollbar(log_inner, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_sb.pack(side="right", fill="y")
        self._log("应用已就绪。请在“影院与影片”中自定义目标影院与影片，然后点击“开始实时监测”。")

    # ------------------------------------------------------------------
    # Tab 2: Cinemas & Movie Rules Customization
    # ------------------------------------------------------------------
    def _build_targets_tab(self) -> None:
        self.targets_tab.columnconfigure(0, weight=1)
        self.targets_tab.columnconfigure(1, weight=1)
        self.targets_tab.rowconfigure(0, weight=1)

        # Left: Cinemas
        cinema_frame = ttk.LabelFrame(self.targets_tab, text="监控影院（支持任意猫眼影院链接或 ID）", padding=10)
        cinema_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        cinema_frame.rowconfigure(0, weight=1)
        cinema_frame.columnconfigure(0, weight=1)

        c_tree_wrap = ttk.Frame(cinema_frame)
        c_tree_wrap.grid(row=0, column=0, columnspan=3, sticky="nsew")
        self.cinema_tree = ttk.Treeview(
            c_tree_wrap, columns=("enabled", "name", "maoyan_id", "url"), show="headings", height=10
        )
        self.cinema_tree.heading("enabled", text="状态")
        self.cinema_tree.heading("name", text="影院名称")
        self.cinema_tree.heading("maoyan_id", text="ID")
        self.cinema_tree.heading("url", text="猫眼链接")
        self.cinema_tree.column("enabled", width=52, anchor="center")
        self.cinema_tree.column("name", width=190)
        self.cinema_tree.column("maoyan_id", width=65, anchor="center")
        self.cinema_tree.column("url", width=185)
        self.cinema_tree.tag_configure("disabled", foreground="#8b949e")
        c_sb = ttk.Scrollbar(c_tree_wrap, orient="vertical", command=self.cinema_tree.yview)
        self.cinema_tree.configure(yscrollcommand=c_sb.set)
        self.cinema_tree.pack(side="left", fill="both", expand=True)
        c_sb.pack(side="right", fill="y")
        self.cinema_tree.bind("<<TreeviewSelect>>", self._select_cinema)

        c_quick = ttk.Frame(cinema_frame)
        c_quick.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 4))
        ttk.Button(c_quick, text="启用/停用", command=self._toggle_cinema_enabled).pack(side="left")
        ttk.Button(c_quick, text="删除影院", command=self._delete_cinema).pack(side="left", padx=(6, 0))
        ttk.Button(c_quick, text="去猫眼找影院 ↗", command=self._open_maoyan_directory).pack(side="right")

        ttk.Separator(cinema_frame, orient="horizontal").grid(row=2, column=0, columnspan=3, sticky="ew", pady=6)

        ttk.Label(cinema_frame, text="猫眼影院链接或纯数字 ID（如 12345）").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(2, 2)
        )
        url_row = ttk.Frame(cinema_frame)
        url_row.grid(row=4, column=0, columnspan=3, sticky="ew")
        self.cinema_url_var = tk.StringVar()
        ttk.Entry(url_row, textvariable=self.cinema_url_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.probe_button = ttk.Button(url_row, text="自动获取名称", command=self._probe_cinema_name)
        self.probe_button.pack(side="right")

        ttk.Label(cinema_frame, text="影院名称（可自定义备注，留空将自动显示 ID）").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(8, 2)
        )
        self.cinema_name_var = tk.StringVar()
        ttk.Entry(cinema_frame, textvariable=self.cinema_name_var).grid(
            row=6, column=0, columnspan=3, sticky="ew"
        )

        self.cinema_enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(cinema_frame, text="启用此影院监控", variable=self.cinema_enabled_var).grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(6, 4)
        )

        c_actions = ttk.Frame(cinema_frame)
        c_actions.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        ttk.Button(c_actions, text="添加为新影院", style="Accent.TButton", command=self._add_cinema).pack(side="left")
        self.update_cinema_btn = ttk.Button(
            c_actions, text="保存修改", command=self._update_cinema, state="disabled"
        )
        self.update_cinema_btn.pack(side="left", padx=6)
        ttk.Button(c_actions, text="清空表单", command=self._clear_cinema_form).pack(side="right")

        # Right: Movie Watch Rules
        rule_frame = ttk.LabelFrame(self.targets_tab, text="监控影片（支持限定影院、版本与日期）", padding=10)
        rule_frame.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        rule_frame.rowconfigure(0, weight=1)
        rule_frame.columnconfigure(0, weight=1)

        r_tree_wrap = ttk.Frame(rule_frame)
        r_tree_wrap.grid(row=0, column=0, columnspan=2, sticky="nsew")
        self.rule_tree = ttk.Treeview(
            r_tree_wrap,
            columns=("enabled", "pattern", "mode", "scope", "filters"),
            show="headings",
            height=10,
        )
        self.rule_tree.heading("enabled", text="状态")
        self.rule_tree.heading("pattern", text="片名/表达式")
        self.rule_tree.heading("mode", text="匹配方式")
        self.rule_tree.heading("scope", text="监控影院")
        self.rule_tree.heading("filters", text="版本/日期筛选")
        self.rule_tree.column("enabled", width=52, anchor="center")
        self.rule_tree.column("pattern", width=155)
        self.rule_tree.column("mode", width=78)
        self.rule_tree.column("scope", width=110)
        self.rule_tree.column("filters", width=120)
        self.rule_tree.tag_configure("disabled", foreground="#8b949e")
        r_sb = ttk.Scrollbar(r_tree_wrap, orient="vertical", command=self.rule_tree.yview)
        self.rule_tree.configure(yscrollcommand=r_sb.set)
        self.rule_tree.pack(side="left", fill="both", expand=True)
        r_sb.pack(side="right", fill="y")
        self.rule_tree.bind("<<TreeviewSelect>>", self._select_rule)

        r_quick = ttk.Frame(rule_frame)
        r_quick.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        ttk.Button(r_quick, text="启用/停用", command=self._toggle_rule_enabled).pack(side="left")
        ttk.Button(r_quick, text="删除规则", command=self._delete_rule).pack(side="left", padx=(6, 0))
        ttk.Button(r_quick, text="从当前排片快选…", command=self._open_movie_picker).pack(side="right")

        ttk.Separator(rule_frame, orient="horizontal").grid(row=2, column=0, columnspan=2, sticky="ew", pady=6)

        ttk.Label(rule_frame, text="影片名称 / 关键词 / 正则").grid(row=3, column=0, sticky="w", pady=(2, 2))
        ttk.Label(rule_frame, text="匹配方式").grid(row=3, column=1, sticky="w", pady=(2, 2))
        self.rule_pattern_var = tk.StringVar()
        self.rule_mode_var = tk.StringVar(value=MODE_LABELS["contains"])
        ttk.Entry(rule_frame, textvariable=self.rule_pattern_var).grid(row=4, column=0, sticky="ew", padx=(0, 6))
        ttk.Combobox(
            rule_frame, textvariable=self.rule_mode_var, values=list(LABEL_MODES), state="readonly", width=13
        ).grid(row=4, column=1, sticky="ew")

        scope_row = ttk.Frame(rule_frame)
        scope_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 2))
        ttk.Label(scope_row, text="限定影院：").pack(side="left")
        self.rule_scope_var = tk.StringVar(value="全部已启用影院")
        ttk.Label(scope_row, textvariable=self.rule_scope_var, style="Subtitle.TLabel").pack(side="left", padx=(2, 8))
        ttk.Button(scope_row, text="选择影院…", command=self._choose_rule_cinemas).pack(side="right")

        extra_row = ttk.Frame(rule_frame)
        extra_row.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(6, 2))
        ttk.Label(extra_row, text="版本/影厅筛选(可选)：").pack(side="left")
        self.rule_hall_var = tk.StringVar()
        ttk.Entry(extra_row, textvariable=self.rule_hall_var, width=22).pack(side="left", fill="x", expand=True)

        date_row = ttk.Frame(rule_frame)
        date_row.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(6, 2))
        ttk.Label(date_row, text="日期范围(可选 YYYY-MM-DD)：").pack(side="left")
        self.rule_date_from_var = tk.StringVar()
        self.rule_date_to_var = tk.StringVar()
        ttk.Entry(date_row, textvariable=self.rule_date_from_var, width=12).pack(side="left", padx=(2, 4))
        ttk.Label(date_row, text="至").pack(side="left")
        ttk.Entry(date_row, textvariable=self.rule_date_to_var, width=12).pack(side="left", padx=(4, 0))

        self.rule_enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(rule_frame, text="启用此影片规则", variable=self.rule_enabled_var).grid(
            row=8, column=0, columnspan=2, sticky="w", pady=(6, 4)
        )

        r_actions = ttk.Frame(rule_frame)
        r_actions.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        ttk.Button(r_actions, text="添加为新规则", style="Accent.TButton", command=self._add_rule).pack(side="left")
        self.update_rule_btn = ttk.Button(
            r_actions, text="保存修改", command=self._update_rule, state="disabled"
        )
        self.update_rule_btn.pack(side="left", padx=6)
        ttk.Button(r_actions, text="清空表单", command=self._clear_rule_form).pack(side="right")

        ttk.Label(
            rule_frame,
            text="提示：版本/影厅筛选支持逗号分隔多关键词（如 IMAX, 杜比, 原版），留空表示全部场次。",
            style="Subtitle.TLabel",
            wraplength=490,
        ).grid(row=10, column=0, columnspan=2, sticky="w", pady=(6, 0))

    # ------------------------------------------------------------------
    # Tab 3: Alert History
    # ------------------------------------------------------------------
    def _build_history_tab(self) -> None:
        toolbar = ttk.Frame(self.history_tab)
        toolbar.pack(fill="x", pady=(0, 8))
        ttk.Button(toolbar, text="刷新记录", command=self._refresh_history_tree).pack(side="left")
        ttk.Button(toolbar, text="打开选中购票页", command=self._open_selected_history).pack(side="left", padx=8)
        ttk.Button(toolbar, text="清空历史", command=self._clear_history).pack(side="left")
        self.history_count_var = tk.StringVar(value="最近 0 条记录（最多显示 300 条，双击打开选座页）")
        ttk.Label(toolbar, textvariable=self.history_count_var, style="Subtitle.TLabel").pack(side="right")

        wrap = ttk.Frame(self.history_tab)
        wrap.pack(fill="both", expand=True)
        columns = ("detected", "cinema", "movie", "date", "time", "language", "hall", "push")
        headings = {
            "detected": "发现时间",
            "cinema": "电影院",
            "movie": "影片",
            "date": "日期",
            "time": "时间",
            "language": "版本",
            "hall": "影厅",
            "push": "通知结果",
        }
        widths = {
            "detected": 135,
            "cinema": 195,
            "movie": 175,
            "date": 92,
            "time": 68,
            "language": 98,
            "hall": 120,
            "push": 165,
        }
        self.history_tree = ttk.Treeview(wrap, columns=columns, show="headings")
        for col in columns:
            self.history_tree.heading(col, text=headings[col])
            self.history_tree.column(col, width=widths[col], anchor="w")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.history_tree.yview)
        self.history_tree.configure(yscrollcommand=sb.set)
        self.history_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.history_tree.bind("<Double-1>", self._open_selected_history)

    # ------------------------------------------------------------------
    # Tab 4: Push & Settings
    # ------------------------------------------------------------------
    def _build_settings_tab(self) -> None:
        strategy = ttk.LabelFrame(self.settings_tab, text="监测频率与静默时段", padding=14)
        strategy.pack(fill="x")

        ttk.Label(strategy, text="检查间隔（秒）").grid(row=0, column=0, sticky="w", pady=5)
        self.poll_var = tk.IntVar(value=60)
        ttk.Spinbox(strategy, from_=15, to=3600, textvariable=self.poll_var, width=10).grid(
            row=0, column=1, sticky="w", padx=(10, 12)
        )
        ttk.Label(
            strategy, text="建议 60～180 秒（最低 15 秒）；程序会自动加入轻微随机抖动与 403 退避。", style="Subtitle.TLabel"
        ).grid(row=0, column=2, columnspan=3, sticky="w")

        self.quiet_enabled_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            strategy, text="启用静默时段（期间暂不自动抓取）", variable=self.quiet_enabled_var
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 4))

        quiet_range = ttk.Frame(strategy)
        quiet_range.grid(row=1, column=2, columnspan=3, sticky="w", pady=(8, 4))
        ttk.Label(quiet_range, text="从").pack(side="left")
        self.quiet_start_var = tk.IntVar(value=0)
        ttk.Spinbox(quiet_range, from_=0, to=23, textvariable=self.quiet_start_var, width=4).pack(side="left", padx=4)
        ttk.Label(quiet_range, text="时 至").pack(side="left")
        self.quiet_end_var = tk.IntVar(value=8)
        ttk.Spinbox(quiet_range, from_=0, to=23, textvariable=self.quiet_end_var, width=4).pack(side="left", padx=4)
        ttk.Label(quiet_range, text="时（支持跨午夜，如 23 时至 7 时）", style="Subtitle.TLabel").pack(
            side="left", padx=(4, 0)
        )

        self.quiet_allow_manual_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            strategy, text="静默时段内仍允许手动点击“立即检查一次”", variable=self.quiet_allow_manual_var
        ).grid(row=2, column=0, columnspan=5, sticky="w", pady=(4, 2))

        desktop = ttk.LabelFrame(self.settings_tab, text="电脑端提醒", padding=14)
        desktop.pack(fill="x", pady=(12, 0))
        self.desktop_toast_var = tk.BooleanVar(value=True)
        self.sound_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            desktop, text="发现新排片时弹出非阻塞提醒窗口（不卡住后台监测）", variable=self.desktop_toast_var
        ).pack(side="left")
        ttk.Checkbutton(desktop, text="播放提示音", variable=self.sound_var).pack(side="left", padx=(24, 0))

        push = ttk.LabelFrame(self.settings_tab, text="手机 / 群机器人推送", padding=14)
        push.pack(fill="x", pady=(12, 0))
        push.columnconfigure(1, weight=1)

        ttk.Label(push, text="推送渠道").grid(row=0, column=0, sticky="w", pady=5)
        self.provider_var = tk.StringVar(value=PROVIDER_LABELS["none"])
        provider = ttk.Combobox(
            push, textvariable=self.provider_var, values=list(LABEL_PROVIDERS), state="readonly", width=34
        )
        provider.grid(row=0, column=1, sticky="w", padx=10)
        provider.bind("<<ComboboxSelected>>", lambda _: self._update_push_hint())

        ttk.Label(push, text="Token / Key / SendKey").grid(row=1, column=0, sticky="w", pady=5)
        self.token_var = tk.StringVar()
        self.token_entry = ttk.Entry(push, textvariable=self.token_var, width=62, show="•")
        self.token_entry.grid(row=1, column=1, sticky="ew", padx=10)
        self.show_token_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(push, text="显示", variable=self.show_token_var, command=self._toggle_token).grid(
            row=1, column=2, sticky="w"
        )

        ttk.Label(push, text="Webhook URL").grid(row=2, column=0, sticky="w", pady=5)
        self.webhook_var = tk.StringVar()
        self.webhook_entry = ttk.Entry(push, textvariable=self.webhook_var, width=62)
        self.webhook_entry.grid(row=2, column=1, sticky="ew", padx=10)

        self.notify_issue_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            push, text="采集发生 403 / 验证 / 故障及恢复时，也发送一次提醒（持续异常不重复刷屏）", variable=self.notify_issue_var
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(6, 4))

        self.push_hint_var = tk.StringVar()
        ttk.Label(push, textvariable=self.push_hint_var, style="Subtitle.TLabel", wraplength=880).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )

        actions = ttk.Frame(self.settings_tab)
        actions.pack(fill="x", pady=(14, 0))
        ttk.Button(actions, text="保存设置", style="Accent.TButton", command=self._save_settings).pack(side="left")
        self.test_push_button = ttk.Button(actions, text="发送测试推送", command=self._test_push)
        self.test_push_button.pack(side="left", padx=8)
        ttk.Label(
            actions,
            text="所有设置保存后实时生效（无需停止监测）；密钥由 Windows DPAPI 加密存储在本地。",
            style="Subtitle.TLabel",
        ).pack(side="left", padx=(14, 0))

    # ------------------------------------------------------------------
    # Config -> UI Sync & Atomic Persistence
    # ------------------------------------------------------------------
    def _load_config_into_ui(self) -> None:
        self.poll_var.set(self.config_data.poll_seconds)
        qh = self.config_data.quiet_hours
        self.quiet_enabled_var.set(qh.enabled)
        self.quiet_start_var.set(qh.start_hour)
        self.quiet_end_var.set(qh.end_hour)
        self.quiet_allow_manual_var.set(qh.allow_manual_check)

        n = self.config_data.notification
        self.provider_var.set(PROVIDER_LABELS.get(n.provider, PROVIDER_LABELS["none"]))
        self.token_var.set(n.token)
        self.webhook_var.set(n.webhook_url)
        self.desktop_toast_var.set(n.desktop_toast)
        self.sound_var.set(n.sound)
        self.notify_issue_var.set(n.notify_on_issue)

        self._refresh_cinema_tree()
        self._refresh_rule_tree()
        self._update_push_hint()
        self._update_summary()

    def _update_summary(self) -> None:
        enabled_cinemas = sum(1 for c in self.config_data.cinemas if c.enabled)
        total_cinemas = len(self.config_data.cinemas)
        enabled_rules = sum(1 for r in self.config_data.rules if r.enabled)
        total_rules = len(self.config_data.rules)
        self.summary_var.set(
            f"影院 {enabled_cinemas}/{total_cinemas} 家启用 · 影片规则 {enabled_rules}/{total_rules} 条启用"
        )

        # Build unique display labels keyed to cinema_id so filtering never breaks on custom aliases or duplicate names
        prev_cid = self._filter_cinema_map.get(self.filter_cinema_var.get(), "")
        name_counts: dict[str, int] = {}
        for c in self.config_data.cinemas:
            name_counts[c.name] = name_counts.get(c.name, 0) + 1

        new_map: dict[str, str] = {"全部影院": ""}
        labels = ["全部影院"]
        selected_label = "全部影院"
        for c in self.config_data.cinemas:
            label = f"{c.name} (#{c.maoyan_id})" if name_counts[c.name] > 1 and c.maoyan_id else c.name
            new_map[label] = c.id
            labels.append(label)
            if c.id == prev_cid:
                selected_label = label

        self._filter_cinema_map = new_map
        self.filter_cinema_combo.configure(values=labels)
        self.filter_cinema_var.set(selected_label)

    def _save_and_apply(self, candidate: AppConfig) -> bool:
        """Persist candidate config to disk FIRST; only mutate in-memory UI & engine state on success."""
        try:
            save_config(candidate)
        except OSError as error:
            logger.exception("Failed to save configuration")
            messagebox.showerror("保存配置失败", f"无法写入配置文件，本次修改未生效：\n{error}", parent=self)
            return False
        self.config_data = candidate
        self.engine.update_config(self.config_data)
        self._update_summary()
        return True

    def _cinema_name_by_id(self, cid: str) -> str:
        found = next((c.name for c in self.config_data.cinemas if c.id == cid), None)
        return found or "未知影院"

    def _rule_scope_text(self, scope_mode: str, cinema_ids: list[str]) -> str:
        if scope_mode == "all":
            return "全部已启用影院"
        if not cinema_ids:
            return "未选择影院（暂不生效）"
        names = [self._cinema_name_by_id(cid) for cid in cinema_ids]
        if len(names) == 1:
            return names[0]
        return f"{names[0]} 等 {len(names)} 家"

    def _refresh_cinema_tree(self) -> None:
        self.cinema_tree.delete(*self.cinema_tree.get_children())
        for cinema in self.config_data.cinemas:
            tag = () if cinema.enabled else ("disabled",)
            self.cinema_tree.insert(
                "",
                "end",
                iid=cinema.id,
                values=("启用" if cinema.enabled else "停用", cinema.name, cinema.maoyan_id, cinema.url),
                tags=tag,
            )

    def _refresh_rule_tree(self) -> None:
        self.rule_tree.delete(*self.rule_tree.get_children())
        for rule in self.config_data.rules:
            tag = () if (rule.enabled and (rule.scope_mode == "all" or bool(rule.cinema_ids))) else ("disabled",)
            self.rule_tree.insert(
                "",
                "end",
                iid=rule.id,
                values=(
                    "启用" if rule.enabled else "停用",
                    rule.pattern,
                    MODE_LABELS.get(rule.mode, rule.mode),
                    self._rule_scope_text(rule.scope_mode, rule.cinema_ids),
                    rule.filter_summary(),
                ),
                tags=tag,
            )

    # ------------------------------------------------------------------
    # Cinema CRUD + Auto-Probe
    # ------------------------------------------------------------------
    def _select_cinema(self, _: object = None) -> None:
        selected = self.cinema_tree.selection()
        if not selected:
            self.update_cinema_btn.configure(state="disabled")
            return
        cinema = next((item for item in self.config_data.cinemas if item.id == selected[0]), None)
        if cinema:
            self.cinema_name_var.set(cinema.name)
            self.cinema_url_var.set(cinema.url)
            self.cinema_enabled_var.set(cinema.enabled)
            self.update_cinema_btn.configure(state="normal")

    def _validate_cinema_inputs(self, exclude_id: str | None = None) -> tuple[str, str, bool] | None:
        raw_url = self.cinema_url_var.get().strip()
        try:
            url = normalize_cinema_url(raw_url)
            maoyan_id = extract_maoyan_cinema_id(url)
        except ValueError as error:
            messagebox.showerror("影院链接或 ID 无效", str(error), parent=self)
            return None

        for existing in self.config_data.cinemas:
            if existing.id != exclude_id and existing.maoyan_id == maoyan_id:
                messagebox.showwarning(
                    "影院已存在",
                    f"猫眼 ID {maoyan_id} 已存在于列表中（{existing.name}），请勿重复添加。",
                    parent=self,
                )
                return None

        name = self.cinema_name_var.get().strip() or f"猫眼影院 #{maoyan_id}"
        return name, url, bool(self.cinema_enabled_var.get())

    def _add_cinema(self) -> None:
        validated = self._validate_cinema_inputs()
        if not validated:
            return
        name, url, enabled = validated
        candidate = copy.deepcopy(self.config_data)
        candidate.cinemas.append(Cinema.create(name, url, enabled=enabled))
        if not self._save_and_apply(candidate):
            return
        self._refresh_cinema_tree()
        self._clear_cinema_form()
        self._log(f"已添加电影院：{name}（{url}）")

    def _update_cinema(self) -> None:
        selected = self.cinema_tree.selection()
        if not selected:
            return
        target_id = selected[0]
        validated = self._validate_cinema_inputs(exclude_id=target_id)
        if not validated:
            return
        name, url, enabled = validated
        candidate = copy.deepcopy(self.config_data)
        cinema = next((item for item in candidate.cinemas if item.id == target_id), None)
        if not cinema:
            return
        url_changed = cinema.url != url
        cinema.name = name
        cinema.url = url
        cinema.enabled = enabled
        if not self._save_and_apply(candidate):
            return
        if url_changed:
            self.engine.reset_baseline(cinema_id=cinema.id)
            self._cinema_shows.pop(cinema.id, None)
            self._cinema_matched_keys.pop(cinema.id, None)
            self._cinema_new_keys.pop(cinema.id, None)
            self._log(f"影院地址已变更，已重置 {name} 的基线。")
        self._refresh_cinema_tree()
        self._refresh_rule_tree()
        self._render_show_table()
        self._clear_cinema_form()
        self._log(f"已更新电影院：{name}")

    def _toggle_cinema_enabled(self) -> None:
        selected = self.cinema_tree.selection()
        if not selected:
            return
        target_id = selected[0]
        candidate = copy.deepcopy(self.config_data)
        cinema = next((item for item in candidate.cinemas if item.id == target_id), None)
        if not cinema:
            return
        cinema.enabled = not cinema.enabled
        if not self._save_and_apply(candidate):
            return
        self._refresh_cinema_tree()
        self.cinema_tree.selection_set(cinema.id)
        self.cinema_enabled_var.set(cinema.enabled)
        self._log(f"{'已启用' if cinema.enabled else '已停用'}电影院：{cinema.name}")

    def _delete_cinema(self) -> None:
        selected = self.cinema_tree.selection()
        if not selected:
            return
        target_id = selected[0]
        cinema = next((item for item in self.config_data.cinemas if item.id == target_id), None)
        if not cinema:
            return
        if not messagebox.askyesno("删除电影院", f"确定删除“{cinema.name}”及其监测基线吗？", parent=self):
            return

        candidate = copy.deepcopy(self.config_data)
        candidate.cinemas = [item for item in candidate.cinemas if item.id != target_id]
        orphaned_rules: list[str] = []
        for rule in candidate.rules:
            if rule.scope_mode == "selected" and target_id in rule.cinema_ids:
                rule.cinema_ids = [cid for cid in rule.cinema_ids if cid != target_id]
                if not rule.cinema_ids:
                    orphaned_rules.append(rule.pattern)

        if not self._save_and_apply(candidate):
            return

        self.engine.reset_baseline(cinema_id=target_id)
        self._cinema_shows.pop(target_id, None)
        self._cinema_matched_keys.pop(target_id, None)
        self._cinema_new_keys.pop(target_id, None)
        self._cinema_movie_titles.pop(target_id, None)
        self._refresh_cinema_tree()
        self._refresh_rule_tree()
        self._render_show_table()
        self._clear_cinema_form()
        self._log(f"已删除电影院：{cinema.name}")
        for pattern in orphaned_rules:
            self._log(f"提示：规则“{pattern}”限定的影院已全部删除，已保持限定模式（暂不生效，不会自动扩大到其他影院）。")

    def _clear_cinema_form(self) -> None:
        self.cinema_tree.selection_remove(self.cinema_tree.selection())
        self.cinema_name_var.set("")
        self.cinema_url_var.set("")
        self.cinema_enabled_var.set(True)
        self.update_cinema_btn.configure(state="disabled")

    def _probe_cinema_name(self) -> None:
        if self._is_probing:
            return
        raw = self.cinema_url_var.get().strip()
        try:
            url = normalize_cinema_url(raw)
            maoyan_id = extract_maoyan_cinema_id(url)
        except ValueError as error:
            messagebox.showerror("影院链接或 ID 无效", str(error), parent=self)
            return

        self.cinema_url_var.set(url)
        self._is_probing = True
        self._probe_seq += 1
        seq = self._probe_seq
        self._probe_target_maoyan_id = maoyan_id
        self.probe_button.configure(state="disabled", text="识别中…")
        self._log(f"正在从猫眼获取影院信息：{url}")

        def worker() -> None:
            try:
                with tempfile.TemporaryDirectory(
                    prefix="cinema-probe-", ignore_cleanup_errors=True
                ) as tmp:
                    source = MaoyanSource(Path(tmp) / "edge-profile")
                    try:
                        result = source.probe_cinema(url)
                        self.event_queue.put(
                            ("probe_ok", {"seq": seq, "maoyan_id": maoyan_id, "url": url, "result": result})
                        )
                    finally:
                        source.close()
            except Exception as error:
                self.event_queue.put(("probe_error", {"seq": seq, "error": str(error)}))

        threading.Thread(target=worker, name=f"cinema-probe-{seq}", daemon=True).start()

    def _open_maoyan_directory(self) -> None:
        try:
            open_edge_window(MAOYAN_CINEMA_DIRECTORY_URL, data_dir() / "manual-edge-profile")
            self._log("已在独立 Edge 窗口打开猫眼影院列表，找到目标影院后复制地址栏链接或数字 ID 即可。")
        except (BrowserUnavailableError, OSError) as error:
            messagebox.showerror("无法打开 Edge", str(error), parent=self)

    # ------------------------------------------------------------------
    # Movie WatchRule CRUD + Movie Picker
    # ------------------------------------------------------------------
    def _select_rule(self, _: object = None) -> None:
        selected = self.rule_tree.selection()
        if not selected:
            self.update_rule_btn.configure(state="disabled")
            return
        rule = next((item for item in self.config_data.rules if item.id == selected[0]), None)
        if rule:
            self.rule_pattern_var.set(rule.pattern)
            self.rule_mode_var.set(MODE_LABELS.get(rule.mode, MODE_LABELS["contains"]))
            self._selected_rule_scope_mode = rule.scope_mode
            self._selected_rule_cinema_ids = list(rule.cinema_ids)
            self.rule_scope_var.set(self._rule_scope_text(rule.scope_mode, rule.cinema_ids))
            self.rule_hall_var.set(rule.hall_or_version)
            self.rule_date_from_var.set(rule.date_from)
            self.rule_date_to_var.set(rule.date_to)
            self.rule_enabled_var.set(rule.enabled)
            self.update_rule_btn.configure(state="normal")

    def _choose_rule_cinemas(self) -> None:
        dialog = _CinemaScopeDialog(
            self,
            self.config_data.cinemas,
            self._selected_rule_scope_mode,
            self._selected_rule_cinema_ids,
        )
        self.wait_window(dialog)
        if dialog.result is not None:
            mode, cids = dialog.result
            self._selected_rule_scope_mode = mode
            self._selected_rule_cinema_ids = cids
            self.rule_scope_var.set(self._rule_scope_text(mode, cids))

    def _validate_rule_inputs(self) -> dict[str, Any] | None:
        pattern = self.rule_pattern_var.get().strip()
        mode = LABEL_MODES.get(self.rule_mode_var.get(), "contains")
        if not pattern:
            messagebox.showerror("缺少片名", "请填写影片名称、关键词或正则表达式。", parent=self)
            return None
        if mode == "regex":
            try:
                validate_regex_pattern(pattern)
            except ValueError as error:
                messagebox.showerror("正则表达式无效或不安全", str(error), parent=self)
                return None
        try:
            date_from = validate_iso_date(self.rule_date_from_var.get())
            date_to = validate_iso_date(self.rule_date_to_var.get())
        except ValueError as error:
            messagebox.showerror("日期格式无效", str(error), parent=self)
            return None
        if date_from and date_to and date_from > date_to:
            messagebox.showerror("日期范围无效", "起始日期不能晚于结束日期。", parent=self)
            return None
        return {
            "pattern": pattern,
            "mode": mode,
            "enabled": bool(self.rule_enabled_var.get()),
            "scope_mode": self._selected_rule_scope_mode,
            "cinema_ids": list(self._selected_rule_cinema_ids),
            "hall_or_version": self.rule_hall_var.get().strip(),
            "date_from": date_from,
            "date_to": date_to,
        }

    def _add_rule(self) -> None:
        data = self._validate_rule_inputs()
        if not data:
            return
        rule = WatchRule.create(**data)
        candidate = copy.deepcopy(self.config_data)
        candidate.rules.append(rule)
        if not self._save_and_apply(candidate):
            return
        self._refresh_rule_tree()
        self._recompute_matched_in_view()
        self._clear_rule_form()
        self._log(f"已添加影片监控规则：{rule.pattern}")

    def _update_rule(self) -> None:
        selected = self.rule_tree.selection()
        if not selected:
            return
        target_id = selected[0]
        data = self._validate_rule_inputs()
        if not data:
            return
        candidate = copy.deepcopy(self.config_data)
        rule = next((item for item in candidate.rules if item.id == target_id), None)
        if not rule:
            return
        old_fp = rule.matching_fingerprint()
        rule.pattern = str(data["pattern"])
        rule.mode = str(data["mode"])
        rule.enabled = bool(data["enabled"])
        rule.scope_mode = str(data["scope_mode"])
        rule.cinema_ids = list(data["cinema_ids"]) if rule.scope_mode == "selected" else []
        rule.hall_or_version = str(data["hall_or_version"])
        rule.date_from = str(data["date_from"])
        rule.date_to = str(data["date_to"])
        fp_changed = rule.matching_fingerprint() != old_fp
        if not self._save_and_apply(candidate):
            return
        if fp_changed:
            self.engine.reset_baseline(rule_id=rule.id)
            self._log(f"规则“{rule.pattern}”条件已变更，已重置该规则基线。")
        self._refresh_rule_tree()
        self._recompute_matched_in_view()
        self._clear_rule_form()
        self._log(f"已更新影片监控规则：{rule.pattern}")

    def _toggle_rule_enabled(self) -> None:
        selected = self.rule_tree.selection()
        if not selected:
            return
        target_id = selected[0]
        candidate = copy.deepcopy(self.config_data)
        rule = next((item for item in candidate.rules if item.id == target_id), None)
        if not rule:
            return
        rule.enabled = not rule.enabled
        if not self._save_and_apply(candidate):
            return
        self._refresh_rule_tree()
        self.rule_tree.selection_set(rule.id)
        self.rule_enabled_var.set(rule.enabled)
        self._recompute_matched_in_view()
        self._log(f"{'已启用' if rule.enabled else '已停用'}影片规则：{rule.pattern}")

    def _delete_rule(self) -> None:
        selected = self.rule_tree.selection()
        if not selected:
            return
        target_id = selected[0]
        rule = next((item for item in self.config_data.rules if item.id == target_id), None)
        if not rule:
            return
        if not messagebox.askyesno("删除影片规则", f"确定删除影片监控“{rule.pattern}”吗？", parent=self):
            return
        candidate = copy.deepcopy(self.config_data)
        candidate.rules = [item for item in candidate.rules if item.id != target_id]
        if not self._save_and_apply(candidate):
            return
        self.engine.reset_baseline(rule_id=target_id)
        self._refresh_rule_tree()
        self._recompute_matched_in_view()
        self._clear_rule_form()
        self._log(f"已删除影片监控：{rule.pattern}")

    def _clear_rule_form(self) -> None:
        self.rule_tree.selection_remove(self.rule_tree.selection())
        self.rule_pattern_var.set("")
        self.rule_mode_var.set(MODE_LABELS["contains"])
        self._selected_rule_scope_mode = "all"
        self._selected_rule_cinema_ids = []
        self.rule_scope_var.set("全部已启用影院")
        self.rule_hall_var.set("")
        self.rule_date_from_var.set("")
        self.rule_date_to_var.set("")
        self.rule_enabled_var.set(True)
        self.update_rule_btn.configure(state="disabled")

    def _open_movie_picker(self) -> None:
        if not self._cinema_movie_titles:
            messagebox.showinfo(
                "尚未获取片单",
                "请先点击“立即检查一次”或使用左侧“自动获取名称”，程序会自动收录影院当前在映片单供快选。",
                parent=self,
            )
            return
        catalog: list[tuple[str, list[str]]] = []
        for cid, titles in self._cinema_movie_titles.items():
            if not titles:
                continue
            label = "最近识别影院" if cid == "__probe__" else self._cinema_name_by_id(cid)
            catalog.append((label, titles))
        dialog = _MoviePickerDialog(self, catalog)
        self.wait_window(dialog)
        if not dialog.selected_titles:
            return
        candidate = copy.deepcopy(self.config_data)
        existing_patterns = {rule.pattern.casefold() for rule in candidate.rules}
        added = 0
        for title in dialog.selected_titles:
            if title.casefold() in existing_patterns:
                continue
            candidate.rules.append(WatchRule.create(title, mode="contains"))
            existing_patterns.add(title.casefold())
            added += 1
        if added and self._save_and_apply(candidate):
            self._refresh_rule_tree()
            self._recompute_matched_in_view()
            self._log(f"已从在映片单快速添加 {added} 部监控影片。")

    # ------------------------------------------------------------------
    # Settings & Push
    # ------------------------------------------------------------------
    def _toggle_token(self) -> None:
        self.token_entry.configure(show="" if self.show_token_var.get() else "•")

    def _update_push_hint(self) -> None:
        provider = LABEL_PROVIDERS.get(self.provider_var.get(), "none")
        hints = {
            "none": "发现新增排片时仅在本机弹窗/响铃提醒。",
            "bark": "填写 Bark Key（或自建 Bark 完整地址，如 https://bark.example.com/你的Key），通知可直达购票页。",
            "pushplus": "在 pushplus.plus 获取 Token，填入上方 Token 框，支持微信、App、邮件推送。",
            "serverchan": "支持 Server酱 Turbo（SCT...）及 Server酱³（sctp...），将 SendKey 填入 Token 框即可自动识别。",
            "wecom": "在企业微信群添加机器人，将生成的 HTTPS Webhook 地址填入下方 Webhook URL 框。",
            "feishu": "在飞书群添加自定义机器人（无需加签，建议关键词设“排片”），填入 HTTPS Webhook 地址。",
            "dingtalk": "在钉钉群添加自定义机器人（关键词模式，建议设“排片”），填入 HTTPS Webhook 地址。",
            "webhook": "填写接收 JSON 的 HTTPS Webhook 地址；请求体为 {title, body, url}，HTTP 2xx 视为成功。",
        }
        self.push_hint_var.set(hints.get(provider, ""))
        self.token_entry.configure(state="normal" if provider in TOKEN_PROVIDERS else "disabled")
        self.webhook_entry.configure(state="normal" if provider in WEBHOOK_PROVIDERS else "disabled")

    def _save_settings(self, quiet: bool = False) -> bool:
        try:
            poll = max(15, min(3600, int(self.poll_var.get())))
            q_start = max(0, min(23, int(self.quiet_start_var.get())))
            q_end = max(0, min(23, int(self.quiet_end_var.get())))
        except (ValueError, tk.TclError):
            if not quiet:
                messagebox.showerror("参数无效", "检查间隔与静默时间必须是有效数字。", parent=self)
            return False

        provider = LABEL_PROVIDERS.get(self.provider_var.get(), "none")
        webhook = self.webhook_var.get().strip()
        if provider in WEBHOOK_PROVIDERS:
            parsed = urlparse(webhook)
            if parsed.scheme != "https" or not parsed.hostname:
                if not quiet:
                    messagebox.showerror("Webhook 无效", "Webhook 必须是有效的 HTTPS 地址。", parent=self)
                return False

        candidate = copy.deepcopy(self.config_data)
        candidate.poll_seconds = poll
        candidate.quiet_hours = QuietHours(
            enabled=bool(self.quiet_enabled_var.get()),
            start_hour=q_start,
            end_hour=q_end,
            allow_manual_check=bool(self.quiet_allow_manual_var.get()),
        )
        old_n = self.config_data.notification
        new_token = self.token_var.get().strip()
        candidate.notification = NotificationSettings(
            provider=provider,
            token=new_token,
            webhook_url=webhook,
            desktop_toast=bool(self.desktop_toast_var.get()),
            sound=bool(self.sound_var.get()),
            notify_on_issue=bool(self.notify_issue_var.get()),
            preserved_token_cipher="" if new_token else old_n.preserved_token_cipher,
            preserved_webhook_cipher="" if webhook else old_n.preserved_webhook_cipher,
            secret_load_error="" if (new_token or webhook) else old_n.secret_load_error,
        )
        if not self._save_and_apply(candidate):
            return False
        if not quiet:
            messagebox.showinfo("已保存", "设置已保存并立即生效。", parent=self)
        return True

    def _test_push(self) -> None:
        if self._is_testing_push:
            return
        if not self._save_settings(quiet=True):
            return
        settings = copy.deepcopy(self.config_data.notification)
        sample_url = self.config_data.cinemas[0].url if self.config_data.cinemas else "https://www.maoyan.com/cinemas"
        self._is_testing_push = True
        self.test_push_button.configure(state="disabled", text="发送中…")

        def worker() -> None:
            try:
                result = send_notification(
                    settings,
                    "影院排片监测：测试通知成功",
                    "如果你看到这条消息，说明推送渠道配置可用。",
                    sample_url,
                )
                self.event_queue.put(("push_test_ok", result))
            except Exception as error:
                self.event_queue.put(("push_test_error", str(error)))

        threading.Thread(target=worker, name="push-test", daemon=True).start()

    # ------------------------------------------------------------------
    # Monitor Controls (State Machine with run_id)
    # ------------------------------------------------------------------
    def _validate_ready_to_monitor(self) -> bool:
        if not self._save_settings(quiet=True):
            return False
        if not any(c.enabled for c in self.config_data.cinemas):
            messagebox.showwarning("没有已启用的影院", "请先在“影院与影片”中添加并启用至少一家影院。", parent=self)
            self.notebook.select(self.targets_tab)
            return False
        if not any(r.enabled for r in self.config_data.rules):
            messagebox.showwarning("没有已启用的影片", "请先在“影院与影片”中添加并启用至少一条影片规则。", parent=self)
            self.notebook.select(self.targets_tab)
            return False
        return True

    def _toggle_monitor(self) -> None:
        if self.engine.running:
            self.engine.stop()
            # Disable BOTH start & check while stopping so a check click is never dropped during STOPPING
            self.start_button.configure(state="disabled")
            self.check_button.configure(state="disabled")
            return
        if not self._validate_ready_to_monitor():
            return
        self._active_run_id = self.engine.start()
        self.start_button.configure(text="停止监测", state="normal")
        self.check_button.configure(state="normal")

    def _check_once(self) -> None:
        if not self._validate_ready_to_monitor():
            return
        was_running = self.engine.running
        run_id = self.engine.check_once()
        if not was_running:
            self._active_run_id = run_id
            self.check_button.configure(state="disabled")
            self.start_button.configure(state="disabled")
            self._set_status("正在检查…", "active")

    def _reset_all_baselines(self) -> None:
        if not messagebox.askyesno(
            "重置监测基线",
            "重置基线后，下一次检查会把当前所有匹配场次重新记录为基准（不推送），之后新出现的场次才会提醒。\n\n确定重置吗？",
            parent=self,
        ):
            return
        self.engine.reset_baseline()
        self._cinema_new_keys.clear()
        self._render_show_table()
        self._log("已重置全部监测基线，下次检查将重新建立基准。")

    def _open_selected_cinema(self) -> None:
        show_sel = self.show_tree.selection() if hasattr(self, "show_tree") else ()
        if show_sel and self.notebook.index(self.notebook.select()) == 0:
            url = self._show_row_urls.get(show_sel[0])
            if url:
                self._open_url_in_edge(url)
                return
        selected = self.cinema_tree.selection() if hasattr(self, "cinema_tree") else ()
        cinema = None
        if selected:
            cinema = next((item for item in self.config_data.cinemas if item.id == selected[0]), None)
        if not cinema:
            cinema = next((c for c in self.config_data.cinemas if c.enabled), None) or (
                self.config_data.cinemas[0] if self.config_data.cinemas else None
            )
        if not cinema:
            self._open_maoyan_directory()
            return
        self._open_url_in_edge(cinema.url)

    def _open_url_in_edge(self, url: str) -> None:
        try:
            open_edge_window(url, data_dir() / "manual-edge-profile")
        except (BrowserUnavailableError, OSError) as error:
            messagebox.showerror("无法打开 Edge", str(error), parent=self)

    # ------------------------------------------------------------------
    # Showtimes & History Rendering
    # ------------------------------------------------------------------
    def _recompute_matched_in_view(self) -> None:
        rules = [r for r in self.config_data.rules if r.enabled]
        for cid, shows in self._cinema_shows.items():
            self._cinema_matched_keys[cid] = {
                show.key for show in shows if any(rule.matches_show(show) for rule in rules)
            }
        self._render_show_table()

    def _sort_shows_by(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = False
        self._render_show_table()

    def _render_show_table(self) -> None:
        prev_selection = list(self.show_tree.selection())
        prev_yview = self.show_tree.yview()[0] if self.show_tree.get_children() else 0.0

        self.show_tree.delete(*self.show_tree.get_children())
        self._show_row_urls.clear()
        self._show_row_titles.clear()

        selected_cid = self._filter_cinema_map.get(self.filter_cinema_var.get(), "")
        keyword_filter = self.filter_keyword_var.get().strip().casefold()
        only_matched = self.only_matched_var.get()
        cinema_aliases = {c.id: c.name for c in self.config_data.cinemas}

        rows: list[tuple[tuple[str, ...], str, Show]] = []
        total_all = 0
        for cid, shows in self._cinema_shows.items():
            if cid not in cinema_aliases:
                continue
            matched_keys = self._cinema_matched_keys.get(cid, set())
            new_keys = self._cinema_new_keys.get(cid, set())
            display_cinema = cinema_aliases[cid]
            for show in shows:
                total_all += 1
                is_new = show.key in new_keys
                is_matched = show.key in matched_keys
                if only_matched and not is_matched:
                    continue
                if selected_cid and show.cinema_id != selected_cid:
                    continue
                if keyword_filter and keyword_filter not in show.movie_title.casefold():
                    continue
                state_text = "★ 新增" if is_new else ("已监控" if is_matched else "其他")
                tag = "new_show" if is_new else ("" if is_matched else "other_show")
                time_label = f"{show.start_time}-{show.end_time}" if show.end_time else show.start_time
                values = (
                    state_text,
                    display_cinema,
                    show.movie_title,
                    show.show_date,
                    time_label,
                    show.language,
                    show.hall,
                )
                rows.append((values, tag, show))

        col_idx = {"state": 0, "cinema": 1, "movie": 2, "date": 3, "time": 4, "language": 5, "hall": 6}.get(
            self._sort_column, 3
        )
        rows.sort(
            key=lambda item: (item[0][col_idx], item[0][3], item[0][4], item[0][2]),
            reverse=self._sort_reverse,
        )

        inserted_iids: set[str] = set()
        for values, tag, show in rows:
            iid = show.key
            if iid in inserted_iids:
                continue
            inserted_iids.add(iid)
            tags = (tag,) if tag else ()
            self.show_tree.insert("", "end", iid=iid, values=values, tags=tags)
            self._show_row_urls[iid] = show.booking_url or show.cinema_url
            self._show_row_titles[iid] = show.movie_title

        restored = [iid for iid in prev_selection if iid in inserted_iids]
        if restored:
            self.show_tree.selection_set(restored)
        if inserted_iids and prev_yview > 0:
            self.show_tree.yview_moveto(prev_yview)

        self.show_count_var.set(f"显示 {len(inserted_iids)} / 共 {total_all} 场（双击打开选座页）")

    def _open_selected_show(self, event: Any = None) -> None:
        target_iid = ""
        if event is not None and hasattr(event, "y"):
            target_iid = self.show_tree.identify_row(event.y)
        if not target_iid:
            selected = self.show_tree.selection()
            target_iid = selected[0] if selected else ""
        if not target_iid:
            return
        url = self._show_row_urls.get(target_iid)
        if url:
            self._open_url_in_edge(url)

    def _show_table_context_menu(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        row = self.show_tree.identify_row(event.y)
        if not row:
            return
        self.show_tree.selection_set(row)
        self._show_menu.tk_popup(event.x_root, event.y_root)

    def _add_selected_show_to_rules(self) -> None:
        selected = self.show_tree.selection()
        if not selected:
            return
        title = self._show_row_titles.get(selected[0], "").strip()
        if not title:
            return
        if any(rule.pattern.casefold() == title.casefold() for rule in self.config_data.rules):
            self._log(f"“{title}”已在监控规则列表中。")
            return
        candidate = copy.deepcopy(self.config_data)
        candidate.rules.append(WatchRule.create(title, mode="contains"))
        if not self._save_and_apply(candidate):
            return
        self._refresh_rule_tree()
        self._recompute_matched_in_view()
        self._log(f"已将《{title}》加入监控列表。")

    def _refresh_history_tree(self) -> None:
        self.history_tree.delete(*self.history_tree.get_children())
        self._history_row_urls.clear()
        records: list[AlertRecord] = self.engine.store.list_alerts(limit=300)
        for rec in records:
            iid = f"hist-{rec.id}"
            self.history_tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    rec.detected_at,
                    rec.cinema_name,
                    rec.movie_title,
                    rec.show_date,
                    rec.start_time,
                    rec.language,
                    rec.hall,
                    rec.push_result,
                ),
            )
            self._history_row_urls[iid] = rec.booking_url
        self.history_count_var.set(f"最近 {len(records)} 条记录（最多显示 300 条，双击打开选座页）")

    def _open_selected_history(self, event: Any = None) -> None:
        target_iid = ""
        if event is not None and hasattr(event, "y"):
            target_iid = self.history_tree.identify_row(event.y)
        if not target_iid:
            selected = self.history_tree.selection()
            target_iid = selected[0] if selected else ""
        if not target_iid:
            return
        url = self._history_row_urls.get(target_iid)
        if url:
            self._open_url_in_edge(url)

    def _clear_history(self) -> None:
        if not messagebox.askyesno("清空历史记录", "确定清空所有历史新增排片记录吗？（不会影响监测基线）", parent=self):
            return
        self.engine.store.clear_alerts()
        self._refresh_history_tree()

    # ------------------------------------------------------------------
    # Event Loop & Non-Blocking Notifications
    # ------------------------------------------------------------------
    def _set_status(self, text: str, level: str = "idle") -> None:
        self.status_var.set(text)
        style_map = {"idle": "StatusIdle.TLabel", "active": "StatusActive.TLabel", "warn": "StatusWarn.TLabel"}
        self.status_label.configure(style=style_map.get(level, "StatusIdle.TLabel"))

    def _is_stale_run(self, payload: Any) -> bool:
        if isinstance(payload, dict) and "run_id" in payload:
            try:
                run_id = int(payload["run_id"])
            except (TypeError, ValueError):
                return False
            if self._active_run_id and run_id != self._active_run_id:
                return True
        return False

    def _dispatch_event(self, kind: str, payload: Any) -> None:
        if kind == "log":
            self._log(str(payload))
        elif kind == "status":
            if self._is_stale_run(payload):
                return
            text = str(payload.get("text", "")) if isinstance(payload, dict) else str(payload)
            level = "warn" if ("静默" in text or "停止" in text) else "active"
            self._set_status(text, level)
        elif kind == "error":
            self._log("错误：" + str(payload))
        elif kind == "checked":
            if self._is_stale_run(payload):
                return
            info = payload if isinstance(payload, dict) else {}
            if info.get("skipped"):
                self.last_check_var.set(f"静默时段 · {info.get('resume', '08:00')} 自动恢复")
            else:
                self.last_check_var.set(f"最近检查 {info.get('time', '')} · 共 {info.get('total', 0)} 场")
        elif kind == "next_check":
            if self._is_stale_run(payload):
                return
            next_time = str(payload.get("time", "")) if isinstance(payload, dict) else str(payload)
            current = self.last_check_var.get().split(" · 下次")[0]
            self.last_check_var.set(f"{current} · 下次 {next_time}")
        elif kind == "scan" and isinstance(payload, dict):
            self._handle_scan(payload)
        elif kind == "new" and isinstance(payload, dict):
            self._handle_new(payload)
        elif kind == "history_updated":
            self._refresh_history_tree()
        elif kind == "stopped":
            if self._is_stale_run(payload):
                return
            self._set_status("已停止", "idle")
            self.start_button.configure(text="开始实时监测", state="normal")
            self.check_button.configure(state="normal")
        elif kind == "probe_ok" and isinstance(payload, dict):
            self._handle_probe_ok(payload)
        elif kind == "probe_error":
            self._is_probing = False
            self.probe_button.configure(state="normal", text="自动获取名称")
            detail = str(payload.get("error", payload)) if isinstance(payload, dict) else str(payload)
            self._log(f"自动识别影院失败：{detail}")
            if not self._closing:
                messagebox.showerror("识别失败", detail, parent=self)
        elif kind == "push_test_ok":
            self._is_testing_push = False
            self.test_push_button.configure(state="normal", text="发送测试推送")
            if not self._closing:
                messagebox.showinfo("推送成功", str(payload), parent=self)
        elif kind == "push_test_error":
            self._is_testing_push = False
            self.test_push_button.configure(state="normal", text="发送测试推送")
            if not self._closing:
                messagebox.showerror("推送失败", str(payload), parent=self)

    def _drain_events(self) -> None:
        if self._closing:
            return
        try:
            processed = 0
            while processed < MAX_EVENTS_PER_TICK:
                try:
                    kind, payload = self.event_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                try:
                    self._dispatch_event(kind, payload)
                except Exception as error:
                    logger.exception("Error dispatching UI event %s", kind)
                    try:
                        self._log(f"处理界面事件 {kind} 时异常：{error}")
                    except tk.TclError:
                        pass
        finally:
            if not self._closing:
                self.after(200, self._drain_events)

    def _handle_probe_ok(self, payload: dict[str, Any]) -> None:
        self._is_probing = False
        self.probe_button.configure(state="normal", text="自动获取名称")
        if payload.get("seq") != self._probe_seq:
            return
        result = payload.get("result")
        if result is None:
            return
        name = getattr(result, "cinema_name", "")
        titles = getattr(result, "movie_titles", [])
        if titles:
            self._cinema_movie_titles["__probe__"] = list(titles)
        # Only update the cinema name input if the URL field still points to the same cinema ID
        try:
            current_mid = extract_maoyan_cinema_id(self.cinema_url_var.get())
        except ValueError:
            current_mid = ""
        if name and current_mid == str(payload.get("maoyan_id", "")):
            self.cinema_name_var.set(name)
        self._log(f"识别影院成功：{name}（当前在映 {len(titles)} 部影片）")

    def _handle_scan(self, payload: dict[str, Any]) -> None:
        cid = str(payload.get("cinema_id", ""))
        shows = payload.get("shows", [])
        if not cid or not isinstance(shows, list):
            return
        # Drop delayed scans for cinemas that were already deleted
        if not any(c.id == cid for c in self.config_data.cinemas):
            return
        revision = payload.get("revision")
        if isinstance(revision, int) and revision != self.engine.config_revision:
            return

        self._cinema_shows[cid] = shows
        current_keys = {show.key for show in shows}
        matched_keys = payload.get("matched_keys")
        if isinstance(matched_keys, set):
            self._cinema_matched_keys[cid] = matched_keys & current_keys
        new_keys = payload.get("new_keys")
        # Intersect previous new_keys with current live shows so expired shows never leak memory
        retained_new = self._cinema_new_keys.get(cid, set()) & current_keys
        if isinstance(new_keys, set):
            retained_new |= new_keys & current_keys
        self._cinema_new_keys[cid] = retained_new

        movie_titles = payload.get("movie_titles")
        if isinstance(movie_titles, list):
            self._cinema_movie_titles[cid] = list(movie_titles)
        self._render_show_table()

    def _handle_new(self, payload: dict[str, Any]) -> None:
        if payload.get("sound", True):
            try:
                import winsound

                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except (ImportError, RuntimeError):
                self.bell()

        title = str(payload.get("title", "发现新排片"))
        body = str(payload.get("body", ""))
        push_result = str(payload.get("push_result", ""))
        target_url = str(payload.get("target_url", ""))
        self._log(f"★ {title}；{push_result}")
        try:
            self._refresh_history_tree()
        except Exception as error:
            logger.exception("Failed refreshing history after new alert")
            self._log(f"刷新历史列表失败（不影响提醒）：{error}")
        try:
            flash_window_handle(self.winfo_id())
        except tk.TclError:
            pass
        if payload.get("desktop_toast", True):
            self._show_nonblocking_alert(title, f"{body}\n\n通知状态：{push_result}", target_url)

    def _show_nonblocking_alert(self, title: str, message: str, target_url: str) -> None:
        self._alert_total_count += 1
        self._alert_messages.append((title, message, target_url))
        if self._alert_popup is not None and self._alert_popup.winfo_exists():
            self._update_alert_popup()
            self._alert_popup.lift()
            return

        popup = tk.Toplevel(self)
        popup.title("发现新排片")
        popup.geometry("460x340")
        popup.attributes("-topmost", True)
        self._alert_popup = popup

        container = ttk.Frame(popup, padding=14)
        container.pack(fill="both", expand=True)

        self._alert_title_var = tk.StringVar()
        ttk.Label(
            container,
            textvariable=self._alert_title_var,
            font=("Microsoft YaHei UI", 12, "bold"),
            foreground="#137333",
        ).pack(anchor="w", pady=(0, 8))

        text_wrap = ttk.Frame(container)
        text_wrap.pack(fill="both", expand=True)
        self._alert_text = tk.Text(text_wrap, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9))
        sb = ttk.Scrollbar(text_wrap, orient="vertical", command=self._alert_text.yview)
        self._alert_text.configure(yscrollcommand=sb.set)
        self._alert_text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        btn_bar = ttk.Frame(container)
        btn_bar.pack(fill="x", pady=(10, 0))
        self._alert_open_btn = ttk.Button(
            btn_bar, text="打开猫眼选座页", style="Accent.TButton", command=self._open_latest_alert_url
        )
        self._alert_open_btn.pack(side="left")
        ttk.Button(btn_bar, text="知道了", command=self._close_alert_popup).pack(side="right")

        popup.protocol("WM_DELETE_WINDOW", self._close_alert_popup)
        self._update_alert_popup()

    def _update_alert_popup(self) -> None:
        if not self._alert_messages:
            return
        latest_title, _, latest_url = self._alert_messages[-1]
        if self._alert_total_count <= 1:
            self._alert_title_var.set(latest_title)
        elif self._alert_total_count > MAX_ALERT_MESSAGES:
            self._alert_title_var.set(
                f"{latest_title}（共 {self._alert_total_count} 条，显示最近 {MAX_ALERT_MESSAGES} 条）"
            )
        else:
            self._alert_title_var.set(f"{latest_title}（共 {self._alert_total_count} 条新通知）")
        self._alert_text.configure(state="normal")
        self._alert_text.delete("1.0", "end")
        chunks = [f"【{t}】\n{m}" for t, m, _ in reversed(self._alert_messages)]
        separator = "\n\n" + ("─" * 36) + "\n\n"
        self._alert_text.insert("1.0", separator.join(chunks))
        self._alert_text.configure(state="disabled")
        self._alert_open_btn.configure(state="normal" if latest_url else "disabled")

    def _open_latest_alert_url(self) -> None:
        if self._alert_messages:
            url = self._alert_messages[-1][2]
            if url:
                self._open_url_in_edge(url)

    def _close_alert_popup(self) -> None:
        self._alert_messages.clear()
        self._alert_total_count = 0
        if self._alert_popup is not None and self._alert_popup.winfo_exists():
            self._alert_popup.destroy()
        self._alert_popup = None

    def _log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {message}\n")
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.log_text.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _on_close(self) -> None:
        self._closing = True
        self._close_alert_popup()
        self.engine.close()
        self.destroy()
