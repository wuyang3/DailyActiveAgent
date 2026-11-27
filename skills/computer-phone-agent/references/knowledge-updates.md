# 页面与元素知识更新

页面检测、定位器、图像参照和示例应独立于用户姓名、电话、具体地址或账号。保存结算页等模板时，使用稳定字段标签、控件结构或经验证的非个人区域。原始观测及证据引用留在本机。

适用于新增页面/元素、页面检测规则或结果核验需要调整的现场。CLI与MCP通过同一Application提供准备、状态查询和见证工具。先用已有Observation判断缺项；完整记录用`get_observation`读取。未知页的`diagnostics.page_detection`给出各特征命中、标题条件和可见文字，直接复用已采数据。

语义核验采用`{"method":"page_policy","params":{"region_ref":null}}`：使用预期目的页或字段所属页的有效页面order，按能力跳过T4；元素点击order单独配置。可选`region_ref`只在实际采用T1时使用。键盘/App状态和显式image保留专用方法。旧活动T0/T1绑定返回准备需要时，通过本流程显式迁移。`verification_plan`记录配置链、跳过原因、实际采用层和尝试结果。

## 从零接入App

首次接入时先从现场T0/XML、当前观测的app_package或项目允许的只读安装信息确认真实包名。get_page_state可省略app_id读取当前现场；观察本身不创建权威页面模板。

1. `query_knowledge(target_type="ui", identifier=<app_id>)`读取UI及content_hash。文件缺失时返回pages=[]、app_package=null及content_hash=null。
2. 使用`write_knowledge(target_type="ui", identifier=<app_id>, payload={"app_id":<app_id>,"app_package":<现场真实包名>,"pages":[]}, expected_hash=null)`初始化App身份。此步仅创建空UI，页面和元素规则留给后续实际验证。已有UI使用当前hash并保留其页面内容。
3. 调用`new_session()`加载新知识快照，再`get_page_state(app_id=<app_id>)`取得新session现场及合法origin。未知页按App策略观察，必要时让Agent读取已有图片；通过现场文字或合法origin坐标探索。
4. 页面特征和元素明确后，用新UI hash准备page_add候选，经本页的试运行流程保存。App业务经验和文字Skill可通过知识工具单独创建。

源码保留CLI用于安装、诊断及开发；Agent日常操作直接调用已注册MCP工具。下文的参数对象直接作为MCP工具参数提交。

## 准备候选

在同一进程中用 `query_knowledge` 分别读取 `target_type=ui, identifier=<app_id>` 和 `target_type=device, identifier=<device_id>`，保留返回的文件 `content_hash`。`prepare_knowledge_update` 参数：

| 参数 | 内容 |
| --- | --- |
| `skill_id`, `app_id` | 本次候选归属的Skill标识和已有UI的App；UI trial可直接act推进 |
| `base_hashes` | `{"ui":"<文件SHA256>","device":"<文件SHA256>"}`；资产及dump模式调整必填device，其他调整可省略device |
| `source_observation_id` | 当前session已有Observation；结构候选可用经原始XML核对的无图T0，含图像/T1来源继续核对实际截图 |
| `source_refs` | 可选归档列表，每项为`{"path":"Evidence/...yaml","sha256":"<文件SHA256>"}`；归档须有可核对device_id和截图摘要 |
| `updates` | 下表的明确改动列表，合并成同文件候选 |

