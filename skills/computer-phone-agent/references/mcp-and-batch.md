# 工具接入与批量动作

## 本地MCP配置

通用宿主按[Agent 安装与检查](agent-setup.md)注册 MCP 并加载 Skill。Codex 和 Hermes 可用 `agent-setup`，或从仓库根目录生成条目：

```bash
.venv/bin/phone-agent --config config.yaml mcp-config --format codex
.venv/bin/phone-agent --config config.yaml mcp-config --format hermes
```

将输出中的本项目条目合并到客户端配置。Codex使用受信任项目的`.codex/config.toml`；Hermes使用`~/.hermes/config.yaml`中的`mcp_servers`。配置含当前虚拟环境解释器、绝对config路径及cwd，换电脑后重新生成。通用JSON格式使用`--format json`。配置生成只输出文本。

Codex按宿主要求重新载入MCP配置；Hermes可使用其MCP重新载入功能。工具列表应包含`start_session/act/act_batch/get_page_state/get_observation_image/stop/new_session/start_mirror/stop_mirror`。MCP超时设为300秒；每步Runtime预算仍由expected_change约束。模型等待新信息的判断点应拆分工具调用。

MCP会话内直接调用工具名和参数。本文及其他参考的CLI JSON外层`tool/arguments`仅用于CLI；MCP调用参数取其中arguments对象。

## 连续动作

Agent确认下一段动作及其参数后，调用`act_batch(actions=[...])`。每步使用原ActionRequest结构；每步必须有expected_change，中间步骤必须能明确核验。Runtime逐步采集/复用观测，执行同一随机化、坐标映射、投递和后置核验。

下面是基于已有盒马UI知识的请求示例。使用前先确认手机实际在home；关键词由Agent按任务决定。

```json
{
  "actions": [
    {
      "action_type": "tap",
      "target": {"app_id": "com.wudaokou.hippo", "page_id": "home", "element_id": "search_field"},
      "expected_change": {"type": "page_id", "value": "search_input", "timeout_ms": 15000}
    },
    {
      "action_type": "type_text", "text": "口蘑", "clear_first": true, "focus_first": false,
      "target": {"app_id": "com.wudaokou.hippo", "page_id": "search_input", "element_id": "search_field"},
      "expected_change": {
        "type": "text_equals", "value": "口蘑", "timeout_ms": 15000,
        "target": {"app_id": "com.wudaokou.hippo", "page_id": "search_input", "element_id": "search_field"}
      }
    },
    {
      "action_type": "tap",
      "target": {"app_id": "com.wudaokou.hippo", "page_id": "search_input", "element_id": "submit_search"},
      "expected_change": {"type": "page_id", "value": "search_results", "timeout_ms": 15000}
    }
  ]
}
```

搜索结果返回后，Agent使用observation_view选择商品。后续动作涉及新观测中的坐标、origin或index时，在该步骤前结束当前段；首步可带合法origin和坐标。逐步Runtime动作也可使用已验证T4缓存。整批请求最多10步，全部参数在首步前校验。

上例的连续输入使用focus_first=false，前提是上一动作已确认搜索框聚焦且当前来源仍有效。保持clear_first处理残留文字，并以text_equals核验；焦点未知时使用默认聚焦。工具拒绝未声明的顶层参数，按E_INVALID_PARAMS中的allowed_parameters修正，不为参数拼写错误重复探索页面。

返回counts（requested/executed/succeeded）、stopped_index（从0开始）、results、最后observations及observation_view、当前控制权和Evidence引用。成功后由Agent决定下一段；任何失败或视觉交棒立即结束此段。已完成步骤保留真实效果与回执，Agent依据当前现场决定后续动作。

MCP的`act/act_batch/run_skill`及快捷动作`tap/tap_coordinates/type_text/swipe/long_press`默认`detail=summary`，保留业务与最终观测，原始返回保存到result_ref；排查时可传`detail=full`。快捷动作只执行一次并复用act的一次归档与展示。`open_app`同样支持summary/full，导航steps和arrival保持，附带现场共用观测展示；展示沿用已有记录。摘要生成新增设备I/O为0。普通JSON回包仍为一份紧凑正文。

快捷 `swipe` 按 `direction` 走比例轨迹。按手机像素精准起滑和结束时，用 `act`，同时传 `action_type=swipe`、`target.coordinates`、`end` 和绑定同次观测的 `origin`。仅提供坐标起点时返回 `gesture_end_required`，该请求零投递。

每个精简成功动作至多增加一个`diagnostic_ref`指向原动作；按需追加`/verification_plan`、`/observation_reuse`、`/resolved`或`/resolved/matched_locator`后调用`get_tool_result(result_ref=...)`。根动作引用使用`<result_ref>#/verification_plan`，批量动作引用如`<result_ref>#/results/0`则追加`/verification_plan`。`timing_ref`继续经该工具读取，`learning_ref`保留学习Evidence文件路径；工具取学习详情时在动作引用后追加`/learning_update`。旧plan_ref/reuse_ref/payload_ref继续可读。字段缺失时按引用错误处理，获取诊断无需重跑动作。

summary中的observation_view使用`encoding=compact_v1`：bounds为`[left,top,right,bottom]`，先将view.element_defaults合并到节点，再用节点中的显式值覆盖，随后判断状态。节点顺序、全部文字/标识、来源和origin保持。checked/selected/checkable恢复为bool、null或缺失；null和缺失均表示未知，显式false表示已知false，数值0保持原类型。默认值可为null，某字段存在原始缺失时该字段不设公共默认值。下一步直接读取此view，已有数据足够时继续提交动作。detail=full和get_observation保留原始对象结构。

复选框可用具体状态作为中间步，例如`expected_change={"type":"element_state","state":"checked","value":"true","target":<实际唯一控件目标>}`。Runtime按页面策略读取T0明确状态；缺少状态时报告无法核验。`changed`只确认变化，作为批量末步或单步探索使用。

## 图片与停止

`get_observation_image(observation_id)`返回已登记原图及原来源，新增截图/dump/OCR为0。T0/T1结构数据足够时直接使用；结构信息不足或收到needs_agent_vision时，再显式读取图片。需要新帧时使用screenshot。

`stop`使当前generation失效并停止输入监听；`new_session`先停止并排空旧任务，再加载当前配置和知识。旧观测保留原session范围。`start_mirror`要求活动任务已停止，`stop_mirror`先停止任务再关闭项目持有的镜像。

## CLI调试

CLI同名工具共用Application；需要工程排查时用`.venv/bin/phone-agent --config config.yaml debug`，同一进程逐行发送JSON，等待完整响应再提交下一条。CLI串行接收，其stop会等待当前调用结束。较长请求使用PIPE；stderr为诊断。

默认使用summary，`debug --detail full`设置进程默认；单条请求可在`tool/arguments`同层传`"detail":"full"`或`"detail":"summary"`覆盖。例如`{"tool":"open_app","arguments":{"app_id":"com.wudaokou.hippo"},"detail":"full"}`。CLI的open_app与MCP使用同一公共展示；act/observe沿现有路径，JSON继续调试排版。原图、get_observation/get_tool_result、定位/文字/知识/任务状态工具保留专用格式。
