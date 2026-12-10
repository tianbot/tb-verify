"""6. 主控平台与序列号。

用户 2026-11-13 的要求原话：

> 确认是 RDK 平台，能读到序列号就 pass，如果不是 RDK X5 或者读不到
> 序列号就报错结束。

## 为什么不再读 CP2102 的序列号

旧实现跑的是：

    udevadm info -q property -n /dev/ttyUSB0 | grep ID_SERIAL_SHORT

`/dev/ttyUSB0` 是 **CP2102 USB 转串口芯片**，不是主控。CP2102 出厂时
厂家可以不烧唯一 ID，不烧就是默认 `0001` —— 同一批模块全一样。
所以那个字段无法识别车辆，比对它只会制造假告警（全批 WARN）。

主控是 **D-Robotics RDK X5**（不是 Jetson），它的序列号在
`/proc/device-tree/serial-number`，是硬件级的、每台唯一的。

实测（2026-11-13）：

    192.168.1.82  model=D-Robotics X5 MD V0.2  serial=308118a90a2dc19403bb44d80000024
    192.168.1.93  model=D-Robotics X5 MD V1.2  serial=328150681214c98a00d868f80012004

## 为什么这一项是 fatal

平台不对，后面所有阈值（传感器频率、电压范围、相机分辨率、轴距轮距）
都可能是错的。继续测会给出误导性的 PASS，比直接停下更糟。
"""

from __future__ import annotations

from core.verdict import CheckResult, Status

from ._util import read_vid_pid

# 读 device-tree 的辅助：`tr -d '\0'` 去掉字符串尾部的 NUL，
# 否则比较时会带上不可见字符。
_READ_DT = (
    "cat /proc/device-tree/{name} 2>/dev/null | tr -d '\\0'"
)


def _read_dt(r, name: str) -> str:
    return r.run(_READ_DT.format(name=name), timeout=15, record=False).stdout.strip()


def _vid_pid_diff(actual: str, expected: str) -> str:
    """说清 VID:PID 差在哪一段。相同返回空串。

    只比 vendor 会把「换了另一颗同厂芯片」报成正常（P2-1）。
    反过来，不区分 VID/PID 就只说「不符」，也会让人看不出到底是
    换了厂家（接口板换了）还是同厂换了型号（PID 不同）——
    这两种情况的排查方向不一样。
    """
    got_vid, _, got_pid = (actual or "").partition(":")
    want_vid, _, want_pid = (expected or "").partition(":")
    if got_vid == want_vid and got_pid == want_pid:
        return ""
    if got_vid != want_vid:
        return f"VID {got_vid or '?'} ≠ {want_vid}"
    return f"PID {got_pid or '?'} ≠ {want_pid}"


def run(ctx) -> CheckResult:
    result = CheckResult(number=6, title="主控平台与序列号", status=Status.PASS)
    baseline = ctx.baseline.get("hardware", {})
    r = ctx.remote

    # ---- 平台确认 ----
    model = _read_dt(r, "model")
    compatible = _read_dt(r, "compatible")
    serial = _read_dt(r, "serial-number")

    result.add("平台型号", model or "读取失败")
    if compatible:
        # compatible 可能是多个 NUL 分隔的串，转成逗号分隔便于阅读
        result.add("compatible", compatible.replace("\x00", ", "))

    keywords = baseline.get("required_platform_keywords") or [
        "D-Robotics X5", "D-Robotics, x5",
    ]
    probe = f"{model} {compatible}"
    matched = next((k for k in keywords if k in probe), "")

    if not matched:
        result.status = Status.FAIL
        result.summary = (
            f"不是 RDK X5 平台（读到 model={model or '空'}），"
            f"后续检测项的阈值不适用，已中止"
        )
        result.detail = baseline.get("note", "")
        return result

    # ---- 序列号 ----
    result.add("主控序列号", serial or "读取失败")

    if not serial:
        result.status = Status.FAIL
        result.summary = "平台正确但读不到序列号（device-tree 无 serial-number），已中止"
        result.detail = (
            "device-tree 里应该有 /proc/device-tree/serial-number。\n"
            "读不到说明镜像或设备树不完整，车辆身份无法确认。\n"
            + baseline.get("note", "")
        )
        return result

    # ---- CP2102 只作拓扑记录，不判序列号 ----
    vendor = str(baseline.get("vendor_id", "10c4")).strip().lower()
    model_id = str(baseline.get("model_id", "ea60")).strip().lower()
    expected = f"{vendor}:{model_id}"
    # 与第 5/14 项共用同一套取法（checks/_util.py:read_vid_pid），
    # 不在本文件重复一遍 udevadm + 解析。
    actual = read_vid_pid(r, "/dev/ttyUSB0", timeout=20)
    result.add("底盘串口芯片", actual or "读取失败",
               expected=expected,
               note="CP2102 USB 转串口；只验证拓扑，不比对它的序列号"
                    "（同批模块的 ID_SERIAL_SHORT 全是 0001，无区分度）")

    # 同时比 VID 与 PID。只比 vendor 时，同厂另一颗芯片（比如把 CP2102
    # 换成 CP2105）仍会判一致，而拓扑其实已经变了。
    diff = _vid_pid_diff(actual, expected) if actual else ""
    if diff:
        result.status = Status.WARN
        result.summary = (
            f"{model}，序列号 {serial}；但底盘串口芯片是 "
            f"{actual}，不是预期的 CP2102 {expected}（{diff}）"
        )
        return result

    result.summary = f"{model}，序列号 {serial}"
    return result
