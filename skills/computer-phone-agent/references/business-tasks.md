# 业务请求示例与继续方式

默认通过已注册的 `computer_phone_agent` MCP工具直接编排，Hermes沿用`general` profile和现有注册，见[Agent安装与检查](agent-setup.md)。下列JSON展示CLI请求格式；调试时在项目根目录启动同一 `phone-agent --config config.yaml debug` 进程并逐行发送。预算、餐品、食材、数量和终点按用户实际任务填写。

## 美团：读取文字Skill后直接编排

美团保留 `buy_meituan_takeout` ID，[当前美团Skill](../../../knowledge/Memory/skills/buy_meituan_takeout/SKILL.md)为 `script: null` 的文字指引。先通过 `query_knowledge` 读取业务步骤和引用，再由Agent使用通用MCP推进：

```json
{"tool":"query_knowledge","arguments":{"target_type":"skill","identifier":"buy_meituan_takeout"}}
{"tool":"query_knowledge","arguments":{"target_type":"knowledge","identifier":"com.sankuai.meituan"}}
{"tool":"query_knowledge","arguments":{"target_type":"ui","identifier":"com.sankuai.meituan"}}
```

App经验与UI按任务需要读取，返回的 `payload/content_hash` 用于复用知识及后续CAS更新。会话启动与收尾沿用[入口Skill](../SKILL.md)，观察、动作及具体后置条件沿用[直接编排](direct-orchestration.md)：

1. 用 `open_app(app_id="com.sankuai.meituan")` 进入App，读取实际到达页及动作后的 `observation_view`；缺少结构时用 `get_page_state`，缺字段时按策略 `continue_observation`。
2. 按用户目标处理领券、搜索、选店、选餐、规格与份数；商家和餐品从当前观测选择。领取优惠后核对实际领取状态，再继续点餐。
3. 使用 `act` 执行当前决定；已确定且中途无需业务选择的连续动作可用 `act_batch`。已知控件用真实页面/元素ID，动态目标使用现场文字或合法 `origin`。具体核验与页面/元素order继续由Runtime处理。
4. 结算时核对餐品、规格、份数、优惠、配送费、包装费、实付、地址与配送时段。符合要求后按项目 R8 推进到任务终点，记录实际订单和支付状态。

感知续采、视觉交棒和来源复用沿用通用指引。驱动已确认投递后的普通核验未确认返回needs_agent_action，在同一session读取after或续采后决定下一动作；用户stop、控制失效或投递传输未定时按R8停止。发现可复用分支或规则改进时，按[使用中学习](learning-during-use.md)和[知识更新](knowledge-updates.md)保存文字经验、UI候选与验证证据。

## 盒马采购

读取 [盒马采购 Skill](../../../knowledge/Memory/skills/hema_grocery_agent/SKILL.md)、App 经验和 UI 知识：

```json
{"tool":"query_knowledge","arguments":{"target_type":"skill","identifier":"hema_grocery_agent"}}
{"tool":"query_knowledge","arguments":{"target_type":"knowledge","identifier":"com.wudaokou.hippo"}}
{"tool":"query_knowledge","arguments":{"target_type":"ui","identifier":"com.wudaokou.hippo"}}
```

按用户的食材清单和预算搜索。核对可见商品的名称、规格和实际价格后加购，进入购物车确认选中行、调整件数并核对合计。符合要求后按项目 R8 推进到任务终点。通用动作、页面续采、核验及任务进度见[直接编排](direct-orchestration.md)。
