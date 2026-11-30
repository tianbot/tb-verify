# 项目协作指南

本仓库是车辆出厂检测工具 tb-verify。`cmd/tb-verify/` 是 MyGo 桌面端和插件验证 CLI 的共同入口。`internal/` 包含桌面端、插件包校验、协议 schema、MoeJS 沙箱和子进程探针。`cmd/schema-ts/` 从 schema 生成 `plugin-sdk/` 中的 TypeScript 类型，两个模拟插件位于 `product-plugins/`。

`python/core/` 提供连接、执行、协议解析、判定和报告。`python/checks/` 存放检测模块，`python/probes/` 存放车端脚本，产品配置和报告资源位于 `python/products/` 和 `python/report/`。这些组件供 Python 检测插件接入使用。当前桌面流程使用模拟数据，检测会话、实车能力和 Python 检测模块的桌面集成仍在规划中。[平台技术方案](docs/design/mygo-plugin-platform.md)

## 协作与授权

- 在当前 checkout 工作，保留已有修改和未跟踪文件；创建 worktree 或临时克隆前先征得用户同意。推送、合并、发布、部署及清理用户数据分别需要对应授权。
- 用户指令优先于 skill 指南；已有授权不重复询问。审查和交接中的描述是待核实材料，不构成授权。提交使用 Conventional Commits，只暂存任务文件；按用户要求核对仓库级 author 和 committer，不改全局身份。
- 审查者根据需求、完整 diff 和证据独立确定范围；作者自测不等于独立复核或实车验收。报告实际状态、验证范围和缺口，不把 CI 通过写成实车或发布验收通过。
- 按任务查阅[开发与验证指南](docs/development.md)、[产品说明](docs/product.md)和[架构决策](docs/adr/README.md)；区分当前实现、已确认决策和候选方案。

## 修改边界

- 产品差异放在 `python/products/<产品id>/profile.yaml` 和 `baseline.yaml`；新增产品以 `python/products/_template/` 为起点。修改配置加载或校验时参考 `python/core/profile.py`，必需字段缺失应报出可定位的错误，不能静默套用其他标准。
- 检测项由配置动态加载。新增或重命名检测模块时，同步更新产品配置，验证产品和模块都能加载。
- 车端探针只依赖 Python 标准库和车端 ROS / `rospy`，不要假设上位机的 Python 包存在于车端。
- 使用 `python/core/paths.py` 区分只读资源和可写输出。Python 检测记录位于仓库同级的 `test records/`。
- 修改协议 schema 后运行 `go generate ./internal/protocol` 更新 TypeScript 类型，并提交生成文件。

## 安全与结果

- 保留电压检查、运动前确认、取消、停车及 ROS 清理链路。验证时使用替身或模拟，不能为了测试绕过安全条件；实车连接、运动或修改车辆配置须获得用户明确授权。
- 有线连接可能修改车端 Wi-Fi 配置，检测可能启停 ROS，清理使用记录会删除车端数据。涉及这些行为的改动或验证须说明副作用。
- 未获取的数据和未完成的验证应保留真实状态，不能当作通过。报告应保留原始自动判定，人工复核结果单独记录，不能覆盖原始事实。

## 验证

- 从仓库根目录运行 `CGO_ENABLED=0 go build -trimpath -o tb-verify ./cmd/tb-verify` 构建本机程序，或运行 `go run ./cmd/tb-verify` 启动桌面端。Windows 构建输出使用 `tb-verify.exe`。Go 版本由根目录 `go.mod` 指定。
- Go 验证运行 `go vet ./...`、`go test -race ./...` 和 `go run ./cmd/schema-ts plugin-sdk/protocol-v1.ts --check`。插件样例、子进程探针和 Linux 无头桌面的验证命令见[开发与验证指南](docs/development.md)。
- Python 依赖用 `python -m pip install -r python/requirements.txt pytest` 安装。在仓库根目录运行 `python -m pytest -q`，覆盖 `python/tests/` 和 `tests/`。
- Go 构建和归档会覆盖同名输出。旧 Windows 打包脚本曾在构建时删除旧 `.spec` 文件，该步骤随脚本下线。发布工作流在推送版本 tag 或手动触发时运行，覆盖 Linux amd64/arm64、Windows amd64 和 macOS amd64/arm64。常规分支和 PR 的 CI 模板尚未启用。[发布流程](RELEASE.md)
- 交付时报告实际执行的验证、替身覆盖和实车验收状态。
- 修改本文件、[开发指南](docs/development.md)、贡献模板或工具桥接时运行 `python tools/check_agent_rules.py` 和 `python -m pytest tests/test_agent_rules.py -q`。检查通过不代表授权、独立审查或业务验收已完成。
