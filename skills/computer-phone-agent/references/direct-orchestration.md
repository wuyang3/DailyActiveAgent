# Agent直接编排

Agent维护任务目标、已选商品、目标件数、最新已知实际件数及结算核对；系统提供通用工具。相同App的新任务可直接使用现有UI/device知识。以下JSON为实际CLI工具形态；ID与坐标取本次现场返回值。

## 打开与观察

```json
{"tool":"open_app","arguments":{"app_id":"com.wudaokou.hippo"}}
{"tool":"query_knowledge","arguments":{"target_type":"ui","identifier":"com.wudaokou.hippo"}}
{"tool":"get_page_state","arguments":{"app_id":"com.wudaokou.hippo"}}
```

`open_app`经已验证桌面路线和Runtime打开App；已在App时保留当前页面。先读取它返回的after，按需要再新观察。`query_knowledge`返回payload、content_hash和文件路径；只在需要查页面/元素ID或准备知识候选时调用，逐动作无需查文件。

`open_app`成功表示目标包名已确认；`arrival`列出package_confirmed、实际page_id、observation_kind、structure_available和origin_eligible。state-only结果的observation_kind为state，仅含状态证据；page_id可为null，当前页面按after中的已有结构判断。信息足够直接act，缺少结构时按需观察；origin_eligible=false时先取得有效来源再做坐标动作。

需要在同一次调用等待开屏结束，可显式传`observation_timeout_ms`（整数0–30000，默认0）。例如调用者为本次打开选择10秒观察预算：`open_app(app_id="com.wudaokou.hippo", observation_timeout_ms=10000)`。只在当前缺少已识别页面及有效结构时启动等待，沿App有效order观察新Scene。ADB读取、控件树RPC和Apple Vision使用剩余预算。读`arrival.observation_wait`的ready、reason、elapsed_ms和attempt_count。超时保留最近一次完成的观测，首轮未完成时返回打开App的原始观测，attempt_count计已完成的观测轮次。ready表示当前页面已有实际结构和识别来源，后续业务目标仍由Agent判断。

默认调用缺结构时先`get_page_state(app_id=...)`；页面未知时根据现场数据/截图探索。开屏可能在输入序号不变时自动结束，这类明确过渡用新观察确认，避免沿用广告截图上的空OCR结果。普通稳定页面继续使用原观测，观测年龄与Activity名称均不替代实际页面判断。

`open_app` 先判断实际前台。目标 App 已在前台时从当前页继续；桌面已识别时从当前桌面或文件夹继续找入口；其他 App 在前台时由 Runtime 返回桌面。`foreground.route` 记录入口分支，`arrival` 和 `observation_view` 记录最终现场。业务需要返回 App 内首页时，依据当前页另行导航。

`open_app`和五个快捷动作`tap/tap_coordinates/type_text/swipe/long_press`与act一样支持`detail=summary/full`，默认summary；快捷动作执行和归档各一次。open_app保留导航steps、arrival和现有origin，现场按公共观测规则展示。CLI的detail放在tool/arguments同层，MCP直接作为工具参数传入，见[工具接入](mcp-and-batch.md)。

观测包含`page_id`、`elements`（text/content_desc/resource_id/bounds/source）、截图引用、尺寸和device_generation。页面可未知；现场文字和视觉目标仍可按通用契约使用。T0/T1取数由Runtime按有效页面或App顺序推进；业务字段是否完整由Agent核对。

直接`act`回包的`observation_view`提供最后实际观测的原ID、origin、可读节点与bounds。优先消费此视图；完整原记录用`get_observation`读取，新增设备读取为0。失败回包也应读取实际现场与投递状态；view中的origin_eligible说明该记录是否具备通用来源资格，投递前仍由Runtime检查。

