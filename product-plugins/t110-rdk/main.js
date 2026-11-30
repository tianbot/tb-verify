const pluginId = "org.tianbot.t110-rdk";
const productId = "tianracer_t110_rdk";
const staticChecks = ["network", "identity", "rustdesk", "envvars", "devices", "hardware", "source", "lannet", "teb", "health", "traces"];
const runtimeChecks = ["lidar", "camera", "tf", "voltage", "mapping"];
const motionChecks = ["imu", "odom", "motion"];
const required = [...staticChecks, "protocol", ...runtimeChecks, ...motionChecks];
const schema = {type:"object",properties:{label:{type:"string",minLength:1,maxLength:120},replay:{type:"boolean"}},
  required:["label"],additionalProperties:false};

export function describe() {
  return {id:pluginId, products:[{id:productId, title:"Tianracer T110（RDK X5）", inputSchema:schema, requiredChecks:required,
    form:{schemaVersion:1,blocks:[
      {kind:"text",id:"scope",props:{text:"现场只读采集使用工作站绑定的 SSH 和被动串口证据。回放只读取合成记录。"}},
      {kind:"form",id:"connection",props:{fields:[
        {kind:"text",id:"label",label:"工位备注",required:true},
        {kind:"boolean",id:"replay",label:"评估合成运动记录",required:false}
      ]}}
    ]}}]};
}

export function plan(input) {
  const make = (id, title, checkIds, dependsOn, capability) => ({
    id,title,checkIds,dependsOn,effect:"read",resources:[],timeoutMs:60_000,maxAttempts:1,
    requiredCapabilities:[capability],requiredGates:[],params:{criteria:input.baseline.criteria,replay:input.inputs.replay === true}
  });
  return {schemaVersion:1,requiredChecks:required,
    deliveryGates:[{id:"battery",checkIds:["voltage"]},{id:"ground-heading",checkIds:motionChecks}],
    steps:[
      make("static","1–11 · 静态与 SSH 诊断",staticChecks,[],"ssh"),
      make("protocol","12 · 底盘串口协议",["protocol"],["static"],"serial"),
      make("runtime","13–17 · ROS 与独立电压",runtimeChecks,["protocol"],"ssh"),
      make("motion","18–20 · IMU、里程计和运动记录",motionChecks,["runtime"],"ssh")
    ]};
}

function result(checkId, verdict, reasonCode, message, criteria = null, entries = []) {
  return {checkId,verdict,reasonCode,message,measurements:entries.map(([key,value,unit]) => ({
    key,value,unit,quality:"valid",observedAt:new Date().toISOString(),artifactIds:[]
  })),criteria,artifactIds:[]};
}

function pending(id, message = "本轮未取得可判定的观测") {
  return result(id,"PENDING","OBSERVATION_REQUIRED",message);
}

function boolean(id, value, description) {
  return typeof value !== "boolean" ? pending(id) : result(id,value ? "PASS" : "FAIL","OBSERVED",description);
}

const finite = value => typeof value === "number" && Number.isFinite(value);
const within = (value, bounds) => finite(value) && value >= bounds.min && value <= bounds.max;

function sourceCheck(repos, expected) {
  const details = [];
  let grade = "PASS";
  for (const name of expected.repos) {
    const repo = repos?.[name] ?? {state:"unreadable"};
    let decision = "WARN";
    let note = repo.state;
    if (repo.state === "unpushed") {
      const allowed = expected.allowedLocal[name] === repo.branch;
      decision = allowed ? "WARN" : "FAIL";
      note = allowed ? "已声明的本地分支" : "未推送";
    } else if (repo.state === "sync") {
      decision = "PASS";
    } else if (repo.state === "unreachable" && expected.acceptUnreachable.includes(name)) {
      decision = "PASS";
      note = "远端无法比对（已声明接受）";
    } else if (repo.state === "different") {
      const known = expected.knownDivergence[name];
      const sameSet = (actual, approved) => Array.isArray(actual) && actual.length === approved.length &&
        approved.every(prefix => actual.filter(sha => typeof sha === "string" && sha.startsWith(prefix)).length === 1);
      if (known && repo.ref === known.ref && sameSet(repo.localCommits, known.local) && sameSet(repo.remoteCommits, known.remote)) {
        decision = "PASS";
        note = "已确认等价分叉";
      }
    }
    if (repo.dirty > 0 && !expected.acceptDirty && decision === "PASS") decision = "WARN";
    if (decision === "FAIL" || (decision === "WARN" && grade === "PASS")) grade = decision;
    details.push(`${name}: ${note}${repo.guessed ? "（按同名分支）" : ""}${repo.dirty > 0 ? `；未提交 ${repo.dirty}` : ""}`);
  }
  return result("source",grade,"READ_ONLY_COMPARISON",details.join("；"),expected);
}

