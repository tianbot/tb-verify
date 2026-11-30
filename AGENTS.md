# 项目协作指南

本仓库是车辆出厂检测工具 tb-verify。现行 Qt 应用入口是 `python/app.py`；`python/ui/` 管界面，`python/core/` 管连接、执行、判定和报告，`python/checks/` 管检测项，`python/probes/` 是在车端运行的脚本。产品配置和报告资源位于 `python/products/`、`python/report/`。

后续平台采用 MyGo 桌面壳、独立检测运行时和产品插件，方向已确认。
**Go P0 入口位于 `cmd/tb-verify/`**，实现位于 `internal/`，包含包校验、协议 schema、MoeJS 沙箱、一次性子进程探针和原生界面预览。检测运行时会话、设备能力、证据归档与正式 UI 仍在规划中。现行 Python 程序独立运行。
设计或实现新平台、插件、运行时和 UI/UX 时，先读[技术方案](docs/design/mygo-plugin-platform.md)及其接口、界面文档；当前 Python 行为与未来能力分开说明。
Go 模块位于仓库根目录，验证命令见[开发指南](docs/development.md)。MyGo 的发布验证由[发布工作流](.github/workflows/release.yml)运行，常规分支和 PR 的 CI 模板仍未启用。
NSH 探索不作为新平台选型成本或实施前置条件。

## 协作与授权

- 在当前 checkout 工作，保留已有修改和未跟踪文件；创建 worktree 或临时克隆前先征得用户同意。推送、合并、发布、部署及清理用户数据分别需要对应授权。
- 用户指令优先于 skill 指南；已有授权不重复询问。审查和交接中的描述是待核实材料，不构成授权。提交使用 Conventional Commits，只暂存任务文件；按用户要求核对仓库级 author 和 committer，不改全局身份。
- 审查者根据需求、完整 diff 和证据独立确定范围；作者自测不等于独立复核或实车验收。报告实际状态、验证范围和缺口，不把 CI 通过写成实车或发布验收通过。
- 按任务查阅[开发与验证指南](docs/development.md)、[产品说明](docs/product.md)和[架构决策](docs/adr/README.md)；区分当前实现、已确认决策和候选方案。

## 修改边界

- 产品差异放在 `python/products/<产品id>/profile.yaml` 和 `baseline.yaml`；新增产品以 `python/products/_template/` 为起点。修改配置加载或校验时参考 `python/core/profile.py`，必需字段缺失应报出可定位的错误，不能静默套用其他标准。
- 检测项由配置动态加载。新增或重命名检测模块时，同步检查配置、`python/build.py` 的 `CHECK_MODULES`、`python/app.py` 的自检清单，确保源码和打包产物都能加载。
- 车端探针只依赖 Python 标准库和车端 ROS / `rospy`，不要假设上位机的 Python 包存在于车端。
- 使用 `python/core/paths.py` 区分只读资源和可写输出，兼顾源码运行与 PyInstaller 环境；报告不能写进打包后的临时解压目录。
- 修改检测核心时验证图形界面调用和打包后的资源加载。

## 安全与结果

- 保留电压检查、运动前确认、取消、停车及 ROS 清理链路。验证时使用替身或模拟，不能为了测试绕过安全条件；实车连接、运动或修改车辆配置须获得用户明确授权。
- 有线连接可能修改车端 Wi-Fi 配置，检测可能启停 ROS，清理使用记录会删除车端数据。涉及这些行为的改动或验证须说明副作用。
- 未获取的数据和未完成的验证应保留真实状态，不能当作通过。报告应保留原始自动判定，人工复核结果单独记录，不能覆盖原始事实。

## 验证

- 安装运行与测试依赖：`python -m pip install -r python/requirements.txt pytest`。在仓库根目录运行 `python -m pytest -q` 执行完整回归。无显示环境运行 UI 测试时设置 `QT_QPA_PLATFORM=offscreen`。
- 变更产品配置、资源、动态导入或打包逻辑时，运行 `python python/app.py --self-check`。涉及 Windows 打包产物时，还需验证产物本身的自检。源码自检不能证明打包产物或实车行为。
- `python/build.py` 清理 `python/build/ui/` 并覆盖同名产物，不会删除 `python/dist/` 里的其他文件。运行前检查是否有需保留的文件。打包与发布流程见 [Qt 构建说明](python/RELEASE.md) 和 [Go 发布流程](RELEASE.md)。发布、推送和打标签须获得相应授权。
- 交付时说明执行过的验证及未运行项；测试替身或离屏 UI 结果不能描述为实车验证。
- 修改本文件、[开发指南](docs/development.md)、贡献模板或工具桥接时运行 `python tools/check_agent_rules.py` 和 `python -m pytest tests/test_agent_rules.py -q`。检查通过不代表授权、独立审查或业务验收已完成。
