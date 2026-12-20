---
name: win-pilot
description: 使用常驻本地的 win-pilot 插件高效、无打扰地操控 Windows 桌面应用和 Obsidian 笔记库（支持短名/URI启动、结构化错误码、后台 WM_CLOSE 关窗、UIA3 缓存读取正文与文本、无头 ValuePattern 写值、回显防误判等待、原子剪贴板输入、焦点早归还批量序列与 Obsidian 零弹窗快车道）。
---

# Win-Pilot 操作速查

## 1. Obsidian 零弹窗直连快车道
- 查看仓库：`obsidian_notes(action="list_vaults")`
- 列出笔记：`obsidian_notes(action="list", folder="", limit=30)`
- 搜索笔记：`obsidian_notes(action="search", query="关键词", folder="")`（支持目录限定）
- 读取笔记：`obsidian_notes(action="read", title="笔记标题或相对路径", folder="")`
- 新建笔记：`obsidian_notes(action="create", title="标题", folder="", content="正文", overwrite=False, open_in_app=False)`
- 追加内容：`obsidian_notes(action="append", title="标题或相对路径", folder="", content="补充内容")`（同名歧义时会返回 `AMBIGUOUS_MATCH` 列出候选路径，仅在笔记不存在时新建）

## 2. 窗口管理与启动（不抢焦点）
- 列举窗口：`list_windows(query="关键词", include_minimized=True, include_system=False)`（传入 `include_system=True` 或 `"taskbar"`/`"任务栏"`/`"tray"` 可定位任务栏与系统托盘溢出区）
- 启动应用：`launch_app(app="应用名、短命令、URI或路径", wait_timeout=8.0, background=False, args="")`
  - 支持短命令（`notepad`、`calc`、`wt`、`services`）、URI 协议（`ms-settings:about`、`obsidian://...`）、开始菜单中文应用名与 `.exe` 完整路径
  - `background=True` 会在后台打开并自动归还焦点（不再最小化窗口，保证记事本等 WinUI 3 控件树正常挂载）
  - 可用 `args="--force-renderer-accessibility"` 为 Electron/Chromium 应用开启无障碍树
- 安静关闭：`manage_window(action="close", query="Obsidian")`（后台发 `WM_CLOSE`，不切前台）
- 最小化 / 还原 / 最大化 / 聚焦：`manage_window(action="minimize" | "restore" | "maximize" | "focus", query="...")`

## 3. UIA3 控件树、快速读字与精确操作
- 后台查看控件树：`inspect_ui(query="窗口关键词", max_depth=6, max_nodes=120, interactive_only=True, skeleton=False)`（大型窗口先加 `skeleton=True` 看 2 层结构骨架，再按需展开）
- 单次批量抓字：`read_text(query="窗口关键词", tail=40, min_len=1)`
  - 单次 COM 缓存同步读取 `Text`、独立 `Document` 正文与 `Edit` 框内容（不混入浏览器整页容器），并在有编辑框正文时附 `sources` 标注节点类型
  - 若 Electron/Chromium 窗口未暴露渲染文本，会自动尝试 `WM_GETOBJECT` 唤醒并给出提示
- 智能等待新字稳定：`wait_text(query="窗口关键词", baseline=None, expect_sent="", timeout=12.0, settle_seconds=0.8)`
  - 传入 `expect_sent` 时先等待本轮发出的文案上屏，再排除回显并等待回复停字稳定，返回 `settled`、`reason` 与 `echo_confirmed`
- 触发按钮 / 填值 / 读取：`act_ui(action="invoke" | "set_value" | "read" | "focus", query="...", name="控件名", automation_id="控件ID", control_type="", text="...", return_diff=True)`

## 4. 无头写入、键盘输入与焦点早归还批量序列
- 写入文本：`type_text(text="...", query="目标窗口", mode="auto", press_enter=False, restore_focus=True, paste_delay=0.2, replace=False, name="", automation_id="", control_type="")`
  - **优先无头直写**：对标准控件（如记事本、表单输入框）传 `mode="uia"`（或传 `name`/`automation_id`/`control_type` 配合 `mode="auto"`）会直接走 `ValuePattern.SetValue`，**不抢前台、不碰剪贴板且直接覆盖全文**
  - 需要先清空再键盘/粘贴输入时可加 `replace=True`；粘贴模式前会备份原剪贴板并校验变更序号
- 发送组合键：`send_hotkey(keys="ctrl+n", query="目标窗口", restore_focus=True)`
- 批量串联动作：`run_sequence(query="目标窗口", restore_focus=True, steps=[...])`
  - 全量步骤在执行前校验；进入 `wait_text`/`read_text`/`inspect_ui`/`wait` 前会立即归还借用焦点
  - 所有工具失败均返回结构化 JSON 错误（包含 `code`、`message` 与 `suggestion` 恢复建议）
