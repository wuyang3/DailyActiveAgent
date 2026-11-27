---
app_id: com.wudaokou.hippo
app_package: com.wudaokou.hippo
knowledge_type: business_rule
app_version_constraint: null
---
# 盒马采购操作经验（业务样例）

本样例来自有限的 Android 真机任务，覆盖搜索、选规格、加购、购物车、结算预览及待支付状态。`app_version_constraint: null` 表示未限定版本；适用性仍需现场确认。设备 YAML 中的桌面路线、页面/元素 `order`、dump 模式、图像参照与坐标来自原设备，迁移时须按自己的设备、App 版本和布局验证、调整。定位器以当前 `ui.yaml` 为准。

通过[入口 Skill](../../../../skills/computer-phone-agent/SKILL.md)调用通用 MCP；所有交互经 Runtime → cua-driver → scrcpy。页面观测和元素定位分别采用有效策略，已有 T0 节点或 T1 文字/bounds 足够时直接使用，缺信息才续采。坐标动作绑定同源 `origin` 和已识别的 `page_id`。

## 入口、搜索与规格

- `open_app(app_id="com.wudaokou.hippo")`使用设备保存的桌面路线。原设备经“生活”文件夹进入；实际路线需在本机验证。已在目标 App 时保留当前业务页，先消费 `arrival` 和实际页面。缺结构时用 `get_page_state`；等待开屏可传 `observation_timeout_ms`，检查 `arrival.observation_wait`。
- 首页右侧“搜索”可能直接提交推荐词。编辑关键词应点击搜索输入区域或结果页当前关键词，进入 `search_input`；“搜商品”是页签，输入框在其下方。输入后核对当前值，再用 `search_input.submit_search` 点页面顶部“搜索”。存在键盘同文按钮时，结合当前位置消歧；原布局顶部按钮为视觉顺序 `index=0`。
- 输入用 `type_text`，按残留文字决定 `clear_first`。前一步已确认聚焦且来源有效时传 `focus_first=false`，保留 `text_equals` 核验；焦点未知时使用默认聚焦。剪贴板内容受干扰时先核对实际输入值。
- 原设备 `search_input` 页面采用 `[T0,T1,T4]`，页面核验为 `page_policy`；元素自身策略独立。原生 `input_bar_edittext`、`input_bar_search_btn`、`tab_search_goods` 是定位器线索，工具目标仍用 UI 中的 `search_field` 等 `element_id`。整图漏读时可按策略用 `continue_observation(observation_id, app_id, region)` 补局部识别，并使用返回的新 `origin`。
- 按名称、规格、价格选择 SKU。`product_options` 可依据原生组件、购买数量和加入购物车特征识别；“产品名称”文字在部分面板缺失。`add_to_cart` 和加工选项按当前面板处理，原生 `checked` 可读时核对选中状态。
- 加购后可能进入 `search_results` 并带推荐内容，或出现 `cart_recommendations`。根据实际落点配置核验；`any_of` 仅保留需要的分支，并将现场更可能的页面放前。推荐商品仍须核对名称、规格和价格。

## 数量、购物车与勾选

加购前关联同一商品的名称、规格、`cart_num` 与目标件数。达到目标即停止，超量留待购物车调回；已有一盒、需要一盒时跳过加购。数量不足时每次加购一次，读取 `after` 的同商品数量后再决定下一步。卡片重排后重新关联商品与控件。字段缺失保持未知，只有已验证页面规则才可将特定缺失解释为零。

已观察到 `cart_num.content_desc=×N` 表示该 SKU 件数，顶部“购物车，N”可体现 SKU 行数，同 SKU 加量时可能不变。数量判断使用同商品字段或结算行。`changed` 与 `verification_scope=observed_change` 仅确认画面变化；角标不变或字段缺失均不足以决定再次点击。

搜索结果可用 `search_results.cart_entry` 进入购物车；推荐弹层也可能提供“去购物车结算”。保留已有商品，按任务调整件数和勾选。按名称、规格和当前 bounds 确定商品行，已符合目标选中状态则跳过点击。

