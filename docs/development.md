# 开发与验证指南

## 协作与交付

先确认当前分支、工作区状态、任务范围和已有授权。保留无关改动；本地修改、提交、推送、合并、发布、实车操作和清理是不同动作。发生外部写入后回读目标、状态和相关 SHA。具体仓库边界见 [Agent 规则](../AGENTS.md)。

开始实现前明确问题、预期行为和可观察的完成条件；Issue 和 PR 模板可用于记录，不因模板内容自动获得操作授权。审查者从实际需求和完整差异确定范围，独立报告发现、证据缺口和实际看过的内容；作者的自测不冒充独立审查。结论随被审查 SHA 变化而失效。

## tb-verify 实现

Go 入口位于 `cmd/tb-verify/`，内部实现位于 `internal/`，包含 MyGo 模拟桌面流程、插件包校验、协议 schema、JS/TS 沙箱和子进程探针。`python/` 保留检测模块、执行核心、报告和车端探针。检测运行时会话、设备能力、Python 检测插件接入与证据归档仍在规划中。[技术方案](design/mygo-plugin-platform.md) · [接口契约](design/plugin-api-v1.md) · [UI/UX 方案](design/mygo-ui-ux.md)

每阶段保留源码 SHA、插件与基线摘要、替身/实车区别、平台和失败路径证据。插件加载或无头测试通过不等于目标系统、设备安全或产品验收完成。新增必需能力会影响协议、适配器、结果完整性和界面，需要共同验证。当前 Python 代码仍按下表验证，新平台文档不改变现有运行行为。

## 按改动选择验证

安装运行及测试依赖 `python -m pip install -r python/requirements.txt pytest`。以下命令从仓库根目录运行。

| 改动 | 最小验证 |
| --- | --- |
| Agent 规则、桥接、贡献模板或本指南 | `python tools/check_agent_rules.py`；`python -m pytest tests/test_agent_rules.py -q`；`git diff --check` |
| 产品配置、检测项、共享核心或报告 | 对应测试和 `python -m pytest python/tests/test_checks_smoke.py python/tests/test_harness_contract.py -q` |
| MyGo 界面或 Python 连接流程 | 在桌面会话操作模拟流程。无显示环境的 Linux 可用 `xvfb-run -a go run ./cmd/tb-verify ui -auto-close 2s` 验证启动。Python 连接变更运行 `python -m pytest python/tests/test_connect.py -q` |
| Go 平台 | `go vet ./...`、`go test -race ./...`；插件包结构改动另跑 `go run ./cmd/tb-verify check <插件目录> <os/arch>`；沙箱或协议改动另跑 `go run ./cmd/tb-verify smoke <entry>` |
| Go 发布归档 | 按 [Go 发布流程](../RELEASE.md) 构建、打包并验证 SHA-256；使用 `actionlint` 校验工作流 |

Go 工具链版本以根目录 `go.mod` 的 `go` 指令为准。运行 `go generate ./internal/protocol` 更新 TypeScript SDK。
MyGo [发布工作流](../.github/workflows/release.yml)会在推送版本 tag 或手动触发时运行 Go 验证。Python 回归可独立运行。

完整 Python 回归使用 `python -m pytest -q`，包含 `python/tests/` 和仓库级 `tests/`。产品清单测试加载已配置的产品并导入其检测模块。规则检查器校验仓库内文档链接、标题和工具桥接。

## 车辆与证据

自动测试使用替身，不连接车辆。实车连接、运动及修改车端配置需要用户明确授权；运动前验证电压、人员与场地，并保留停止和清理路径。**第 16 项电压独立判定**（ADR-0014），运动前由操作员确认电量符合要求。采集窗口里没有数据只说明该窗口未观察到，不能推断固件或硬件根因。测试记录和报告中的凭据、车辆信息及现场数据按授权处理，不随意提交。

仓库提供未启用的 [CI 工作流模板](../.github/ci.yml.example)，包含规则检查、Python 回归和 Go 验证。版本构建及发行包验证由独立工作流执行。[发布流程](../RELEASE.md)