function healthCheck(data, bounds) {
  const {diskPct,temp,memGiB,load} = data ?? {};
  const metrics = [["磁盘占用",diskPct,"%"],["最高温度",temp,"°C"],["可用内存",memGiB,"GiB"],["一分钟负载",load,""]];
  const entries = metrics.filter(([,value]) => finite(value));
  const fail = diskPct > bounds.diskFail || temp > bounds.tempFail;
  const warn = diskPct > bounds.diskWarn || temp > bounds.tempWarn ||
    (finite(memGiB) && memGiB <= bounds.memMin) || load > bounds.loadWarn;
  const verdict = fail ? "FAIL" : warn ? "WARN" : entries.length === metrics.length ? "PASS" : "PENDING";
  return result("health",verdict,"SYSTEM_HEALTH","核对磁盘、温度、可用内存和负载",bounds,entries);
}

function networkCheck(data, bounds) {
  if (typeof data?.subnet !== "boolean") return pending("lannet");
  if (!data.subnet || !finite(data.loss)) {
    return result("lannet","FAIL","LIDAR_NETWORK_UNREACHABLE",data.subnet ? "雷达 ICMP 未取得统计" : "eth0 无雷达网段地址");
  }
  const entries = [["丢包",data.loss,"%"]];
  if (finite(data.rtt)) entries.push(["平均延迟",data.rtt,"ms"]);
  const verdict = data.loss > bounds.lossMax ? "FAIL" : data.rtt > bounds.rttMax ? "WARN" : "PASS";
  return result("lannet",verdict,"LIDAR_NETWORK","核对工位雷达网段和 ICMP 统计",bounds,entries);
}

function tracesCheck(data, bounds) {
  const {logMiB,historyLines} = data ?? {};
  const entries = [["ROS 日志",logMiB,"MiB"],["命令历史行数",historyLines,"行"]].filter(([,value]) => finite(value));
  const grade = logMiB >= bounds.logWarn || historyLines >= bounds.historyWarn ?
    "WARN" : entries.length === 2 ? "PASS" : "PENDING";
  return result("traces",grade,"USAGE_COUNTS","读取体积和行数，本轮无清理操作",bounds,entries);
}

function staticResults(data, criteria) {
  return [
    boolean("network",data.ssh,data.mode === "replay" ? "读取合成 SSH 诊断" : "SSH 连接并取得只读诊断"),
    data.hostname && data.os && data.kernel && typeof data.noetic === "boolean" ?
      result("identity",data.noetic ? "PASS" : "WARN","IDENTITY_READ","已读取主机名、系统和内核，核对 Noetic 安装",
        criteria.identity) : pending("identity"),
    typeof data.rustdesk === "string" && data.rustdesk !== "" ?
      result("rustdesk",data.rustdesk === "active" ? "PENDING" : "WARN","SERVICE_ONLY","仅检查服务状态，待验证会话和屏幕") : pending("rustdesk"),
    pending("envvars","待按独立登录 shell、工作空间环境与会话覆盖逐项核对"),
    Array.isArray(data.deviceNodes) ? result("devices","PENDING","NODE_LIST_ONLY","已列出设备节点，待核对映射、权限和打开状态") : pending("devices"),
    boolean("hardware",data.serial && (data.model || data.compatible) ?
      /d-robotics[, ]+x5\b/i.test(`${data.model ?? ""} ${data.compatible ?? ""}`) && /^[a-f0-9]{16,64}$/i.test(data.serial) : undefined,
      "读取 RDK X5 device-tree 主控型号与序列号"),
    sourceCheck(data.source,criteria.source),
    networkCheck(data.lidarNetwork,criteria.lannet),
    pending("teb","待验证导航插件安装和加载"),
    healthCheck(data.health,criteria.health),
    tracesCheck(data.traces,criteria.traces)
  ];
}

