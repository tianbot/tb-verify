# MyGo P0 发布流程

发布资产包含 `tb-p0`、`tb-p0-ui` 和 `product-plugins/`。Linux 和 macOS 使用 `.tar.gz`，Windows 使用 `.zip`。每个归档配套一个 `.sha256` 文件。

## GitHub Actions

| 目标 | Runner |
| --- | --- |
| `linux-amd64` | `ubuntu-24.04` |
| `linux-arm64` | `ubuntu-24.04-arm` |
| `windows-amd64` | `windows-2025` |
| `darwin-amd64` | `macos-15-intel` |
| `darwin-arm64` | `macos-15` |

[`release.yml`](.github/workflows/release.yml) 在每个原生 runner 上构建 Go 产物，运行 `go vet`、Go 单测、TypeScript schema 一致性校验、插件包校验和产物的 `smoke` 命令。Linux runner 还在 Xvfb 中启动 MyGo 窗口；Windows 和 macOS 的 GUI 需要另做桌面验收。工作流使用 Python 3.12 标准库生成归档及校验和。

- **Tag 自动发布**。确认发布授权、目标版本与源码提交后，在含有工作流的提交上创建并推送 `vMAJOR.MINOR.PATCH` 格式的 tag。工作流将构建固定在该提交，全部矩阵任务成功且校验和通过后创建 GitHub Release。
- **手动构建**。工作流进入默认分支后，在 **Actions → Cross-platform Release → Run workflow** 选择源码 ref，或填写已有 `tag`，保留 `publish` 关闭。产物可在运行页面的 **Artifacts** 下载。未填写 `tag` 时文件名包含构建提交的 SHA。
- **手动发布**。填写已有的 `tag` 并启用 `publish`，可为该 tag 创建 Release。已发布的同名 Release 保留原有资产。完成后核对 tag、提交、资产和校验和。

GitHub Release 的 tag 标识此次 P0 发布，MyGo 库版本由 `platform/go.mod` 决定。当前发行资产未配置发布者签名或 macOS 公证。自动验证使用模拟插件和数据。

## 本地构建与校验

以下命令以 Linux amd64 为例，从仓库根目录执行。构建其他目标时，同步替换 `GOOS`、`GOARCH` 和归档参数，例如 Windows amd64 对应 `windows`、`amd64` 和 `windows-amd64`。

```bash
mkdir -p dist/release-bin
(cd platform && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -trimpath -o ../dist/release-bin/ ./cmd/tb-p0 ./cmd/tb-p0-ui)
python -m tools.package_release linux-amd64 "sha-$(git rev-parse HEAD)"
(cd dist/release && sha256sum --check "tb-verify-sha-$(git rev-parse HEAD)-linux-amd64.tar.gz.sha256")
```

验证已下载资产时，把归档与 `.sha256` 保存在同一目录。Linux 用 `sha256sum --check <校验文件>`，macOS 用 `shasum -a 256 -c <校验文件>`。Windows 可用 PowerShell 的 `Get-FileHash <归档> -Algorithm SHA256` 并与 `.sha256` 内容比对。

## 历史 Windows Qt 产物

旧版 Windows Qt 产物可在历史 [GitHub Releases](https://github.com/tianbot/tb-verify/releases) 查阅。旧版 Qt 源码当前 `2.4.0` 尚未发布。`build.py`、`core/__init__.py` 中的版本及 `tools/prepare_release.py` 仍用于旧版构建与清单校验。`tools/create_release.py`、`tools/update_release.py`、`tools/publish_release.py` 是已停用的历史入口。
