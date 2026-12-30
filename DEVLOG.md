# 开发记录与踩坑复盘（DEVLOG）

> 记录 `nano-skydive` 从 M1 最小闭环到 M2 原生悬浮 HUD、多轮常驻会话与 PydanticAI V2 开源 Harness 升级过程中真实踩过的每一个坑、根因定位与工程解法，持续维护。

---

## 2026-12-29 · M1 核心闭环 & M2 原生悬浮胶囊 HUD

### 坑 1：Shell 高危正则里的 `\b` 误漏 `rm -rf /`
- **现象**：单元测试 `test_catastrophic_shell_blocked` 报 `rm -rf /` 未被硬拦截。
- **根因**：正则表达式末尾写了 `(/|~|\$HOME|\*)\b`，而 `/`、`~`、`*` 都不是正则单词字符（`\w`），后面接行尾或空格时 `\b` 不成立。
- **解法**：将边界断言改为 `(?:\s|$)`（[skydive/safety.py](skydive/safety.py)），所有毁灭性 Shell 命令 100% 拦截。

### 坑 2：只给 IDE 开了辅助功能，终端里运行 `skydive` 导致 `SoM=0` 且点击静默失效
- **现象**：397B 视觉坐标已经精准点在计算器 `AC` 键中心 `(853, 454)`，但连点 25 步屏幕纹丝不动（`Diff=0.000`），且 `AXUIElement` 返回 0 个控件（`SoM=0`）。
- **根因**：macOS 权限按宿主应用隔离——当时只给 IDE 开了 **Accessibility（辅助功能）**，未给运行 CLI 的 `Terminal.app` 开；无辅助功能权限时 macOS 会静默丢弃 `CGEvent.post` 且拒绝遍历控件树。
- **解法**：
  1. 在 [skydive/agent.py](skydive/agent.py) 启动 `run` / `live` 前增加权限预检，缺少 Accessibility 时直接红字告警；
  2. 给实际运行 `skydive` 的终端应用开启 Accessibility 后，计算器 24 个按键立刻全部识别并精准命中。

### 坑 3：悬浮 HUD 输入 `/resume` 被当成了普通 Steering 文本
- **现象**：触发 `LoopGuard` 自动暂停后，在 HUD 输入框敲 `/resume`，结果模型收到了一条 `[USER STEERING]: /resume`。
- **根因**：`SteeringController.handle_hud_command` 收到 `cmd="steer"` 时直接调用了 `push_steering(text)`，绕过了斜杠命令解析器 `handle_user_line`。
- **解法**：将 `cmd="steer"` 统一路由至 `handle_user_line(text)`（[skydive/steering.py](skydive/steering.py)），HUD 与终端共享完全一致的 `/pause`、`/resume`、`/stop`、`/mode`、`/dryrun`、`/new`、`/compact` 指令集。

### 坑 4：本地感知（900ms）竟然比 397B 视觉推理（530ms）还慢
- **现象**：首次跑通计算器 `29 × 37 = 1,073` 用了 `20.57s`（12 步），剖析 `audit.jsonl` 发现单步 `OBSERVE + post_delay` 占了 `830–940ms`（超过总耗时的 52%）。
- **根因**：
  1. `post_action_delay_ms = 350ms` 硬等待过长；
  2. `screencapture` 写 5MB Retina PNG + 串行调用 `ax-tree` 两个子进程 + Pillow `LANCZOS` 缩放；
  3. 模型绕路 Spotlight 浪费 4 步，且每轮只发 1 次点击。
- **解法**：
  1. `capture` 改原生 `-t jpg`，与 `ax_tree` 通过 `asyncio.gather` 并发执行，缩放改 `BILINEAR`（`1024px / quality=75`）；
  2. `post_action_delay_ms` 降至 `100ms`，`click` 内部 `usleep` 降至 `37ms`；
  3. System Prompt 明确直用 `focus_app`、允许确定性序列单轮批量下发。
