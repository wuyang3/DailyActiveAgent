---
name: phone_ui_learning
description: Agent通过通用手机工具探索并保存页面/元素定位、感知策略、核验和业务经验。
args: {}
references: []
script: null
---
# 手机UI探索与知识保存

在重复探索、现有规则失效或发现可复用方法时读取。[通用入口](../../../../skills/computer-phone-agent/SKILL.md)说明工具与会话用法；参数和保存流程见[知识更新](../../../../skills/computer-phone-agent/references/knowledge-updates.md)及[使用中学习](../../../../skills/computer-phone-agent/references/learning-during-use.md)。

## 探索与沉淀

1. 读取已有UI、App经验及相关业务Skill，优先使用动作after。T0/T1节点足够时直接决定下一步；缺信息沿有效order续采，需要视觉判断再读取实际图片。
2. 对新入口或定位修改提出模板级element_id及现场可验证定位器；实际商品、价格和件数放任务Evidence。UI修改经候选trial、实际使用覆盖和结果复核后保存。
3. 页面与元素order、dump模式和核验可分别配置。记录实际采用层、采集成本、适用条件与结果；通过知识工具保存本机设备策略，新session验证复用。自动跨会话统计与调序留后续。
4. 业务分支、导航、输入、勾选、批量与续采经验按适用范围写入App knowledge.md或文字Skill；引用已有元素，UI规则保持单一保存位置。
5. 任务结束整理复用、新增或更新、待验证项。真实动作和观测引用保存在本机任务归档；公开经验只保留可复用规则，个人信息和原始现场留在本地。

## 观测与定位经验

- 确认页面、定位下一元素和核对业务结果分别使用必要证据。仅有图片时可沿continue_observation补结构，已有完整观测用get_observation读取；复用仍受输入证明和资源适用条件约束。
- 选择页面特征时覆盖同页不同商品或业务变体。优先使用稳定组件、数量字段与操作入口，普通页面保持两处独立锚点及适用的标题条件。
- 大容器的clickable标记需结合实际可响应子节点判断；跨行容器中心可能为空白。动态文字入口可保存为正则定位器，再用当前行的region排除同文节点。
- 原生checkable/checked可靠时使用element_state。选中状态只出现在文字或content-desc时，用具体文字条件核验，并关联同一商品行。
- 多目的页any_of按任务实际更可能的落点排列；各分支保留自己的策略，共享已采资源。到达App、到达页面、业务结果完成分别用对应证据确认。
- 输入复用已确认的焦点，按残留文字处理clear_first；用户复制其他内容可能改变系统剪贴板，输入后核对实际文本。

## 候选验证与保存

- 同一批候选围绕当前能完成的业务段准备。先确认入口、营业状态与必选项，再合并能自然覆盖的步骤；未完成项按最新hash另行准备，保留旧批次的真实状态。
- 页面检测失效时，先验证并保存检测规则，再调整page_policy核验。页面特征、定位器和业务经验分别保存到所属知识文件。
- 归档复核按本动作verification_plan实际采用层和after资源选择方法。纯T0结果使用真实XML；T1结果使用已归档图片。来源缺失时补齐真实覆盖后再保存。
- 新trial需要与之绑定的origin。普通观测输入证明有效时，可经continue_observation(..., trial_id=...)重新识别并取得trial来源；其他情况在正确trial重新观察。保持session和trial作用域一致。
- 中断属性通过page_update局部更新；重叠页面通过page_remove及replacement_page_id验证合并。按action_plan实际使用目标或替代页，确认具体结果、归档复核和CAS后，再用普通新session复验。残留设备、资产或导航引用先显式迁移。
- 图像规则和中断检测须覆盖真实前后状态及正常页面反例。原生树可能含隐藏内容，T0文字转为T1规则前需实际OCR与动作验证。固定坐标由Runtime学习，动态商品、价格与挑战坐标留任务Evidence。

## 现场处理与收尾

预期目的页未确认时，先检查实际after是否存在遮挡或其他页面。按真实所在页和资源调整规则，避免将遮挡归为某层感知缺失。中断处理和手势契约见[中断指引](../../../../skills/computer-phone-agent/references/interruption-handling.md)。

输入、数量和勾选优先核对实际字段；加购后面板可能继续显示，先核对数量，再按需要关闭。首次未知分支可用changed探索，按页面或App策略观察实际after；observed_change只确认变化。稳定路线保存具体后置条件。

needs_agent_action结束当前批量并保留会话，读取实际结果或按order续采后再决定下一动作。用户stop、控制失效或投递传输未定时停止；恢复控制后新建会话观察。已投递动作保持原回执，禁止自动重放。Android返回键使用android_back。

跨App跳转、订单生成与付款完成分别取证。达到用户指定终点后结束手机控制，按入口Skill收尾。summary保留状态、缺项、动作要求和原始引用；需要详情时用full、get_tool_result和JSON Pointer读取归档，保持零新增设备采集。