summary视图的`encoding=compact_v1`用四数组表达bounds；先合并同一view的element_defaults，再用显式节点值覆盖，随后读取状态。全部节点顺序、文字与origin保留，当前任务可直接继续。get_page_state和continue_observation同样支持紧凑summary及detail=full；诊断摘要附原观测引用，get_observation读取完整原记录，设备I/O为0。checked/selected/checkable的默认值可为bool或null；恢复后的null或缺失表示未知，显式false保持false，数值0保持原类型。某字段在原节点中存在缺失时该字段不设公共默认值。采集层失败简报与实际来源以view的感知诊断为准，T0失败后按配置回退不增加自动重试。

精简成功动作至多附一个`diagnostic_ref`指向该动作原记录。需要核验、输入复用或定位细节时，按既有JSON Pointer规则追加`/verification_plan`、`/observation_reuse`或`/resolved`，传给`get_tool_result(result_ref=...)`。根动作引用补`#/字段`，已有fragment后补`/字段`。`timing_ref`经该工具读取，`learning_ref`保留学习Evidence文件路径；工具取学习详情时在动作引用后追加`/learning_update`。旧plan_ref/reuse_ref/payload_ref仍可读；字段缺失按原引用错误处理。失败/交棒保留实际原因、控制状态和投递事实，先据此判断下一步。get_observation/get_tool_result读取原始内容，原图和其他专用工具格式保持。

结构信息不足时调用`continue_observation(observation_id, app_id, page_id?, trial_id?)`，沿有效页面/App顺序补下一可用结构层。原现场有效时复用已采资源，T4按观测用途跳过；现场变化则按order起点重新观察。读取`diagnostics.continuation`区分补层、现场重置和结构层耗尽，耗尽后根据实际缺项决定视觉判断或其他任务分支。

整图T1已尝试但漏读目标时，可先用get_observation_image查看已有图，确定局部区域，再调用`continue_observation(observation_id, app_id, region={left,top,right,bottom})`补局部OCR。region采用0到1归一化范围。该显式请求复用原图，要求T1在有效策略中允许且已尝试或轮到其执行、原图存在、输入证明有效；前置层尚未执行时先按order普通续采，来源失效先get_page_state刷新。相同区域/参数（含空结果或错误）复用已尝试结果，读取resource_reads/ocr_attempts确认实际新增，文字框返回手机全屏坐标。此入口只观察；后续动作使用返回origin。成功方法按知识更新流程保存。轮到T1且已知目标区域时也可直接指定region进行首次T1识别，避免先跑整图。

### 截图与Agent视觉输入

- T0节点或T1 OCR的文字/bounds足够时，直接据此选点，通过`coordinates + origin`操作。T1在软件内部使用截图执行OCR。
- 输入监听就绪、T0节点和当前显示/键盘元信息齐全时，Observation可仅含XML、节点及尺寸，`screenshot_ref=null`。T1、图像核验和视觉交棒按需采帧；元信息不足或监听不可用时沿原截图路径。
- 结构数据不足且确实需要看图时，已有`screenshot_ref`用`get_observation_image`；无图观测用`screenshot(app_id)`获取新图，后续点击使用该新图返回的origin。
- 定位链耗尽返回`needs_agent_vision`时，读取回包绑定的已有截图并使用其origin。业务结构数据不足且需要视觉判断时，也优先读取已有适用观测的截图。
- 显式`screenshot`采集新手机帧，MCP同时返回图片内容；原图尺寸、origin与该新帧绑定。需要新现场时再调用。

输入监听就绪且原观测epoch/seq匹配时，来源复核直接复用，专门为新鲜度新增的截图/dump/OCR为0。监听失效或发生输入后沿既有来源核验；已知同页的唯一T0语义目标可在核心特征核对后使用新树重新定位。直接坐标失配时读取当前观测重新选点，新的点绑定新的origin。

## 已知控件和输入

下例使用仓库已有盒马页面/元素ID，执行前按当前页确认适用：

