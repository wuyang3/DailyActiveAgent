# AGENTS.md

computer_phone_agent 为本地 Agent 提供 Android 界面感知、scrcpy 镜像操作和结果核验。Agent 编排 App 业务，系统提供可复用的通用工具和知识存储。

和用户沟通时先给结论和必要依据。直接说明实际限制和未完成事项，避免否定假想问题、无关对照和预防性辩解。

## 1. 开发入口与验证

| 工作范围 | 入口 |
| --- | --- |
| 工具协议与应用生命周期 | [`server.py`](src/phone_agent/server.py)、[`app.py`](src/phone_agent/app.py) |
| Runtime 动作与观测管道 | [`runtime/`](src/phone_agent/runtime/) |
| 级联感知 | [`perception/`](src/phone_agent/perception/) |
| ADB 只读采集、镜像动作与驱动 | [`device/`](src/phone_agent/device/) |
| 知识层与业务经验 | [`knowledge/`](src/phone_agent/knowledge/)、[`knowledge/Memory/`](knowledge/Memory/) |

从仓库根目录运行。按改动范围执行相关检查，局部回归可直接把测试文件或用例传给 pytest。

Python 代码遵循 [PEP 8](https://peps.python.org/pep-0008/)，项目已有的具体风格配置以 [Ruff 配置](pyproject.toml)为准。

```bash
uv sync --locked --group dev --python 3.11
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python scripts/check_architecture.py
.venv/bin/python -m pytest -q
```

修改实际设备输入、窗口映射或手机侧感知和核验时，补做受影响路径的真机验证。首次真机调试逐步核对目标和结果，按 R6、R11 的生效策略和顺序取证。归档实际验证范围与结果。设备配置见[安装指引](docs/install.md)，自动检查见 [CI](.github/workflows/ci.yml)。

## 2. 硬规则

### R1 交互只能走 cua-driver，SDK 只读

- 点击、长按、滑动、按键和输入统一走 `Runtime → cua-driver → scrcpy → Android`。Agent 通过项目入口发出请求和读取诊断，窗口、鼠标与前台应用检查也走项目入口。禁止用 ADB 或 Android SDK 发送设备动作、启动 App、安装组件或修改系统状态。
- 按具体需求克制使用 ADB 辅助读取，按有效感知顺序执行 T0。实际出现 App 风控信号时记录读取接口、页面、现象与时序，再依据证据调整 App 或页面策略。策略禁用 T0 时，采集入口须跳过控件树。录制、探索和学习的辅助观测放在本地 Evidence 或作业归档，经真实动作验证后才可沉淀为权威规则。只读采集由[设备观察器](src/phone_agent/device/observer.py)和[T0适配器](src/phone_agent/device/uiautomator.py)统一封装。

### R2 UIAutomator只读适配与SDK导入边界

- T0 使用 Android 内置 `uiautomator dump` 或已有只读 HTTP RPC。若引入 `uiautomator2`，仅允许由 `device/uiautomator.py` 导入和封装，返回冻结数据，禁止构造器隐式向设备推送或安装组件。
- T0 dump 模式由页面显式配置或 App 默认配置决定，禁止运行时自动交替 `normal` 与 `compressed`。

### R3 知识分层、坐标与首版边界

- `knowledge/Memory/` 保存权威 UI／设备 YAML 与业务文字知识。`knowledge/Evidence/` 保存现场观测、动作归档和候选引用。`page_id` 在 App 内唯一，独立日志和证据引用带上 `app_id`。
- `ui.yaml` 放可移植定位器。点击坐标只放在设备文件的 `coordinate_overrides`，须满足 `LocatorConditions`。图像核验区域和参照使用独立的设备核验数据。T4 仅使用已验证、条件匹配且未标记 stale 的缓存。
- Agent 根据现场判断是否启用元素坐标学习，通过 UI 知识候选保存学习策略。仅 Runtime 可根据普通动作的实际定位和具体投后证据写入缓存坐标及有效条件。策略选择与操作步骤见[坐标学习指引](skills/computer-phone-agent/references/knowledge-updates.md#坐标学习)。
- 候选须经显式 trial，按目标绑定候选版本、真实执行和具体后置条件，复核后按文件哈希提交。依赖失败或未覆盖项保留 pending，单纯画面变化不构成提交证据。

### R4 知识快照与现场观测

- 现场观测与会话知识快照分开。定位复用会话知识和有效覆盖。Runtime 学习和已提交的 trial 更新应在当前会话立即生效，并在持久化后供新会话加载。
- `knowledge/` 与 `perception/` 互不依赖，`common/` 禁止依赖上层。

### R5 页面识别

- `page_id` 命名页面模板，引用知识中的 `element_id` 时须传 `page_id`。实际页面由现场证据识别，并记录传入页与实际页的差异。未知页按 App 策略探索，保留合法 `origin`，歧义保持未知。页面锚点、中断优先级和 T4 图像守卫由[感知层](src/phone_agent/perception/)实现，工具使用见[动作与观测](skills/computer-phone-agent/references/direct-orchestration.md)。
- App 包名优先取 XML，缺失时可通过白名单内的 ADB 焦点读取补证，并归档来源。从桌面启动 App 必须经 Runtime 操作桌面或文件夹图标，验证后的路线写入设备知识。录制生成的 `ui.yaml` 须包含 `detection`。

### R6 定位、观测有效性与失败判定

- 定位顺序为元素策略、页面策略、App 默认策略、系统默认 `T0 → T1 → T4`，按优先级选取生效顺序。各层只申请当前所需资源，禁止预跑后续层。T4 定位阶段零新增 OCR，守卫所需的 T0 读取须遵守读取许可，同轮可复用结果。单次 T0 失败按有效顺序回退并留证据，禁止据此自动修改策略。
- `find_element` 的命中点、页面、截图及 `origin` 必须绑定实际完成定位的同一观测。直接坐标须绑定合法 `origin`。输入序号证明有效时复用观测，失效时按动作类型和实际来源做最少补采。缺少必要依据或现场不一致时拒绝旧坐标。窗口、任务状态及 generation 在提交投递时仍须核对。
- 核验、学习和候选证据须绑定实际投递基线。Back 专属观测只用于本次 Back。不同动作的来源检查、允许重定位的条件、感知耗尽后的视觉交棒与重试规则由[Runtime 动作管道](src/phone_agent/runtime/pipeline.py)统一执行，工具约定见[动作与观测](skills/computer-phone-agent/references/direct-orchestration.md)。
- 动作结果用手机侧证据核验。单纯画面变化只记 `observed_change`。

### R7 MCP / Runtime / 知识层分工

- Agent 决定业务步骤和现场分支，新增业务 Skill 使用文字。现有脚本走公共装载器，执行前校验参数，通过同一 Runtime 动作管道执行。
- 同一行为由职责所属模块统一实现，同一配置项有一个权威定义。优先复用现有实现和配置字段，现有字段无法表达需求时再扩展。App 特有规则放在 App 知识与 Skill。
- 开源交付使用第三方依赖的官方发行版及公开接口/配置；禁止将本项目维护的第三方驱动源码补丁或自行构建作为安装前置条件。上游问题保留复现证据，通过官方配置或已发布修复版本评估处理。
- MCP 工具名、参数、默认值、返回状态和持久化 YAML Schema 属于兼容契约。改动时验证已有调用和旧配置，确需破坏兼容时同步受影响的调用方、迁移说明和相关测试。
- `server.py` 负责工具映射。Runtime 负责会话、观测、来源检查、投递与核验。`query_knowledge` 和 `write_knowledge` 由 KnowledgeStore 处理，无需进入动作队列。`act_batch` 按顺序逐步核验，遇到失败或交回 Agent 即停止，禁止跨会话自动续投。
- 隔离子进程输入。一次性 ADB、驱动 CLI、OCR 和编译子进程使用 `stdin=DEVNULL`，驱动 MCP 和剪贴板协议使用专用管道。驱动动作请求发出后若超时或断连，按结果未知处理，禁止换路径重投。连接与配置见[驱动安装](docs/install.md#固定版本的桌面工具)及[MCP客户端](src/phone_agent/device/cua_mcp.py)。

### R8 首版范围与接管预留状态

- 采购任务和采购验收默认可按清单加购、调量、结算和提交订单。指定结算预览时停在预览页。
- 明确识别的 UI 中断或符合契约的字段不符返回 `needs_agent_action`，结束当前批量并保留会话，Agent 根据现场证据决定下一动作。通用中断识别优先复用已有资源，禁止固定增加 dump、截图或 OCR。详见[中断处理与结果核验](skills/computer-phone-agent/references/direct-orchestration.md)。
- 驱动已确认投递后，普通核验不符或证据不足返回 `needs_agent_action`，停止当前批量并保留会话、输入监听和动作历史，Agent 先核对现场再决定下一动作。禁止自动重放已投递动作，未知结果不得用于学习或候选提交。用户主动停止、取消、设备／驱动控制失效或传输结果未定时停止会话并拒绝后续投递；恢复控制后新建会话重新观察。具体状态与调用约定见[使用入口](skills/computer-phone-agent/SKILL.md)。
- 首版执行仅支持竖屏，横屏返回 `E_ORIENTATION`。完整接管未开放，T2、横屏映射和其他未交付能力见[项目状态](docs/project_status.md#待开发)。

### R9 真实可用的YAML存储

- 运行中的 UI／设备知识使用真实 YAML，字段和路径符合实际 Schema 与 loader。运行配置源于现场采集或真实验证。示例须标明示意内容，可复制配置须能加载。修改持久化能力时，验证写入、重载、往返一致及 Runtime 实际消费。
- 真实姓名、收货地址、电话、账号标识等个人信息仅用于本次授权任务的必要核对。Skill、App 经验、UI／设备规则、通用示例与公开夹具只保存可复用的语义和规则。必要现场原始证据留在本地 Evidence，分享或发布前移除个人信息。

### R10 按具体疑点参考已有仓库

- 遇到具体设计或实现疑点，先核对本仓库实现，再按具体问题查阅相关上游项目。用官方文档、源码与测试确认结论，记录来源、版本、采用方式和实际验证结果。复用继续遵守本仓库动作、只读和知识写入边界。

### R11 页面观察、元素定位与结果核验

- 页面和元素定位策略独立。页面跳转核验默认按预期目的页的策略，字段核验按字段所属页的策略；目的页未知时按有效源页或 App 策略，禁止把未知页的普通 changed 自动降为仅图像比较。实际页面由现场匹配产生。语义核验跳过 T4，T0／T1 仅在数据不足或无法判定时继续回退，可靠不符交 Agent。键盘／App 状态和显式图像核验保持独立方法。
- Runtime 统一调度定位、补采和核验，复用已采资源。业务脚本禁止直接调用 OCR。缺适用核验条件时投前提示准备需要，禁止据此新增独立的语义核验顺序或隐式切换 dump 模式。需与 before 比较时使用同来源基线。候选更新沿 R3 的实际取证和保存流程，要求复核的核验规则须完成独立见证。详见[结果核验实现](src/phone_agent/runtime/verification.py)与[候选验证流程](skills/computer-phone-agent/references/knowledge-updates.md)。

### R12 独立改动完成后提交

- 每完成一项相对独立的改动并通过相应验证，立即在当前分支创建本地 Git 提交，无需另行征求用户确认。
- 每个提交只包含本项改动及直接相关的测试和文档。提交前检查暂存差异，保留工作区内无关改动。

## 3. 按需阅读与文档维护

| 任务 | 查阅 |
| --- | --- |
| 使用项目、接入本地 Agent | [README](README.md)、[入口 Skill](skills/computer-phone-agent/SKILL.md) |
| 架构及模块职责 | [架构说明](docs/architecture.md) |
| 感知调度、投递与核验 | [动作与观测](skills/computer-phone-agent/references/direct-orchestration.md)、[Runtime](src/phone_agent/runtime/) |
| YAML Schema、候选与知识写入 | [Schema](src/phone_agent/common/models.py)、[知识更新指引](skills/computer-phone-agent/references/knowledge-updates.md) |
| 示教与离线沉淀 | [录制实现](src/phone_agent/recording/)、[当前范围](docs/project_status.md#录制与归纳) |
| 当前范围、安装与待开发能力 | [项目状态](docs/project_status.md)、[安装指引](docs/install.md) |
| 探索与经验沉淀 | [使用中学习](skills/computer-phone-agent/references/learning-during-use.md)、[App知识样例](knowledge/Memory/apps/) |

架构和使用文档与本文件的硬规则冲突时，以硬规则为准，并同步相关正文。修改功能时同步公开的架构、工具指引和能力状态；核对 `app_id`、`device_id`、`app_package`、`coordinate_fallback` 等术语及旧接口、路径和写入模型。公开仓库保留通用测试和使用文档；内部设计、开发流水、测试报告和私人现场材料留在内部存储。
