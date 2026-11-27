---
name: buy_meituan_takeout
description: Agent通过通用MCP完成美团领券、搜索选店选餐、结算核对，并保存可复用的UI与业务经验。
args: {}
references:
- apps/com.android.launcher/ui.yaml
- apps/com.sankuai.meituan/ui.yaml
- apps/com.sankuai.meituan/knowledge.md
script: null
---
# 美团外卖：Agent直接编排

本文件是有限真机任务形成的业务样例，覆盖范围见所引用的 App 经验。迁移时须按自己的设备、App 版本与布局现场验证桌面路线、页面/元素 order、dump 模式、图像参照及坐标；以当前 UI/device 配置和实际观测为准。

先读取App经验和UI知识，结合用户要求维护餐品、实际包装份数、总额上限、地址/时间与任务终点。操作与停止规则见[通用 Skill](../../../../skills/computer-phone-agent/SKILL.md)；通过已注册MCP调用通用工具。

## 推进任务

1. `open_app(app_id="com.sankuai.meituan")`使用设备保存的桌面路线；消费返回的实际页面与观测。已在搜索、商家、详情或结算页时，根据任务接续。缺结构才用get_page_state；阻挡弹窗先经Runtime关闭并确认恢复现场。
2. 用户需要领券时，从主App首页进入购物车，查看顶部可用神券入口。结合当前“可领取/已领取/已到账”等实际状态决定操作；核对领取结果后继续。活动入口和关闭方式以当前UI为准。
3. 从外卖搜索入口进入输入页。已有文字按实际残留使用clear_first；上一步已确认目标输入框聚焦且来源有效时传focus_first=false。核对text_equals后提交搜索。
4. 从搜索卡片先读取营业状态、配送条件与起送价。选择符合用户预算的真实餐品、份数和可选规格。用商品小计核对起送条件，并按页面规则核对打包、配送和优惠后的实际应付。
5. 进入结算后，逐项核对商家、餐品/套餐、规格、包装份数、已选地址、配送日期/时段、优惠、包装费、配送费和实付总额。预算以实际结算总额为准；已选优惠或餐具符合要求时继续沿用。
6. 入口被顶部吸顶栏/底部支付栏遮挡时，结合当前bounds短滑露出目标，读取after后再定位。缺地址、时段或规格时，按用户已授权信息选择；存在业务歧义时询问用户。
7. 复核最终页面与金额，按用户授权推进到任务终点；指定结算预览时停在预览页。提交时经 Runtime 单次投递，按下文“支付交接”确认终点并结束手机控制。普通核验未确认时保留同一 session，读取 needs_agent_action 的实际 after 后决定下一动作；用户 stop、控制失效或投递传输未定时停止会话，恢复控制后新建会话重新观察。保留实际投递回执。

## 搜索框调用示例

点击 `takeout_home.search_field` 后用 `page_id=search_input` 核对到页。以下请求适用于已确认输入框聚焦且有残留文字的现场。首次进入且为空时将 `clear_first` 设为 false，焦点未知时将 `focus_first` 设为 true。核验继承同一个 `search_field`，因此可直接使用 T0 读到的输入值。

```json
{"request":{"action_type":"type_text","target":{"app_id":"com.sankuai.meituan","page_id":"search_input","element_id":"search_field"},"text":"瑞幸咖啡","focus_first":false,"clear_first":true,"expected_change":{"type":"text_equals","value":"瑞幸咖啡","timeout_ms":8000}}}
```

## 选规格与结算

- 到商家后先读当前页签、可见分类和商品。已经在「点菜」时直接使用列表。目标分类已经可见时直接定位，需要翻动时以露出所需分类或商品为终点。