- **收益**：单步 `OBSERVE` 从 `~900ms` 降至 **`220–380ms`**，同一任务总耗时从 `20.57s` 压至 **`5.35s`**（提速 **3.8×**）。

### 坑 5：悬浮窗被截屏拍进去会干扰视觉模型
- **设计预防**：原生 SwiftUI 悬浮胶囊 `NSPanel` 设置 `panel.sharingType = .none`（[native/skydive_hud.swift](native/skydive_hud.swift)），`screencapture` 自动忽略 HUD 自身，模型永远不会看到或误点到悬浮窗。

---

## 2026-12-30 · 速度 vs 准确率复盘 & PydanticAI V2 开源 Harness 升级

### 坑 6：`--fast`（关 Thinking）批量连点看串编号 + 幻觉验收
- **现象**：开启 `--fast`（`chat_template_kwargs: {"enable_thinking": false}`）后，同一任务总耗时 `4.62s` vs 不开 `--fast` 的 `5.35s`（仅快 0.7s），但连续两次把 `29 × 37` 点成 `23 × 37 = 851`，且在看到终端里上一次残留的 `1,073` 日志后直接幻觉调用 `done()` 谎称屏幕显示 `1,073`。
- **根因**：零思考链下自回归惯性把 `[18] "2"` 顺手接成了下一个数字 `[19] "3"`（而不是 `[11] "9"`），且不做视觉核验。
- **解法**：
  1. 高吞吐推理底座下**默认保持 Thinking 开启**（5.35s 即可 100% 一次命中，无需用 `--fast` 牺牲准确率）；
  2. 给 `click` 增加 `label` 自动纠偏逻辑（[skydive/actions.py](skydive/actions.py)），当编号与标签不匹配时自动回查唯一匹配的 AX 控件；
  3. 在 System Prompt 中加入调用 `done()` 前的强制视觉结果核验规则（[skydive/context.py](skydive/context.py)）。

### 坑 7：PydanticAI V2 `agent.iter` 在 `CallToolsNode` 后遗漏 `ToolReturnPart` 与 `EndNode`
- **现象**：
  1. 用 `agent.iter` 单步控制时，执行完 `await run.next(node)` 后 `run.all_messages()` 里还没包含工具返回结果 `ToolReturnPart`；
  2. 面对纯问答任务（「告诉我当前页面有什么」），模型未调工具直接输出 577 token 文本，但代码丢弃了文本并继续循环喂图，导致模型懵掉反复 `wait(5.0)`。
- **根因**：在 PydanticAI V2 图状态机中，`await run.next(CallToolsNode)` 返回的 `next_node` 有两种分支：
  - 有工具调用 → `next_node` 是 `ModelRequestNode`，工具返回在 `next_node.request` 里；
  - 无工具调用（纯文本回答）→ `next_node` 是 `EndNode`，回答在 `next_node.data.output` 里。
- **解法**：同时处理 `ModelRequestNode`（追加 `next_node.request`）与 `EndNode`（读取 `next_node.data.output` 并直接结束当前轮次回到 `IDLE`），并补齐单元测试 `test_harness_step_captures_plain_text_end_node`（[skydive/harness.py](skydive/harness.py)、[tests/test_harness.py](tests/test_harness.py)）。

### 坑 8：PydanticAI V2 默认并发执行同轮 Tool Calls，导致批量 GUI 点击乱序打架
- **现象**：计算 `123 × 321` 时，模型单轮正确下发了 8 个按键，但日志显示实际执行顺序乱成 `乘 → 2 → 1 → 3 → 等于 → 3 → 2 → 1`，macOS 计算器因鼠标事件重叠直接停在 `0`。
- **根因**：PydanticAI V2 对同一轮的多个 Tool Call 默认并发调度；但桌面 GUI 鼠标/键盘是强有序独占资源，绝不能并发。
- **解法**：构造 `Agent(...)` 时显式设置 **`max_tool_concurrency=1`**（[skydive/harness.py](skydive/harness.py)），强制同轮批量 GUI 操作严格按序串行执行。

