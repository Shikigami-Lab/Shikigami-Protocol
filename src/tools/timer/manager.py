"""Countdown operations backed by the application's one-shot reminder store."""
import time

from src.tools.timer.reminders import ReminderStore
from src.utils.debug_logger import log_timer, log_tool_timer


class TimerManager:
    def __init__(self, store: ReminderStore):
        self.store = store

    def start_timer(self, seconds: int, label: str = "计时器", session_id: str = "") -> str:
        seconds = max(1, int(seconds))
        session_id = session_id.strip()
        timer_id = self.store.start_countdown(session_id, seconds, label)
        log_timer("", "start", timer_id=timer_id, label=label, seconds=seconds)
        log_tool_timer("start", timer_id=timer_id, label=label, seconds=seconds, session_id=session_id)
        return timer_id

    def stop_timer(self, timer_id, session_id=None):
        info = self.store.stop_countdown(timer_id, session_id)
        if info:
            log_timer("", "stop", timer_id=timer_id, label=info["label"])
            log_tool_timer("stop", timer_id=timer_id, label=info["label"], session_id=info["session_id"],
                           seconds=info["seconds"], remaining_seconds=max(0, int(info["end_timestamp"] - time.time())))
        return info

    def list_timers(self):
        return self.store.active_countdowns()


# Prompt segments do not have an application reference.
_active_manager = None


def bind_manager(manager):
    global _active_manager
    _active_manager = manager


def list_timers():
    return _active_manager.list_timers() if _active_manager else []
