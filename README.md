# Windows 后台助手 (Win-Pilot)

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?style=flat-square)](#环境要求)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square)](#环境要求)
[![MCP](https://img.shields.io/badge/Protocol-MCP%20stdio-10B981?style=flat-square)](#工具一览11-个-mcp-工具)
[![License](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

**Win-Pilot** 是一个专为 AI 编程助手与智能体打造的 **轻量、低打扰 Windows 桌面自动化与 Obsidian 本地知识库直连 MCP 服务**。

它的核心目标是解决桌面自动化常见痛点——把原本需要多轮模型往返、频繁抢鼠标焦点、容易漏字或误判的桌面操作，收口为高响应、可校验、尽量后台化的本地工具链。

---

## 核心特性

- **后台优先，极简前台打扰**
  - 读取控件树（`inspect_ui`）、抓取窗口文字（`read_text`）、等待流式回复稳定（`wait_text`）以及关闭窗口（`manage_window(action="close")` 发送 `WM_CLOSE`）全程无需切换前台窗口。
  - 在 `run_sequence` 批处理中，一旦完成输入操作并进入等待/读屏阶段，**立即归还借用的焦点**，只在必须输入时极短暂借用前台；若期间用户主动切往其他窗口，绝不回抢焦点。
- **高速 UIA3 缓存读控与多轮防误判**
  - 通过 `FindAllBuildCache` + `CacheRequest` **单次 COM 缓存调用**抓取全窗文本节点，并将轮询 `sleep` 放在 COM 工作线程外执行，避免长等待阻塞并发读取。
  - `wait_text` 支持 `expect_sent` 回显确认：在连续多轮对话中，先确认本轮发出的文本已上屏，再排除用户回显并等待后续回复稳定，过滤上一轮迟到提示引起的提前误触发。
- **原子剪贴板输入与序列前置校验**
  - `type_text` 写入剪贴板前使用独立仅消息所有者窗口句柄并校验剪贴板变更序号，仅在未被用户新复制内容覆盖时才还原原剪贴板；发送失败或部分入队时自动中止后续 `Enter`。
  - `run_sequence` 在执行第 0 步前先完成全量步骤参数与严格布尔校验，支持步骤级选择器覆盖、上下文绑定基线自动传递以及 `require_settled` 严格判定。
- **Obsidian 本地 Vault 零弹窗快车道**
  - 直接解析 `%APPDATA%\obsidian\obsidian.json`（兼容 UTF-8 BOM），对本地 Markdown 文件进行列表、读取、新建、追加与目录限定搜索，全程零弹窗、零焦点抢占。
  - 内置严格优先级匹配（精确相对路径 > 唯一文件名 > 模糊匹配）、同名歧义保护、Windows 保留设备名拦截、软链接/目录联接越界防护与临时文件原子替换。

---

## 工具一览（11 个 MCP 工具）

| 分类 | 工具名 | 核心能力 |
| :--- | :--- | :--- |
| **窗口管理** | `list_windows` | 列举可见或最小化顶层窗口（支持 `include_system=True` 或关键词定位任务栏、系统托盘溢出区） |
| | `launch_app` | 支持短命令（`notepad`、`calc`、`services`）、URI 协议（`ms-settings:about`、`obsidian://`）、开始菜单名与 `.exe` 路径，支持自定义 `args` 与不最小化后台启动 |
| | `manage_window` | 管理窗口状态：`close`（后台发 `WM_CLOSE`）、`focus`、`minimize`、`restore`、`maximize` |
| **UIA3 读控** | `inspect_ui` | 后台获取紧凑版 UIA3 控件树；支持 `skeleton=True` 轻量结构骨架概览 |
| | `read_text` | 单次 COM 缓存批量读取窗口 `Text`、独立 `Document` 正文与 `Edit` 输入框（不混入浏览器容器正文，附 `sources` 标注；支持 Chromium `WM_GETOBJECT` 唤醒尝试） |
| | `wait_text` | 轮询对比基线文本直到新回复停字稳定；支持 `expect_sent` 回显校验，返回 `settled`、`reason`、`echo_confirmed` |
| | `act_ui` | 按 `name` / `automation_id` / `control_type` 精确操作控件（`invoke`、`set_value`、`read`、`focus`）并返回前后状态对比 |
| **输入编排** | `type_text` | 支持剪贴板粘贴（`paste`）、Unicode `SendInput`（`unicode`）与**无头 `ValuePattern` 直写（`uia`）**，支持 `replace=True` 覆盖、控件选择器、`paste_delay` 与剪贴板按序号保护还原 |
| | `send_hotkey` | 通过 `SendInput` 发送单键或组合键（如 `ctrl+n`、`enter`、`alt+f4`） |
| | `run_sequence` | 单次往返串联多步工作流；前置全量校验、自动传递基线与 `expect_sent`、进入后台等待前自动归还焦点 |
| **知识库直连** | `obsidian_notes` | 本地 Vault 操作：`list_vaults`、`list`、`read`、`create`、`append`、`search`，支持精确匹配、原子写盘与 URI 跳转 |

> 💡 所有工具严格保持 **11 个 MCP 工具** 的极简规模以节省模型上下文；任意工具失败时都会直接透出结构化 JSON 错误（`code`、`message` 与 `suggestion` 恢复建议）。

---

## 快速开始

### 环境要求

- **操作系统**：Windows 10 / Windows 11（依赖 Win32 API 与 Windows UI Automation）
- **Python**：`>= 3.11`
- **依赖包**：`mcp >= 2.0.0`、`comtypes >= 1.4.0`

### 方式一：一键部署为 Antigravity 本地插件

克隆仓库后运行同步脚本，会自动检查/创建 `.venv`（默认使用清华 TUNA PyPI 镜像）、部署源码与插件规则，并执行完整自检：

```powershell
git clone https://github.com/redmorning7sun/win-pilot.git
cd win-pilot
powershell -ExecutionPolicy Bypass -File .\scripts\sync-plugin.ps1
```

如需指定其他 PyPI 镜像源：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-plugin.ps1 -IndexUrl https://mirrors.aliyun.com/pypi/simple/
```

部署完成后，在 Antigravity 插件管理中重载 `win-pilot`（或新开一轮对话）即可生效。

### 方式二：接入任意标准 MCP 客户端

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -i https://pypi.tuna.tsinghua.edu.cn/simple mcp comtypes
```

在支持 stdio 传输的 MCP 客户端配置中加入：

```json
{
  "mcpServers": {
    "win-pilot": {
      "command": "D:\\path\\to\\win-pilot\\.venv\\Scripts\\python.exe",
      "args": ["D:\\path\\to\\win-pilot\\src\\server.py"]
    }
  }
}
```

---

## 典型使用示例

### 1. 单次调用完成桌面端提问并后台等回复

```json
{
  "tool": "run_sequence",
  "arguments": {
    "query": "豆包",
    "restore_focus": true,
    "steps": [
      { "op": "read_text", "tail": 40 },
      { "op": "type_text", "text": "请用三句话总结今天的日程重点", "press_enter": true },
      { "op": "wait_text", "timeout": 15.0, "settle_seconds": 0.8, "require_settled": true }
    ]
  }
}
```

执行流程：先在后台采集当前文本基线 → 短暂聚焦发送文本并自动将提问内容传递给 `wait_text` 作为 `expect_sent` → 发送完成立即归还用户原焦点 → 后台等待提示词上屏且回复停字稳定后返回新增文本。

### 2. 零弹窗操作本地 Obsidian 笔记

```json
{
  "tool": "obsidian_notes",
  "arguments": {
    "action": "append",
    "title": "工作日志",
    "folder": "Daily",
    "content": "\n- 完成 Win-Pilot 后台焦点归还与原子剪贴板加固"
  }
}
```

---

## 目录结构

```text
win-pilot/
├── README.md
├── LICENSE
├── pyproject.toml
├── .gitignore
├── src/
│   ├── desktop.py              # Win32 窗管、原子剪贴板、SendInput、常驻 UIA3 与序列引擎
│   ├── obsidian.py             # Obsidian 本地 Vault 零弹窗直连与原子读写通道
│   └── server.py               # MCP stdio 服务端入口（暴露 11 个工具）
├── tests/
│   ├── test_desktop.py         # 序列焦点、等待状态机、剪贴板保护与 Win32 逻辑单元测试
│   ├── test_obsidian.py        # Vault 校验、路径安全、匹配优先级、原子写与搜索单元测试
│   └── test_server.py          # MCP 工具注册、参数 Schema 与端到端封装测试
├── plugin/
│   ├── plugin.json             # Antigravity 插件清单
│   ├── rules/win-pilot.md      # 桌面操控优先级规则
│   └── skills/win-pilot/SKILL.md
└── scripts/
    ├── sync-plugin.ps1         # 一键同步源码、创建/校验依赖并生成无 BOM 配置
    └── verify.py               # 语法检查、单元测试、真实 UIA3 缓存探测与 MCP 握手自检
```

---

## 验证与测试

运行离线单元测试（基于 Python 标准库 `unittest`，无需真实窗口副作用）：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

运行全链路自检（内存语法编译 + 全部单元测试 + 本机 UIA3 缓存探测 + 真实 MCP stdio 握手与 Schema 校验）：

```powershell
.\.venv\Scripts\python.exe -B .\scripts\verify.py
```

---

## 适用边界与说明

- **后台与前台边界**：Obsidian 笔记读写、窗口文本抓取、流式输出等待、`WM_CLOSE` 关窗及标准 UIA3 控件读写均可纯后台完成；部分自研框架或富文本输入框走 `type_text` / `send_hotkey` 时仍需短暂聚焦目标窗口，输入完成后即刻归还焦点。
- **纯自绘界面**：若目标应用完全不暴露 UIA3 节点（如部分游戏或 Canvas 自绘客户端），建议配合截图/视觉类工具兜底。

---

## 开源协议

基于 [MIT License](LICENSE) 开源。
