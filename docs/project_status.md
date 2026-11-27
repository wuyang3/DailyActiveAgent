# computer_phone_agent 开源现状

截至 2026-11-27，本文记录 0.1.0 首轮源码交付的能力范围。
首轮可交付能力是本机 Agent 通过 MCP 编排 Android 任务，完成现场观察、镜像投递、手机侧核验和显式知识更新。
本文核对当前注册与实现，真机结论采用既有验收记录。

## 当前可用

### MCP、Runtime、Perception 与 Action

- **正常入口**为 MCP `serve`，当前源码注册 34 个工具。本地 CLI 可走同一 Application。Agent 读取入口 Skill 和业务文字，再调用 `open_app`、`get_page_state`、`find_element`、`act` 等推进任务；`act_batch` 只串行执行已决定的步骤，逐步核验并在首个异常结果处返回。[入口 Skill](../skills/computer-phone-agent/SKILL.md) · [MCP 注册](../src/phone_agent/server.py) · [stdio 测试](../tests/test_mcp.py) · [批量实现](../src/phone_agent/runtime/action_batch.py)
- **感知与核验**由 Runtime 按需调度。定位按有效 App／页面／元素策略消费 T0 只读控件树、T1 手机帧 OCR 和 T4 带有效条件的设备坐标缓存。默认顺序为 T0→T1→T4，T4 定位阶段零新增 OCR。语义结果按目的页或字段所属页策略及实际资源核验，另有显式手机状态和图像核验。T1 默认使用 RapidOCR、ONNX Runtime CPU 与随包 PP-OCRv6 tiny。[定位链](../src/phone_agent/perception/cascade.py) · [结果核验](../src/phone_agent/runtime/verification.py) · [RapidOCR 实现](../src/phone_agent/perception/rapid.py)
- **动作投递**统一走 Runtime → cua-driver → scrcpy → Android。Application 默认复用内部驱动 MCP 连接。Runtime 检查任务状态、观测来源和窗口映射，对适用动作做坐标扰动与映射，投后根据手机证据核验。显式坐标须绑定合法 `origin`。有效输入序号可复用已有观测，缺证或失效时按动作类型重新检查。已投递且结果未知时停止自主重试。[动作管道](../src/phone_agent/runtime/pipeline.py) · [驱动接入](../src/phone_agent/device/cua_mcp.py)

### 业务入口

- **盒马 Hema**读取 `hema_grocery_agent`（`script: null`）以及 App 的 UI 和经验。Agent 负责搜索选品、加购、购物车调量和结算核对，已有直接编排预览和获授权后单次提交到支付密码页的记录。旧采购执行器已移除。[盒马文字 Skill](../knowledge/Memory/skills/hema_grocery_agent/SKILL.md)
- **美团**沿用 `buy_meituan_takeout` 标识，当前为 `script: null` 的文字 Skill，由 Agent 编排。已有两类商家的结算预览记录，以及单次提交后订单生成并由用户确认到微信支付页的记录。旧美团分段执行器、专用核验器及失去生产调用方的业务解析器已清理。通用装载器继续支持显式配置脚本的既有 Skill。[美团文字 Skill](../knowledge/Memory/skills/buy_meituan_takeout/SKILL.md) · [装载器](../src/phone_agent/runtime/script_execution.py)

### Knowledge、候选 trial 与使用中学习

