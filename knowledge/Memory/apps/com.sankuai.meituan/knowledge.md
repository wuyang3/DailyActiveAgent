---
app_id: com.sankuai.meituan
app_package: com.sankuai.meituan
knowledge_type: business_rule
app_version_constraint: null
---
# 美团外卖操作经验（业务样例）

本样例来自有限的 Android 真机任务与保存的 UI，覆盖领券、搜索选餐、规格、预约、结算预览和支付交接，部分变体仍待自然任务验证。`app_version_constraint: null` 表示未限定版本；使用者须按自己的设备和 App 版本现场验证桌面路线、定位器、页面/元素 `order`、dump 模式、图像参照及坐标。运行时以当前 UI/device 配置与实际观测为准。

通用 MCP 操作见[入口 Skill](../../../../skills/computer-phone-agent/SKILL.md)，所有交互经 Runtime → cua-driver → scrcpy。优先消费 `after`/`observation_view`，信息不足才按有效策略 `continue_observation`；坐标动作绑定同源 `origin` 和实际 `page_id`。

## 入口和页面

`open_app(app_id="com.sankuai.meituan")`使用设备 `desktop_entries` 保存的路线。原设备经“生活”文件夹进入；本机路线须验证。已在目标 App 时保留当前业务页，按任务接续或返回；开屏过渡按预算观察，每步读取真实 `after`。

页面区分 `main_home`（主首页）、`main_cart`（主购物车）、`takeout_home`（外卖首页）、`search_input`、`search_results`、`restaurant_menu`、`meal_detail` 与 `checkout`。领券入口曾位于主购物车顶端；点餐从外卖搜索入口进入。

搜索结果曾依据“综合排序”“销量优先”识别，旧 resource_id 在部分版本缺失。输入页保留原生定位器，并有“历史搜索”“猜你想搜”OCR 特征。换版后核对现场特征及跨页区分。原设备 `main_home` 继承 `[T0,T1,T4]`，`takeout_home`、`restaurant_menu` 有各自策略；单次 T0 超时或空结果按有效顺序回退。曾出现滑块，触发原因未知，策略调整须依据实际页面与读取/输入时序。

## 领券与中断

- `coupon_center`、`coupon_receipt`、`coupon_received` 分别保存相关领券状态。先看“可领取/已领取/已到账”；领取后核对结果、清除遮挡，再恢复业务。
- `coupon_receipt` 曾可用原生 `content_desc="关闭"`；`coupon_received` 旧定位器使用 OCR 锚点偏移。活动换版时从当前 T0/T1 或截图确认真实关闭入口。
- `coupon_receipt_overlay` 已保存到账浮窗，以“获得”文字及“关闭”控件识别中断。Runtime 拦截背景批量后，Agent 显式绑定中断页关闭，同 session 继续。其他浮窗的中断属性及模板合并仍需通过 `page_update`/`page_remove` 候选分别验证。
- 外卖首页可能延迟出现“神券已到账”窗。搜索未到目的页时先读现有 `after`/图片，确认是否被遮挡；收下免费券或关闭后重新定位搜索框。
- 已观察到外卖底部“神券”tab 打开券包/用券中心，已领取现场仅有券包购买和用券商家列表。此时回到点单流程，避免反复寻找领取按钮。
- 原布局主购物车 `main_cart.claim_coupon` 的“立即领取”只在仍有可领券时出现。该布局完整 T0 树缺少此文本时，按“今日无可领”跳过此分支；采集不完整或版本/布局变化时先核对现场。店卡“已领”可作为领取证据，下单仍以结算优惠与实付为准。
- 券包 WebView 曾只在 T0 返回底部导航，内容需沿策略用 T1 读取；页面可能未知，坐标动作仍须 `origin`。付费券包是独立购买项。

滑块可按[中断处理](../../../../skills/computer-phone-agent/references/interruption-handling.md)，由 Agent 通过 Runtime 尝试拖动并核验。已有轨道/bounds 足够时使用当前来源，缺视觉依据再读图片；本样例中的历史滑块由用户完成，Agent 实际通过仍待自然现场验证。

## 搜索、选店与规格

进入输入框后按残留文字决定 `clear_first`；已确认聚焦且来源有效时 `focus_first=false`，以 `text_equals` 核对后提交搜索。已确认相同返回路线时，搜索结果返回可核验 `search_input`；未知目的页用 `changed` 查看实际落点，再记录路线。`any_of` 仅保留必要分支。

