# 源码安装

在已检出的 `computer_phone_agent` 仓库根目录运行以下命令。源码入口为 `bash scripts/install.sh`，首次联网安装依赖，随后可以离线跑 OCR 和本地 MCP。系统包、设备授权与 Agent 注册由使用者分别执行。

## Python 和 uv

安装使用 CPython 3.11 与 `uv.lock`。uv 会使用已有的 3.11，缺少时可以下载 uv 管理的解释器。精简 Ubuntu 若缺少下载或克隆工具，先由管理员运行 `sudo apt-get update` 和 `sudo apt-get install ca-certificates curl git`。已有可用的 uv 可直接使用，需复现本轮环境时可安装已核验的 uv 0.12.3。[uv 官方安装](https://docs.astral.sh/uv/getting-started/installation/) · [0.12.3 发行版](https://github.com/astral-sh/uv/releases/tag/0.12.3)

```bash
mkdir -p .tools
curl -fL https://astral.sh/uv/0.12.3/install.sh -o .tools/install-uv.sh &&
  UV_NO_MODIFY_PATH=1 sh .tools/install-uv.sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

脚本默认同步到仓库 `.venv`，按 `uv.lock` 安装运行依赖，并首次从 [配置模板](../config.example.yaml) 创建 `config.yaml`。重复执行沿用现有配置。之后的命令使用默认 `.venv`，自定义 `UV_PROJECT_ENVIRONMENT` 时用实际环境的 `bin/phone-agent`。

## macOS

在登录的图形桌面中准备 Apple Command Line Tools 或 Xcode，以及 ADB。缺少命令行工具时执行 `xcode-select --install` 并完成系统对话框。已有可运行的 ADB 可直接使用，需安装时可用 Homebrew，或从 Android 官方下载及解压 Platform-Tools，把其中的 `platform-tools` 目录加入 `PATH`。[Apple 工具链](https://developer.apple.com/documentation/xcode/installing-the-command-line-tools) · [Homebrew ADB cask](https://formulae.brew.sh/cask/android-platform-tools) · [Android Platform-Tools](https://developer.android.com/tools/releases/platform-tools)

```bash
# 仅在未安装 ADB 且已装 Homebrew 时运行
brew install --cask android-platform-tools
xcrun --find swiftc
xcrun --find clang
adb version
bash scripts/install.sh
```

默认安装会执行 `native-prepare clipboard sdl_ingress`。剪贴板组件用于文字粘贴，SDL 组件用于项目启动的 scrcpy 窗口输入兼容。换源码或缓存后可显式补建：

```bash
.venv/bin/phone-agent native-prepare clipboard sdl_ingress
```

默认原生缓存为 `~/Library/Caches/phone-agent/native`。使用 `PHONE_AGENT_NATIVE_CACHE`（或构建时的 `--cache-dir`）指定路径时，让实际 CLI 和 MCP 服务使用同一个 `PHONE_AGENT_NATIVE_CACHE`。默认 RapidOCR 无需 Swift OCR 组件。显式选用 `perception.ocr_backend: macos_vision` 时另运行 `.venv/bin/phone-agent native-prepare vision_ocr`。

安装下文的官方 scrcpy 5.0.1 和 cua-driver 0.6.8 后，核对本机 `config.yaml` 的 `mirror` 中有 `macos_input_compat: true`、`mouse_mode: sdk` 和 `keyboard_mode: sdk`，复现已验收组合。用 `cua-driver permissions grant` 启动授权流程，在系统设置的「辅助功能」和「屏幕录制」中授权实际运行的 `CuaDriver.app`。权限更新后按系统提示重新启动该应用。Apple 芯片使用原生 arm64 终端和工具。当前上游文档的 macOS 14+ 要求适用于其现行发行版，项目在 Monterey 的记录使用以下固定版本。[上游授权流程](https://cua.ai/docs/cua-driver/quickstart) · [项目实测](project_status.md#平台证据)

辅助功能权限用于投递鼠标与键盘输入；屏幕录制权限用于截取 scrcpy 窗口。项目在镜像启动和映射条件变化时通过窗口截图测量画布尺寸；固定版本 cua-driver 0.6.8 的坐标点击路径也通过窗口截图计算 Retina 缩放比例。手机页面感知所用截图通过 ADB 获取。

## Ubuntu 24.04

先完成核心安装，运行依赖、离线 OCR 和 stdio MCP 都可以在无桌面、无手机的环境检查。

```bash
bash scripts/install.sh --python-only --smoke
```

要读取已授权的 USB 设备，请由管理员安装 ADB 与 udev 规则。相关包来自 Ubuntu 软件源，`android-sdk-platform-tools-common` 位于 `universe`。若当前账号缺少 `plugdev` 组，管理员执行下方命令后重新登录，再用 `id -nG` 确认。项目及 ADB 以普通桌面用户身份运行。[Android USB 官方步骤](https://developer.android.com/studio/run/device#setting-up) · [Ubuntu udev 规则包](https://packages.ubuntu.com/noble/android-sdk-platform-tools-common)

```bash
sudo apt-get update
sudo apt-get install adb android-sdk-platform-tools-common
# 仅当 id -nG 中没有 plugdev 时执行，再注销并登录
sudo usermod -aG plugdev "$(id -un)"
```

安装脚本在 Ubuntu 首次生成配置时设置 `mirror.macos_input_compat: false`。从 Mac 迁移配置或手工复制模板时，请在 Ubuntu 配置中核对该项。scrcpy 与 cua-driver 安装步骤可用于桌面依赖核对。若要单独检查 Linux driver，在登录的桌面会话安装 `libxi6` 与 `at-spi2-core`（精简系统可运行 `sudo apt-get install libxi6 at-spi2-core`），再从该会话运行 `cua-driver serve`。0.6.8 的 Linux x86_64 和 ARM64 构建属于预览版，X11/XWayland 和 AT-SPI 可用性取决于桌面会话。[0.6.8 官方发行版](https://github.com/trycua/cua/releases/tag/cua-driver-rs-v0.6.8) · [上游 Linux 桌面条件](https://cua.ai/docs/cua-driver/concepts/platform-support)

Linux 首发范围为核心安装和已授权设备的只读路径。桌面动作还有四项 P0 待验收：实现 Linux 文本输入以接替当前 `MacClipboardLease` 与 `Cmd+V` 路径，验证 scrcpy SDL 后台投递，升级驱动时接入共享的显式 driver session 并把窗口与图像绑定到同一会话，以及适配 Linux 的 `doctor` 权限和就绪判据。完整的点击、拖动、文字输入及投后验证需要独立的真机验收。

## 固定版本的桌面工具

从 scrcpy 5.0.1 官方发行版下载并校验。Apple 芯片、Intel Mac 和 Ubuntu x86_64 可直接用以下代码。Ubuntu ARM64 的 5.0.1 release 没有静态压缩包，桌面实验可按同标签的 [scrcpy 构建文档](https://github.com/Genymobile/scrcpy/blob/v5.0.1/doc/build.md) 准备该版本。官方指南标记 Ubuntu 和 Snap 仓库中的版本过旧。[macOS 发行包与 SHA-256](https://github.com/Genymobile/scrcpy/blob/v5.0.1/doc/macos.md) · [Linux 发行包与 SHA-256](https://github.com/Genymobile/scrcpy/blob/v5.0.1/doc/linux.md)

```bash
scrcpy_release=
case "$(uname -s):$(uname -m)" in
  Darwin:arm64)
    scrcpy_release=scrcpy-macos-aarch64-v5.0.1
    scrcpy_sha=33611e51977a8289e2e124b220f727895181ef2eb9060e0987a4dc2db9cf0d6b ;;
  Darwin:x86_64)
    scrcpy_release=scrcpy-macos-x86_64-v5.0.1
    scrcpy_sha=31a5467a9e907f162b093267cbbab1276b15c6e709c2ea8159566a8d165beb50 ;;
  Linux:x86_64)
    scrcpy_release=scrcpy-linux-x86_64-v5.0.1
    scrcpy_sha=9f969d30cc574816077edecda65719c1c70b0aee1df1ba5fa00779ac07b8fd6e ;;