```json
{"tool":"act","arguments":{"request":{"action_type":"tap","target":{"app_id":"com.wudaokou.hippo","page_id":"home","element_id":"search_field"},"expected_change":{"type":"page_id","value":"search_input","timeout_ms":10000}}}}
{"tool":"act","arguments":{"request":{"action_type":"type_text","target":{"app_id":"com.wudaokou.hippo","page_id":"search_input","element_id":"search_field"},"text":"番茄","clear_first":true,"focus_first":false,"expected_change":{"type":"text_equals","value":"番茄","target":{"app_id":"com.wudaokou.hippo","page_id":"search_input","element_id":"search_field"},"timeout_ms":10000}}}}
{"tool":"act","arguments":{"request":{"action_type":"tap","target":{"app_id":"com.wudaokou.hippo","page_id":"search_input","element_id":"submit_search"},"expected_change":{"type":"page_id","value":"search_results","timeout_ms":10000}}}}
```

直接act会定位并投递，`find_element`可留给目标消歧。输入沿Runtime剪贴板与cua-driver路径；内容可能残留时保留clear_first。结果核验默认消费目的页或字段所属页策略，与点击元素order独立。

上例用于上一动作已确认目标输入框聚焦、当前观测仍有效的连续输入，focus_first=false跳过再次点击。焦点未知时保留默认聚焦；clear_first及text_equals保持。批量示例使用同一条件和参数，见[mcp-and-batch](mcp-and-batch.md)。

聚焦确认可复用上一步已有后置条件、键盘状态和经过验证的App进入方式；无需专为这个参数再采一轮dump/OCR。

element_id使用当前有效UI/候选中的真实ID；T0 节点的 resource_id 是 Android 原生标识，知识中的 element_id 是工具目标标识，例如 search_field 的定位器可引用 input_bar_edittext。E_UNKNOWN_ELEMENT的details.available_element_ids列出可用ID。修正引用后沿同一session继续；预检拒绝时投递为0。`resolved.tiers_tried/diagnostics`保留实际定位层顺序及各层原因，整理策略时连同失败层诊断保存。

## 动态商品与视觉目标

Agent一次结合已有节点、文字和必要截图，理解商品、规格、价格并选定目标。动态商品内容保留本任务记录。现场文字可在`target`中使用`text/text_match/region`；视觉点击使用返回原图的手机像素坐标和origin。`region`为0到1归一化范围。

下面是参数模板，尖括号必须替换成当前session真实值：

```json
{"tool":"get_observation","arguments":{"observation_id":"<上一步observations.after>"}}
{"tool":"act","arguments":{"request":{"action_type":"tap","target":{"app_id":"com.wudaokou.hippo","page_id":"search_results","coordinates":[100,200]},"origin":{"observation_id":"<实际观测ID>","device_generation":1,"action_type":"tap"},"expected_change":{"type":"text_present","value":"<预期出现的真实文字>","timeout_ms":10000}}}}
```

模板中的坐标、generation、page_id和预期文字仅示意，实际全部取现场。已知页坐标动作同时传入源观测的page_id与origin，保持读取许可、页面order和dump模式一致；源观测页面未知时用null或省略page_id，走App策略。已知页省略page_id会改走App策略，原层无法复核时可能拒投。使用已知目的页时，改用`expected_change={type:page_id,value:<页面ID>}`。未知效果的探索可用`changed`，其`observed_change`回执只证明画面变化，随后由Agent看实际观测判断业务结果。

`get_observation`返回原记录，保持原时间与generation；构造origin时使用该原记录和本次动作类型。Runtime仍执行输入序号或既有严格来源检查，来源失效时按回执重新观察。

## 连续操作与结算

已识别的遮挡、滑块尝试和跨App核验使用[阻挡与支付交接](interruption-handling.md)。needs_agent_action终止当前批量并保留Agent控制；先读取reason和after，存在明确interruption时下一请求绑定中断页，普通核验未确认时依据当前现场决定后续动作。结束处理后先核对原动作的业务结果。

提交动作前，按要确认的事实选择expected_change：