正常调用通过项目MCP提交参数对象。工程调试需要CLI时，长JSON使用专用stdin PIPE并保持同一调试进程，按[CLI调试说明](mcp-and-batch.md#cli调试)处理响应与收尾。

至少提供一种来源。结构候选可使用已有纯T0 Observation，软件核对原始XML、归档hash、节点及设备/App范围，准备本身新增设备I/O为0。T1/图像及其他需要像素的候选仍要求真实图片、尺寸和RGB摘要；缺图时按实际需要显式`screenshot(app_id)`。历史归档缺少设备绑定或原始资源时，在新session取得可验证Observation。调用可在停止后的旧session准备候选；实际trial使用新session。

| `kind` | 字段与范围 |
| --- | --- |
| `page_add` | 完整`page`，使用真实Page Schema；page_id在当前App中尚未存在，提供detection与元素定义；结构阶段verification保留None |
| `page_update` | 已有`page_id`及非空`patch`，只修改`interruption`；可取overlay/verification，显式null清除，未提供字段保持 |
| `page_remove` | 重叠页面的`page_id`及已有`replacement_page_id`；须当前来源同时匹配两页、设备/资产等无残留引用，并实际使用替代页验证后合并 |
| `element_add` | 已有`page_id`、完整`element`，使用真实ElementSpec Schema；element_id尚未存在；结构阶段verification保留None |
| `element_update` | 已有`page_id/element_id`与非空`patch`，允许locators/description/role/coordinate_learning；未提供字段和原verification保留，核验规则用单独verification_spec |
| `page_detection` | 已有`page_id`、完整`detection`。OCR关键字可用`text_match=contains`及归一化`region`；按minimum_anchors要求独立节点，单锚点只用于显式中断模板 |
| `verification_spec` | 已有`page_id`、可选`element_id`、完整`spec`，例如method/params |
| `default_t0_dump_mode` | App默认的`mode=normal|compressed`，必填device hash；未知页使用该值 |
| `page_t0_dump_mode` | 已有`page_id`及`mode`，覆盖App默认；必填device hash |
| `verification_asset` | 已有`asset_id`和完整`comparison`；首批只更新已有image资产的比较模式/参数，沿用其已验证参照、区域与条件 |

结构模式的参数从正反样本评估结果取得。新增页面/元素先通过结构候选实际验证并保存，再按新hash单独准备verification_spec；保持现有结构与固定核验的两阶段闸门。参照缺失或需要新图像区域时，使用既有探索准备流程补齐；坐标继续由Runtime的动作学习通路处理。

element_update针对准备时UI基线已经存在的元素。新元素的最终locators/description等字段直接放进element_add或page_add的元素定义；同批新增再element_update会在准备阶段返回具体原因，避免留下无法完成覆盖的候选。同批新页面与element_add继续支持。

动态文字可以保存为text_match=regex的text/content_desc/ocr定位器，并使用归一化region排除同文节点。resource_id保持精确；relative_offset只在OCR定位内部使用。例：`{"strategy":"text","value":"^共[0-9]+件\\s*[〉>›]?$","text_match":"regex","region":{"left":0.7,"top":0.2,"right":1,"bottom":0.5}}`仅为Schema示意，区域必须取当前页面实际汇总行并验证；商品和实际件数保持现场实例。

请求默认summary，返回`pending_id`、`pending_hash`、目标与步骤摘要、`action_plan`、`required_steps`及原始结果引用。逐项检查候选和步骤；需要完整配置时传detail=full或通过get_tool_result读取原引用及JSON Pointer。同页同时更新image方案与其实际引用的图像资产时，两项共享一个稳定step_id；其hash绑定两项配置，action_plan保留每个target，每个target的独立见证和CAS分别检查。准备过程只写Evidence。

已有页面新增中断标记使用page_update，保持原page_id与元素引用。重叠模板合并使用page_remove并明确替代页；工具报告残留引用时，先明确迁移对应规则。当前现场尚无浮窗或只有背景拒投时，保留候选，实际语义处理和具体结果复核完成后再提交。

## 试运行、查看缺项与保存

trial是候选知识的验证过程：临时加载本次候选，通过真实手机动作确认其定位/核验效果，再提交已覆盖的配置。探索由Agent使用现有工具发现页面、选区域、尝试定位并形成候选；trial负责验证和保存该候选。当前run_skill兼有启动/提交UI候选trial的接口，动作可全程由Agent调用act编排。

普通业务直接调用 `act`，使用已保存的知识。只在验证新规则时开启 trial，并给相关动作传 `trial_id` 和 `step_id`。确认覆盖后调用 `run_skill(..., trial_id=..., finalize=true)`，查看目标返回 `applied`，随后继续用普通动作。新 session 会加载更新后的 YAML。

prepare_knowledge_update、get_trial_state、record_verification_witness与run_skill支持相同detail=summary/full。summary保留状态、步骤/缺项、核验结论、提交结果及真实归档引用；完整UI、原树和重复诊断按需读取。full与get_tool_result读取原始完整值；这些读取新增设备I/O为0。

局部OCR规则保存element_add/element_update的locators.region、文字匹配及必要relative_offset；页面尚未定义时先准备真实page_add。原图显式区域续采见直接编排指引，OCR读到文字作为候选来源，实际使用候选完成动作及结果核验后再保存。页面/元素order按下节单独保存。

1. `run_skill(skill_id, pending_id)`开启trial，记下`trial_id`。覆盖仅供该trial使用。
2. 按实际现场执行`act`或业务`run_skill`；传`trial_id`。直接`act`时，按`action_plan`传对应的`step_id`、真实目标及具体`expected_change`。每个改动都需有实际使用记录。
3. 新核验方案或资产实际确认后，调用`record_verification_witness(action_id, method)`。先看原动作 after 留存了什么证据，再选能独立确认结果的方法。T0 使用可用的归档原生树，T1 需要归档截图。page_policy候选继续保存自身身份、策略hash和实际层。键盘等状态条件可用已有state见证支持。读取其`verification`和原因。
4. `get_trial_state(trial_id)`查看覆盖、缺少的步骤/见证、依赖与当前CAS。此工具只读已有记录，保持trial开放。若显示ready，执行`run_skill(skill_id, trial_id, finalize=true)`；finalize再次检查证据和文件hash。
5. 核对返回中每个target的实际提交状态。已应用配置进入当前session有效覆盖并写入真实YAML；建立新session正常运行，验证复用。

### 动作参数与trial来源

开启trial的回包包含`action_requirements`：`trial_id`、`required_fields=["trial_id","step_id"]`和`steps_by_target`。按其中实际目标/步骤选择当前要验证的`step_id`。准备、导航等辅助动作可使用独立非空step_id；候选覆盖仍按实际采用和结果确认判断。

直接`act`时，`trial_id`和`step_id`都放在`request`内，与`target`、`origin`、`expected_change`并列。`act_batch`的每项动作各自携带这两个字段。普通动作按原契约调用。下面是参数位置示意，尖括号使用本次返回的真实ID替换：

```json
{"tool":"act","arguments":{"request":{"action_type":"tap","trial_id":"<trial_id>","step_id":"<本步step_id>","target":{"app_id":"<app_id>","page_id":"<当前page_id>","element_id":"<目标element_id>"},"expected_change":{"type":"page_id","value":"<预期page_id>"}}}}
```

动作入口提前检查trial开放状态和step_id；批量先预检全段，再逐步执行和核验。缺参数时先修正请求。来自trial的origin继续用于同一trial请求；软件按登记来源核对作用域，回包给出的origin_trial_id用于修正外层请求，软件保持显式trial选择。

开启 trial 后，如果已在当前 session 取得还有效的普通观测，先调用 `continue_observation(observation_id=<普通观测ID>, app_id=<当前App>, trial_id=<新trial ID>)`。Runtime 用候选重新识别已有资源，返回新 ID 和该 trial 的 origin。用这个 origin 绑定后续真实动作。此调用只复用已采资源，拿到新 origin 后可按需在同一 trial 内继续补采；需要区域 OCR 时单独请求。输入变化或资源不兼容时先用 `get_page_state(..., trial_id=...)` 重新观察。动作后的结果继续取实际证据。

下面三个请求使用真实返回的ID替换尖括号内容：

```json
{"tool":"record_verification_witness","arguments":{"action_id":"<action_id>","method":"T1"}}
{"tool":"get_trial_state","arguments":{"trial_id":"<trial_id>"}}
{"tool":"run_skill","arguments":{"skill_id":"<skill_id>","trial_id":"<trial_id>","finalize":true}}
```

驱动已确认投递后普通核验未确认时，保留原动作回执和同一 session，先观察或续采实际结果；该步骤不构成候选通过证据。原 trial 仍开放时可按步骤要求继续实际验证，保存前重新核对覆盖；用户 stop、控制失效或传输未定导致会话结束时，新会话重新准备 trial。完成后按入口Skill收尾。

普通动作的旧成功记录可作为提出候选的来源；开启候选前的动作继续保留其原身份。将候选试运行安排在下一次任务本来需要的自然访问中，完成后保存。定位器局部更新需要实际使用修改后的规则，旧fallback命中留为未验证分支。

### 感知order和文字经验

具体App/页面/元素顺序使用device中的default_locator_policy、page_locator_policy及locator_policy；先读取payload/hash，只修改目标策略，保留坐标、资产和其他字段，经write_knowledge按hash保存。当前session基线保持，在下次任务/new_session装载；候选UI提交仍保留既有session有效覆盖。记录实际层、资源计数、耗时和适用条件，自动统计/调序留后续。

某类页面/元素的经验、稳定业务分支、导航/输入/勾选、续采和批量方法按[使用中学习](learning-during-use.md)分别保存到App经验或文字Skill。文字Skill引用已有元素ID，运行时定位规则在UI中维护。

### App与页面dump模式

`prepare_knowledge_update`的updates支持`{"kind":"default_t0_dump_mode","mode":"compressed"}`及`{"kind":"page_t0_dump_mode","page_id":"checkout","mode":"normal"}`。页面显式值覆盖App默认值；未知页面直接使用App默认。实际请求外层参数继续按本文既有示例，候选须经试运行和实际采用证据核验/CAS。被页面覆盖的动作无法证明App默认已采用；候选通过后保留当前session覆盖，新session读取真实YAML。

### 坐标学习

Agent 根据现场判断目标位置是否适合复用。对已知元素，用 `prepare_knowledge_update` 的 `element_update` 提议 `patch.coordinate_learning`，按本页的 trial 流程验证并保存 UI 规则。候选只保存学习策略，设备坐标和适用条件由 Runtime 根据已验证动作生成。

| 模式 | 何时使用 | Runtime 写入条件 |
| --- | --- | --- |
| `off` | 默认。商品行的加减号等位置会随滚动或列表重排变化的控件保持关闭 | 跳过学习 |
| `fixed` | 已知位置稳定的目标，例如固定底栏入口 | 一次满足条件的确认 |
| `repeat` | 同一个页面元素预计稳定，希望先重复确认 | 同一会话、相容布局下同一元素两次满足条件的确认 |

trial 保存启用策略后，在正常任务中用该 `page_id` 和 `element_id` 执行普通动作，并提供能确认结果的具体后置条件。当生效顺序含 T4、普通动作经 T0 或 T1 定位并核验成功，Runtime 按模式积累确认次数，依据实际定位点和设备／页面适用条件写入缓存。写入后在该会话中前置该元素的 T4，并持久化供新会话复用。