### 坑 9：PydanticAI V2 API 变更与启动横幅
- **现象**：V2 移除了 `MCPServerStdio`（改为统一 `MCPToolset` + FastMCP `StdioTransport`/`StreamableHttpTransport`），`run.usage()` 改为属性 `run.usage`，且默认在控制台打印 ASCII 横幅。
- **解法**：按 V2 原生接口封装 `build_mcp_toolsets`、改用 `run.usage`，并在模块入口设置 `PYDANTIC_AI_NO_BANNER=1` 与 `PYDANTIC_AI_NO_VERSION_CHECK=1`。

### 坑 10：无菜单栏的独立 SwiftUI Accessory 应用里 `Cmd+C / Cmd+V / Cmd+A` 全部失效
- **现象**：在悬浮胶囊 HUD 输入框里无法用 `Cmd+V` 粘贴、`Cmd+C` 复制或 `Cmd+A` 全选，且输入 `/` 时没有斜杠命令提示。
- **根因**：以 `.accessory` 启动的独立 `swiftc` 进程默认没有 `NSApp.mainMenu`，macOS 的标准编辑快捷键不会分发到 `NSText` responder chain。
- **解法**：在 [native/skydive_hud.swift](native/skydive_hud.swift) 的 `AppDelegate` 中注册标准 `Edit` 菜单（`undo:`/`redo:`/`cut:`/`copy:`/`paste:`/`selectAll:`），给日志流开启 `.textSelection(.enabled)`，并增加输入 `/` 时实时过滤弹出的斜杠命令联想面板。

### 坑 11：悬浮窗挡住浏览器地址栏，导致 Agent 点进自己输入框触发「自我 Steering 死循环」
- **现象**：Agent 点击 Chrome 地址栏 `(722, 96)` 并输入 URL + 回车，结果反复触发 `[STEERING QUEUED]: https://github.com/...` 自我打断循环，Chrome 地址栏纹丝不动。
- **根因**：悬浮窗虽对截屏隐身（`sharingType = .none`），但物理位置默认停在屏幕顶部正中央（正好盖住浏览器地址栏）；`click(722, 96)` 实际点进了悬浮窗自己的输入框，随后的 `type_text(..., press_enter=True)` 直接把 URL 当成用户 Steering 指令发给了自己！
- **解法**：
  1. 悬浮窗默认停靠位置从顶部正中改为**右下角**，彻底避开浏览器地址栏与应用顶部工具栏；
  2. 新增 `click_through` IPC 协议：执行任意 GUI 输入动作（`click` / `type_text` / `hotkey` / `scroll` / `drag`）前自动将悬浮窗设为 `ignoresMouseEvents = true` 并 `resignKey()`，动作完成后立即恢复——哪怕悬浮窗被拖到按钮正上方，Agent 也永远不会再误点或误输入到自己身上！

### 坑 12：`focus_app("Notes")` 误激活后台隐身 XPC 服务 `LinkedNotesUIService`
- **现象**：Agent 调用 `focus_app("Notes")` 打开备忘录，日志返回 `Focused app 'LinkedNotesUIService'`，屏幕上根本没有备忘录窗口，导致后续 25 步盲点空屏幕。
- **根因**：`NSWorkspace.shared.runningApplications` 包含所有无界面的后台 XPC 进程，模糊子串匹配 `name.contains("notes")` 命中了 `LinkedNotesUIService` 而跳过 `/usr/bin/open -a Notes`。
- **解法**：在 [native/skydive_mac.swift](native/skydive_mac.swift) 的 `cmdFocusApp` 中仅过滤 `activationPolicy == .regular` 的真实前台 GUI 应用，并优先精确匹配，未运行则直接走 `/usr/bin/open -a`。
