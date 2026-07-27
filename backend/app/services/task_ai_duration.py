from __future__ import annotations

import re


_DURATION_PREFIX = (
    r"(?:预计(?:耗时)?|预估(?:耗时)?|估计(?:耗时)?|大约|约|耗时|用时|"
    r"时长(?:为|是)?|持续|需要|需)"
)
_CONNECTOR = r"\s*(?:需要|需|为|是|约)?\s*"
_MINUTE_SUFFIX = r"(?:分钟|分(?!钟))(?:左右)?(?!\s*后)"

_COMPOUND_DURATION_RE = re.compile(
    _DURATION_PREFIX
    + _CONNECTOR
    + r"(?P<hours>\d+(?:\.\d+)?)\s*(?:个)?(?:小时|钟头)"
    + r"(?:\s*(?P<minutes>\d+)\s*"
    + _MINUTE_SUFFIX
    + r")?"
)
_HALF_HOUR_DURATION_RE = re.compile(
    _DURATION_PREFIX
    + _CONNECTOR
    + r"(?:(?P<whole>\d+|一|两|二)\s*(?:个)?)?半(?:个)?(?:小时|钟头)"
)
_MINUTE_DURATION_RE = re.compile(
    _DURATION_PREFIX
    + _CONNECTOR
    + r"(?P<minutes>\d+)\s*"
    + _MINUTE_SUFFIX
)

_SMALL_CHINESE_NUMBERS = {"一": 1, "两": 2, "二": 2}


def extract_explicit_task_duration_minutes(text: str) -> int | None:
    """从用户原文中提取明确声明的任务时长。

    只接受带“预计/耗时/时长/持续”等时长标记的表达，避免把
    “20 分钟后提醒我”这类相对时间误当成持续时间。原文没有明确
    声明时返回 ``None``，由任务编辑器继续使用产品默认值。
    """

    normalized = re.sub(r"[，,。；;]", " ", (text or "").strip())
    if not normalized:
        return None

    compound = _COMPOUND_DURATION_RE.search(normalized)
    if compound:
        hours = float(compound.group("hours"))
        minutes = int(compound.group("minutes") or 0)
        total = round(hours * 60 + minutes)
        return total if total > 0 else None

    half_hour = _HALF_HOUR_DURATION_RE.search(normalized)
    if half_hour:
        whole_raw = half_hour.group("whole")
        if whole_raw is None:
            whole = 0
        elif whole_raw.isdigit():
            whole = int(whole_raw)
        else:
            whole = _SMALL_CHINESE_NUMBERS.get(whole_raw, 0)
        return whole * 60 + 30

    minutes_only = _MINUTE_DURATION_RE.search(normalized)
    if minutes_only:
        minutes = int(minutes_only.group("minutes"))
        return minutes if minutes > 0 else None

    return None
