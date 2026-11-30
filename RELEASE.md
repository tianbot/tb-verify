# tb-verify 发布流程

`tb-verify-<版本>-<目标>` 发布归档包含 `tb-verify`（Windows 下为 `tb-verify.exe`）和 `product-plugins/`。Linux 和 macOS 使用 `.tar.gz`，Windows 使用 `.zip`。每个归档配套一个 `.sha256` 文件。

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
- **手动构建**。在 **Actions → Cross-platform Release → Run workflow** 选择源码 ref，或填写已有 `tag`，保留 `publish` 关闭。产物可在运行页面的 **Artifacts** 下载。未填写 `tag` 时归档版本为 `sha-<完整提交 SHA>`。
- **手动发布**。填写已有的 `tag` 并启用 `publish`，可为该 tag 创建 Release。已发布的同名 Release 保留原有资产。完成后核对 tag、提交、资产和校验和。

GitHub Release 的 tag 标识 tb-verify 版本，MyGo 库版本由根目录 `go.mod` 决定。当前发行资产未配置发布者签名或 macOS 公证。自动验证使用模拟插件和数据。在 Linux arm64 和 Intel macOS runner 上，工作流以 `linux/amd64` 为目标验证两个模拟插件的包结构。

## 本地构建与校验

以下命令以 Linux amd64 为例，从仓库根目录执行。构建其他目标时，同步替换 `GOOS`、`GOARCH` 和 `target`。Windows amd64 使用 `windows`、`amd64`、`windows-amd64`，输出文件名为 `tb-verify.exe`。

```bash
target=linux-amd64
version="sha-$(git rev-parse HEAD)"
mkdir -p "dist/release-bin/$target"
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -trimpath -o "dist/release-bin/$target/tb-verify" ./cmd/tb-verify
python -m tools.package_release "$target" "$version"
(cd dist/release && sha256sum --check "tb-verify-$version-$target.tar.gz.sha256")
```

验证已下载资产时，把归档与 `.sha256` 保存在同一目录。Linux 用 `sha256sum --check <校验文件>`，macOS 用 `shasum -a 256 -c <校验文件>`。Windows 可用 PowerShell 的 `Get-FileHash <归档> -Algorithm SHA256` 并与 `.sha256` 内容比对。