function frames(hex, allowed, upstream) {
  if (typeof hex !== "string" || hex.length > 24576 || !/^(?:[0-9a-f]{2})*$/i.test(hex)) return null;
  const bytes = [];
  for (let offset=0; offset<hex.length; offset+=2) bytes.push(parseInt(hex.slice(offset,offset+2),16));
  const stats = {frames:0,badBCC:0,valid:0};
  for (let offset=0; offset+1<bytes.length;) {
    if (bytes[offset] !== 0x55 || bytes[offset+1] !== 0xAA || offset+5 >= bytes.length) { offset++; continue; }
    const length = bytes[offset+2] + bytes[offset+3]*256;
    const end = offset+5+length;
    if (length < 2 || length > 4096 || end > bytes.length) { offset++; continue; }
    let checksum = 0;
    for (let index=offset+4; index<end-1; index++) checksum ^= bytes[index];
    stats.frames++;
    if (checksum !== bytes[end-1]) { stats.badBCC++; offset++; continue; }
    const type = bytes[offset+4] + bytes[offset+5]*256;
    const sizes = {2:8,3:4,32768:40,32769:12,32771:40,32772:48,49153:upstream ? 0 : 4};
    if (allowed.includes(type) && (sizes[type] === undefined || sizes[type] === length-2)) stats.valid++;
    offset = end;
  }
  return stats;
}

function protocol(data, criteria) {
  if (data.state === "read-error") return result("protocol","FAIL","CAPTURE_READ_ERROR","采集文件读取失败");
  if (data.state !== "captured" || (data.up === "" && data.down === "")) {
    return result("protocol","SKIP","NO_CAPTURE","本轮无可用被动串口采集");
  }
  const up = frames(data.up,criteria.upTypes,true);
  const down = frames(data.down,criteria.downTypes,false);
  if (!up || !down) return result("protocol","FAIL","INVALID_CAPTURE","采集内容格式无效");
  const hasErrors = [up,down].some(item => !item.valid || item.badBCC/Math.max(1,item.frames) > criteria.bccMax);
  const window = data.upTruncated || data.downTruncated ? "；至少一侧只保留前 12 KiB" : "";
  return result("protocol",hasErrors ? "FAIL" : "PASS","PASSIVE_CAPTURE","已分析受管采集的双向帧和 BCC；采集窗口外行为未观测",
    criteria,[["上行有效帧",up.valid,"帧"],["下行有效帧",down.valid,"帧"],["上行 BCC 错误",up.badBCC,"帧"],["下行 BCC 错误",down.badBCC,"帧"],
      ["采集范围",window || "完整输入",""]]);
}

function voltage(ros, criteria) {
  const value = ros?.voltage;
  if (!finite(value) || value < criteria.plausibleMin || value > criteria.plausibleMax) {
    return ros?.baseNode === false ? result("voltage","FAIL","BASE_NODE_MISSING","底盘节点未发布电压") :
      pending("voltage","只读订阅窗口未取得新鲜电压，未使用旧 tap；完整现场窗口待验收");
  }
  const grade = value < criteria.low ? "FAIL" : value < criteria.normal ? "WARN" : "PASS";
  return result("voltage",grade,"FRESH_ROS_VOLTAGE","独立计入交付，运动记录评估独立执行",criteria,[["电池电压",value,"V"]]);
}