- 已实际验证的页面跳转填一个准确的 `page_id`。例如从搜索结果返回搜索输入页，已确认该路线时直接指定输入页。只有当前路线确有多个合法落点时才用 `any_of`。每个候选消费自己的 order，共用已采数据和本次总预算。候选含禁读 T0 的页面时，可能先用 T1 判定现场许可。
- 首次探索、目的页分支尚未确定时使用changed，按有效源页或 App order 观察并比较真实同来源前态，随后读取实际after决定下一步。未知页保持可读的 T0/T1 节点；verification=confirmed且verification_scope=observed_change仅确认变化，正式知识提交仍要求具体结果覆盖。显式 image_change 规则仍只核验图片变化。
- 加购前关联同商品名称、规格与数量，由Agent比较最新实际件数和目标：达到目标即停止加购，超量记为待调量；不足时一次加购后读取after的同商品数量，再决定下一步。规格面板仍显示时，确认实际数量达标后关闭面板。数量缺失保持未知，仅已验证页面规则可将特定缺失状态解释为零。
- 加购、数量、勾选和输入使用可唯一绑定的实际字段或状态作为条件。number_delta当前只读取唯一匹配节点的纯ASCII整数text，text_equals也比较text；content_desc=×2这类字段可用element_present，通过target.text、text_match=exact及适用region限定同商品字段，T0匹配text/content_desc，T1匹配相应OCR文字。单次+1对1→2、2→3均可通过，是否继续由Agent按目标数量决定。
- 吸顶标题、汇总容器与实际可操作控件按当前bounds区分。优先唯一语义控件或已确认可响应的子控件；点击后回顶/展开应按实际after接续。
- 同一页面 ID 可能对应带底部导航和带顶部返回的两种布局。先从已有观测确认可见的导航控件，再决定点击目标和预期落点。
- 一次动作结果明确不符时，保留其回执并按R8处理。已经投递的加购/提交需先核对实际业务结果，后续动作由Agent重新决定。

- 每个动作后的after优先供下一步理解使用，所需节点已足够时直接使用；完整原记录按引用回取，缺项才按有效order续采，已有图足够时复用。
- 加购可能插入推荐内容并重排卡片，Agent须从after重新关联同一商品的名称、规格和数量，重新确定字段范围；字段无法唯一绑定时可保留observed_change范围，再按实际数量决定下一步。一次加购已投递但效果未知时，先读取已有归档或现场核对数量，保留已投递事实并按控制状态处理。角标语义按App现场判断；角标不变、字段缺失或observed_change均不足以决定再次点击。
- text_present的target只含App/页面时核验对应范围文字；含text或element_id时按唯一字段核验。明确page_id需与现场识别一致，字段region用于约束字段范围。输入值使用text_equals及实际输入框目标。
- 在未知页面核对唯一可见文本字段时，给 `expected_change.target` 同时填现场文字定位和归一化 `region`，覆盖整个字段值，避开相邻图标。页面策略执行到 T1 时优先读取该区域。局部证据不足且还有预算时，Runtime 可在同一张图上补读整图，仍按字段范围筛选。
- 按“直接搜索、必要时加购、统一进购物车核对”推进；仅为置顶的额外加购须由Agent事先明确计划一次并记录待调回数量，任务要求跳过已有商品时按该要求执行。购物车按真实字段核对同一商品并统一调量，动态行坐标绑定当前观测。
- 结算前核对本任务选中商品、包装件数、商品小计、包装/运费、实付总额、地址和时间。符合要求后按项目 R8 推进到任务终点，提交只投递一次。报告已确认事实及仍缺证据的字段。
- 当前any_of支持已实现的同类条件组合；页面到达与文字条件的混合组合会返回incompatible_any_of。未知分支可先用changed观察实际结果，再由Agent读取after判断。
- T0容器标注clickable时，整块空白区域仍可能不响应；按真实文字/箭头定位。结算商品明细按现场识别的page_id处理；页面未知时也可读取节点并用合法origin操作。
- 控件已有明确的选中/未选中文字时，可使用限定该控件或该行的element_present/text_present核验，作为批量具体中间条件；原生checkable/checked/selected可读时再使用element_state。
- 当前公共工具没有自动签发通用采购账本；Agent的业务判断和Runtime的后置条件结果分别记录到任务归档。

## 勾选的具体后置条件

