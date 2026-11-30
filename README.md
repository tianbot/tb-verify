# tb-verify

tb-verify 面向机器人出厂检测。新平台以 Go 和 **MyGo v0.10.0** 为基础，目前交付 **P0 技术预览**。桌面界面使用模拟数据演示连接和检测流程，命令行工具验证产品插件和隔离执行机制。

![MyGo P0 连接界面](docs/screenshots/mygo-main.png)

## P0 能力

- `tb-p0-ui` 提供原生桌面预览，包含连接表单及校验、检测列表、运行和停止状态。另见[无效地址](docs/screenshots/mygo-invalid-address.png)、[检测运行中](docs/screenshots/mygo-checks-running.png)及[检测停止](docs/screenshots/mygo-checks-stopped.png)。
- `tb-p0` 校验目录或 ZIP 格式的插件包，检查清单、schema、目标平台和完整性文件。它也可为插件生成完整性清单。
- JSON Schema 定义平台协议，TypeScript SDK 由 schema 生成。隔离子进程使用 MoeJS 运行 JS/TS，样例探针覆盖执行、内存限制、超时、取消和父进程输入关闭。

P0 的设备、检测与结果均为模拟数据。正式检测运行时、设备能力接入和证据归档仍在规划中。仓库保留 `app.py` 及原有 Python 实现，供现行 Tianracer T110 RDK 的 SSH/ROS 诊断、底盘串口协议采集、运动检测与报告流程使用，详见[产品说明](docs/product.md)。新平台发行包包含 Go 程序和模拟插件。

## 运行与验证

- 从源码构建需要 `platform/go.mod` 指定的 **Go 1.27.3**。MyGo 版本由该文件固定。
- 启动桌面预览需要图形会话。在 Ubuntu 24.04 可用 `sudo apt-get install -y libegl1 libgl1 libwebkit2gtk-4.1-0` 安装 Linux 运行库。
- 本地封装发布归档使用 Python 3.12 标准库。

从仓库根目录执行：

```bash
cd platform
go run ./cmd/tb-p0-ui
go run ./cmd/tb-p0-ui -theme dark -page checks
go run ./cmd/tb-p0 check ./product-plugins/sim-base linux/amd64
go run ./cmd/tb-p0 check ./product-plugins/sim-serial linux/amd64
go run ./cmd/tb-p0 smoke ./product-plugins/sim-base/main.ts
go run ./cmd/schema-ts plugin-sdk/protocol-v1.ts --check
go vet ./...
go test -race ./...
```

`check` 的最后一个参数是要校验的目标平台。当前模拟插件清单声明 `linux/amd64`、`windows/amd64` 和 `darwin/arm64`。`smoke` 可在发行矩阵的各目标上运行，用本机子进程验证 JS/TS 探针。无图形会话的 Linux 可安装 `xvfb` 与 `xauth`，然后执行 `xvfb-run -a go run ./cmd/tb-p0-ui -auto-close 2s`。

## 跨平台发行

| 系统 | 架构 | 资产格式 |
| --- | --- | --- |
| Linux | amd64、arm64 | `.tar.gz` |
| Windows | amd64 | `.zip` |
| macOS | amd64、arm64 | `.tar.gz` |

每个归档包含 `tb-p0`、`tb-p0-ui`（Windows 下带 `.exe` 后缀）及 `product-plugins/`，并附有同名 `.sha256` 校验文件。解压后，从归档内启动桌面预览，或对模拟插件执行 CLI 检查。例如 Linux 本机：

```bash
./tb-p0-ui
./tb-p0 check ./product-plugins/sim-base linux/amd64
```

推送 `vMAJOR.MINOR.PATCH` tag 会运行发布工作流。手动触发默认生成 Actions artifacts，选择已有 tag 并启用 `publish` 可创建 GitHub Release。构建、校验、手动发布及本地打包命令见[发布流程](RELEASE.md)。

## 目录

| 路径 | 内容 |
| --- | --- |
| `platform/cmd/`、`platform/desktop/` | P0 命令、schema 生成器与 MyGo 桌面预览 |
| `platform/plugincheck/`、`platform/probe/`、`platform/worker/` | 插件包校验、子进程协议和 MoeJS 执行 |
| `platform/protocol/`、`platform/plugin-sdk/`、`platform/product-plugins/` | 协议 schema、TypeScript SDK 与模拟插件 |
| `app.py`、`ui/`、`core/`、`checks/`、`probes/` | 现行 Python 检测流程及车端探针 |
| `products/`、`report/` | 现行产品配置与报告模板 |
| `.github/workflows/release.yml`、`tools/package_release.py` | MyGo 发布工作流与归档工具 |

[开发与验证](docs/development.md) · [MyGo 平台设计](docs/design/mygo-plugin-platform.md) · [架构决策](docs/adr/README.md) · [GitHub Releases](https://github.com/tianbot/tb-verify/releases)
