---
trigger: always_on
---

## Win-Pilot 桌面操控优先级规则

1. **优先使用 `win-pilot`**：需要操作 Windows 窗口、控件或输入文本时，优先使用 `win-pilot` 提供的常驻工具（`list_windows`、`launch_app`、`manage_window`、`inspect_ui`、`read_text`、`wait_text`、`act_ui`、`type_text`、`send_hotkey`、`run_sequence`），替代冷启动较慢的旧版工具。`launch_app` 已支持短命令（`notepad`/`calc`）、`ms-settings:` 等 URI 与 `args` 参数。
2. **Obsidian 笔记优先走快车道**：读取、创建、追加或搜索 Obsidian 笔记时，优先调用 `win-pilot` 的 `obsidian_notes` 直接操作本地 Vault（零弹窗、零抢焦点）；追加写入前尽量提供精确路径或带 `folder` 范围以避免同名歧义，仅在用户明确要求界面打开时加 `open_in_app=True`。
3. **不抢焦点的窗管与无头写入优先**：关闭窗口优先用 `manage_window(action="close")`（后台 `WM_CLOSE`），后台启动用 `launch_app(..., background=True)`（保留不抢焦点的后台窗口）。向记事本或标准表单写字时优先 `type_text(..., mode="uia")`（纯后台、不碰剪贴板）；大型窗口结构先用 `inspect_ui(..., skeleton=True)`，读屏优先 `read_text`（已覆盖 `Text`/`Document`/`Edit` 正文）。
4. **多步聊天/表单合并单次往返**：涉及“读基线 + 输入发送 + 等待生成”的流程，合并进一次 `run_sequence(..., restore_focus=True)` 中按 `read_text` → `type_text(press_enter=True)` → `wait_text(settle_seconds=0.8, require_settled=True)` 执行。`run_sequence` 会在发送结束后立即归还借用的焦点、把等待阶段留给后台，并自动传递提问文案用于回显防误判。
5. **视觉兜底**：只有遇到纯自绘界面（如未开放无障碍树的 Electron/Chromium 客户端，或尝试 `--force-renderer-accessibility` 后仍为空）、必须看图或需要精确像素点击/滚轮滚动时，才调用视觉类桌面工具，并在完成后立即释放控制权。
