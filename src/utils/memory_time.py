"""Temporal evidence for memory writers; storage/update times are not event dates."""
from datetime import datetime
import math
import re

_FLOATING_DATE = re.compile(
    r'(?:上|下|这|本)(?:一?个)?(?:星期|礼拜|周)(?:[一二三四五六日天1-7末])?'
    r'|(?:上|下|这|本)(?:个)?月|(?:明|今|去|后|前)年|(?:明|昨|今|后|前)天|(?:今|明|昨)晚'
    r'|\b(?:today|tomorrow|yesterday|tonight)\b'
    r'|\b(?:next|last|this)\s+(?:week|month|year|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b',
    re.IGNORECASE,
)


def annual_date(value: str) -> str:
    """Month and day for an annual reminder, including legacy MMDD and ISO dates."""
    raw = value.strip()
    if len(raw) == 4 and raw.isdecimal():
        raw = raw[:2] + "-" + raw[2:]
    if raw.count("-") == 2:
        return datetime.strptime(raw, "%Y-%m-%d").strftime("%m-%d")
    # Use a leap year because an annual reminder can fall on February 29.
    return datetime.strptime("2000-" + raw, "%Y-%m-%d").strftime("%m-%d")


def has_floating_date(text: str) -> bool:
    return bool(_FLOATING_DATE.search(text or ''))


def source_time(value) -> str:
    if type(value) not in (int, float) or not math.isfinite(value):
        return 'unknown'
    try:
        return datetime.fromtimestamp(value).astimezone().isoformat(timespec='seconds')
    except (OverflowError, OSError, ValueError):
        return 'unknown'


def write_time_context(turns, locale='zh') -> str:
    dates = '\n'.join(f'{i}: {source_time(turn.get("timestamp"))}' for i, turn in enumerate(turns, 1))
    if locale == 'en':
        rules = (
            '[Source message times; same line order as the conversation]\n'
            'Resolve relative event dates against the originating message time, not the refresh date. '
            'Write explicit YYYY-MM-DD dates when the evidence is unambiguous; retain plan vs completed status. '
            'Do not persist floating dates such as next Tuesday or tomorrow. If the date or reference is '
            'unknown/ambiguous, state that uncertainty without inventing a date. Existing memory update '
            'times do not establish when its quoted relative date was spoken. Do not rebase old memories on today.\n'
        )
    else:
        rules = (
            '【原消息时间索引：与对话行一一对应】\n'
            '相对日期必须以原话的时间为参照，不以整理时间计算。证据明确时，把事件日期写为YYYY-MM-DD，'
            '保留计划/已发生的区别；不得将“下个礼拜二”“明天”等悬空日期写入新记忆。'
            '原消息时间unknown或语义有歧义时，明确日期尚未确定，不猜测。旧记忆的更新时间不等于'
            '原话时间或事件日期，不能把旧记忆里的相对日期按今天重算。\n'
        )
    return rules + dates


def dialogue_time_rule(locale="zh"):
    if locale == "en":
        return ("Resolve today, yesterday and just now in earlier speech against the speaker's local date. "
                "Mentioning an event later does not move it to that day. Your past replies are not independent "
                "confirmation of user events. Prefer dated first-hand statements and corrections. "
                "If timing is uncertain, omit the date or check the original when it matters.")
    return ("旧对话里的“今天、昨天、刚才”以当时的发言时间为准。提到一件事的时间不等于事情发生的时间。"
            "你以前的回复不能单独证明用户何时做了什么，优先依据用户原话、明确日期与后续更正。"
            "时间不确定就省略日期，不要顺口说成今天；确有必要时查原话。")