esac
if [ -n "$scrcpy_release" ]; then
  mkdir -p .tools
  scrcpy_archive=".tools/$scrcpy_release.tar.gz"
  curl -fL "https://github.com/Genymobile/scrcpy/releases/download/v5.0.1/$scrcpy_release.tar.gz" \
    -o "$scrcpy_archive" &&
    printf '%s  %s\n' "$scrcpy_sha" "$scrcpy_archive" | {
      if command -v sha256sum >/dev/null; then sha256sum -c -; else shasum -a 256 -c -; fi
    } &&
    tar -xzf "$scrcpy_archive" -C .tools &&
    export PATH="$PWD/.tools/$scrcpy_release:$PATH" &&
    scrcpy --version
fi
```

驱动基线为 cua-driver **0.6.8**。官方独立安装器接受版本固定值，`--no-connect` 跳过直接给 Agent 注册驱动，`--no-test` 跳过桌面自测。已安装同版本的机器可直接用 `cua-driver --version` 检查。[0.6.8 发行包与 SHA-256](https://github.com/trycua/cua/releases/tag/cua-driver-rs-v0.6.8) · [官方安装器参数](https://github.com/trycua/cua/blob/main/libs/cua-driver/scripts/install.sh)

```bash
mkdir -p .tools
curl -fL https://cua.ai/driver/install.sh -o .tools/install-cua-driver.sh &&
  CUA_DRIVER_RS_VERSION=0.6.8 bash .tools/install-cua-driver.sh --no-connect --no-test --no-modify-path
