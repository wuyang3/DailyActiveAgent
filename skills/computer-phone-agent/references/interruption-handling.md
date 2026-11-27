# 阻挡与支付交接

优先读当前动作的observation_view。已识别中断模板时，`interruptions`列出page_id和kind；`needs_agent_action`结束当前批量，会话仍为agent_active。`interruption.phase/delivered`说明原动作是否已投递。先处理中断，再核对原动作业务结果、决定下一步。

## 关闭或操作当前中断

目标绑定返回的中断page_id，使用现场语义元素或合法origin坐标。原始节点不足时用continue_observation按策略补层；需要看图时先get_observation_image读取已有图，无图再screenshot。Runtime从已采资源匹配模板，正常动作没有新增固定扫描。

广告可定位关闭；验证框可由Agent尝试当前要求的操作。未知弹窗沿现场探索入口处理；驱动已确认投递后，普通核验证据不足返回 needs_agent_action，保留同一 session，以实际 after 或按 order 续采后决定下一动作。原已投递业务步骤保留回执，核对实际结果后再决策。用户停止、控制失效或投递传输未定时按 R8 停止。

## 滑块拖动

使用`act(action_type="swipe")`，同时提供手机像素`target.coordinates`、`end`、合适的显式`duration_ms`和`origin.action_type="swipe"`。Runtime映射两个端点并通过cua-driver发送一次连续按住拖动。快捷swipe只提供方向滚动参数；分开long_press再swipe会产生两次独立手势。

若T0提供滑块和轨道bounds，可从滑块中心开始，按当前任务拖向轨道终点（通常扣除滑块半宽以保持中心在轨道内）。拼图需要按实际缺口决定端点，必要时读取图片。端点、方向与时长由本次现场决定；挑战轨迹/坐标保留本任务Evidence。

拖动后使用真实目的页、验证提示消失等具体条件核验，读取after。仍在验证框且获得新的修正依据时，可再尝试一次；连续失败、出现次数限制或信息不足时向用户报告现场。软件交回Agent处理和Agent请求用户帮助分别判断。`changed`只确认画面变化，业务通过由Agent结合新现场核对。

## 中断模板沉淀

新增模板使用prepare_knowledge_update的page_add。`Page.interruption="overlay"|"verification"`；普通页面默认null。普通页面至少两个独立锚点；中断模板确有唯一识别标记时显式配置`detection.minimum_anchors=1`。锚点使用实际确认的精确文字/资源ID及必要region，避免“验证”等宽泛词。配置只描述模板，当前挑战内容/坐标放Evidence。

已有模板补中断属性时使用page_update，继续保留原page_id。多份知识实际描述同一浮窗时，用page_remove指定已验证替代页，经重叠来源、结构引用检查与实际处理动作验证后合并。T0可能包含隐藏节点：保存前用现场截图核对浮窗确实可见，保留正常背景页反例；仅凭bounds在屏幕内及几段抽屉文字时，继续按有效order/必要视觉确认。

完成实际处理动作、具体结果复核后，沿既有trial/CAS保存。保存模板的试运行使用实际可定位的语义元素，例如slider_handle配合同源end；纯coordinates探索结果保留Evidence，结构动作覆盖后再提交。新模板可先把已确认背景目的页作为关闭/拖动后置条件；模板本身的page_policy配置另做验证。观察不足或任务当前无该中断时保留候选，后续自然出现再试运行。

## 跨App与支付

确定会跳转到某个支付App时，使用`expected_change={"type":"app_package","value":"<已确认的目标包>","timeout_ms":<本次预算>}`。此核验直接读App状态。page_policy用于目的页/字段，changed用于同App变化。App切换成功后根据真实支付内容/订单状态或用户反馈判断任务终点。

支付页可能晚于App首页出现；沿明确预算只读观察，保持单次提交。当前真实购买验证终点为订单已生成、实际支付页已出现。保持支付页，stop结束Runtime、stop_mirror结束镜像，由用户支付；免密支付按后续设置另验。当轮用户指定的终点优先。
