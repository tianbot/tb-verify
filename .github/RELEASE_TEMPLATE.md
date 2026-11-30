# tb-verify vX.Y.Z

## 主要变化

- 按用户可见行为说明本版变更，包含必要的兼容性和升级影响。

## 下载

| 文件 | 平台与用途 |
| --- | --- |
| `tb-verify-vX.Y.Z-linux-{amd64,arm64}.tar.gz` | Linux 桌面端与 CLI |
| `tb-verify-vX.Y.Z-windows-amd64.zip` | Windows 桌面端与 CLI |
| `tb-verify-vX.Y.Z-darwin-{amd64,arm64}.tar.gz` | macOS 桌面端与 CLI |
| 各归档对应的 `.sha256` 文件 | 归档 SHA-256 校验值 |

## 验证与限制

- 源码提交：完整 SHA；tag 必须指向该提交。
- 构建环境与验证：列出实际执行的检查、环境及结果，区分源码、产物和实车验证。
- 限制：说明未执行的验证、签名状态和已知问题；不要把声明的源码 SHA 当作独立构建证明。

详细流程见 [RELEASE.md](../RELEASE.md)。