function runtimeResults(ros, criteria) {
  let lidar = pending("lidar");
  const scan = ros?.scan;
  if (Array.isArray(scan?.shape) && scan.shape.length === 4 && scan.shape.every(finite) && finite(scan.hz)) {
    const [points,min,max,valid] = scan.shape;
    const ok = within(scan.hz,criteria.lidar.hz) && points === criteria.lidar.points &&
      Math.abs(min-criteria.lidar.minAngle) <= criteria.lidar.tolerance && Math.abs(max-criteria.lidar.maxAngle) <= criteria.lidar.tolerance &&
      valid >= criteria.lidar.valid;
    lidar = result("lidar",ok ? "PASS" : "FAIL","LASER_SCAN","根据频率、扫描点数、首尾角和有效点比判定",criteria.lidar,
      [["频率",scan.hz,"Hz"],["扫描点数",points,"点"],["有效点比例",valid,""]]);
  }
  const camera = ros?.camera;
  const map = ros?.map?.shape;
  const mapping = Array.isArray(map) && map.length === 3 && map.every(finite) ?
    result("mapping",Math.abs(map[0]-criteria.mapping.resolution) < 1e-6 && map[1] === criteria.mapping.size &&
      map[2] === criteria.mapping.size ? "PASS" : "WARN","ACTIVE_MAP_METADATA","采集运行中地图的分辨率和尺寸",
      criteria.mapping,[["分辨率",map[0],"m/pix"],["宽度",map[1],"pix"],["高度",map[2],"pix"]]) : pending("mapping");
  return [lidar, finite(camera?.hz) && camera.shape?.length === 3 ?
    result("camera",within(camera.hz,criteria.camera.hz) && camera.shape[0] === criteria.camera.width &&
      camera.shape[1] === criteria.camera.height && camera.shape[2] === criteria.camera.encoding ? "PASS" : "FAIL",
      "IMAGE_STREAM","已核对图像尺寸、编码和采样频率",criteria.camera,[["频率",camera.hz,"Hz"]]) :
    pending("camera"), Array.isArray(ros?.tf) && ros.tf.length ?
    pending("tf","已采集 TF 边，完整树和实际连通性待验证") : pending("tf"),
    voltage(ros,criteria.voltage),mapping];
}

function heading(replay, criteria) {
  if (!Array.isArray(replay?.turns) || replay.turns.length !== 2) return {verified:false,grade:"PENDING",entries:[]};
  const entries = [];
  const targets = [criteria.target,-criteria.target];
  let grade = "PASS";
  let verified = true;
  for (let index=0; index<targets.length; index++) {
    const target = targets[index];
    const turn = replay.turns[index];
    if (!turn || turn.reached !== true || turn.safetyFailure || !finite(turn.imu) || !finite(turn.odom) ||
        turn.imu*Math.sign(target) < -5 || turn.odom*Math.sign(target) < -5) {
      return {verified:false,grade:"FAIL",entries};
    }
    const error = Math.abs(turn.imu-target);
    entries.push([`${index+1} 姿态误差`,error,"°"]);
    if (finite(turn.closure)) entries.push([`${index+1} 闭合误差`,turn.closure,"m"]);
    if (error > criteria.tolerance) verified = false;
    if (error > criteria.warn) grade = "FAIL";
    if (grade === "PASS" && (error > criteria.tolerance ||
        (finite(turn.slip) && Math.abs(turn.slip-criteria.expectedSlip) > criteria.slipWarn))) grade = "WARN";
    if (finite(turn.slip)) entries.push([`${index+1} 打滑率`,turn.slip,"%"]);
  }
  return {verified,grade,entries};
}

