# tb-verify

tb-verify 面向机器人出厂检测。Go 程序提供基于 **MyGo v0.10.0** 的桌面端和插件验证 CLI。桌面端使用模拟数据演示连接、检测进度和停止操作。独立检测运行时、实车接入和证据归档仍在规划中。

![MyGo 桌面端连接界面](docs/screenshots/mygo-main.png)

## 当前能力

- `tb-verify` 或 `tb-verify ui` 启动 MyGo 桌面端，包含连接表单及校验、检测列表、运行和停止状态。另见[无效地址](docs/screenshots/mygo-invalid-address.png)、[检测运行中](docs/screenshots/mygo-checks-running.png)及[检测停止](docs/screenshots/mygo-checks-stopped.png)。
- `tb-verify check` 校验目录或 ZIP 格式的插件包，检查清单、schema、目标平台和完整性文件。`tb-verify integrity` 为插件生成完整性清单。
- JSON Schema 定义平台协议，TypeScript SDK 由 schema 生成。隔离子进程使用 MoeJS 运行 JS/TS，样例探针覆盖执行、内存限制、超时、取消和父进程输入关闭。

`python/` 保留 Tianracer T110 RDK 检测模块、SSH/ROS 执行核心、底盘串口协议解析、车端探针、产品配置和报告模板，供 Python 检测插件接入使用。MyGo 桌面端尚未接入这些模块。[T110 检测范围](docs/product.md)

## 运行与验证

- 从源码构建需要根目录 `go.mod` 指定的 **Go 1.27.3**。MyGo 版本由该文件固定。
- 启动桌面预览需要图形会话。在 Ubuntu 24.04 可用 `sudo apt-get install -y libegl1 libgl1 libwebkit2gtk-4.1-0` 安装 Linux 运行库。
- 本地封装发布归档使用 Python 3.12 标准库。

从仓库根目录执行：

```bash
CGO_ENABLED=0 go build -trimpath -o tb-verify ./cmd/tb-verify
go run ./cmd/tb-verify
go run ./cmd/tb-verify ui -theme dark -page checks
go run ./cmd/tb-verify check ./product-plugins/sim-base linux/amd64
go run ./cmd/tb-verify check ./product-plugins/sim-serial linux/amd64
go run ./cmd/tb-verify smoke ./product-plugins/sim-base/main.ts
go run ./cmd/tb-verify runtime-smoke ./product-plugins/sim-base
go run ./cmd/tb-verify runtime-smoke ./product-plugins/sim-serial
go run ./cmd/schema-ts plugin-sdk/protocol-v1.ts --check
go vet ./...
go test -race ./...
```

Windows 构建输出使用 `tb-verify.exe`。`check` 的 `os/arch` 参数可省略，默认使用本机平台。`sim-base` 和 `sim-serial` 均声明 `linux/amd64`、`windows/amd64` 和 `darwin/arm64`。在 Linux arm64 或 Intel macOS 上验证这两个样例时，显式传入 `linux/amd64`，与发布工作流一致。`smoke` 用本机子进程验证 JS/TS 探针。无图形会话的 Linux 可安装 `xvfb` 与 `xauth`，然后执行 `xvfb-run -a go run ./cmd/tb-verify ui -auto-close 2s`。

`runtime-smoke` 在上述模拟插件支持的本机平台运行完整只读会话并输出有序 JSON 事件。模拟会话完成时检查结果仍为 `PENDING`。可按 Ctrl+C 取消。

使用 `plugin` 子命令在本机平台管理离线开发包。默认版本库位于系统用户配置目录下的 `tb-verify/plugins`，也可指定 `-root`。安装更新版本时保留旧版，可按版本解析或卸载。卸载保留插件数据。安装同样支持包含包根文件的 `.zip`。

```bash
go run ./cmd/tb-verify plugin install ./product-plugins/sim-base
go run ./cmd/tb-verify plugin list
go run ./cmd/tb-verify plugin resolve org.tianbot.demo-base
go run ./cmd/tb-verify plugin uninstall org.tianbot.demo-base 0.1.0
```

安装 Python 检测模块依赖并运行完整回归：

```bash
python -m pip install -r python/requirements.txt pytest
python -m pytest -q
```

## 跨平台发行

[GitHub Releases](https://github.com/tianbot/tb-verify/releases) 尚未提供 MyGo 下载，`v2.1.2` 及更早版本的资产是历史产物。可从源码构建，或从手动构建的 Actions 运行页面下载归档。

| 系统 | 架构 | 资产格式 |
| --- | --- | --- |
| Linux | amd64、arm64 | `.tar.gz` |
| Windows | amd64 | `.zip` |
| macOS | amd64、arm64 | `.tar.gz` |

归档名为 `tb-verify-<版本>-<目标>.tar.gz` 或 `tb-verify-<版本>-<目标>.zip`。版本为 tag 或 `sha-<完整提交 SHA>`，目标为 `linux-amd64`、`linux-arm64`、`windows-amd64`、`darwin-amd64` 或 `darwin-arm64`。每个归档包含 `tb-verify`（Windows 下为 `tb-verify.exe`）和 `product-plugins/`，并附有在完整归档名后加 `.sha256` 的校验文件。解压后可启动桌面端，也可用 CLI 校验模拟插件。以下为 Linux 示例。

```bash
./tb-verify
./tb-verify check ./product-plugins/sim-base linux/amd64
```

推送 `vMAJOR.MINOR.PATCH` tag 会触发发布工作流。手动触发时，留空 `tag` 会构建所选 ref。手动发布须在 `tag` 输入中填写已存在的 `vMAJOR.MINOR.PATCH` tag，并启用 `publish`。[构建、校验与发布流程](RELEASE.md)

## 目录

| 路径 | 内容 |
| --- | --- |
| `go.mod`、`cmd/tb-verify/`、`cmd/schema-ts/` | Go 模块、桌面和 CLI 入口、schema 生成器 |
| `internal/desktop/`、`internal/plugincheck/`、`internal/probe/`、`internal/protocol/`、`internal/worker/` | 桌面、插件校验、子进程、协议 schema 与 MoeJS 执行 |
| `plugin-sdk/`、`product-plugins/` | TypeScript SDK 与模拟产品插件 |
| `python/core/` | Python 检测核心、连接、协议解析和报告 |
| `python/checks/`、`python/probes/`、`python/products/`、`python/report/` | 检测模块、车端探针、产品配置与报告模板 |
| `python/tests/`、`python/tools/` | Python 回归测试、串口采集与转向标定工具 |
| `docs/`、`tests/`、`tools/`、`.github/` | 文档、仓库级测试和工具、GitHub 工作流 |

[开发与验证](docs/development.md) · [MyGo 平台设计](docs/design/mygo-plugin-platform.md) · [架构决策](docs/adr/README.md) · [GitHub Releases](https://github.com/tianbot/tb-verify/releases)