export PATH="$HOME/.local/bin:$PATH"
cua-driver --version
```

Agent 从图形界面启动时可能继承不同的 `PATH`。可运行 `command -v adb scrcpy cua-driver` 获取当前终端路径，在本机 `config.yaml` 中将 `device.adb`、`mirror.executable`、`driver.executable` 改为各自的绝对路径。scrcpy 解压目录整体保留，以便客户端找到配套的 server 文件。

项目按需启动 `cua-driver mcp` 并复用连接。Agent 只需配置项目 MCP。需要对照旧传输时，可显式设置 `driver.transport: cli`。

## Android USB 与 doctor

在手机上打开「开发者选项 → USB 调试」，用支持数据传输的 USB 线连接，解锁手机并确认该电脑的 RSA 调试授权。`adb devices -l` 应显示目标设备状态 `device`。`unauthorized` 时检查手机上的授权弹窗，设备缺席时检查线缆、USB 端口和 Ubuntu 的组权限及 udev 规则。多台设备时，在 `config.yaml` 的 `device.serial` 填入所需设备序列号并用引号包裹，单台设备可保留 `null`。[Android ADB 授权](https://developer.android.com/tools/adb#Enabling) · [scrcpy 设备先决条件](https://github.com/Genymobile/scrcpy/blob/v5.0.1/README.md#prerequisites)

```bash
adb devices -l
.venv/bin/phone-agent --config config.yaml doctor
```

| 字段 | 判据 |
| --- | --- |
| `installation_ready` | ADB、scrcpy、cua-driver 可执行且版本命令成功，当前配置要求的原生组件可用，默认 OCR 的依赖和模型检查通过。 |
| `device_ready` | 正好一台 `device` 状态的设备匹配配置的序列号。序列号为 `null` 时要求只连接一台已授权设备。 |
| `mirror_ready` | 精确窗口绑定仍有效，有内容区映射，且 driver 报告辅助功能与屏幕录制均已授权。当前权限判据取自 macOS。 |
| `ready` | 上述三项均为 `true` 才退出 `0`。诊断成功生成但仍缺设备或镜像等条件时退出 `2`。`live_input_verified` 由 doctor 固定报告为 `false`，实际动作需使用手机侧证据核验。 |

首次授权后，macOS 通常先看到 `installation_ready` 与 `device_ready` 为 `true`。在已获准使用设备后，启动项目镜像，再检查 `mirror_ready`。`mirror` 会将实际绑定与校准写入所选配置，`init-device` 写入实际设备知识。Linux 只读检查可以在 USB 授权后直接运行 `inspect`，窗口适配和 `doctor` 总体就绪仍按上文的 Linux 范围处理。[首次设备联调](project_status.md#平台证据)

```bash
# macOS 首次建立项目镜像和真实设备知识
.venv/bin/phone-agent --config config.yaml mirror
.venv/bin/phone-agent --config config.yaml doctor
.venv/bin/phone-agent --config config.yaml init-device

# 两平台的已授权设备只读检查
.venv/bin/phone-agent --config config.yaml inspect --html artifacts/inspect.html

