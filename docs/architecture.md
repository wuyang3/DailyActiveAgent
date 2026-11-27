# 架构

`computer_phone_agent` 将业务判断交给本地 Agent，把手机观察、输入投递、结果核验和知识写入约束放在本机 Runtime 与知识层。

## 请求如何到达手机

| 模块 | 职责 |
| --- | --- |
| Agent 与入口 | Agent 根据目标和当前观测决定下一步。MCP 和 CLI 共用 Application，业务文字 Skill 提供页面和操作经验。[MCP](../src/phone_agent/server.py) · [CLI](../src/phone_agent/cli.py) · [Application](../src/phone_agent/app.py) |
| 感知与定位 | 按策略读取 T0 原生控件树、T1 手机截图 OCR，或使用符合页面、设备等条件的 T4 坐标。默认 T1 采用 RapidOCR、ONNX Runtime CPU 和随包模型。按需采集使可用的控件树能够直接定位，T4 定位阶段无需新增 OCR。[定位链](../src/phone_agent/perception/cascade.py) · [OCR](../src/phone_agent/perception/rapid.py) |
| 动作与核验 | Runtime 检查会话、观测来源和窗口绑定，映射手机与镜像坐标，经 cua-driver 投递至 scrcpy 窗口。随后依据预期页面、控件值等具体后置条件读取手机证据。页面核验策略与动作定位顺序分别配置。批量动作逐步走同一管道。[动作管道](../src/phone_agent/runtime/pipeline.py) · [结果核验](../src/phone_agent/runtime/verification.py) |

Application 负责建立和关闭与 cua-driver 的 MCP stdio 连接。Runtime 和镜像管理共用该连接，外层 Agent 仍调用项目本身的 MCP。[驱动客户端](../src/phone_agent/device/cua_mcp.py)

输入序号等来源证明有效时，Runtime 可以复用已有观测，减少重复截图或控件树采集。显式坐标须携带同次观测的 `origin`，在投递前接受现场有效性检查。画面变化可以作为探索回执，语义成功需要相应的后置条件。已识别中断，以及驱动确认投递后核验不符或证据不足的情况，交回 Agent 同会话处理并停止自动重放。驱动传输结果未定或控制失效时停止会话，恢复控制后新建会话并重新观察。[动作与观测](../skills/computer-phone-agent/references/direct-orchestration.md)

## Runtime 内部分工

| 组件 | 职责 |
| --- | --- |
| [Runtime](../src/phone_agent/runtime/pipeline.py) | 会话、动作顺序、来源检查、投递锁、单次投递、失败处理与结果归档。 |
| [Scene](../src/phone_agent/runtime/observation.py) | 按需取得控件树、截图和 OCR，复用同轮已采资源。 |
| [核验计划](../src/phone_agent/runtime/verification.py) | 解析知识中的核验配置，生成具体方法、目标和来源绑定。 |
| [VerificationExecutor](../src/phone_agent/runtime/verification_execution.py) | 准备同源基线、按计划采集与核验结果，逐次返回观测；Runtime 及时保留证据并决定下一步。 |
| [CoordinateLearner](../src/phone_agent/runtime/coordinate_learning.py) | 按普通动作的定位与核验结果更新命中记录和设备坐标，应用会话覆盖并持久化。 |
| [候选复核](../src/phone_agent/runtime/verification_learning.py) | 核对 trial 的实际规则使用、动作结果与归档证据，为候选提交提供依据。 |

核验与坐标学习组件接收各自所需的资源和读取函数，动作投递与会话控制统一由 Runtime 执行。计划投影、定位结果复核和 OCR 提示词提取使用共享函数；调用内复用已准备的数据，后续调用仍检查当前配置与候选版本。

## 知识、探索与 trial

- **Memory** 保存会话加载的 App／设备 YAML、App 经验和文字 Skill。**Evidence** 保存观测、动作回执及待验证候选。文字经验可以显式更新并用内容哈希处理冲突。设备坐标由 Runtime 在显式启用学习且满足定位与核验条件时写入。[知识存储](../src/phone_agent/knowledge/store.py) · [使用中学习](../skills/computer-phone-agent/references/learning-during-use.md)
- **探索** 从当前控件、可见文字或截图出发。Agent 可以续采观测、指定 OCR 区域，或用绑定现场的目标探索未知页。发现的页面、定位和核验规则可以据此准备候选。手工录制和轨迹导入也可以提供证据。[直接编排](../skills/computer-phone-agent/references/direct-orchestration.md) · [手工录制](../src/phone_agent/recording/recorder.py)
- **候选 trial** 显式加载临时覆盖。用绑定试运行和步骤的真实动作确认实际采用的候选规则及具体后置条件，按要求补独立见证。提交时按内容哈希核对文件版本，只保存覆盖通过且依赖满足的目标。普通任务和旧归档可以提供候选来源，保存仍需本次 trial 的执行证据。[试运行实现](../src/phone_agent/runtime/trials.py) · [知识更新与 trial](../skills/computer-phone-agent/references/knowledge-updates.md)

当前动作范围为单设备、单会话、竖屏。新设备的可复用桌面路线须取自实际桌面。自动探索、自动演示归纳、通用跨会话学习与原会话接管恢复仍待开发。Ubuntu 当前交付范围和两平台验收状态见安装指南。[源码安装](install.md) · [项目状态](project_status.md)
