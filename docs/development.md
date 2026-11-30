# 开发与验证指南

## 协作与交付

先确认当前分支、工作区状态、任务范围和已有授权。保留无关改动；本地修改、提交、推送、合并、发布、实车操作和清理是不同动作。发生外部写入后回读目标、状态和相关 SHA。具体仓库边界见 [Agent 规则](../AGENTS.md)。

开始实现前明确问题、预期行为和可观察的完成条件；Issue 和 PR 模板可用于记录，不因模板内容自动获得操作授权。审查者从实际需求和完整差异确定范围，独立报告发现、证据缺口和实际看过的内容；作者的自测不冒充独立审查。结论随被审查 SHA 变化而失效。

## MyGo 插件平台实施

新平台按[技术方案](design/mygo-plugin-platform.md)的 P0–P5 推进，插件与运行时遵守[接口契约](design/plugin-api-v1.md)，界面参考 [UI/UX 方案](design/mygo-ui-ux.md)。

Go P0 入口位于 `cmd/tb-verify/`，内部实现位于 `internal/`，包含插件包校验、协议 schema、
JS/TS 沙箱、一次性子进程探针和原生界面预览。检测运行时会话、设备能力、证据归档
与正式 UI 仍在规划中。现行 Qt 程序位于 `python/`，独立加载 Python 检测模块和车端探针。

每阶段保留源码 SHA、插件与基线摘要、替身/实车区别、平台和失败路径证据。插件加载或无头测试通过不等于目标系统、设备安全或产品验收完成。新增必需能力会影响协议、适配器、结果完整性和界面，需要共同验证。当前 Python 代码仍按下表验证，新平台文档不改变现有运行行为。

## 按改动选择验证

安装运行及测试依赖 `python -m pip install -r python/requirements.txt pytest`。以下命令从仓库根目录运行。

| 改动 | 最小验证 |
| --- | --- |
| Agent 规则、桥接、贡献模板或本指南 | `python tools/check_agent_rules.py`；`python -m pytest tests/test_agent_rules.py -q`；`git diff --check` |
| 产品配置、检测项、共享核心或报告 | 对应测试和 `python -m pytest python/tests/test_checks_smoke.py python/tests/test_harness_contract.py -q`；确认受影响的图形界面行为 |
| UI 或连接流程 | 对应 UI／连接测试；无显示环境设 `QT_QPA_PLATFORM=offscreen` |
| 资源、动态模块、Qt 打包 | `python python/app.py --self-check` 和 `python -m pytest python/tests/test_harness_contract.py python/tests/test_build_entrypoints.py -q`；产物交付前还须在目标系统检查实际产物 |
| Qt 发布清单 | `python -m pytest python/tests/test_prepare_release.py -q`；按 [Qt 构建说明](../python/RELEASE.md) 核对版本和产物 |
| Go 平台 | `go vet ./...`、`go test -race ./...`；插件包结构改动另跑 `go run ./cmd/tb-verify check <插件目录> <os/arch>`；沙箱或协议改动另跑 `go run ./cmd/tb-verify smoke <entry>` |
| Go 发布归档 | 按 [Go 发布流程](../RELEASE.md) 构建、打包并验证 SHA-256；使用 `actionlint` 校验工作流 |

Go 工具链版本以根目录 `go.mod` 的 `go` 指令为准。运行 `go generate ./internal/protocol` 更新 TypeScript SDK。
MyGo [发布工作流](../.github/workflows/release.yml)会在推送版本 tag 或手动触发时运行 Go 验证。当前 Python 程序的验证不需要 Go。

完整回归使用 `python -m pytest -q`，包含 `python/tests/` 和仓库级 `tests/`。规则检查器只校验仓库内文档链接、标题和工具桥接；产品清单检查覆盖已发现的产品配置与入口打包清单，不能证明所有运行分支或真实产物可用。

## 车辆与证据

自动测试使用替身，不连接车辆。实车连接、运动及修改车端配置需要用户明确授权；运动前验证电压、人员与场地，并保留停止和清理路径。**注意第 16 项电压是独立检测项，程序不再因低电压自动跳过运动**（ADR-0014）——低电量判断靠人，别依赖程序兜底。采集窗口里没有数据只说明该窗口未观察到，不能推断固件或硬件根因。测试记录和报告中的凭据、车辆信息及现场数据按授权处理，不随意提交。

仓库提供未启用的 [CI 工作流模板](../.github/ci.yml.example)，包含规则检查、配置与打包清单契约、Python 回归与界面离屏测试和源码自检。模板不位于 GitHub Actions 工作流目录，不会自动运行；启用前需核对运行环境和授权。它不启用分支保护，不构建 Windows 产物、不连接实车，也不自动发布。发布和实际产物验证见[发布流程](../RELEASE.md)。
