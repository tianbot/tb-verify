# T110 RDK X5 插件试点

MyGo 从 `product-plugins/t110-rdk` 安装 `org.tianbot.t110-rdk`。插件定义产品表单、20 项检测、步骤顺序、阈值和判据。工作站适配器固定 SSH 命令和被动采集路径，只向插件开放 `ssh.read` 和 `serial.read`。SSH 账号与密钥留在工作站配置中。宿主先用 `known_hosts` 校验 SSH 主机，再用 device-tree 型号与主控序列号核对车辆身份。

## 安装和合成回放

在仓库根目录构建 `tb-verify`。以下示例以 `./pilot-workstation` 为独立工作站目录。

```sh
./tb-verify check product-plugins/t110-rdk
./tb-verify plugin -root ./pilot-workstation/plugins install product-plugins/t110-rdk
./tb-verify ui -root ./pilot-workstation -t110-replay
```

ZIP 的根目录包含 `plugin.json`。用 `tb-verify integrity product-plugins/t110-rdk` 在包外生成清单，生成成功后替换 `integrity.json`。以下命令生成 ZIP，安装时可直接传入 ZIP 路径。

```sh
(cd product-plugins/t110-rdk && zip -q ../../t110-rdk.zip \
  plugin.json input.schema.json main.js integrity.json products/t110-rdk.json baselines/pilot.json)
./tb-verify check t110-rdk.zip
./tb-verify runtime-smoke t110-rdk.zip
```

在 MyGo 选择 T110、填写工位备注、勾选「评估合成运动记录」，然后开始检测。走到运动项时确认回放，也可点击「立即请求停止」。在「历史与报告」打开归档并导出。合成会话的设备 ID 是 `t110-fixture`，运动结果使用 `SYNTHETIC_MOTION_REPLAY`，整机结论为 `NOT_ELIGIBLE`。`-t110-fixture` 可替换合成 JSON，`SerialDelayMS` 可用于测试串口读取中的取消。

## 现场只读配置

获现场授权后，可使用 `-t110-config /path/to/workstation.json`。该配置与回放模式互斥。配置字段为 `Address`（含端口）、`User`、`IdentityFile`、`KnownHosts`、`Serial`（RDK X5 的 device-tree 序列号）、`PluginDigest`（经工作站管理员批准的插件 `contentDigest`）和可选的 `Capture`（本机被动采集目录）。请仅启用可信的插件包和采集目录，并为 SSH 账号配置车端最小权限。`Capture` 只读取已经由工位采集的 `to_mcu.raw` 和 `from_mcu.raw`。每个方向归档前 12 KiB 的原始字节（hex 编码）及截断标记。现场需确认采集文件属于本轮、双向窗口对应并已交接给工作站。

适配器在远端的 `timeout` 内采集已有 ROS 1 话题。本地取消会关闭 SSH 连接和工作站读操作，远端探针受独立截止时间约束。探针订阅会在 ROS master 注册临时节点，车端运行环境可能留有普通日志。当前运行时只允许只读操作和观察确认，因此现场运动发布、停机确认和受管 ROS 进程所有权仍需能力适配与实机验收。

## 20 项对照

| 项 | 插件实现 | 待补或实机复验 |
| --- | --- | --- |
| 1 网络 | SSH 主机密钥认证及诊断响应 | SSH 延时和真实链路 |
| 2 系统身份 | 主机名、OS、内核、Noetic 路径 | 现场镜像与活动 ROS 版本 |
| 3 RustDesk | 服务状态 | 图形会话及屏幕，现场修复另行授权 |
| 4 环境变量 | `PENDING` | 登录 shell、工作区及会话覆盖 |
| 5 设备节点 | 节点证据 | 映射、打开状态及权限 |
| 6 硬件 | RDK X5 型号与主控序列号核对 | 真实设备树及 CP2102 拓扑 |
| 7 源码 | 只读 `ls-remote`，保留未推送、等价分叉和已知可接受项 | 真实远端配置和本地对象可用性 |
| 8 雷达局域网 | 地址及 ICMP 丢包、延时 | 真实接口、路由与链路 |
| 9 TEB | `PENDING` | 导航插件、注册和地图文件 |
| 10 系统健康 | 磁盘、温度、可用内存和负载 | 真实设备的传感器与资源读数 |
| 11 使用记录 | 日志体积和命令历史行数 | 现场目录权限，清理另行授权 |
| 12 底盘协议 | 被动采集，双向帧、长度与 BCC | 真实串口采集、同步及链路时序 |
| 13 雷达 | 频率、扫描角、点数、有效占比 | 真实 `/scan` |
| 14 相机 | 频率、分辨率、编码 | 真实图像及稳定性 |
| 15 TF | TF 边证据 | 完整树和查询连通性 |
| 16 电压 | 新鲜 ROS 电压，11.0 V 独立判定 | 8 秒观测窗未取到样本记 `PENDING`，需验证原流程 90 秒窗口 |
| 17 建图 | 已运行地图的分辨率和尺寸 | 现场启动、停止、掉帧与恢复 |
| 18 IMU | 静态采样与双向航向回放门槛 | 现场静态采样与落地互校 |
| 19 里程计 | 静态采样、漂移和双向航向回放门槛 | 现场位移与落地互校 |
| 20 运动 | 合成微脉冲、架空响应、地面直行/转向和双向航向判据 | 现场运动能力、授权门槛、零速确认和独立急停 |

源码查询使用 `git ls-remote`，关闭可选锁并保持设备上的 Git 引用不变。符合已确认分叉时要求两侧提交集合精确匹配。电压结果参与交付判断，运动记录评估独立执行。双向航向以 IMU 累积姿态误差主判，里程计方向用于合理性检查。打滑率独立告警，闭合误差保留在报告中。

合成回放覆盖 MyGo 插件加载、运行、确认、停止和证据归档。实机复验需要核对车端 ROS 消息和采集路径，在架空、空旷地面及急停保护下逐级确认运动与中断清理。以上缺项在试点报告中保留原有状态。
