---
name: computer-phone-agent
description: 通过本地项目通用工具观察Android并操作scrcpy镜像，由Agent读取美团、盒马文字经验，直接推进App任务、复用UI知识和核对结果。
---

# 本地 Agent 使用入口

安装入口给出本机仓库与 config 路径。仓库中有 `AGENTS.md` 时先遵守其中规则。首次安装或接入检查见[Agent安装与检查](references/agent-setup.md)。页面与元素知识由 Runtime 加载。

## 选择执行方式

**默认直接编排**：Agent理解任务、读取页面、选择商品和决定下一动作，通过通用MCP工具完成操作。先读[直接编排请求与观测复用](references/direct-orchestration.md)。盒马和美团的文字入口见[业务请求](references/business-tasks.md)。

美团任务先读取文字业务Skill：`query_knowledge(target_type="skill", identifier="buy_meituan_takeout")`；保留该ID，`script: null`。Agent读取后通过通用MCP直接编排，再按引用读取美团App经验和UI知识。盒马采购优先读取文字业务Skill：`query_knowledge(target_type="skill", identifier="hema_grocery_agent")`。遇到重复探索、规则失效或可加速的处理方法，按[使用中学习](references/learning-during-use.md)整理定位、页面/元素order、dump模式、核验及业务经验；具体UI修改读[知识更新](references/knowledge-updates.md)。业务选择由Agent维护，已验证规则由系统复用。

手机交互统一走 Runtime → cua-driver → scrcpy；窗口、鼠标、前台检查也走项目入口。用户目标、件数、预算、地址/时间和提交终点由Agent结合任务确认并维护。付款按用户当前指令处理。

## 工具接入与启动

直接调用宿主加载的 `computer_phone_agent` MCP 工具。通用注册与检查见[Agent 安装与检查](references/agent-setup.md)，批量参数和 CLI 调试方式见[工具接入与批量动作](references/mcp-and-batch.md)。

1. `get_task_state()`读取当前会话，`doctor()`检查设备和权限，两者均无需创建Runtime。
2. 设备已连接但镜像绑定失效时，先`stop()`，再`start_mirror()`；已有有效镜像继续使用。
3. `start_session()`开始任务。活动会话重复调用返回同一session；停止后的会话用`new_session()`显式重建，并重新观察。