原布局用完整 `content-desc`“商品选中按钮,已选中”或“商品选中按钮,未选中”表达业务状态，原生 `checked` 曾不可用。改变状态时用 `element_present`，`target.text` 精确匹配目标描述、`text_match=exact`，`region` 限定当前商品行；从 `after` 同时核对商品身份与按钮状态。原生 `checkable=true` 且状态可读时使用 `element_state`，字段为 `state=checked` 与字符串 `value="true"|"false"`。重排或多匹配时重新定位。

`cart_list` 有不同导航布局：底部显示“首页”时可用 `home_tab`；从结算返回的独立购物车可能仅有顶部返回和底部结算栏。此时使用现场返回控件，从 `after` 确定落点。曾观察到 `checkout → cart_list → search_results → search_input`，返回路线应结合进入方式判断。

## 结算明细与配送

展开明细优先用 `checkout.items_entry`。“商品,共N件”大容器中心可能为空白；`contains` 后取首项可能误选该容器。可用入口是商品汇总行右侧独立“共N件”文字，动态文本支持 `text_match=regex`、`^共[0-9]+件\s*[〉>›]?$`，并按现场汇总行 `region` 排除底部合计。

若 T0 仅提供大容器，按其实际 bounds 限定汇总行，再用 `continue_observation` 沿页面 `order` 补 T1。保留尾部导航箭头匹配；裁剪漏读时的整图回退仅有离线重放覆盖，应由 Runtime 按策略复用原图处理。进入 `checkout_items` 后核对商品、规格、单价与数量；`checkout_items.close` 已观察到返回 `checkout`。

结算逐项核对选中商品、包装件数、小计、运费、包装费、优惠、应付额、收货地址、配送时段和支付方式。费用门槛与库存以当前页面为准。重连或长时间停留后重新读取配送信息；曾出现过期时段，返回购物车重新结算后刷新为尽快送达。返回次数及落点以实际页面为准。

## 提交、中断与收尾

按任务终点推进；指定结算预览时停在预览页。提交前完成上述核对，经 Runtime 单次提交并保留投递回执，使用订单详情的状态、商品和应付额判断结果。付款由用户按任务安排完成；当前购买验证保持实际支付页并结束控制，免密能力留待另行验证，当轮明确终点优先。

支付密码页曾出现镜像黑屏而 T0 仍可读“关闭”；在需要退出付款时，已观察到“关闭”→“是否放弃本次付款？”→“放弃”返回待支付订单详情。支付密码交用户处理；此路线按当前任务需要使用。

`needs_agent_action` 时读取 `reason`、实际 `after` 和中断信息，在同一 session 核对或续采后决定下一动作。已投递动作禁止自动重放；用户停止、控制失效或传输结果未定时停止会话，恢复后新建会话观察。通知横幅可能遮住顶部搜索按钮；先确认遮挡和投递状态，再决定后续操作。`needs_agent_vision` 时先读返回图片与合法 `origin`；`needs_takeover` 时停止并恢复控制后重新建会话。`home_activity_popup` 候选的未覆盖分支保留待验证。

广告、到账窗、滑块和跨 App 支付按[中断处理](../../../../skills/computer-phone-agent/references/interruption-handling.md)执行。结束按入口要求 `stop()`、`stop_mirror()`，报告实际终点和未完成事项；需要统计时读取 `get_session_metrics()`。

## 学习与迁移

按[知识更新](../../../../skills/computer-phone-agent/references/knowledge-updates.md)准备 UI 候选，经真实 trial、具体结果复核、必要的独立见证和 CAS 保存。页面/元素 `order` 用设备策略字段显式保存，新 session 加载；固定按钮坐标由 Runtime 在条件匹配的真实动作后学习，动态商品行保持现场定位。

按[使用中学习](../../../../skills/computer-phone-agent/references/learning-during-use.md)更新 App 经验或 `phone_ui_learning`。文字经验用 `query_knowledge`/`write_knowledge` 按 hash 更新；任务实例用 `record_task_progress` 保存真实动作/观测引用。公开样例仅保留可复用规则，收货人、地址、电话及任务原始证据留在本机。