- 先确认用户指定的规格，再依据面板当前可选组合与商品报价判断起送。若当前组合令必选项变灰，先选一个可用的中间规格，复核「已选规格」后再选择目标项。曾观察到瑞幸美式默认「超大杯＋冰」，此时「热」为灰态。选「大杯」、改「热」后，「超大杯」变灰而「特大杯」可选。其他商品以当前面板为准。已在现场识别到 `meal_spec_panel` 时使用该页；点开面板可直接核验该目的页。
- 面板识别为 `meal_spec_panel` 时，核验目标用该页的 `element_id=selected_spec`。用 `text_present` 核对可靠分隔后的真实选中值，例如「、热、」。定位规则会匹配带实际内容的汇总行。收到 `postcondition_mismatch` 时查看返回的实际规格，通过同一 session 调整可用组合。节点缺少可用性时，优先读取现有观测截图核对灰态。
- 加购后先核对数量。若仍见「关闭选规格」或当前图仍显示面板，则关闭面板并核对它已消失，再定位「去结算」。面板在场时避免尝试其下方的按钮。

## 支付交接

本样例沿用的购买终点约定：以订单已生成、实际支付页已出现为终点。核对订单金额和支付界面后，保持当前支付页，结束Runtime控制并报告，付款交由用户。用户设置免密支付后，另行验证自动支付能力；当轮任务明确指定的终点优先。

App包名状态核验用于确认跳转；实际收银台内容或用户明确反馈用于确认支付页到达。支付界面可能在初次App切换后才出现，过渡阶段沿现有预算只读观察或交接用户，始终保持单次提交。用户指定终点达到后结束后续导航。

到达提交步骤且已核实当前支付方式会跳转微信时，可用以下单次 `act` 请求。若当前支付方式留在美团收银台，使用实际目的页核验。

```json
{"request":{"action_type":"tap","target":{"app_id":"com.sankuai.meituan","page_id":"checkout","element_id":"submit_order"},"expected_change":{"type":"app_package","value":"com.tencent.mm","timeout_ms":12000}}}
```

## 页面与动作

页面和element_id从App UI查询，感知order由Runtime从页面/元素配置解析。当前搜索页模板为search_input/search_results；主App首页main_home与外卖首页takeout_home分别识别。其他页面和入口按实际现场使用。

动态商家、餐品、券、地址从本次观测选择。T0/T1已有文字与bounds足够时直接使用语义目标或合法coordinates + origin；坐标动作带来源page_id。规则需新增或修正时，通过知识候选试运行与保存。

优先消费动作after/observation_view；缺字段时按策略续采。已确定、无需中途业务选择的动作段可act_batch；商家、餐品、规格及费用决策处交回Agent。输入证明有效时继续复用，T4定位阶段保持零新增OCR。

## 核对与沉淀

- 餐品描述中的“约N克/适合N人”与购买份数分别核对；数量来自实际控件或结算行。
- 默认地址/时间读取当前已选状态；字段滚出屏幕后缺读时按需补读。打烊、预约及退出确认按当前现场和用户时间要求处理。
- 免费领券、红包选择、餐具与地址是按任务需要处理的分支；修改后重新核对实付总额。
- 本次商家/餐品、数量和进度用record_task_progress及真实action/observation引用保存。
- 重复定位、稳定入口、更有效的order/dump/核验和业务分支按[使用中学习](../../../../skills/computer-phone-agent/references/learning-during-use.md)沉淀。结构规则按[知识更新](../../../../skills/computer-phone-agent/references/knowledge-updates.md)，经prepare_knowledge_update、实际trial、结果复核及CAS保存；页面/元素order用设备策略字段显式保存。坐标由Runtime验证学习。
- App经验和本文字Skill通过query_knowledge/write_knowledge按当前hash持续更新。结束报告业务实际终点、费用、已复用/新保存/待验证知识及本机证据引用；get_session_metrics读取实际耗时和采集计数。

## 中断处理与通用支付契约

现场广告、到账窗和滑块按[中断处理](../../../../skills/computer-phone-agent/references/interruption-handling.md)处理。needs_agent_action时先读取reason和after；存在明确interruption时绑定中断page_id处理，普通核验未确认时在同一session根据现场决定下一步；允许Agent尝试实际滑块拖动并核验，再决定是否需要用户。提交和支付终点按本文“支付交接”执行。

个人信息仅用于本次授权任务核对；公开经验保留语义规则，原始任务证据留在本机。
