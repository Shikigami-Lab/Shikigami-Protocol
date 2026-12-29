"""EnergyRefreshTask — 后台 asyncio 任务，定期对所有已加载 session 做能量时间恢复。"""
import asyncio
import logging
import time

logger = logging.getLogger(__name__)


def start_energy_refresh_from_config(session_manager, emotion_engine, app, config) -> None:
    """从 config 读取 energy 引擎配置并启动后台刷新任务。"""
    energy_cfg = config.get_engine_config("energy") if hasattr(config, "get_engine_config") else {}
    interval = energy_cfg.get("refresh_interval", 300)
    skip_if_active_secs = energy_cfg.get("recovery_skip_if_active_secs", 300)
    asyncio.create_task(
        start_energy_refresh(
            session_manager, emotion_engine, app,
            interval=interval,
            skip_if_active_secs=skip_if_active_secs,
        ),
        name="energy_refresh",
    )


async def start_energy_refresh(
    session_manager,
    emotion_engine,
    app,
    interval: int = 300,
    skip_if_active_secs: float = 300.0,
) -> None:
    """Wake for the first role due, or when the loaded roles or their settings change."""
    logger.info("[energy_refresh] started, interval=%ds skip_if_active=%ds",
                interval, skip_if_active_secs)
    from src.config.effective_config import get_effective_engine_config
    changed = session_manager.engine_schedule_changed
    while True:
        changed.clear()
        deadlines = []
        for session in session_manager.list_sessions():
            try:
                energy_cfg = get_effective_engine_config(app, session.profile_id, "energy")
                refresh_interval = max(60, energy_cfg.get("refresh_interval", interval))
                if energy_cfg.get("enabled", True) is not False:
                    recovery_gain = energy_cfg.get("recovery_gain_per_300s")
                    if recovery_gain is not None:
                        try:
                            recovery_gain = float(recovery_gain)
                        except (TypeError, ValueError):
                            recovery_gain = None
                    full_secs = energy_cfg.get("full_recovery_secs")
                    if full_secs is not None:
                        try:
                            full_secs = float(full_secs)
                        except (TypeError, ValueError):
                            full_secs = None
                    due = emotion_engine.apply_time_recovery(
                        session,
                        skip_if_active_secs=energy_cfg.get("recovery_skip_if_active_secs", skip_if_active_secs),
                        refresh_interval=refresh_interval,
                        recovery_gain_per_300s=recovery_gain,
                        full_recovery_secs=full_secs,
                    )
                    deadlines.append(due)

                emotion_cfg = get_effective_engine_config(app, session.profile_id, "emotion")
                if (
                    emotion_cfg.get("enabled", True) is not False
                    and emotion_cfg.get("decay_enabled", True) is not False
                ):
                    decay_full = emotion_cfg.get("decay_full_secs")
                    if decay_full is not None:
                        try:
                            decay_full = float(decay_full)
                        except (TypeError, ValueError):
                            decay_full = None
                    decay_skip = emotion_cfg.get("decay_skip_if_active_secs", skip_if_active_secs)
                    try:
                        decay_skip = float(decay_skip)
                    except (TypeError, ValueError):
                        decay_skip = skip_if_active_secs
                    neutral = emotion_cfg.get("neutral_emotion", "calm")
                    # Decay stays active even if energy recovery is disabled.
                    deadlines.append(time.time() + refresh_interval)
                    emotion_engine.apply_emotion_decay(
                        session,
                        decay_full_secs=decay_full,
                        skip_if_active_secs=decay_skip,
                        neutral_emotion=neutral,
                    )
            except Exception as e:
                logger.warning("[energy_refresh] failed for %s: %s", session.id, e)
        timeout = min(deadlines) - time.time() if deadlines else None
        try:
            await asyncio.wait_for(changed.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
