---
name: win-pilot
description: 使用常驻本地的 win-pilot 插件高效、无打扰地操控 Windows 桌面应用和 Obsidian 笔记库（支持后台 WM_CLOSE 关窗、UIA3 单次缓存读字、回显防误判的智能等待、原子剪贴板中文输入、焦点早归还批量序列与 Obsidian 零弹窗快车道）。
---

# Win-Pilot 操作速查

## 1. Obsidian 零弹窗直连快车道
- 查看仓库：`obsidian_notes(action="list_vaults")`
- 列出笔记：`obsidian_notes(action="list", folder="", limit=30)`
- 搜索笔记：`obsidian_notes(action="search", query="关键词", folder="")`（支持目录限定）
- 读取笔记：`obsidian_notes(action="read", title="笔记标题或相对路径", folder="")`
- 新建笔记：`obsidian_notes(action="create", title="标题", folder="", content="正文", overwrite=False, open_in_app=False)`
- 追加内容：`obsidian_notes(action="append", title="标题或相对路径", folder="", content="补充内容")`（同名歧义时会报错列出候选路径，仅在笔记不存在时新建）

## 2. 窗口管理（不抢焦点）
- 列举窗口：`list_windows(query="关键词", include_minimized=True)`
- 启动应用：`launch_app(app="应用名或路径", wait_timeout=8.0, background=False)`
- 安静关闭：`manage_window(action="close", query="Obsidian")`（后台发 `WM_CLOSE`，不切前台）
- 最小化 / 还原 / 最大化 / 聚焦：`manage_window(action="minimize" | "restore" | "maximize" | "focus", query="...")`

## 3. UIA3 控件树、快速读字与精确操作
- 后台查看控件树：`inspect_ui(query="窗口关键词", max_depth=6, max_nodes=120, interactive_only=True)`
- 单次批量抓字：`read_text(query="窗口关键词", tail=40, min_len=1)`（单次 COM 缓存调用读取文本节点，不抢焦点）
- 智能等待新字稳定：`wait_text(query="窗口关键词", baseline=None, expect_sent="", timeout=12.0, settle_seconds=0.8)`
  - 传入 `expect_sent` 时先等待本轮发出的文案上屏，再排除回显并等待回复停字稳定，返回 `settled`、`reason` 与 `echo_confirmed`
- 触发按钮 / 填值 / 读取：`act_ui(action="invoke" | "set_value" | "read" | "focus", query="...", name="控件名", automation_id="控件ID", control_type="", text="...", return_diff=True)`

## 4. 中文输入与焦点早归还批量序列
- 输入中文或长文：`type_text(text="...", query="目标窗口", mode="auto", press_enter=False, restore_focus=True, paste_delay=0.2)`
  - 粘贴前备份原剪贴板，并在还原前校验剪贴板变更序号，绝不覆盖用户中途新复制的内容
- 发送组合键：`send_hotkey(keys="ctrl+n", query="目标窗口", restore_focus=True)`
- 批量串联动作：`run_sequence(query="目标窗口", restore_focus=True, steps=[...])`
  - 全量步骤在执行前校验；进入 `wait_text`/`read_text`/`inspect_ui`/`wait` 前会立即归还借用焦点
  - 聊天发收合批示例：
    `run_sequence(query="豆包", restore_focus=True, steps=[{"op": "read_text", "tail": 40}, {"op": "type_text", "text": "你好", "press_enter": true}, {"op": "wait_text", "timeout": 12.0, "settle_seconds": 0.8, "require_settled": true}])`
    （前一步 `type_text(press_enter=True)` 会自动将文案传递为 `wait_text` 的 `expect_sent`，显式传 `"expect_sent": ""` 可关闭）
