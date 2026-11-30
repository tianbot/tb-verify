"""检测项共用的解析与执行工具。

放这里的都是「多个 check 都要用、且不涉及具体业务判定」的东西。
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, List, Optional

from core.paths import resource_path
from core.remote import ros
from core.ssh import shquote


def parse_float(text: str) -> Optional[float]:
    """从一段文本里抠出第一个浮点数。抠不到返回 None，而不是 0。

    返回 0 会让调用方误以为「测到了且值为 0」，这是漏报的常见来源。
    """
    match = re.search(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text or "")
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_key_value(text: str, separator: str = "=") -> Dict[str, str]:
    """把 key=value 或多行 key: value 解析成字典。"""
    result: Dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or separator not in line:
            continue
        key, _, value = line.partition(separator)
        result[key.strip()] = value.strip()
    return result


def read_vid_pid(remote, device: str, timeout: int = 15) -> str:
    """读一个 video 设备的真实 USB VID:PID，形如 `0bda:9143`。

    ## 为什么放在这里

    第 5 项（设备节点）与第 14 项（摄像头）都要回答同一个问题：
    「这台摄像头的 VID:PID 是多少、udev 规则盖不盖它」。
    两处原来各写一套取法，边缘行为还不一致：

      - camera.py：grep 后在 Python 侧 partition 解析
      - devices.py：grep 后在 shell 侧 `cut -d= -f2 | paste -d: - -`

    `paste` 那版在「只有 VID 没有 PID」时会输出 `0bda:` ——
    末尾多一个冒号，看着像一个完整值，实际 PID 是空的。
    统一到这里，只有两者都读到才返回，否则返回空串。

    在 Python 侧解析而不是拼进 shell：转义层次少一层，且
    vendor / product 的键名规则只写一遍。
    """
    out = remote.run(
        f"udevadm info -q property -n {device} 2>/dev/null | "
        "grep -E '^ID_(VENDOR_ID|MODEL_ID)='",
        timeout=timeout, record=False,
    ).stdout or ""
    got = parse_key_value(out)
    vendor = got.get("ID_VENDOR_ID", "")
    product = got.get("ID_MODEL_ID", "")
    if not vendor or not product:
        # 读不全就是不知道。不能返回 "0bda:" 这种半截值。
        return ""
    # 统一小写：udev 输出惯例是小写，但规则文件允许大写 HEX。
    # 两边（显示与规则比对）用同一个大小写，报告里不会出现
    # 「实际 0BDA:9143、规则覆盖 0bda:9143」这种看着像不匹配的情形。
    return f"{vendor.lower()}:{product.lower()}"


def measure_hz(ctx, topic: str, seconds: int = 5) -> Optional[float]:
    """测话题频率。

    用 timeout 包住 rostopic hz，无消息时会返回 None，
    与「频率为 0」区分开——前者是没测到，后者是测到了但不动。
    """
    result = ctx.remote.run(
        ros(f"timeout {seconds} rostopic hz {topic} 2>&1 | tail -3", ctx.profile),
        timeout=seconds + 15,
    )
    match = re.search(r"average rate:\s*([\d.]+)", result.stdout)
    if match:
        return float(match.group(1))
    return None


def echo_once(ctx, topic: str, field: str = "", timeout: int = 12) -> Optional[str]:
    """取一条话题消息（或其中某个字段）的值。

    `rostopic echo` 的输出会带尾部 `---` 分隔符，且字符串值带双引号。
    这里统一清洗成纯值，否则 encoding 会变成 'bgr8"\n---'。
    """
    target = f"{topic}/{field}" if field else topic
    result = ctx.remote.run(
        ros(f"timeout {timeout} rostopic echo -n 1 {target} 2>&1", ctx.profile),
        timeout=timeout + 10,
    )
    text = result.stdout.strip()
    if not text or "does not appear to be published" in text:
        return None

    for line in text.splitlines():
        candidate = line.strip()
        if not candidate or candidate == "---":
            continue
        # 字符串字段会带引号："bgr8" → bgr8
        if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
            return candidate[1:-1]
        return candidate
    return None


def run_probe(ctx, probe_name: str, *args: str, timeout: int = 90,
              needs_ros: bool = True) -> Optional[dict]:
    """把 probes/<name>.py 送到车上执行，解析它输出的 JSON。

    探针统一用 `RESULT {json}` 单行输出，避免和 ROS 的日志混在一起。
    """
    source = resource_path(f"probes/{probe_name}.py").read_text(encoding="utf-8")
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    arg_text = " ".join(shquote(str(arg)) for arg in args)
    cmd = (
        'probe_file=$(mktemp /tmp/tb-verify-probe.XXXXXXXX) || exit $?; '
        'trap \'rm -f -- "$probe_file"\' EXIT; '
        f'printf %s {encoded} | base64 -d > "$probe_file" && '
        f'python3 "$probe_file" {arg_text} 2>&1'
    )
    if needs_ros:
        cmd = ros(cmd, ctx.profile)
    result = ctx.remote.run(cmd, timeout=timeout)
    data = _extract_json(result.stdout)
    if not result.ok and (data is None or data.get("ok") is not False):
        return {"ok": False, "reason": "probe_failed",
                "detail": f"exit {result.exit_code}: {result.stderr[-300:]}"}
    return data


def _extract_json(text: str) -> Optional[dict]:
    """从可能混杂 ROS 日志的输出里找出 RESULT 行。"""
    for line in reversed((text or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith("RESULT "):
            try:
                parsed = json.loads(stripped[len("RESULT "):])
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def count_lines(text: str) -> int:
    return len([ln for ln in (text or "").splitlines() if ln.strip()])


def as_list(text: str) -> List[str]:
    """把多行输出转成去空白的列表。"""
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def first_present(values: List[Any]) -> Any:
    """返回第一个非 None 的值。"""
    for value in values:
        if value is not None:
            return value
    return None
