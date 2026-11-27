# 本地Agent安装与检查

先按 [Quickstart](../../../README.md#quickstart) 准备项目，在仓库根目录运行。Agent 接入本身无需连接手机。

支持本地 MCP stdio 的宿主可生成 `computer_phone_agent` 配置，按宿主的格式合并输出中的 `command`、`args` 和 `cwd`。然后让 Agent 读取仓库的 `skills/computer-phone-agent/SKILL.md` 并调用 `get_task_state()`。使用 DeepSeek 的 harness 由其 MCP 客户端或适配器加载同一个服务。

```bash
.venv/bin/phone-agent --config config.yaml mcp-config --format json
```

Codex 提供一键注册和检查：

```bash
.venv/bin/phone-agent --config config.yaml agent-setup --agent codex
.venv/bin/phone-agent --config config.yaml agent-check --agent codex --connect
```

Hermes可显式使用已存在的`general` profile：

```bash
.venv/bin/phone-agent --config config.yaml agent-setup --agent hermes --profile general
.venv/bin/phone-agent --config config.yaml agent-check --agent hermes --profile general --connect
hermes --profile general
```

Codex默认写项目`.agents/skills/computer-phone-agent/`和`.codex/config.toml`；Hermes省略--profile时跟随其当前active_profile或HERMES_HOME，默认profile写`~/.hermes/`，命名profile写其`profiles/<name>/`下的配置和skills目录。--profile也可指定其他已有profile或default。安装到指定profile后，启动Hermes时使用同一profile。

安装器写入带本机仓库/config绝对路径的短Skill入口，正文指向仓库权威Skill。仓库正文更新后，Agent按原路径读取最新版本；移动仓库或切换配置后重新运行安装命令。可用`--project-root`指定仓库、`--client-config`指定宿主配置、`--skills-dir`指定技能父目录。

native-prepare负责源码安装的宿主组件准备，agent-setup负责Agent入口与MCP注册。组件使用持久缓存，运行时与未来包内预编译资源共用解析。缺件可按doctor的repair_command处理；doctor分别报告installation_ready/device_ready/mirror_ready，检查本身不编译。需要固定缓存目录时准备和实际MCP进程使用相同PHONE_AGENT_NATIVE_CACHE；默认目录按当前用户解析。

安装会保留其他服务和用户设置；修改文件先备份。同名非管理Skill、人工编辑的入口或不同启动方式的同名MCP服务会报告冲突。确认要替换该项目入口时，使用`--replace`保留备份并重绑。正常重复运行返回unchanged。

`agent-check`的结果分别报告：

- configuration_ready：实际配置、Skill入口和客户端声明一致。
- mcp_connectivity：加--connect后启动实际注册stdio服务，发现核心工具并读取空闲get_task_state；结果connected时仍未创建Runtime。
- host_tools_loaded：此检查保持unverified，目标Agent中的实际工具调用用于确认该项。

完成安装后让目标Agent重新载入技能和MCP配置。本机可进一步执行`codex mcp get computer_phone_agent --json`、`hermes skills list --source local`及`hermes mcp test computer_phone_agent`。

独立CLI检查使用新进程。长期运行的Hermes gateway需重新载入general配置：在用户允许重启该gateway后执行`hermes gateway restart --profile general`，再从实际对话调用get_task_state确认原生工具可用。项目工具数量以实际list_tools为准，宿主资源/提示辅助工具另计；本轮应能发现get_session_metrics。任务会话工具未出现时先处理目标宿主加载，保留诊断供检查。

建议先向目标Agent发一个只读任务：使用computer-phone-agent技能，调用项目get_task_state，再通过query_knowledge读取hema_grocery_agent，报告当前会话状态与业务Skill名称。此任务无需手机操作。确认工具能直接调用后，再执行普通购物任务。

computer-phone-agent是通用工具入口。hema_grocery_agent是可选的盒马采购文字经验，通过query_knowledge读取，script=null。任务Skill可跨App复用；App页面和元素知识分别保存在其ui.yaml，App经验保存在knowledge.md。当前跨App采购Skill尚待提取。

手机首次使用仍需doctor、init-device及真实桌面入口/核验参照准备；按诊断与项目知识更新流程处理。首次安装与完整发版的范围见实施计划§5.4。