先结合实际商品名、规格和位置确定当前行，再读取其控件状态；已满足目标状态时跳过点击。T0真实提供`checkable=true`且checked有值时，可使用以下后置条件示意（target取当前真实控件）：

```json
{"type":"element_state","state":"checked","value":"true","target":{"app_id":"<实际app_id>","page_id":"<实际页面>","text":"<唯一控件标识>"}}
```

`selected`同样通过state字段传入。控件的checkable=false时，checked=false无法表达业务是否选中；先读App实际描述/文字。若描述随状态改变，使用`element_present`及**完整精确描述**，target.region取当前商品行归一化范围。如下为条件字段示意，region和target值由现场构造：

```json
{"type":"element_present","target":{"app_id":"<实际app_id>","page_id":"<实际页面>","text":"<目标状态的完整描述>","text_match":"exact","region":{"left":0.0,"top":0.5,"right":1.0,"bottom":0.7}}}
```

示例区域仅演示字段格式。Runtime核验该范围的目标控件；Agent还须从after确认商品名/规格与该控件仍属同一行。发生重排或出现多个匹配时重新读取实际行，避免以其他商品的已选中状态作为回执。动态点击坐标使用当前origin；勾选类动作按上述具体后置条件核验，可省去changed所需的前态对比准备。T0仍读取窗口树后本地匹配，实际采集次数从原始计时/诊断读取。

T1交棒的`prepared_elements_unavailable`附有实际识别诊断时，先看region、raw_count/retained_count、error和截图引用。空结果可在同一原图上显式尝试另一合理区域；同区域重发仍会复用原结果。明确开屏过渡需要新现场时调用get_page_state；按有效order继续，普通T4定位保持零新增OCR。

## 任务进度与知识更新

在选品、完成加购、结算核对或停止时，可用`record_task_progress`保存商品身份、目标件数、最新已知实际件数（缺失保持未知）、待调量等Agent状态及真实Runtime引用：

```json
{"tool":"record_task_progress","arguments":{"task_id":"dinner_purchase","state":{"goal":"按用户菜式采购","next_step":"核对购物车","selected_items":[]},"observation_ids":["<本session实际观测ID>"],"action_ids":["<本session实际动作ID>"]}}
```

后续记录可传返回的`evidence_ref`作为`previous_ref`，继续同一任务链。`read_task_progress(evidence_ref)`可在新session读取历史进度，读取本身不启动设备；Agent状态与软件确认结果分列。旧观测ID保持原session范围，新session重新取得合法动作来源。

跨session保存时，observation_ids/action_ids只填写当前session的实际ID，历史记录通过previous_ref连接。例如新session的第一条记录传`previous_ref=<旧记录evidence_ref>`，并引用新session的Observation；历史观测继续留在旧记录中。

UI知识学习使用[知识更新工具](knowledge-updates.md)：`run_skill(pending_id)`启动候选trial，之后可全程直接act，完成覆盖/核验后finalize。文字业务步骤保存为无script的Skill，App操作经验保存为knowledge.md，两者通过query_knowledge/write_knowledge读取及按hash更新；页面/元素与核验规则走候选验证链。新结构先保存，再单独验证其固定核验规则。

重复定位、策略取数低效或可复用业务分支按[使用中学习](learning-during-use.md)保存。复用范围包含页面/元素order、dump、核验、导航、输入、勾选、批量与续采；具体配置与按类经验分别记录。跨App探索经验由phone_ui_learning文字Skill积累，Agent可通过同一知识工具更新。

## 统计与报告

`get_session_metrics(session_id?)`只读已有Evidence；省略ID读取当前session，停止后可继续，显式ID可跨服务进程读取。以工具输出的runtime动作数、实际定位层、动作类型分母和各阶段计时生成报告；driver子命令与父delivery分列。实际MCP正文仅统计已保存的会话绑定响应TextContent UTF-8字节；图片/宿主包装/token另有边界，YAML归档大小独立列出。历史没有协议记录时不从YAML或重放JSON推算正文。本次查询回包在返回后记账，当前快照包含此前记录。参数错误和未绑定session的服务启动调用与Runtime动作分开解释。
