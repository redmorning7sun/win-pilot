---
name: win-pilot
description: 使用常驻本地的 win-pilot 插件高效、无打扰地操控 Windows 桌面应用和 Obsidian 笔记库（支持后台 WM_CLOSE 关窗、UIA3 控件树与单次缓存读字、智能等待回复、原子剪贴板中文输入、批量序列动作与 Obsidian 直连快车道）。
---

# Win Pilot 操作速查

## 1. Obsidian 直连快车道（零弹窗）
- 查看仓库：`obsidian_notes(action="list_vaults")`
- 列出最近笔记：`obsidian_notes(action="list", limit=20)`
- 搜索笔记：`obsidian_notes(action="search", query="关键词")`
- 读取笔记：`obsidian_notes(action="read", title="笔记标题")`
- 新建笔记：`obsidian_notes(action="create", title="标题", content="正文")`（需要时加 `open_in_app=True` 在界面中打开）
- 追加内容：`obsidian_notes(action="append", title="标题", content="补充内容")`

## 2. 窗口管理（不抢焦点）
- 列举窗口：`list_windows(query="关键词")`
- 启动应用：`launch_app(app="Obsidian", background=False)`
- 安静关闭：`manage_window(action="close", query="Obsidian")`（后台发 `WM_CLOSE`，不切前台）
- 最小化 / 还原 / 聚焦：`manage_window(action="minimize" | "restore" | "focus", query="...")`

## 3. UIA3 控件树、快速读字与精确操作
- 后台查看控件树：`inspect_ui(query="窗口关键词", max_depth=6, max_nodes=120)`
- 单次批量抓字：`read_text(query="窗口关键词", tail=40)`（一次 COM 缓存调用读取文本节点，不抢焦点）
- 智能等待新字稳定：`wait_text(query="窗口关键词", timeout=12.0, settle_seconds=0.8)`（检测到新文本出现且停顿稳定后立即返回新增内容）
- 触发按钮 / 填值 / 读取：`act_ui(action="invoke" | "set_value" | "read" | "focus", query="...", name="控件名", automation_id="控件ID", text="...", return_diff=True)`

## 4. 中文输入与单次往返批量动作
- 输入中文或长文：`type_text(text="...", query="目标窗口", mode="auto", press_enter=False, restore_focus=True)`（自动备份并在粘贴后立即还原用户原剪贴板）
- 批量串联动作：`run_sequence(query="目标窗口", restore_focus=True, steps=[{"op": "hotkey", "keys": "ctrl+n"}, {"op": "wait", "seconds": 0.4}, {"op": "type_text", "text": "标题", "press_enter": true}, {"op": "type_text", "text": "正文"}])`
- 聊天/表单“发送并读回复”单次合批快车道（避免多轮对话往返）：
  `run_sequence(query="豆包", restore_focus=True, steps=[{"op": "read_text", "tail": 40}, {"op": "type_text", "text": "你好", "press_enter": True}, {"op": "wait_text", "timeout": 12.0, "settle_seconds": 0.8}])`（`wait_text` 会自动复用前一步 `read_text` 的结果作为基线）
