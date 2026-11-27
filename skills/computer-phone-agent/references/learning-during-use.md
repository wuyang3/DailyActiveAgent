# 在任务中探索、复用与保存

Agent根据实际任务决定操作与现场处理。软件负责按配置观察、校验来源、投递、核验和保存；判断新的规则是否值得复用时，优先使用已取得的节点、动作回执和计时。

## 什么时候整理经验

遇到以下情况，在本次或下次自然访问中保存已验证规则：

- 为同一个入口反复看图、文字消歧、尝试容器/子节点，或现有定位器失效。
- 某个页面的T0缺少业务信息、某个T1识别更稳定，或固定元素已有可复用T4；有现场证据可调整该页面/元素策略。
- normal/compressed有稳定差异，或某个具体核验可以用更少资源准确完成。
- 导航路线、弹窗关闭、输入清理、购物车勾选、多个可确定动作的顺序已验证。
- 发现可用于多类任务的处理方法，例如优先读取after、按策略续采、在需要Agent决策的地方拆开batch。

先查已保存的UI、App经验和相关文字Skill，沿用适用规则。页面整体识别、元素定位、动作结果核验分别选择对应规则。观察中缺少字段时按配置续采；需要视觉判断再读取已有图片或获取新图。通过当前授权和Runtime状态选择下一步，未知结果按入口R8处理。

## 保存到哪里

保存能够复用的页面、操作条件和结果判据。真实姓名、电话、地址、账户标识等个人信息仅用于当前任务的必要核对。写入 Skill、App 经验、UI／设备规则、任务示例或测试素材前移除这些值。比如保存“确认结算页已选用户授权的收货地址”和字段定位方法，地址本身留在当前任务现场。需保留的原始观测留在本机 Evidence，分享前复查并脱敏。

| 内容 | 文件/接口 | 使用方式 |
| --- | --- | --- |
| 页面模板、元素ID、定位器/区域、动态文字模式、页面检测 | App ui.yaml，prepare_knowledge_update | 正常动作使用元素ID；动态商品内容和件数留现场 |
| 固定核验规则 | UI/device候选链 | 保存所确认的页面/字段语义，image_change仅记录画面变化 |
| App/页面/元素感知order | device YAML，query/write_knowledge | 用现有default_locator_policy/page_locator_policy/locator_policy字段显式保存，下一session装载 |
| App/页面dump模式 | 已有default_t0_dump_mode/page_t0_dump_mode候选 | 实际采用模式、结果核验通过后保存 |
| App操作分支和探索经验 | App knowledge.md，query/write_knowledge | 记录条件、方法、实际结果、来源及仍待验证范围 |
| 业务任务步骤和选择原则 | 无script的文字Skill，query/write_knowledge | 引用element_id及App知识，按输入和现场推理下一步 |
| 某类页面/元素的通用探索经验 | phone_ui_learning文字Skill的经验段 | 标注适用场景、证据和限制，在其他App验证后扩充 |
| 当前商品、实际价格、数量、任务进度 | record_task_progress | 保存Agent判断和真实action/observation引用 |
| 固定按钮坐标 | Runtime显式学习 | 使用独立element_id，Runtime维护条件及设备坐标 |

感知order调整使用真实实际层和读取计数/耗时作为依据。页面和元素策略独立；页面/App排除T0会改变采集许可，须有对应现场证据。某类页面的经验可供Agent选择候选；具体App先验证。自动失败计数、跨session统计及通用自动调序保持后续。

动作回执的`resolved.tiers_tried/diagnostics`记录本次实际尝试与失败原因，成功降级后也保留这些字段作为经验依据。精简成功动作共用一个`diagnostic_ref`；准备沉淀时，按需通过既有JSON Pointer读取`/resolved`、`/verification_plan`或`/observation_reuse`中的本次成功依据。根动作引用补`#/字段`，已有fragment后补`/字段`，再传给get_tool_result。`learning_update`的summary保留目标、学习状态/计数、持久化状态、当前hash、实际changes及审计错误；`timing_ref`继续经该工具读取，`learning_ref`保留学习Evidence文件路径，工具读取学习详情使用动作引用后的`/learning_update`。旧storage.payload_ref也可读取。需要全文时读取归档或detail=full；无归档引用时payload保留全文。摘要只使用回执已有字段，缺少逐字段差异时保留现有学习事实，候选仍按真实trial与独立核验保存。

## 最短保存流程

1. 发现重复探索或规则缺口，保留现有Observation、实际动作ID及结果；查当前知识和hash。
2. UI结构使用[知识更新](knowledge-updates.md)准备局部候选。同一业务段中能自然覆盖的修改可合并准备，减少查询和提交往返。新元素给模板级ID；已有元素用element_update，未提供字段保持原值。
3. 在任务本来需要的下一次操作中开启trial，按返回的trial_id/step_id使用候选并给出具体后置条件。已完成普通动作可作来源；候选使用证据来自真实trial。
4. get_trial_state查看缺少的步骤/结果确认，满足后finalize并检查实际提交。固定核验继续按其单独阶段验证。
5. 保存对应文字经验或Skill，引用已提交element_id。记录适用条件、实际Evidence、验证日期和尚未覆盖分支；已取代的“待验”说明按对应证据更新。
6. 任务结束说明本轮直接复用、新增/更新、仍待验证的规则。下一session先使用已保存知识；失配时交回现场探索。

避免为保存知识重复加购、提交订单等业务动作。当前暂不需要再次访问的入口，先保留候选/经验和证据，留下一次自然任务完成试运行。UI规则的当前session有效覆盖与持久化由Runtime处理；显式write_knowledge改设备order后当前session基线保持，在任务边界新建session使用。

## 文字经验和Skill的更新

query_knowledge(target_type="knowledge", identifier=<app_id>)或target_type="skill"读取当前payload/hash，修改相关段落后用write_knowledge提交完整payload及expected_hash。纯文字Skill保留script=null；真实文件并发变化时重新读取合并。新文字Skill使用已有Markdown Schema及可验证references，现有脚本Skill保持其单独验证通路。

经验至少交代：遇到的现场、采用的读取/定位/核验方式、结果、可复用条件和实际引用。例如“整行容器中心无响应，右侧独立数量文字可用”需要定位器进入UI；文字Skill只说明何时打开明细、核对哪些业务字段。

读取跨App经验可用query_knowledge(target_type="skill", identifier="phone_ui_learning")。新增经验仍标明已验证的App/页面和来源；开发探索记录继续与docs/app_exploration_experience.md交叉引用。
