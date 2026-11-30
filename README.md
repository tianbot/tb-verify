# tb-verify

tb-verify 面向机器人出厂检测。新平台以 Go 和 **MyGo v0.10.0** 为基础，目前交付 **P0 技术预览**。桌面界面使用模拟数据演示连接和检测流程，命令行工具验证产品插件和隔离执行机制。

![MyGo P0 连接界面](docs/screenshots/mygo-main.png)

## P0 能力

- `tb-verify` 或 `tb-verify ui` 启动原生桌面预览，包含连接表单及校验、检测列表、运行和停止状态。另见[无效地址](docs/screenshots/mygo-invalid-address.png)、[检测运行中](docs/screenshots/mygo-checks-running.png)及[检测停止](docs/screenshots/mygo-checks-stopped.png)。
- `tb-verify check` 校验目录或 ZIP 格式的插件包，检查清单、schema、目标平台和完整性文件。`tb-verify integrity` 为插件生成完整性清单。
- JSON Schema 定义平台协议，TypeScript SDK 由 schema 生成。隔离子进程使用 MoeJS 运行 JS/TS，样例探针覆盖执行、内存限制、超时、取消和父进程输入关闭。

P0 的设备、检测与结果均为模拟数据。正式检测运行时、设备能力接入和证据归档仍在规划中。现行 Tianracer T110 RDK 检测工具位于 `python/`，提供 SSH/ROS 诊断、底盘串口协议采集、运动检测和报告，详见[产品说明](docs/product.md)。Go 发行包包含桌面和 CLI 共用的可执行文件及模拟插件。Python 检测模块由 Qt 应用独立加载。

## 运行与验证

- 从源码构建需要根目录 `go.mod` 指定的 **Go 1.27.3**。MyGo 版本由该文件固定。
- 启动桌面预览需要图形会话。在 Ubuntu 24.04 可用 `sudo apt-get install -y libegl1 libgl1 libwebkit2gtk-4.1-0` 安装 Linux 运行库。
- 本地封装发布归档使用 Python 3.12 标准库。

从仓库根目录执行：

```bash
go run ./cmd/tb-verify
go run ./cmd/tb-verify ui -theme dark -page checks
go run ./cmd/tb-verify check ./product-plugins/sim-base linux/amd64
go run ./cmd/tb-verify check ./product-plugins/sim-serial linux/amd64
go run ./cmd/tb-verify smoke ./product-plugins/sim-base/main.ts
go run ./cmd/schema-ts plugin-sdk/protocol-v1.ts --check
go vet ./...
go test -race ./...
```

`check` 的最后一个参数是要校验的目标平台。当前模拟插件清单声明 `linux/amd64`、`windows/amd64` 和 `darwin/arm64`。`smoke` 可在发行矩阵的各目标上运行，用本机子进程验证 JS/TS 探针。无图形会话的 Linux 可安装 `xvfb` 与 `xauth`，然后执行 `xvfb-run -a go run ./cmd/tb-verify ui -auto-close 2s`。

运行现行 Qt 检测工具和测试：

```bash
python -m pip install -r python/requirements.txt pytest
python python/app.py --self-check
python python/app.py
python -m pytest -q
```

无图形会话时，运行 Qt 自检或 pytest 前设置 `QT_QPA_PLATFORM=offscreen`。

## 跨平台发行

| 系统 | 架构 | 资产格式 |
| --- | --- | --- |
| Linux | amd64、arm64 | `.tar.gz` |
| Windows | amd64 | `.zip` |
| macOS | amd64、arm64 | `.tar.gz` |

每个 `tb-verify-*` 归档包含 `tb-verify`（Windows 下为 `tb-verify.exe`）及 `product-plugins/`，并附有同名 `.sha256` 校验文件。解压后，从归档内启动桌面预览，或对模拟插件执行 CLI 检查。例如 Linux 本机：

```bash
./tb-verify
./tb-verify check ./product-plugins/sim-base linux/amd64
```

推送 `vMAJOR.MINOR.PATCH` tag 会运行发布工作流。手动触发默认生成 Actions artifacts，选择已有 tag 并启用 `publish` 可创建 GitHub Release。构建、校验、手动发布及本地打包命令见[发布流程](RELEASE.md)。

## 目录

| 路径 | 内容 |
| --- | --- |
| `go.mod`、`cmd/tb-verify/`、`cmd/schema-ts/` | Go 模块、桌面和 CLI 入口、schema 生成器 |
| `internal/desktop/`、`internal/plugincheck/`、`internal/probe/`、`internal/protocol/`、`internal/worker/` | 桌面、插件校验、子进程、协议 schema 与 MoeJS 执行 |
| `plugin-sdk/`、`product-plugins/` | TypeScript SDK 与模拟产品插件 |
| `python/app.py`、`python/ui/`、`python/core/` | 现行 Qt 应用、检测核心及车端协议解析 |
| `python/checks/`、`python/probes/`、`python/products/`、`python/report/` | 检测模块、车端探针、产品配置与报告模板 |
| `python/tests/`、`python/tools/`、`python/build.py` | Python 回归测试、维护脚本与 PyInstaller 构建入口 |
| `docs/`、`tests/`、`tools/`、`.github/` | 文档、仓库级测试和工具、GitHub 工作流 |

[开发与验证](docs/development.md) · [MyGo 平台设计](docs/design/mygo-plugin-platform.md) · [架构决策](docs/adr/README.md) · [GitHub Releases](https://github.com/tianbot/tb-verify/releases)