首次设备用CLI的`init-device`保存真实元信息；App桌面路线来自设备知识，缺失时按诊断探索准备。首次App缺少UI时，按[从零接入App](references/knowledge-updates.md#从零接入app)确认真实包名、初始化空UI并重建session，再探索和验证页面。当前执行仅支持竖屏。

## 继续与核对

- 首先看`status/error`、`verification/verification_scope`、`possibly_delivered`和`control_state`。动作summary保留业务字段；精简成功动作至多附一个`diagnostic_ref`指向原动作，按需用既有JSON Pointer读取`/verification_plan`、`/observation_reuse`或`/resolved`。根动作引用补`#/字段`，已有fragment后补`/字段`；将完整引用传给`get_tool_result(result_ref=...)`。`result_ref/timing_ref`及旧引用继续经该工具读取，设备I/O为0，结束session后仍可读取。`learning_ref`保留学习Evidence文件路径，工具取学习详情时在动作引用后定位`/learning_update`。获取详情直接读引用，避免重跑动作。
- 知识和试运行工具同样保留结构化`error/message/details`。CAS冲突按details重新读hash并合并；缺trial或参数时按具体错误修正请求，保留已发生动作的回执。
- 知识候选准备、trial状态和归档复核也默认summary，按需传detail=full或通过get_tool_result读取原始引用；完整配置、原树和诊断留在Evidence。已有页面属性与重复模板按[知识更新](references/knowledge-updates.md)的page_update/page_remove验证后保存。
- 工具顶层参数按公开Schema校验；E_INVALID_PARAMS的unknown_parameters列出多传字段，allowed_parameters给出当前有效参数。按列表修正后继续，业务字典内容仍由对应Schema处理。
- 下一步优先使用动作回包的`observation_view`；完整原记录用`get_observation`，已有图片用`get_observation_image`。这些读取设备I/O为0。需要新现场才用`get_page_state`，需要新图片才用`screenshot`。
- 打开App可显式传`observation_timeout_ms`等待实际页面，范围0–30000，默认0。检查`arrival.observation_wait.ready`及真实page_id；默认调用缺结构时先get_page_state。开屏过渡按预算读取新Scene，稳定页继续复用；页面未知时先探索现场，避免猜测上次页面ID后重复提交失败动作。
- MCP的`act/act_batch/run_skill`、`tap/tap_coordinates/type_text/swipe/long_press`、`open_app`和`get_page_state/continue_observation`均默认`detail=summary`，可显式传`full`。快捷动作共用act的一次执行与归档；open_app保留导航/到达事实并使用公共观测展示。原图、get_observation/get_tool_result及其他工具的专用内容保持原格式。
- summary的动作和观察工具采用compact_v1：bounds四数组，先合并`element_defaults`再用节点显式值覆盖，随后读取状态；全部节点与文字保留。`checkable/checked/selected`恢复后的bool、null和缺失保持各自含义，null或缺失表示未知，0与false须区分。完整旧观测用get_observation读取，设备I/O为0，具体规则见[直接编排指引](references/direct-orchestration.md)。
- 已确定的一段动作可用`act_batch(actions)`一次提交；Runtime逐步定位并核验，失败即返回。新信息会影响下一步选择时，结束当前批量并交回Agent。批量通常2–3步，每段最多10步；后续步骤用现场可重定位的语义目标。
- `needs_agent_action`：当前批量已结束，会话与输入监听保持。读取 reason、verification 和实际 after；有 interruption 时按中断处理，普通核验不符或证据不足时按现场决定新动作，缺结构可 continue_observation。滑块可通过act的swipe、同源origin及显式起终点/时长尝试，再核验实际结果。跨App支付用app_package状态核验；详细流程见[阻挡与支付交接](references/interruption-handling.md)。
- `reason=postcondition_mismatch` 表示实际结果未满足条件，`reason=verification_inconclusive` 表示证据不足；读取真实 after，存在 `field_mismatch` 时同时读取实际字段。维持当前 session，按已知结果或续采决定下一动作。
- 已知元素直接用`act`，Runtime完成定位；`find_element`用于确实需要先消歧的情况。有效origin和坐标由Runtime投前检查，观测年龄不作为失效条件。
- 上一步已确认目标输入框聚焦、当前来源仍有效时，连续type_text显式传focus_first=false，省去重复点击；焦点未知时保留默认聚焦。clear_first按实际残留文字处理，输入后继续text_equals核验。
- `needs_agent_vision`：使用返回截图、origin和真实手机尺寸判断目标，再提交通用`act`。未知页现场文字/合法origin坐标可用于探索。
- `verification_scope=observed_change`仅记录画面变化。商品身份、数量、费用与提交状态结合实际观测逐项核对，保留Evidence引用。
- 勾选先读取当前状态，已符合要求则跳过；原生状态可读时用`element_state`（`state=checked|selected`、`value="true"|"false"`）。App用描述表达状态时，按当前行region精确核验该描述，并从after核对同一商品身份和控件。具体示例见[直接编排](references/direct-orchestration.md#勾选的具体后置条件)。
- 明确未投递时可按现有预算修正。驱动已确认投递但普通核验未确认时，读取 needs_agent_action 的真实 after，在同一 session 中核对和续采；禁止自动重复原动作。用户 stop、控制失效或投递传输未定返回 needs_takeover 时，恢复控制后才 new_session。
- 页面跳转核验使用预期目的页 order，字段核验使用字段所属页 order，未知页普通 changed 使用 App order。显式图像和键盘/App状态条件独立。OCR 统一经项目 get_page_state／continue_observation 调用 RapidOCR，禁止另跑 Swift 或其他 OCR 脚本绕过策略、来源和复用管理。

UI 规则调整按[知识更新](references/knowledge-updates.md)走候选、trial、实际动作覆盖、独立核验和 CAS。坐标学习由 Runtime 内部处理。跨 App 探索经验可查询 `phone_ui_learning`。个人信息的保存规则见[使用中学习](references/learning-during-use.md)。

## 收尾

调用`stop()`结束任务及输入监听，再调用`stop_mirror()`关闭项目镜像。MCP服务可继续运行；下个任务显式`new_session()`。手机重连或镜像重建后重新诊断、建session。

CLI调试保持同进程顺序请求；结束时发送stop、关闭stdin，再执行mirror-stop。进行中请求后写入的stop会排队，需要立即停止时终止该调试进程，确认退出后停止镜像；未返回的投递按结果未知处理。

报告实际终点、商品/件数、金额、订单/支付状态及未完成事项。日志在`knowledge/Evidence/sessions/<session_id>/`。安全支付窗口可能让镜像黑屏，用户通过手机本体查看。

耗时/体积报告使用`get_session_metrics()`，停止后仍可查询；新进程可传实际session_id读取归档，设备I/O为0。Runtime动作、定位层、投递与其子命令分开计数；只加同层计时。MCP正文UTF-8字节、原YAML文件字节分别报告，协议记录缺失时保留不可用。会话绑定之前的调用和本次统计查询的响应不在当前统计快照内；数字取工具真实输出，业务结果由Agent结合观测核对。

本轮有新探索时，同时报告复用了哪些规则、新增或更新了哪些知识、哪些候选留待自然访问验证，附实际保存结果或Evidence引用。