商家与餐品由 Agent 结合名称、规格、报价、营业/配送状态选择。搜索促销价、首单价和结算报价可能不同，预算最终取 `checkout` 应付总额。重量、适合人数与购买份数分别读取；份数来自同商品数量控件或结算行。

“性价比优选”或推荐商品卡可能进入特价/拼好饭分支；普通餐品卡可能先进入 `restaurant_menu`。未知页先读现场，再从实际“购买”入口推进；点菜、添加和落点分别确认。

规格面板可能识别为 `meal_spec_panel`，用该页 `selected_spec` 核对选中汇总。组合限制以当前可用性为准；部分杯型/温度组合需先切换可用中间规格再选目标项。收到 `postcondition_mismatch` 时查看实际规格，在同一 session 调整；节点未表达灰态时读已有截图。

加购后面板可能继续显示，按钮变为减号/数量/加号。先核对数量，再关闭面板并确认消失，随后定位“去结算”；保持单次加购。商家“未点必选品”可能打开独立餐具分组，需选餐具 SKU 才开放结算。分别核对主餐、餐具份数及附加价，汇总角标可能包含餐具。

`main_cart` 商品行可能先只显示数量，点击后展开加减号且件数不变。先读 `after` 确认展开与实际数量，再操作加减号，达到目标即停止。顶部汇总数字可能保持不变，件数以商品行或结算行判断。

## 结算、费用、地址与时间

逐项核对商家、餐品/规格、实际份数、已选地址、配送日期/时段、商品金额、包装/配送及附加费、优惠和实付总额。优惠汇总与明细按实际包含关系计算，避免重复相减；红包“待使用”时，仍取当前应付额。已有优惠满足任务时直接沿用；修改红包、份数或餐具后重新核对报价。

红包、地址与餐具入口可能被顶部吸顶栏或底部支付栏遮挡。结合当前 bounds 短滑露出完整目标，读取新 `after` 后定位。吸顶地址文字曾仅展开并回到顶部；打开 `address_picker` 使用实际可见的地址按钮。该页已观察到 `page_policy` 核验可用，`cutlery_settings` 的剩余分支仍待自然访问验证。

默认地址指当前实际已选地址。缺地址时使用用户已明确授权的信息，多收件人或身份有歧义时请用户选择；地址头滚出屏幕后按需补读。姓名、电话和具体地址仅用于本次任务核对。

即时配送与预约分别读取。商家打烊时按用户时间要求换店或预约；“未选择(必选)”表示时间缺项。取得预约授权后，从实际选择器读取日期和可选时段，返回 `checkout` 确认。仅见时间范围时仍需日期证据；继续预订/退出确认按当前目的处理。

## 提交与支付交接

按当前任务终点执行，指定预览时停在结算页。购买终点沿用 `buy_meituan_takeout` 的支付交接约定：订单生成、实际支付页出现后核对金额，保持支付页，结束 Runtime 控制并报告，付款交用户；免密能力另行验证，当轮明确终点优先。

已知目的 App 时用 `app_package` 确认跳转；实际收银台内容或用户明确反馈用于确认支付页。提交可能先切换微信、再出现收银台。订单生成、金额和付款完成分别取实际证据；过渡阶段按预算只读观察或交接用户，保持单次提交，终点达到后结束后续导航。

普通核验不符或证据不足返回 `needs_agent_action`，在同一 session 读取 `reason`、`after` 与实际字段后决定下一步。已投递动作禁止自动重放；用户停止、控制失效或传输结果未定时停止会话，恢复后新建会话观察。

## 学习与迁移

按[知识更新](../../../../skills/computer-phone-agent/references/knowledge-updates.md)准备 UI 候选，经真实 trial、结果复核、必要独立见证和 CAS 保存。OCR 特征需有实际动作观测覆盖；仅 T0 成功不足以证明新增 OCR 规则。页面/元素 `order` 显式写设备策略并在新 session 加载，坐标由 Runtime 验证学习。

按[使用中学习](../../../../skills/computer-phone-agent/references/learning-during-use.md)保存可复用经验。App 经验与文字 Skill 用 `query_knowledge`/`write_knowledge` 按 hash 更新；动态商家、餐品、报价、数量和任务进度用 `record_task_progress` 保存。个人信息及任务原始证据留在本机，公开样例只保留可复用规则。
