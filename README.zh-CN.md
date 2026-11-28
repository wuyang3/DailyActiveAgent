# Daily Active Agent

More Daily Active Users(DAU)? Only Daily Active Agent!

[English](README.md) · **[简体中文](README.zh-CN.md)**

面向本地 Agent 的手机自动化操作框架，通过 MCP 提供界面感知、镜像操作与结果核验。

<table>
  <tr>
    <td width="50%" align="center">
      <figure>
        <video src="https://github.com/user-attachments/assets/33abc60a-381a-40b7-960d-d1272a00a995" controls width="100%"></video>
        <figcaption><em>某马日常买菜; 4min</em></figcaption>
      </figure>
    </td>
    <td width="50%" align="center">
      <figure>
        <video src="https://github.com/user-attachments/assets/1c6040c8-0827-4456-8529-d1f6d6b66e46" controls width="100%"></video>
        <figcaption><em>某团点咖啡; 4.5min</em></figcaption>
      </figure>
    </td>
  </tr>
</table>

## 整体架构

![整体架构](assets/architecture.zh-CN.svg)

### 核心设计

- **统一操作路径**。所有点击、滑动、按键和输入仅通过 cua-driver 操作 scrcpy 屏幕镜像，不调用 App 接口执行操作；ADB 仅用于只读观测。scrcpy 镜像与 cua-driver 支持后台运行，不抢占桌面焦点。
- **层级感知**。按配置级联使用 T0 控件树、T1 OCR 和 T4 坐标缓存，按需采集。
- **知识分层**。UI 规则以 YAML 保存，App 业务知识和 Skill 文档保存。
- **验证后沉淀**。UI 候选经真实动作与结果核验后写回，供后续任务复用。
- **点击随机化**。对适用点击在目标点附近采样，再映射到镜像窗口。
- **结果核验与观测复用**。依据后置条件确认动作结果，后续动作可复用有效观测。

[模块职责与设计细节](docs/architecture.md) · [知识更新与试运行](skills/computer-phone-agent/references/knowledge-updates.md)

## Quickstart

### 1. 前置依赖

| 场景 | 需预先安装 |
| --- | --- |
| macOS 真机操作 | `uv`、Apple Command Line Tools、`adb`、scrcpy 5.0.1、cua-driver 0.6.8 |
| Ubuntu 24.04 核心安装 | `uv`。读取 USB 设备另需 `adb` 和 udev 规则。 |

真机使用需启用 Android USB 调试并确认连接授权。macOS 需为 CuaDriver 授予辅助功能权限以投递输入，以及屏幕录制权限以截取 scrcpy 窗口、校准坐标映射。[主机依赖安装与设备授权](docs/install.md)

在仓库根目录运行对应命令。脚本按 `uv.lock` 安装 Python 3.11 项目依赖，首次生成本机配置，并验证 OCR 与 MCP 连通性。macOS 命令同时准备原生组件。

```bash
# macOS
bash scripts/install.sh --smoke

# Ubuntu 24.04
bash scripts/install.sh --python-only --smoke
```

### 2. 接入本地 Agent

在项目根目录生成 MCP stdio 配置：

```bash
.venv/bin/phone-agent --config config.yaml mcp-config --format json
```

将 `computer_phone_agent` 条目合并到宿主的本机 MCP 配置并重新加载。让 Agent 读取项目入口 Skill，调用 `get_task_state()` 检查连通性。[项目入口 Skill](skills/computer-phone-agent/SKILL.md) · [接入参考](docs/install.md#agent-mcp-注册)

### 3. 首次任务：只读 Android 设置

连接并解锁已授权的 Android 设备，打开「设置」首页。调用 `doctor()` 确认 `device_ready`。在 macOS 上执行后续点击示例时，先调用 `start_mirror()` 并通过 `doctor()` 确认 `mirror_ready`，再开始会话。

在同一 MCP 连接中执行以下工具，检查应用包名、页面和可见文字。

```text
start_session()
get_page_state()
read_screen_text()
```

**可选点击（macOS）**。镜像就绪且识别到 `settings_home` 的搜索入口时，调用 `act` 并核验搜索框获得焦点。[动作接口](skills/computer-phone-agent/references/direct-orchestration.md)

```json
{
  "request": {
    "action_type": "tap",
    "target": {"app_id": "com.android.settings", "page_id": "settings_home", "element_id": "search_entry"},
    "expected_change": {
      "type": "element_focused",
      "target": {"app_id": "com.android.settings", "page_id": "settings_search", "element_id": "query"}
    }
  }
}
```

任务结束时调用 `stop()`。如已启动镜像，再调用 `stop_mirror()`。

## 应用与使用边界

- 通过 `query_knowledge` 读取盒马采购 Skill（`hema_grocery_agent`）或美团外卖 Skill（`buy_meituan_takeout`）。采购任务默认可提交订单。指定结算预览时停在预览页。
- 探索由 Agent 根据现场观测推进。当前支持手工录制和离线轨迹导入。自动遍历、自动演示归纳、通用跨会话学习和原会话接管恢复仍待开发。

随仓库提供盒马、美团的UI模板、业务经验和文字Skill作为样例。使用者按实际App版本与布局调整页面和元素规则；感知顺序、桌面路线、学习坐标和核验参照在本机设备知识中建立，通过知识工具验证和保存。可复用坐标由Runtime根据成功动作记录。[适配App样例](docs/install.md#适配盒马与美团知识样例) · [设备知识更新](skills/computer-phone-agent/references/knowledge-updates.md)

业务知识只保存可复用规则。姓名、电话、具体地址和账号标识留在当次任务现场，原始观测归档保存在本机。

## 平台与开发

| 平台 | 已验证范围 |
| --- | --- |
| macOS | Intel macOS 上已通过干净源码安装、离线 OCR、MCP 连接，以及单台竖屏 Android 的真机点击、滑动与文字输入。盒马与美团已有直接编排真机记录。 |
| Ubuntu | 首轮范围为核心安装和已授权设备的只读路径。Ubuntu 24.04 核心安装 CI 已配置，尚未远端运行。Ubuntu 实机只读尚待验证，完整桌面动作链目前不支持。 |

平台证据和实现边界见[源码安装](docs/install.md#离线检查与验收范围)和[项目状态](docs/project_status.md)。

公开源码包含安装冒烟和离线测试。

```bash
uv sync --locked --group dev --python 3.11
.venv/bin/python scripts/check_architecture.py
.venv/bin/python -m pytest -q
```

## License

项目代码采用 MIT 许可证。随包 OCR 模型采用 Apache-2.0。[MIT LICENSE](LICENSE) · [模型 NOTICE](src/phone_agent/perception/models/NOTICE.md) · [第三方声明](THIRD_PARTY_NOTICES.md)