# macOS 结束项目镜像
.venv/bin/phone-agent --config config.yaml mirror-stop
```

## 适配盒马与美团知识样例

仓库提供盒马与美团的 `ui.yaml`、`knowledge.md` 和文字 Skill，作为可加载的 App 接入样例。页面规则取自已有设备上的实际使用，其他 App 版本、屏幕尺寸、字号或账号入口可能需要调整。原设备的坐标、桌面路线、图像参照和个人信息留在本地。

1. 通过项目入口完成新设备初始化。Agent 读取相应文字 Skill、App UI 和本机设备知识，再按当前页面观察和操作。
2. 页面及元素变化时，通过 `prepare_knowledge_update` 提议修改，实际验证候选并保存。`ui.yaml` 保存页面结构和定位器，业务经验保存在 App 的 `knowledge.md` 或文字 Skill。
3. 感知顺序保存在本机设备知识中：`default_locator_policy`、`page_locator_policy` 和 `locator_policy` 分别配置 App、页面和元素顺序。按实际识别结果调整，通过 `write_knowledge` 保留其他字段并按内容哈希保存，再用 `new_session` 装载。
4. 稳定按钮可启用 `coordinate_learning`，由 Runtime 根据实际定位和投后核验生成当前设备的 T4 坐标及适用条件。滚动商品行等动态位置保持现场定位。图像核验缺少本机参照时，先准备适用的核验规则并验证，再继续使用该绑定。

操作参数及候选保存步骤见[知识更新](../skills/computer-phone-agent/references/knowledge-updates.md)和[使用中学习](../skills/computer-phone-agent/references/learning-during-use.md)。设备 YAML、截图和 Evidence 保存在 Git 忽略的本地路径，发布经验时只保留可复用规则。

## Agent MCP 注册

在支持本地 MCP stdio 的宿主中注册该服务。先生成条目，然后把 `command`、`args` 和 `cwd` 按宿主格式合并进去。Pi 可将该条目合并到 `~/.pi/agent/mcp.json` 的 `mcpServers` 中，再运行 `pi mcp list`。如果 Pi 使用自己的 MCP 扩展，按扩展读取的配置位置填写。[Pi MCP 文档](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/mcp.md)

```bash
.venv/bin/phone-agent --config config.yaml mcp-config --format json
```

使用 DeepSeek 的 harness 也沿用同一条目，配置由 harness 的 MCP 客户端或适配器读取。接入后让 Agent 读取仓库的 `skills/computer-phone-agent/SKILL.md` 并调用 `get_task_state()`。工具连接检查无需手机，移动 checkout 或更换虚拟环境后重新生成条目。

以下辅助命令可为 Codex 或 Hermes 同时注册 MCP 和 Skill。`agent-check --connect` 会启动服务、发现工具并读取空闲状态。[自定义路径和冲突处理](../skills/computer-phone-agent/references/agent-setup.md)

```bash
# Codex，写入本项目 .codex/config.toml 与 .agents/skills/
.venv/bin/phone-agent --config config.yaml agent-setup --agent codex
.venv/bin/phone-agent --config config.yaml agent-check --agent codex --connect

# Hermes，使用已存在的 general profile
.venv/bin/phone-agent --config config.yaml agent-setup --agent hermes --profile general
.venv/bin/phone-agent --config config.yaml agent-check --agent hermes --profile general --connect
hermes --profile general
```

## 离线检查与验收范围

首次依赖安装需要访问 Python 下载源及 Python 包索引，或提前提供对应平台的解释器和完整 uv 缓存（含构建依赖）。默认 OCR 通过 RapidOCR 3.10.0、ONNX Runtime CPU 和项目内 PP-OCRv6 tiny 模型本地推理。默认安装包括 Python OpenCV headless，无需 Paddle 或独立模型下载。首次已联网安装后重复执行：

```bash
bash scripts/install.sh --python-only --offline --smoke
```

`--offline` 限制 uv 使用本地文件和缓存。`--smoke` 生成合成图片，验证 OCR 实际认出 `PHONE AGENT`，然后在临时目录注册、连接 MCP 并确认无 Runtime，完成后移除临时注册。也可用 `.venv/bin/phone-agent --config config.yaml ocr /path/to/image.png` 对现成图片直接推理。

| 环境 | 证据范围 |
| --- | --- |
| macOS 12.7.4 x86_64 | 本轮受控 smoke 使用全新 checkout 副本及虚拟环境，锁定安装 53 个包，实际编译 `clipboard` 与 `sdl_ingress`，通过合成图 OCR 和 34 个工具的空闲 MCP 检查。主机 ADB 36.0.2、scrcpy 5.0.1、cua-driver 0.6.8 版本命令通过。该组合以往的窗口、点击和文字实测见[首次设备联调](project_status.md#平台证据)。 |
| macOS arm64 | scrcpy 和 cua-driver 有上游对应发行包，本轮本地受控 smoke 使用 Intel Mac。 |
| Ubuntu 24.04 x86_64 | [CI 安装任务](../.github/workflows/ci.yml)配置为干净安装后重跑离线 OCR 和 MCP，远端运行待验。USB 授权、只读观察及桌面/真机动作均需 Ubuntu 实机核验。 |
| Ubuntu ARM64 | 现有记录核对过锁定 OCR 依赖的 wheel 匹配，实际安装与 CPU 推理待验。 |
