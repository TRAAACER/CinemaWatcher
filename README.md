# CinemaWatcher · 影院排片监测

轻量级、零第三方运行依赖的 Windows 桌面影院排片监控工具。通过本机自带的 Microsoft Edge 在后台无头读取猫眼公开影院页面，支持**自由自定义任意目标影院与影片规则**，在出现新增场次时第一时间通过电脑非阻塞弹窗 + 手机/群机器人推送提醒。

> 仅读取公开排片页面，**不登录账号、不自动购票下单、不绕过验证码**，适合影迷个人蹲守 IMAX / 杜比 / 4K 重映 / 热门新片开票排片。

## 核心特性（本项目纯粹vibe coding出来的，由Gemini 4 neon extra high和GPT 6 PRO 共同完成，分享出来给大家省省token，有问题可以提issue。）

- **完全自定义监控影院**
  - 支持直接输入**纯数字猫眼影院 ID**（如 `12345`），或粘贴 PC 端（`https://www.maoyan.com/cinema/12345`）、手机端（`https://m.maoyan.com/shows/12345`）链接，自动规范化并防重复。
  - 内置**「去猫眼找影院 ↗」**入口与**「自动获取名称」**一键识别官方影院名及当前片单。
  - 支持单家影院独立**启用 / 停用**，随时暂停无需删除。
- **完全自定义监控影片规则**
  - 支持**包含关键词 / 完全相同 / 正则表达式**（内置 ReDoS 静态保护防卡死）。
  - 支持按规则**限定指定影院**（或应用至全部已启用影院），删除最后一家限定影院不会意外扩张为全局规则。
  - 支持**版本 / 影厅筛选**（逗号分隔多关键词，例如 `IMAX, 杜比, 原版`）与**日期范围筛选**（`YYYY-MM-DD`）。
  - 支持**从影院当前排片快选**或右键某场次一键加入监控，也可提前录入未上映影片名等待放场。
  - 修改影院、影片、间隔或推送配置**实时热生效**，无需重启监测。
- **可靠的排片去重、重试与桌面交互**
  - 首次检查仅建立基线，不误报已有场次；内置采集完整性校验，页面空壳或改版不会污染基线。
  - 基于 SQLite 事务化持久化基线、新增历史与 **Outbox 推送重试队列**（临时网络失败自动指数退避重试，重启可续传）。
  - 实时排片表支持按影院/片名过滤、列排序、切换查看影院全部场次、**双击直达猫眼选座页**。
  - 非阻塞新排片提醒弹窗 + 任务栏闪烁 + 提示音，离开电脑时不会阻塞后台持续监测。
- **多渠道推送与低占用设计**
  - 支持 **Bark（含自建服务）**、**PushPlus**、**Server酱（Turbo & Server酱³）**、**企业微信 / 飞书 / 钉钉群机器人**、**自定义 HTTPS Webhook**。
  - 可自定义**静默时段**（默认 `00:00–08:00`，支持跨午夜及静默期允许手动“立即检查”）。
  - 单次页面导航（自动绕开系统代理直连本机 Edge 调试端口）、轻微随机轮询抖动、403/限流按影院独立退避。
  - Windows 效率模式 + 每会话独立 Job Object 进程树托管（关闭程序时自动清理后台 Edge）+ 单实例防双开互斥锁。

## 快速开始

### 方式一：直接下载 Windows 免安装版（推荐）

前往 [Releases 页面](https://github.com/TRAAACER/CinemaWatcher/releases/latest) 下载最新的 `CinemaWatcher.exe`，双击即可运行（无需安装 Python）。

> 若 Windows SmartScreen 提示“未知发布者”，选择「更多信息 → 仍要运行」即可（个人开源工具未购买商业代码签名证书，你也可以按方式三自行本地编译）。

### 方式二：源码直接运行

运行环境：Windows 10/11、Python 3.11+、本机已安装 Microsoft Edge（无需 `pip install` 任何运行依赖）。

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

打包完成后会自动运行全量单元测试与 EXE 烟雾测试，产物位于 `dist\CinemaWatcher.exe`（免安装，双击即用）。

## 使用步骤

1. **添加影院**：打开「影院与影片」标签页，点击「去猫眼找影院 ↗」找到目标影院，复制地址栏链接或其中的数字影院 ID（如 `12345`），粘贴后点击「自动获取名称」→「添加为新影院」。
2. **添加影片**：在右侧输入要蹲守的影片关键词（如片名关键词），可选设定限定影院、版本/影厅（如 `IMAX, 原版`）与日期范围，点击「添加为新规则」。检查过一次后也可点击「从当前排片快选…」直接勾选在映影片。
3. **配置推送（可选）**：打开「推送与设置」标签页，选择 Bark / PushPlus / Server酱 / 群机器人 / 自定义 Webhook，填写对应 Key 或 HTTPS Webhook 后点击「发送测试推送」验证。
4. **开始监测**：回到「实时监测」标签页，点击「开始实时监测」即可。

## 推送渠道一览

| 渠道 | 配置方式 |
| --- | --- |
| 仅电脑提醒 | 非阻塞弹窗 + 任务栏闪烁 + 提示音 |
| Bark | 填写 Bark Key 或自建完整 URL（如 `https://bark.example.com/你的Key`） |
| PushPlus | 填写 PushPlus Token（支持微信 / App / 邮件） |
| Server酱 | 自动识别 Turbo（`SCT...`）与 Server酱³（`sctp...`）SendKey |
| 企业微信 / 飞书 / 钉钉机器人 | 填写机器人 HTTPS Webhook 地址（关键词模式建议配置关键词“排片”） |
| 自定义 Webhook | 向任意 HTTPS 地址 POST `{ "title", "body", "url" }` JSON |

## 开发与测试

```powershell
python -m unittest discover -s tests -v
```

## 数据存储与隐私说明

- 所有个人配置保存在当前用户的 `%LOCALAPPDATA%\CinemaWatcher\config.json`，推送 Token 与 Webhook 地址均使用 **Windows DPAPI** 加密保存。
- 监测基线、新增历史与推送重试队列保存在 `%LOCALAPPDATA%\CinemaWatcher\state.sqlite3`，运行错误日志保存在同目录的 `cinema_watcher.log`。
- 如需完全卸载，删除程序文件及 `%LOCALAPPDATA%\CinemaWatcher` 目录即可。

## 免责声明与许可

本工具仅供个人学习与合理频率的公开排片信息查看，请将轮询间隔保持在合理范围（建议 60～180 秒），遵守目标网站的使用条款。

本项目基于 [MIT License](LICENSE) 开源。
