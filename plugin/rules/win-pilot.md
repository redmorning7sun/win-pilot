---
trigger: always_on
---

## Win Pilot 桌面操控优先级规则

1. **优先使用 `win-pilot`**：需要操作 Windows 窗口、控件或输入文本时，优先使用 `win-pilot` 提供的常驻工具（`list_windows`、`launch_app`、`manage_window`、`inspect_ui`、`read_text`、`wait_text`、`act_ui`、`type_text`、`send_hotkey`、`run_sequence`），替代冷启动较慢的旧版 `migrated-settings_windows-uia`。
2. **Obsidian 笔记优先走快车道**：读取、创建、追加或搜索 Obsidian 笔记时，优先调用 `win-pilot` 的 `obsidian_notes` 直接操作本地 Vault（零弹窗、零抢焦点）；只有用户明确要求在桌面界面里打开或演示时才操作 Obsidian 窗口。
3. **不抢焦点的窗管优先**：关闭窗口优先用 `manage_window(action="close")`（后台发送 `WM_CLOSE` 消息），不要先切到前台再按 `Alt+F4`；需要查看界面控件时优先用 `inspect_ui`（不强制切前台）；读取界面文字优先用单次批量抓取 `read_text`。
4. **多步操作尽量合并（单次往返快车道）**：涉及“输入发送 + 等待生成 + 读取回复”的聊天/表单流程（如豆包等），不要拆成 4～5 轮单独工具调用，应合并进一次 `run_sequence(..., restore_focus=true)` 中按 `read_text` → `type_text(press_enter=True)` → `wait_text(settle_seconds=0.8)` 执行，大幅减少模型往返延迟。
5. **视觉兜底**：只有遇到自绘界面、必须看图或需要精确像素点击/滚轮滚动时，再调用 `migrated-settings_windows-mcp`，并在结束后立即调用 `ControlStatus(release=true)` 释放控制权。
