# Windows 后台助手 (Win-Pilot)

**Windows 后台助手（Win-Pilot）** 是一个常驻本地的 Windows 桌面自动化与 Obsidian 知识库直连 MCP 服务项目，面向 AI 助手打造：把原本需要多轮模型往返、容易抢鼠标和弹窗卡顿的桌面操作，收口成高响应、低打扰的本地快车道。

## 核心能力与 11 个 MCP 工具

| 类别 | 工具名 | 说明 |
| :--- | :--- | :--- |
| **窗口管理** | `list_windows` | 列举可见/最小化顶层窗口（句柄、PID、进程名、标题、焦点状态、位置矩形） |
| | `launch_app` | 按开始菜单名称或可执行路径启动应用并等待窗口就绪 |
| | `manage_window` | 静默管理窗口：`close`（后台发 `WM_CLOSE`，不切前台）、`focus`、`minimize`、`restore`、`maximize` |
| **UIA3 无障碍读控** | `inspect_ui` | 不抢前台查看紧凑版 UIA3 控件树 |
| | `read_text` | 通过 `FindAllBuildCache` + `CacheRequest` **单次 COM 缓存调用**抓取全窗口文本节点 |
| | `wait_text` | 轮询对比基线文本，等待新内容出现并在停字稳定后自动返回新增文本 |
| | `act_ui` | 精确触发/读写控件（`invoke`、`set_value`、`read`、`focus`），可选返回操作前后状态对比 |
| **输入与编排** | `type_text` | 原子剪贴板粘贴（自动备份并还原用户原剪贴板）或 Unicode `SendInput` |
| | `send_hotkey` | 通过 `SendInput` 发送组合键（如 `ctrl+n`、`enter`） |
| | `run_sequence` | 单次工具调用串联多步动作（自动继承 `read_text` → `wait_text` 基线，结束自动还焦点） |
| **Obsidian 快车道** | `obsidian_notes` | 直连 `%APPDATA%\obsidian\obsidian.json` 读写本地 Markdown Vault（`list_vaults` / `list` / `read` / `create` / `append` / `search`），零弹窗 |

## 本次实测基准数据（Windows 11 家庭版）

- **单次读屏抓字（`read_text`）**：`27.5 ms`（抓取 23 条文本节点）
- **单轮豆包完整对话（`run_sequence` 合批：抓基线 → 聚焦输入 → 发送 → 等回复稳定 → 还焦点）**：`3,777.3 ms`（约 **3.78 秒**，仅 **1 次工具调用**）
- **10 轮连续压测纯本地操控开销**：总耗时 `68.94 秒`，其中纯本地输入与读控开销仅约 `2.24 秒`（平均约 `0.22 秒 / 轮`）
- **Obsidian 1,542 字文章写入（`obsidian_notes`）**：纯写盘调用耗时 **不足 1 秒**（零弹窗、零焦点抢占）

## 已知边界与后续优化方向

- **纯后台边界**：Obsidian 读写、后台读屏/等回复、后台 `WM_CLOSE` 关窗及标准控件点击填值均已实现纯后台运行；仅自研富文本输入框（如豆包桌面端）发消息走 `Ctrl+V` + `Enter` 时，需短暂借用前台约 `0.2 秒`。
- **计划优化**：
  1. 在 `run_sequence` 发完消息后更早归还焦点，把等回复与读回复完全留在后台静默完成。
  2. 为 `wait_text` 增加“确认发出文本已上屏再开始等回复”的校验，并适当放宽剪贴板还原缓冲，避免高频连发时偶发串字或误判。

## 目录结构

```text
win-pilot/
├── README.md
├── pyproject.toml
├── .gitignore
├── src/
│   ├── desktop.py        # Win32 窗管 + 原子剪贴板/SendInput + 单线程常驻 UIA3 引擎
│   ├── obsidian.py       # Obsidian 本地 Vault 零弹窗直连通道
│   └── server.py         # MCP 服务端入口（暴露 11 个工具）
├── plugin/
│   ├── plugin.json       # Antigravity 插件清单
│   ├── rules/win-pilot.md
│   └── skills/win-pilot/SKILL.md
└── scripts/
    ├── sync-plugin.ps1   # 一键同步源码与插件配置到 ~/.gemini/config/plugins/win-pilot
    └── verify.py         # 语法检查、UIA3 缓存接口及 MCP stdio 握手自检
```

## 快速开始与同步部署

1. **一键部署 / 同步到 Antigravity 本地插件目录**（自动复用或通过清华 TUNA 镜像创建 `.venv`）：

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\sync-plugin.ps1
   ```

2. **运行自检验证**（确认语法、UIA3 缓存接口与 11 个 MCP 工具握手正常）：

   ```powershell
   & "$env:USERPROFILE\.gemini\config\plugins\win-pilot\.venv\Scripts\python.exe" .\scripts\verify.py
   ```
