"""解析 Python 检测资源和可写输出的路径。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional


def resource_path(relative: str) -> Path:
    """从 Python 源码目录解析产品配置、报告模板和探针。"""
    return Path(__file__).resolve().parent.parent / relative


def app_dir() -> Path:
    """返回仓库根目录。"""
    return Path(__file__).resolve().parents[2]


def records_root() -> Path:
    """返回与仓库目录同级的 test records 目录。"""
    return app_dir().parent / "test records"


def _safe_timestamp(moment: Optional[datetime] = None) -> str:
    """生成能直接用作目录名的时间戳。

    Windows 路径不允许冒号，所以不能用 ISO 8601 的
    2026-10-30T17:15:00 形式，必须是 20261030_171500。
    """
    moment = moment or datetime.now()
    return moment.strftime("%Y%m%d_%H%M%S")


def _safe_host(host: str) -> str:
    """把 IP/主机名转成安全的目录名片段。"""
    cleaned = "".join(c if c.isalnum() or c in ".-_" else "_" for c in host)
    return cleaned or "unknown"


def make_record_dir(host: str, moment: Optional[datetime] = None) -> Path:
    """为一次测试创建输出目录并返回。

    目录名格式：<IP>_<YYYYMMDD_HHMMSS>
    若同名目录已存在（同一秒内跑两次），追加序号避免覆盖。
    """
    root = records_root()
    root.mkdir(parents=True, exist_ok=True)
    base_name = f"{_safe_host(host)}_{_safe_timestamp(moment)}"
    candidate = root / base_name
    if not candidate.exists():
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    counter = 2
    while True:
        alternative = root / f"{base_name}_{counter}"
        if not alternative.exists():
            alternative.mkdir(parents=True, exist_ok=True)
            return alternative
        counter += 1


def lock_file_path() -> Path:
    """并发保护用的锁文件，放在程序目录下。"""
    return app_dir() / ".tianracer_test.lock"