function motionResults(data, replay, criteria) {
  const imu = data.ros?.imu;
  const odom = data.ros?.odom;
  const spin = heading(replay,criteria.heading);
  const imuFields = [imu?.hz,imu?.accelZ,imu?.gyroMax,imu?.tilt];
  const odomFields = [odom?.hz,odom?.drift,odom?.seconds];
  const imuOK = within(imu?.hz,criteria.imu.hz) && within(imu?.accelZ,criteria.imu.accel) &&
    imu.gyroMax >= 0 && imu.gyroMax <= criteria.imu.gyroMax && imu.tilt >= 0 && imu.tilt <= criteria.imu.tilt;
  const odomOK = within(odom?.hz,criteria.odom.hz) && odom.drift >= 0 && odom.drift <= criteria.odom.drift;
  const stationary = (id, present, ok, warn, entries, bounds) => !present ? pending(id) :
    result(id,!ok ? "FAIL" : spin.verified ? (warn ? "WARN" : "PASS") : "PENDING","STATIONARY_AND_GROUND",
      spin.verified ? "已取得双向姿态达标的回放" : "待落地方向和完整姿态互校",bounds,entries);
  const imuResult = stationary("imu",imuFields.every(finite),imuOK,imu?.accelZ > criteria.imu.accelWarnHigh,
    [["采样频率",imu?.hz,"Hz"],["Z 轴加速度",imu?.accelZ,"m/s²"]],criteria.imu);
  const odomResult = stationary("odom",odomFields.every(finite) && odom.seconds >= criteria.odom.seconds,odomOK,false,
    [["采样频率",odom?.hz,"Hz"],["静态漂移",odom?.drift,"m"]],criteria.odom);
  if (!replay) return [imuResult,odomResult,pending("motion","待授权现场动作或显式合成回放")];
  const bounds = criteria.motion;
  const observations = [
    ["微脉冲",replay.pulse,"m",value => value >= bounds.pulse],
    ["架空前进",replay.benchForward,"m",value => value >= bounds.bench],
    ["架空后退",replay.benchReverse,"m",value => value >= bounds.bench],
    ["架空左转",replay.benchLeft,"°",value => value >= bounds.benchYaw],
    ["架空右转",replay.benchRight,"°",value => value <= -bounds.benchYaw],
    ["落地前进",replay.forward,"m",value => Math.abs(value-bounds.distance) <= bounds.distance*bounds.tolerance],
    ["落地后退",replay.reverse,"m",value => Math.abs(value-bounds.distance) <= bounds.distance*bounds.tolerance],
    ["落地左转",replay.left,"°",value => Math.abs(value-bounds.yaw) <= bounds.yawTolerance],
    ["落地右转",replay.right,"°",value => Math.abs(value+bounds.yaw) <= bounds.yawTolerance]
  ];
  const present = observations.filter(([,value]) => finite(value));
  const grade = replay.safetyFailure || spin.grade === "FAIL" || present.some(([,value,,valid]) => !valid(value)) ?
    "FAIL" : observations.length !== present.length ? "PENDING" : spin.grade;
  return [imuResult,odomResult,result("motion",grade,"SYNTHETIC_MOTION_REPLAY","合成回放。姿态误差主判，打滑独立告警，闭合误差只记录。",
    {motion:bounds,heading:criteria.heading},[...present.map(([name,value,unit]) => [name,value,unit]),...spin.entries])];
}

export async function execute(input, host) {
  const {id,params} = input.step;
  const capability = id === "protocol" ? "serial" : "ssh";
  const capture = await host.device.invoke({handle:input.deviceHandle,capability,operation:"read",params:null,timeoutMs:30000});
  const value = capture.value;
  const criteria = params.criteria;
  let checks;
  if (id === "static") checks = staticResults(value,criteria);
  else if (id === "protocol") checks = [protocol(value,criteria.protocol)];
  else if (id === "runtime") checks = runtimeResults(value.ros,criteria);
  else if (id === "motion") {
    let replay = null;
    if (params.replay && value.mode === "replay" && value.motion) {
      await host.prompt({purpose:"observation",title:"确认读取合成运动记录",timeoutMs:45000,
        body:{schemaVersion:1,blocks:[{kind:"text",id:"scope",props:{text:"只评估历史合成数据，不向设备发送控制指令。"}}]}});
      replay = value.motion;
    }
    checks = motionResults(value,replay,criteria);
  } else throw new Error("unknown T110 step");
  for (const item of checks) item.artifactIds = capture.artifactIds;
  await host.log({level:"info",code:"T110_OBSERVATION",message:`${id}: ${checks.length} 项完成（${capture.artifactIds.length} 个证据）`});
  return {schemaVersion:1,checks};
}
