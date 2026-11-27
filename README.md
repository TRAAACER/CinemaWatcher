# 🎬 CinemaWatcher · 影院排片监测（Windows）

[![Release](https://img.shields.io/github/v/release/TRAAACER/CinemaWatcher?label=Release&color=137333)](https://github.com/TRAAACER/CinemaWatcher/releases/latest)
[![CI](https://github.com/TRAAACER/CinemaWatcher/actions/workflows/ci.yml/badge.svg)](https://github.com/TRAAACER/CinemaWatcher/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6)](#快速开始)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)](#方式二源码直接运行)
[![Zero Dependencies](https://img.shields.io/badge/Runtime%20Deps-Zero-brightgreen)](#技术架构与低占用设计)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> **Windows 电影院排片监控与开票提醒工具** —— 支持猫眼任意影院与影片完全自定义监测，精准筛选 **IMAX / 杜比 / 4K / 原版 / 指定日期**，新场次上新第一时间推送至 **Bark（iPhone）/ 微信（Server酱 / PushPlus）/ 企业微信 / 飞书 / 钉钉 / Webhook**。
>
> *A lightweight, zero-dependency Windows desktop app that monitors public Maoyan cinema pages via local Microsoft Edge CDP and alerts you the moment new movie showtimes drop.*
>
> 💡 本项目纯粹 vibe coding 出来的，由 Gemini 4 neon extra high 和 GPT 6 PRO 共同完成，分享出来给大家省省 token，有问题欢迎提 [Issue](https://github.com/TRAAACER/CinemaWatcher/issues)。

---

## 界面预览

| 实时监测与排片一览（新增场次高亮，双击直达选座页） | 影院与影片完全自定义（支持 ID 自动识别、限定影院、版本与日期） |
| :---: | :---: |
| ![实时监测界面](docs/preview-monitor.png) | ![影院与影片自定义界面](docs/preview-targets.png) |

---

## 适用场景

- 🎟️ **抢占黄金场次 / 特殊制式**：蹲守 **IMAX 激光、杜比影院、CGS 中国巨幕、原版 2D/3D** 开票与临时加场。
- 🎞️ **艺术影院与重映特映**：跟踪 **4K 修复经典重映、电影节展映、点映、零点首映场** 放票动态。
- 🏢 **多影院 × 多影片并行盯梢**：同时监控周边多家目标影院与多部待映影片，不用反复手动刷新猫眼 App。
- 📱 **手机即时提醒**：离开电脑也能通过 Bark / 微信 / 群机器人第一时间收到含直达购票链接的通知。

> 本工具仅读取猫眼公开影院详情页，**不登录账号、不自动购票下单、不绕过验证码**。

---

## 核心特性（本项目纯粹vibe coding出来的，由Gemini 4 neon和GPT 6 PRO 共同完成，分享出来给大家省省token，有问题可以提issue。）

### 1. 完全自定义监控影院
- 支持直接输入**纯数字猫眼影院 ID**（如 `12345`），或粘贴 PC 端（`https://www.maoyan.com/cinema/12345`）、手机端（`https://m.maoyan.com/shows/12345`）链接，自动规范化并防重复。
- 内置 **「去猫眼找影院 ↗」** 快捷入口与 **「自动获取名称」** 一键识别官方影院名称及当前在映片单。
- 支持自定义影院备注名称，支持单家影院独立 **启用 / 停用**。

### 2. 完全自定义监控影片规则
- 支持 **包含关键词 / 完全相同 / 正则表达式**（内置 ReDoS 静态安全检测，防止恶意或误写正则卡死界面）。
- 支持按规则 **限定指定影院**（或应用到全部已启用影院），删除最后一家限定影院不会意外扩张为全局规则。
- 支持 **版本 / 影厅筛选**（支持逗号分隔多关键词，如 `IMAX, 杜比, 原版`）与 **日期范围筛选**（`YYYY-MM-DD`）。
- 支持 **「从当前排片快选…」** 与排片表右键一键加入监控，也可提前录入未上映影片等待放场。
- 所有影院、影片、频率与推送配置修改后 **实时热生效**，无需停止重启监测。

### 3. 高可靠去重、重试与桌面交互
- **基线与完整性保护**：首次检查仅建立基线，不误报已有场次；内置 DOM 完整性契约，页面空壳加载不全或改版绝不污染基线。
- **SQLite Outbox 持久化重试**：同一事务原子提交已见场次、新增历史与待推送队列，临时网络波动自动指数退避重试，重启可续传。
- **非阻塞桌面提醒**：发现新排片时弹出非阻塞提醒窗 + 任务栏闪烁 + 提示音，离开电脑不阻塞后台继续监测。
- **实时表格交互**：支持按影院/片名过滤、列排序、切换显示影院全部场次、**双击场次直达猫眼选座页**。

### 4. 多渠道推送一览

| 推送渠道 | 说明与配置方式 |
| --- | --- |
| **仅电脑提醒** | 非阻塞桌面弹窗 + 任务栏闪烁 + 提示音（零配置开箱即用） |
| **Bark（iPhone 推荐）** | 填写 Bark Key 或自建完整 URL（如 `https://bark.example.com/你的Key`），点击通知直达选座页 |
| **PushPlus** | 填写 PushPlus Token，支持推送至微信、App、邮件 |
| **Server酱** | 自动兼容 **Server酱 Turbo（`SCT...`）** 与 **Server酱³（`sctp...`）** |
| **企业微信 / 飞书 / 钉钉机器人** | 填写群机器人 HTTPS Webhook 地址（飞书/钉钉关键词模式建议设置关键词“排片”） |
| **自定义 HTTPS Webhook** | 向任意 HTTPS 地址 POST `{ "title", "body", "url" }` JSON，HTTP 2xx 视为送达 |

---

## 快速开始

### 方式一：直接下载 Windows 免安装版（推荐）

前往 [**GitHub Releases**](https://github.com/TRAAACER/CinemaWatcher/releases/latest) 下载最新的 `CinemaWatcher.exe`，双击即可运行（无需安装 Python，已附 `SHA256.txt` 校验文件）。

> 若 Windows SmartScreen 提示“未知发布者”，选择 **「更多信息 → 仍要运行」** 即可（个人开源项目未购买商业代码签名证书；也可按方式三自行本地编译）。

### 方式二：源码直接运行

运行环境：Windows 10/11、Python 3.11+、本机已安装 Microsoft Edge（**零第三方运行依赖**，仅使用 Python 标准库）。

```powershell
git clone https://github.com/TRAAACER/CinemaWatcher.git
cd CinemaWatcher
python app.py
```

### 方式三：自行打包为单文件 EXE

```powershell
python -m pip install pyinstaller
.\build.ps1 -CleanBuildDir
```

脚本会自动运行全量单元测试、生成 `dist\CinemaWatcher.exe` 并执行 EXE 烟雾校验。

---

## 四步上手指南

1. **添加影院**：进入「影院与影片」→ 点击「去猫眼找影院 ↗」找到目标影院 → 复制地址栏 URL 或数字 ID（如 `12345`）粘贴进来 → 点击「自动获取名称」→「添加为新影院」。
2. **添加影片**：在右侧输入要蹲守的影片名或关键词，按需勾选「限定影院」、填写版本/影厅（如 `IMAX, 杜比`）或日期范围 → 点击「添加为新规则」。
3. **配置推送（可选）**：进入「推送与设置」→ 选择推送渠道并填入 Key / Webhook → 点击「发送测试推送」验证通过。
4. **开始监测**：回到「实时监测」→ 点击「开始实时监测」，即可放在后台自动蹲守排片。

---

## 技术架构与低占用设计

- **零第三方运行依赖**：纯 Python 3.11+ 标准库（`tkinter`、`sqlite3`、`socket`、`urllib`、`ctypes`），自实现精简 RFC 6455 WebSocket + Edge CDP 客户端。
- **低占用与进程洁癖**：
  - 启用 Windows 效率模式（`BELOW_NORMAL_PRIORITY_CLASS` + Power Throttling）与独立无头 Edge Profile（禁用图片加载、限制渲染进程与磁盘缓存）。
  - 每次 Edge 会话绑定独立 **Windows Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）**，程序正常或异常退出时由操作系统保证清理全部后台子进程树。
  - 本机 `127.0.0.1` CDP 通信自动绕过系统代理，开启 Clash / V2Ray 等系统代理软件时仍可稳定连接 Edge。
- **反风控友好策略**：单次导航加载、轻微随机轮询抖动、按影院隔离的 403/限流指数退避、可自定义静默时段（默认 `00:00–08:00`，支持跨午夜）。

---

## 常见问题（FAQ）

<details>
<summary><b>1. 如何获取猫眼影院 ID 或链接？</b></summary>

在软件「影院与影片」页点击 **「去猫眼找影院 ↗」**，在打开的猫眼网页中切换到你的城市并点进目标影院详情页，浏览器地址栏形如 `https://www.maoyan.com/cinema/12345`，直接复制整条链接或其中的数字 `12345` 粘贴到软件里，点击「自动获取名称」即可。
</details>

<details>
<summary><b>2. 为什么通过本机 Edge 读取而不是直接请求 HTTP 接口？</b></summary>

猫眼网页端对直接 HTTP 爬虫和私有接口有较强反爬风控，而复用 Windows 自带的 Microsoft Edge 以低占用无头模式渲染公开页面，既无需额外安装 Playwright/Chromium（安装包仅 ~12 MB），又能稳定解析完整多日排片表。
</details>

<details>
<summary><b>3. 遇到 403 或安全验证提示怎么办？</b></summary>

程序遇到 403 / 429 / 安全验证会自动对该影院触发指数退避重试，同时推送一次异常通知（持续期间不刷屏，恢复后再推送恢复通知）。建议将轮询间隔保持在 **60～180 秒**，或点击「打开猫眼页面」查看页面状态。
</details>

<details>
<summary><b>4. 配置、密钥和数据库保存在哪里？如何卸载？</b></summary>

- 配置文件：`%LOCALAPPDATA%\CinemaWatcher\config.json`（所有推送 Token 与 Webhook 地址均由 **Windows DPAPI** 加密存储）
- 数据库与日志：`%LOCALAPPDATA%\CinemaWatcher\state.sqlite3`、`cinema_watcher.log`
- 卸载：退出程序后删除 `CinemaWatcher.exe`；如需清除历史记录与配置，一并删除 `%LOCALAPPDATA%\CinemaWatcher` 目录即可。
</details>

---

## 开发与测试

```powershell
python -m unittest discover -s tests -v
```

项目结构：

```text
CinemaWatcher/
├── app.py                     # 入口（DPI 感知、效率模式、单实例互斥锁、日志）
├── build.ps1                  # 自动测试 + PyInstaller 打包 + EXE 烟雾校验脚本
├── cinema_watcher/
│   ├── models.py              # 影院/规则/场次模型、URL 规范化与安全正则校验
│   ├── config.py              # DPAPI 加密配置与唯一临时文件原子写入
│   ├── storage.py             # SQLite 基线、v1→v2 迁移、历史记录与 Outbox 重试表
│   ├── edge_cdp.py            # RFC 6455 WebSocket + Edge CDP 客户端（绕过本地代理）
│   ├── source.py              # 猫眼页面提取、完整性校验与精准 403/验证识别
│   ├── notifier.py            # Bark / PushPlus / Server酱 / 企微 / 飞书 / 钉钉 / Webhook
│   ├── monitor.py             # 线程安全监控引擎（配置热更新、静默时段、退避、Outbox）
│   ├── performance.py         # Windows 效率模式、Job Object 托管与 WinAPI 封装
│   └── ui.py                  # Tkinter 桌面界面（四标签页 + 非阻塞提醒）
└── tests/                     # 47 项单元测试（契约、并发竞态、协议流、Windows ABI、UI）
```

---

## English Summary

**CinemaWatcher** is a free, open-source, zero-dependency Windows desktop application for tracking new movie showtimes on Maoyan (`maoyan.com`).

- **Fully customizable**: Add any Maoyan cinema by URL or numeric ID; create movie rules with keyword/exact/regex matching, cinema scoping, format/hall filters (`IMAX`, `Dolby`, `4K`, etc.), and date ranges.
- **Reliable alerting**: Establishes a silent baseline on first run, validates DOM completeness before committing state, persists an SQLite retry outbox, and alerts via non-blocking desktop popups + Bark, PushPlus, ServerChan, WeCom, Feishu, DingTalk, or HTTPS webhooks.
- **Lightweight & safe**: Built purely on the Python 3.11+ standard library + local Microsoft Edge CDP with Windows Efficiency Mode, Job Object cleanup, DPAPI secret encryption, and single-instance locking.

---

## 免责声明与许可

本工具仅供个人学习与合理频率的公开排片信息查看，请合理设置检查间隔（建议 60～180 秒），遵守目标网站的服务条款。

本项目基于 [MIT License](LICENSE) 开源。如果觉得好用，欢迎点一个 ⭐ Star！
