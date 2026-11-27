---
name: hema_grocery_agent
description: 由Agent阅读经验并通过通用Runtime工具完成盒马选品、加购、调量和结算核对。
args: {}
references:
- apps/com.wudaokou.hippo/ui.yaml
- apps/com.wudaokou.hippo/knowledge.md
script: null
---
# 盒马采购：Agent直接编排

本文件是有限真机任务形成的业务样例，覆盖范围见所引用的 App 经验。迁移时须按自己的设备、App 版本与布局现场验证桌面路线、页面/元素 order、dump 模式、图像参照及坐标；以当前 UI/device 配置和实际观测为准。

先读取App经验和UI知识，按用户菜式理解食材、预算、数量偏好与任务终点。按商品实际包装规格选择；需要替代、地址或时间选择时结合用户要求决定。操作入口见[通用 Skill](../../../../skills/computer-phone-agent/SKILL.md)，通过已注册 MCP 调用工具。

1. `open_app(app_id="com.wudaokou.hippo")`沿设备已保存的桌面路线打开盒马，读取返回的实际页面。已有搜索页或购物车可直接接续；阻挡业务的弹窗先通过Runtime关闭，再确认现场。
2. 已知控件使用UI中的page_id/element_id。进入搜索输入页，可能残留文字时使用clear_first；前一步已确认该输入框聚焦且当前来源有效时，连续type_text显式传focus_first=false，保留text_equals核验；焦点未知时使用默认聚焦。核对输入值后提交搜索，按search_results页面策略核验。
3. 优先使用after中的T0节点或T1文字/bounds，关联同一商品的名称、规格、价格、数量和加购入口后选定商品；信息不足时按配置补充观测，结构信息足够时直接选点。动态商品实例、目标件数和最新已知实际件数记入任务进度；数量缺失保持未知，只有已验证页面规则才可将特定缺失状态解释为0。
4. 按“直接搜索、必要时加购、统一进购物车核对”推进。Agent在已知实际数量达到目标时停止加购，超过目标则记录待调量；已有1盒、需要1盒时零次加购。数量不足时每次只加购一次，读取该动作after中同商品的数量后再决定是否继续；布局移动时重新关联名称、规格与数量。已投递而结果未知时先读取已有归档或现场，保留已投递事实并按控制状态处理。仅为购物车置顶的额外加购须事先明确计划一次并记录待调回数量；任务要求跳过已有商品时按该要求执行。
5. 购物车按完整名称、规格、价格核对本次商品行，调整包装件数和勾选。使用当前可见行的真实控件或origin坐标；若需要取消全部勾选，先读取全选状态，部分勾选时可先全选、再取消全选。
6. 点击结算，核对实际选中商品、各包装件数、商品小计、包装/运费、实付总额、地址与配送时间。展开商品明细优先使用checkout.items_entry，Runtime按该元素定位规则处理动态件数及区域；现场缺少适用知识时再探索右侧独立文字。明细弹层即使page_id未知，也可直接读取原生节点并按合法origin关闭。
7. 核对通过后按用户授权推进到任务终点；指定结算预览时停在预览页。提交时经 Runtime 单次投递并核对真实订单状态，支付由用户按任务安排完成。保存结果及仍待核对事项，按入口要求 stop 并结束镜像。

动作后的具体页面/字段核验由Runtime完成，Agent核对业务含义。changed及verification_scope=observed_change仅确认画面变化；可唯一绑定同商品数量字段时使用具体后置条件，调用方式见[直接编排](../../../../skills/computer-phone-agent/references/direct-orchestration.md)。普通核验未达成或证据不足返回 needs_agent_action，在同一 session 内读取 after 或续采，再决定下一动作；用户 stop、控制失效或投递传输未定时停止会话，恢复控制后新建会话重新观察。保存实际投递结果，避免重复加购或提交。

## 知识更新与来源

可复用的App经验通过query_knowledge/write_knowledge按hash更新；UI结构和核验规则按[知识更新](../../../../skills/computer-phone-agent/references/knowledge-updates.md)，通过prepare_knowledge_update、真实trial及结果复核/CAS保存。固定按钮坐标由Runtime学习。任务进度保存Agent选择和真实动作/观测引用。

该流程有真机结算预览记录；跨设备和未覆盖分支需要现场验证。

探索与复用：遇到重复定位、感知取数低效、稳定核验或业务分支时，按[使用中学习](../../../../skills/computer-phone-agent/references/learning-during-use.md)保存。具体UI新增/修改通过知识候选；页面/元素order用已有设备策略字段显式保存，按session快照生效。按类经验可更新phone_ui_learning文字Skill。任务结束报告已保存及待验证的知识。

## 勾选与启动的调用细节

打开后先读取实际page_id和arrival；缺结构时get_page_state，等待开屏可显式传observation_timeout_ms并检查arrival.observation_wait。沿当前搜索页或购物车接续。

购物车勾选先读对应商品行状态，已符合要求则跳过；已观察到的布局以完整content-desc“商品选中按钮,已选中”和“商品选中按钮,未选中”表达状态，按两种完整描述分别精确匹配。点击的expected_change用element_present并将target.region限定当前商品行，从after复核商品名/规格与该控件仍在同一行；发生重排则重新确定行。原生checkable为true且checked可读时使用element_state，state=checked、value为字符串true/false。具体参数示例见[直接编排](../../../../skills/computer-phone-agent/references/direct-orchestration.md)。

## 执行统计

收尾调用get_session_metrics读取已有动作、定位层及计时；MCP文本字节和YAML归档大小分别引用工具输出，历史缺协议数据保持不可用。Runtime动作数量和MCP工具调用数量分别统计，T4只按实际resolved.layer计数。接口参数使用公开Schema，打开后等待的参数为observation_timeout_ms。

## 中断处理与通用支付契约

现场广告、到账窗和滑块按[中断处理](../../../../skills/computer-phone-agent/references/interruption-handling.md)处理。needs_agent_action 时先读取 reason 和 after；存在明确 interruption 时绑定中断 page_id 处理；允许Agent尝试实际滑块拖动并核验，再决定是否需要用户。已知支付目的App时用app_package状态核验跳转，随后核对真实支付内容和订单状态。当前购买验证保持实际支付页并结束控制，用户支付，免密能力后续另验；当轮明确终点优先。

个人信息仅用于本次授权任务核对；公开经验保留语义规则，原始任务证据留在本机。
