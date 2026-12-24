# ChatGPT Auto-Continue (Windows)

> Automatically sends `Continue` when the 5-hour usage limit resets on the **Windows ChatGPT / Codex Desktop app**.
> 适配 **Windows ChatGPT / Codex 桌面版** 的 **5 小时限额自动继续工具**，额度恢复后自动发送 `Continue` 并闭环确认会话续跑。

**Language / 语言**: [English](#english-guide) | [简体中文](#中文说明)

---

<a id="english-guide"></a>
## English Guide

Modeled directly after the macOS [chatgpt-auto-continue](https://github.com/1772470169yang/chatgpt-auto-continue) architecture and engineered natively for Windows 10/11 (including machines with **Windows 11 Smart App Control / WDAC** enabled). When Windows ChatGPT / Codex Desktop hits its 5-hour usage limit (`You've hit your usage limit.` / `You’re out of usage until ...`), this tool silently monitors the reset window in the background. Within seconds after the 5-hour quota recovers, it switches back to the paused thread via `codex://threads/<thread_id>`, pastes and sends `Continue` via native Windows UI Automation (`UIAutomationCore.dll` COM), and verifies in the session transcript that a new turn started.

### Tested Version & Compatibility

| Component | Verified Version / Identifier |
|---|---|
| **ChatGPT Desktop App (MSIX)** | `OpenAI.Codex` (`OpenAI.Codex_2p2nqsd0c76g0`), tested on **`26.1215.5372.0`** and **`26.1218.6710.0`** (`app\ChatGPT.exe`) |
| **Bundled Codex CLI** | `app\resources\codex.exe` (`codex-cli 0.179.0+`, auto-discovered across updates) |
| **Python Runtime** | System Python 3, or auto-reuses `OpenAI.CodexPrimaryRuntime` bundled Python 3.12 (`python.exe` / `pythonw.exe`) |
| **Native UI Automation** | Direct Win32/COM calls to Microsoft-signed `UIAutomationCore.dll` (zero unsigned binaries, 100% Smart App Control safe) |
| **Operating System** | Windows 11 x64 (Build `26100` with Smart App Control ON; compatible with Windows 10/11) |

> **Future Update Adaptation Checklist**:
> 1. **MSIX Package & Deep Link**: `OpenAI.Codex_*` in `HKCU\...\AppModel\Repository\Packages` (auto-discovered across version updates) and protocol `codex://threads/<thread_id>`.
> 2. **Bundled CLI & Rate-Limit RPC**: `<PackageRoot>\app\resources\codex.exe app-server --stdio` → JSON-RPC `account/rateLimits/read` (`ordinaryUsageAllowed`, `rateLimits.primary.usedPercent`, `windowDurationMins == 300`, `resetsAt`).
> 3. **Session Logs & SQLite Schema**: `%USERPROFILE%\.codex\state_5.sqlite` (`threads` table) and `%USERPROFILE%\.codex\sessions\YYYY\MM\DD\rollout-*.jsonl` (`task_complete` with `error.codex_error_info == "usage_limit_exceeded"` and `token_count` events).
> 4. **Windows UI Automation Tree (`src/chatgpt_ui_helper.py`)**: `Chrome_WidgetWin_1` window (`ChatGPT.exe`), ProseMirror composer `Edit` (`Name: "Work with Codex"`, `ClassName: "ProseMirror"`), Send `Button` (`Name: "Send"`, token `size-token-button-composer`, excluding `Dictate` / `Voice` / `Stop`), and limit heading `Text` (`You’re out of usage until ...`).
> 5. **Win32 Thread Writer Locks**: `%USERPROFILE%\.codex\thread-writer-locks\<thread_id>.lock` checked via Win32 `LockFileEx` (`LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY`).

### Key Features

- **Triple-Signal 5-Hour Limit Detection**:
  - **Session Transcript Watcher**: Reads `%USERPROFILE%\.codex\state_5.sqlite` (read-only URI + WAL-safe fallback) and `rollout-*.jsonl`, separating the **5-hour limit (300 min)** from weekly limits and skipping threads already resumed manually.
  - **Live Official Rate-Limit RPC**: Queries `account/rateLimits/read` via ChatGPT Desktop's auto-discovered `codex.exe app-server --stdio` (adaptively polling every 5s right before `resetsAt`).
  - **Native Windows COM UI Automation (`UIAutomationCore.dll`)**: Zero unsigned `.exe`/`.dll` compilation — talks directly to Microsoft-signed `UIAutomationCore.dll` and `user32.dll` (Per-Monitor V2 DPI aware), inspecting ProseMirror composer, Send button, and limit banners in ~150–200ms even with **Windows 11 Smart App Control** enabled.
- **Solves Desktop `thread-store conflict` Locks**:
  - Opens the exact paused thread via `codex://threads/<thread_id>`, brings `ChatGPT.exe` to foreground reliably, **backs up and restores your Windows clipboard while pasting via `Ctrl+V`** (preventing Chinese IME interception), and submits via UIA `InvokePattern` → Send button click → `Enter` key fallback.
  - Falls back to `codex.exe exec resume` when ChatGPT Desktop is closed and the thread lock is free.
- **Closed-Loop Verification & Safety Guards**:
  - Refuses to type if the workstation is locked, if `ChatGPT.exe` fails to become foreground, or if unrelated draft text exists in the composer.
  - Polls `rollout-*.jsonl` after sending to confirm a new turn (`user_message` / `task_started`), then records completion in `%USERPROFILE%\.chatgpt-auto-continue\state.json`.
  - Optional `--watch-active-ui` flag also supports cloud/non-rollout ChatGPT tabs that display the limit banner without writing a local rollout file.
- **Silent Windowless Auto-Start at Logon (No Admin Required)**:
  - Registers a per-user Windows Scheduled Task (`AtLogOn`, Interactive) launching a zero-flash hidden wrapper (`launch_watcher.vbs` → `run_watcher_bg.ps1` → signed `pythonw.exe`) that dynamically resolves the newest Python runtime across ChatGPT updates.

### Requirements

- **Windows 10 / 11**
- **Windows ChatGPT / Codex Desktop App** (`OpenAI.Codex` MSIX app)
- **Zero extra installs needed**: Uses system Python 3 if installed, or automatically reuses ChatGPT Desktop's bundled `OpenAI.CodexPrimaryRuntime` Python 3.12!

### Installation Guide

#### Method 1 (Recommended · Easiest): Send the Link to ChatGPT to Auto-Install

Copy and send the prompt below directly to your **Windows ChatGPT / Codex Desktop app**:

```text
Please help me install this Windows ChatGPT 5-hour usage limit auto-continue tool from GitHub:
https://github.com/1772470169yang/chatgpt-auto-continue-win

Please follow these steps:
1. Download or git clone the repository to a permanent local directory (e.g. C:\Users\%USERNAME%\chatgpt-auto-continue-win).
2. Run .\scripts\install_autostart.ps1 in PowerShell to install and start the Windows Scheduled Task (default resume message is "Continue").
3. Run .\bin\chatgpt-auto-continue.cmd status and .\bin\chatgpt-auto-continue.cmd send-now --dry-run to confirm watcher.alive=true, rateLimitsRpc.ok=true, and uiInspect.ok=true.
```

#### Method 2: Manual Installation in PowerShell

1. **Download & Extract**
   Download **`chatgpt-auto-continue-win-v1.0.0.zip`** from this repository (or run `git clone https://github.com/1772470169yang/chatgpt-auto-continue-win.git`), extract it to a permanent folder (e.g. `C:\Users\<YourName>\chatgpt-auto-continue-win`), and open PowerShell in that folder.
2. **Install Auto-Start Service**
   ```powershell
   # Default resume message: "Continue"
   powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1

   # Or use a custom message (e.g. Chinese "继续"):
   # powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -Message "继续"

   # Optional: also watch cloud ChatGPT tabs with no local rollout file
   # powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -Message "Continue" -WatchActiveUI
   ```
3. **Verify**
   ```powershell
   .\bin\chatgpt-auto-continue.cmd status
   .\bin\chatgpt-auto-continue.cmd send-now --dry-run
   ```

### Daily Commands

```powershell
# Show watcher status, live 5h quota percentage, reset time, UI check, and limited threads
.\bin\chatgpt-auto-continue.cmd status

# Safe UI dry-run check (does not type or click anything)
.\bin\chatgpt-auto-continue.cmd send-now --dry-run

# Query live rate limits directly via official RPC
.\bin\chatgpt-auto-continue.cmd rate-limits

# Inspect ChatGPT.exe UI directly via Windows UI Automation
.\bin\chatgpt-auto-continue.cmd inspect-ui

# Follow live logs
Get-Content "$env:USERPROFILE\.chatgpt-auto-continue\watcher.log" -Wait -Tail 30

# Run watcher manually in foreground
.\bin\chatgpt-auto-continue.cmd watch --message "Continue"

# Also watch cloud/active UI conversations without local rollout files
.\bin\chatgpt-auto-continue.cmd watch --message "Continue" --watch-active-ui
```

### Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall_autostart.ps1

# Also remove local logs and state.json:
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall_autostart.ps1 -RemoveState
```

---

<a id="中文说明"></a>
## 中文说明

严格参照 macOS 版 [chatgpt-auto-continue](https://github.com/1772470169yang/chatgpt-auto-continue) 的核心思路，为 **Windows 版 ChatGPT / Codex 桌面端** 打造的 5 小时限额自动续发工具（原生兼容开启 **Windows 11 智能应用控制 Smart App Control** 的系统）。当触发 5 小时用量限制（`You've hit your usage limit.` / `You’re out of usage until ...`）后，后台静默监听重置窗口；额度真正恢复后几秒内自动切回原会话、剪贴板保护粘贴发送 `Continue`，并通过会话日志闭环校验是否成功开始新回合。

### 已实测适配版本

| 组件 | 已实测版本 / 标识 |
|---|---|
| **ChatGPT 桌面版（MSIX）** | `OpenAI.Codex`（`OpenAI.Codex_2p2nqsd0c76g0`），已实测 **`26.1215.5372.0`** 与 **`26.1218.6710.0`**（`app\ChatGPT.exe`） |
| **内置 Codex CLI** | `app\resources\codex.exe`（`codex-cli 0.179.0+`，自动从注册表发现最新版路径） |
| **Python 运行时** | 优先使用系统 Python 3；若未安装，自动复用 ChatGPT 自带的 `OpenAI.CodexPrimaryRuntime` 内置 Python 3.12（零额外依赖） |
| **原生 UI 自动化** | 直接调用微软签名系统库 `UIAutomationCore.dll` COM + `user32.dll`（无需编译无签名 `.exe`，彻底绕开 Smart App Control 拦截） |
| **操作系统** | Windows 11 x64（Build `26100`，Smart App Control 开启环境下实测通过；兼容 Windows 10/11） |

### 核心特性

- **三路精准检测 5 小时限额**：
  - **官方会话日志**：只读扫描 `%USERPROFILE%\.codex\state_5.sqlite`（WAL 兼容）与 `sessions\YYYY\MM\DD\rollout-*.jsonl`，识别 `codex_error_info == "usage_limit_exceeded"`，准确区分 **5 小时限额（300 分钟）** 与周限额，自动跳过已手动继续的会话。
  - **官方实时额度 RPC**：自动定位 WindowsApps 下最新版 `codex.exe app-server --stdio`，调用 `account/rateLimits/read` 获取 `ordinaryUsageAllowed`、`primary.usedPercent` 与重置时间戳（临近重置自动切为 5 秒轮询）。
  - **原生 Windows COM UI Automation**：直接调用系统 `UIAutomationCore.dll`（Per-Monitor V2 DPI 感知），无需任何未签名编译程序，~150–200ms 内精准识别 `ProseMirror` 输入框（`Work with Codex`）、`Send` 按钮（排除 `Dictate`/`Voice`/`Stop`）及限额横幅。
- **解决桌面端线程锁冲突**：
  - 通过 Win32 `LockFileEx` 检测 `%USERPROFILE%\.codex\thread-writer-locks\<thread_id>.lock`。
  - 桌面端运行或会话加锁时，通过 `codex://threads/<thread_id>` 深度链接切回原会话，**先备份用户剪贴板再通过 `Ctrl+V` 粘贴 `Continue`（防止中文输入法拦截英文按键），随后立即恢复原剪贴板**，再按 `InvokePattern` → 点击发送按钮 → `Enter` 键三级兜底发送。
  - 桌面端关闭且线程未加锁时，自动回退到 `codex.exe exec resume`。
- **闭环校验 + 严格防误触**：
  - 锁屏状态下自动跳过并等待解锁；发送前强制校验 `ChatGPT.exe` 位于前台；输入框若已有未发送草稿则默认中止不覆盖。
  - 发送后持续核验 `rollout-*.jsonl` 出现新回合（`user_message` / `task_started`），确认后记录到 `%USERPROFILE%\.chatgpt-auto-continue\state.json` 防止重复发送。
  - 可选开启 `--watch-active-ui`（`-WatchActiveUI`）：针对没有本地 `rollout-*.jsonl` 的云端 ChatGPT 对话窗口，也可在当前窗口检测到限额横幅并等待 5 小时额度恢复后自动发送。
- **无黑框静默开机自启（无需管理员权限）**：
  - 注册当前用户的 Windows 计划任务（`AtLogOn`），通过动态引导器（`launch_watcher.vbs` → `run_watcher_bg.ps1` → 签名 `pythonw.exe`）开机静默后台运行，不弹黑框、不触发 Smart App Control 拦截，且随 ChatGPT 运行时版本更新自动适配。

### 安装教程

#### 教程一（推荐 · 最省事）：发链接给 ChatGPT 让它帮你装

直接把下面这段话复制发给你的 **Windows ChatGPT / Codex 桌面版**：

```text
请帮我安装这个仓库里的 Windows ChatGPT 5 小时限额自动继续工具：
https://github.com/1772470169yang/chatgpt-auto-continue-win

步骤要求：
1. 下载或 git clone 到本机固定目录（例如 C:\Users\%USERNAME%\chatgpt-auto-continue-win）；
2. 在 PowerShell 中运行 .\scripts\install_autostart.ps1 安装并启动开机静默自启计划任务（默认恢复后自动发送 "Continue"）；
3. 运行 .\bin\chatgpt-auto-continue.cmd status 和 .\bin\chatgpt-auto-continue.cmd send-now --dry-run，确认 watcher.alive=true、rateLimitsRpc.ok=true 且 uiInspect.ok=true。
```

#### 教程二：手动在 PowerShell 安装（开机自动启动）

1. **下载并解压**
   点击本仓库中的 **`chatgpt-auto-continue-win-v1.0.0.zip`** 直接下载（或 `git clone https://github.com/1772470169yang/chatgpt-auto-continue-win.git`），解压到固定目录（如 `C:\Users\你的用户名\chatgpt-auto-continue-win`），在该目录打开 PowerShell。
2. **一键安装开机静默自启计划任务并立即启动**
   ```powershell
   # 默认在 5 小时额度恢复后自动发送 "Continue"
   powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1

   # 如需改为发送中文 "继续"：
   # powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -Message "继续"

   # 如希望连云端对话（无本地 rollout 日志的当前窗口）也自动续发，可加 -WatchActiveUI：
   # powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1 -Message "Continue" -WatchActiveUI
   ```
3. **验证安装是否正常**（干跑不会真正输入或发送任何内容）：
   ```powershell
   .\bin\chatgpt-auto-continue.cmd status
   .\bin\chatgpt-auto-continue.cmd send-now --dry-run
   ```

> 注：Windows 不像 macOS 需要手动勾选「辅助功能」开关；只需保持 `ChatGPT.exe` 与本工具处于相同权限级别（默认均为普通用户权限，不要单独以管理员身份运行 ChatGPT）。

### 日常使用命令

```powershell
# 查看监控进程状态、实时 5 小时额度百分比、重置时间、UI 识别结果和受限会话
.\bin\chatgpt-auto-continue.cmd status

# 仅做 UI 干跑检测（不会输入文字，也不会点击发送）
.\bin\chatgpt-auto-continue.cmd send-now --dry-run

# 直接查询官方实时额度 RPC
.\bin\chatgpt-auto-continue.cmd rate-limits

# 查看实时运行日志
Get-Content "$env:USERPROFILE\.chatgpt-auto-continue\watcher.log" -Wait -Tail 30

# 前台手动运行监控（不依赖计划任务）
.\bin\chatgpt-auto-continue.cmd watch --message "Continue"

# 卸载开机自启计划任务（加 -RemoveState 可同时清理日志与 state.json）
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall_autostart.ps1 -RemoveState
```

---

## Project Structure / 目录结构

```text
chatgpt-auto-continue-win/
├── README.md                              # Bilingual docs & Windows compatibility guide / 中英双语文档
├── LICENSE                                # MIT License
├── chatgpt-auto-continue-win-v1.0.0.zip   # Ready-to-download release archive / 一键下载源码压缩包
├── bin/
│   ├── chatgpt-auto-continue.cmd          # Windows CMD entrypoint / 命令行入口
│   └── chatgpt-auto-continue.ps1          # PowerShell entrypoint (auto-detects Python) / PowerShell 入口
├── src/
│   ├── chatgpt_auto_continue.py           # Main watcher (logs + SQLite + RPC + verification) / 主监控脚本
│   └── chatgpt_ui_helper.py               # Pure Win32 + COM UIAutomationCore.dll helper / 原生 UIA 辅助模块
├── scripts/
│   ├── install_autostart.ps1              # Install & start windowless Scheduled Task / 安装开机静默自启
│   ├── uninstall_autostart.ps1            # Uninstall Scheduled Task & optional state / 卸载服务
│   ├── launch_watcher.vbs                 # Zero-flash hidden Task Scheduler bootstrapper / 零黑框启动引导
│   └── run_watcher_bg.ps1                 # Dynamic Python runtime resolver / 动态 Python 运行时解析
└── tests/
    └── test_auto_continue.py              # Automated unit & Windows lock/struct tests / 单元测试套件
```

## License

MIT
