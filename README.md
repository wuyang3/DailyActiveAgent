# Daily Active Agent

More Daily Active Users(DAU)? Only Daily Active Agent!

**[English](README.md)** · [简体中文](README.zh-CN.md)

A smartphone automation framework for local agents. It exposes UI perception, mirror-window control, and action verification through MCP.

<table>
  <tr>
    <td width="50%" align="center">
      <figure>
        <video src="https://github.com/user-attachments/assets/33abc60a-381a-40b7-960d-d1272a00a995" controls width="100%"></video>
        <figcaption><em>Daily grocery through hema; 4min</em></figcaption>
      </figure>
    </td>
    <td width="50%" align="center">
      <figure>
        <video src="https://github.com/user-attachments/assets/1c6040c8-0827-4456-8529-d1f6d6b66e46" controls width="100%"></video>
        <figcaption><em>Coffee ordering through meituan; 4.5min</em></figcaption>
      </figure>
    </td>
  </tr>
</table>

## Architecture

![Architecture](assets/architecture.en.svg)

### Core design

- **A single action path.** All clicks, swipes, key presses, and text input go through cua-driver to the scrcpy mirror window. No app APIs are used to perform actions; ADB is used only for read-only observations. The scrcpy mirror and cua-driver support background operation without taking desktop focus.
- **Tiered perception.** Collect data on demand and follow the configured order of T0 UI trees, T1 OCR, and T4 cached coordinates.
- **Separate stores for UI and business knowledge.** Store UI rules in YAML and keep app workflows in business knowledge and skill documents.
- **Verified knowledge reuse.** Save UI rules after a real action confirms the expected result, then reuse them in later tasks.
- **Click randomization.** Sample applicable clicks near the target before mapping the point to the mirror window.
- **Result verification and observation reuse.** Verify actions against their expected outcomes and reuse valid observations in subsequent actions.

[Module responsibilities and architecture](docs/architecture.md) · [Knowledge updates and trials](skills/computer-phone-agent/references/knowledge-updates.md)

## Quickstart

### 1. Prerequisites

| Use case | Install first |
| --- | --- |
| Physical device control on macOS | `uv`, Apple Command Line Tools, `adb`, scrcpy 5.0.1, and cua-driver 0.6.8 |
| Core installation on Ubuntu 24.04 | `uv`. USB device reads also require `adb` and udev rules. |

For a physical Android device, enable USB debugging and authorize the host. On macOS, grant CuaDriver Accessibility for input control and Screen Recording for scrcpy window screenshots used in coordinate mapping. [Host dependencies and device authorization](docs/install.md)

Run the appropriate command from the repository root. The script installs the Python 3.11 dependencies from `uv.lock`, creates the local configuration on first run, and checks OCR and MCP connectivity. The macOS command also prepares the native components.

```bash
# macOS
bash scripts/install.sh --smoke

# Ubuntu 24.04
bash scripts/install.sh --python-only --smoke
```

### 2. Connect a local agent

Generate the MCP stdio configuration from the repository root.

```bash
.venv/bin/phone-agent --config config.yaml mcp-config --format json
```

Merge the `computer_phone_agent` entry into your agent host's MCP configuration and reload it. Have the agent read the project's entry skill and call `get_task_state()` to check connectivity. [Entry skill](skills/computer-phone-agent/SKILL.md) · [MCP registration](docs/install.md#agent-mcp-注册)

### 3. First task in Android Settings

Connect and unlock an authorized Android device, then open the main Settings page. Call `doctor()` and check `device_ready`. To try the optional tap on macOS, call `start_mirror()` and check `mirror_ready` with `doctor()` before starting the session.

Call these tools over the same MCP connection to inspect the app package, page, and visible text.

```text
start_session()
get_page_state()
read_screen_text()
```

**Optional tap on macOS.** Once the mirror is ready and the search entry on `settings_home` is identified, call `act` to tap it and verify that the search field receives focus. [Action interface](skills/computer-phone-agent/references/direct-orchestration.md)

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

Call `stop()` when finished. If you started a mirror, also call `stop_mirror()`.

## Apps and current scope

- Use `query_knowledge` to load the Hema grocery skill (`hema_grocery_agent`) or the Meituan takeout skill (`buy_meituan_takeout`). Purchase tasks can submit orders. If a checkout preview is requested, stop at the preview.
- The agent explores apps using observations from the current device. Manual recording and offline trace import are available. Automated traversal, automatic extraction of rules from demonstrations, general cross-session learning, and takeover with same-session recovery are planned.

Hema and Meituan UI templates, business knowledge, and text skills are included as examples. Adapt page and element rules to the installed app version and layout. Per-device knowledge holds perception order, launcher routes, learned coordinates, and verification references; establish these on the user's device and validate changes through the knowledge tools. Runtime records reusable coordinates from verified actions. [Adapting the app examples](docs/install.md#适配盒马与美团知识样例) · [Device knowledge updates](skills/computer-phone-agent/references/knowledge-updates.md)

Save reusable rules in business knowledge. Keep names, phone numbers, exact addresses, and account identifiers within the active task. Raw observations are archived locally.

## Platforms and development

| Platform | Validation and support |
| --- | --- |
| macOS | Verified clean installation from source, offline OCR, and MCP connectivity on Intel macOS. Physical device tests cover clicks, swipes, and text input on a single Android device in portrait orientation. Hema and Meituan have also been tested with direct agent orchestration. |
| Ubuntu | The initial scope covers core installation and read-only access to authorized devices. The Ubuntu 24.04 core installation check is configured in CI and awaits its first remote run. Read-only access on an Ubuntu host with a physical device still needs verification. Full desktop control is currently unsupported. |

[Source installation and validation](docs/install.md#离线检查与验收范围) · [Project status](docs/project_status.md)

The source distribution includes installation smoke checks and offline tests.

```bash
uv sync --locked --group dev --python 3.11
.venv/bin/python scripts/check_architecture.py
.venv/bin/python -m pytest -q
```

## License

The project code is licensed under MIT. The bundled OCR models are licensed under Apache-2.0. [MIT license](LICENSE) · [Model notice](src/phone_agent/perception/models/NOTICE.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)