- **知识存储**区分 Memory 中实际加载的 App／设备 YAML 和文字 Skill，以及 Evidence 中的原观测、动作、任务进度与待验证候选。会话加载知识基线，显式保存后的规则可由新会话加载。文字 Skill、App 经验以及允许直接编辑的设备定位顺序可经 `query_knowledge`／`write_knowledge` 按内容哈希更新。[存储实现](../src/phone_agent/knowledge/store.py) · [知识更新参考](../skills/computer-phone-agent/references/knowledge-updates.md)
- **trial 可验证的规则**包括页面／元素新增、元素定位修改、页面检测和中断标记、受限的重复页面合并，以及结果核验规则、已有图像参照的比较方式和参数、App／页面 T0 dump 模式。以已注册观测或证据引用准备候选，`run_skill(pending_id=…)` 固定候选哈希并开启临时覆盖；Agent 按要求带 `trial_id` 和 `step_id` 调用 `act`，使用真实手机投递和结果核验。[候选类型](../src/phone_agent/knowledge/update_tools.py) · [Runtime trial](../src/phone_agent/runtime/trials.py)
- **trial 判定和保存**要求实际步骤确认了具体后置条件，且确实使用对应候选规则或核验分支。需要独立见证的改动由 `record_verification_witness` 复核动作归档；缺适用原始证据时仍待验证。`get_trial_state` 只读覆盖、缺项和依赖；`run_skill(trial_id=…, finalize=true)` 对通过项按哈希比较写入（CAS），未覆盖项及其依赖者留在 pending。画面变化、普通任务成功和准备时的归档回放均不构成候选提交依据。候选不能写像素坐标，脚本 Skill 发布通路已移除。
- **使用中学习**包括 Agent 从当次现场显式保存文字经验或提交已验证 UI 候选，以及 Runtime 对显式启用 `coordinate_learning` 的元素做有限坐标学习。满足条件的 T0／T1 定位和具体后置条件确认后，`fixed` 一次、`repeat` 同会话同条件两次可触发写回。成功更新在当前会话立即生效，落盘后新会话可复用；命中次数在单一会话内累计。[坐标学习实现](../src/phone_agent/runtime/coordinate_learning.py)
- **新设备初始化**随源码提供盒马、美团的 App UI、业务经验和文字 Skill 作为样例。实际桌面路线、感知顺序、学习坐标、区域核验资产和图像参照由本机建立或调整。盒马搜索输入页使用 `page_policy`，按目的页 order 核验；美团外卖首页的区域核验仍要求相应的设备资产。缺失时工具投前返回准备需要，需在当前设备准备适用规则并验证。[初始化与设备授权](install.md#android-usb-与-doctor) · [样例适配](install.md#适配盒马与美团知识样例)

### 平台证据

| 范围 | 已有证据与边界 |
| --- | --- |
| macOS 真机 | Intel macOS 12.7.4、Android 16、scrcpy SDK 模式，单机竖屏。底座验证后台点击、长按、双向滑动和中英文输入／清空重输；另有盒马、美团直接编排真机记录和独立 Hermes 美团预览。真实多屏 DPI 与更多宿主组合待验。 |
| 默认 OCR | macOS 有锁定依赖安装、真实归档回放，以及美团、盒马搜索和局部读字真机记录。该批真机范围到搜索及读取。 |
| Ubuntu | 已核对 x86-64 和 ARM64 的锁定 OCR 依赖。Ubuntu 24.04 核心安装冒烟已加入 CI，远端运行待验。设备只读、窗口投递和真实业务仍待 Ubuntu 实机验收。当前文本投递使用 macOS 剪贴板租约。[安装验收](install.md#离线检查与验收范围) · [剪贴板实现](../src/phone_agent/device/macos_clipboard.py) |

## 部分实现

### 探索与中断恢复

- **Agent 可手动探索**。可用工具覆盖当前页面、可见文字与元素、未知页截图和视觉交棒、按策略续采及原图区域 OCR。已有观测和归档可通过引用回取，保留现场来源与诊断。未知页可用当前可见文字或合法 `origin` 绑定动作，`image_change` 只证明画面变化。导航可沿有限桌面路线打开 App；页面和业务分支由 Agent 决定。
- **投后核验与中断可交回 Agent**。驱动确认投递后，普通核验不符或证据不足返回 `needs_agent_action`，停止批量并保留会话、监听和动作历史；Agent 读取 after 或续采，再决定下一步。明确中断与字段不符继续保留专用详情。已验盒马无变化点击后同会话输入、搜索，以及美团浮窗关闭后继续。真实滑块与各类未知中断的覆盖仍有限。
- **人工介入目前依靠停机与重开**。`needs_takeover` 是 Runtime 停止投递的状态，`stop` 后用户可处理手机。继续执行需 `new_session` 后重新观察。归档任务进度可供 Agent 参考，旧动作和观测来源无法直接续投。[动作状态](../src/phone_agent/runtime/pipeline.py) · [任务归档](../src/phone_agent/runtime/task_progress.py)

### 录制与归纳

- **已有手工录制和离线导入**。注册的 `record_demo(start/append/stop)` 接收调用方提供的步骤和可选 dump，CLI `import-demo` 接收轨迹及 XML。录制期间拒绝 Agent 投递；可从有效 dump 确定性提取 UI 候选，缺证或歧义的步骤保留为 Evidence，滚动后的旧 dump 会失效。已有离线测试覆盖导入、候选及录制互斥。[录制实现](../src/phone_agent/recording/recorder.py) · [CLI](../src/phone_agent/cli.py)

## 待开发

- **自动跨会话学习**包括命中统计、通用坐标晋升／降级、按累计失败自动摘除 T0 和自适应调序。当前跨会话能力限于已写入知识的加载和复用。
- **完整探索与录制归纳**包括自动遍历页面／业务分支、自动捕获用户演示输入并同步采集，以及从轨迹归纳、参数化和生成可用的文字 Skill。当前 Agent 可显式整理文字经验；脚本 Skill 自动发布已从范围移除。
- **正式接管和恢复**包括专用 MCP 接管工具、人工控制权迁移、排空与持续按压释放、原会话恢复及人工纠正序列学习。当前注册表没有 `takeover_enter`／`takeover_exit`。[MCP 注册测试](../tests/test_mcp.py)
- **横屏与旋转**。当前动作遇横屏返回 `E_ORIENTATION`，待实现和验收横屏映射、独立布局与知识条件，以及旋转前中后的观测和缓存失效。[动作方向检查](../src/phone_agent/runtime/pipeline.py)
- **扩展感知与宿主**。T2 和 T3 自动结果核验仍待开发，已有 T3 能力为截图交给 Agent 判断。Ubuntu 完整执行链及其真机验收、正式二进制包继续按首轮计划推进。
