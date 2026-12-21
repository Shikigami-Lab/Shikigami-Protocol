"""Agent settings use the existing application YAML and model presets."""
from pathlib import Path
import os
import tempfile

from src.agent.capabilities import KEYS

DEFAULTS = {"enabled": False, "max_model_requests": 6, "timeout_seconds": 120, "model_preset": ""}
DEFAULTS.update(autonomy_enabled=False, autonomy_interval_seconds=900, autonomy_max_requests_per_hour=12)
# This includes autonomy_independent. Normalizing an old file must never
# opt a dormant persona into external actions.
DEFAULTS.update({key: False for key in KEYS})


def normalize_settings(raw=None):
    value = {**DEFAULTS, **(raw or {})}
    if not isinstance(value['model_preset'], str):
        raise ValueError('model_preset must be a preset name or an empty string')
    for key in ('enabled', 'autonomy_enabled', *KEYS):
        if type(value[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    if value['code_enabled'] and not value['workspace_enabled']:
        raise ValueError('Code execution requires the workspace')
    for name, minimum, maximum in (("max_model_requests", 1, 32), ("timeout_seconds", 10, 600),
            ('autonomy_interval_seconds', 60, 86400), ('autonomy_max_requests_per_hour', 1, 128)):
        if type(value[name]) is not int or not minimum <= value[name] <= maximum:
            raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return {key: value[key] for key in DEFAULTS}


def save_settings(path, settings):
    """Preserve unrelated YAML fields/comments and replace atomically."""
    from ruamel.yaml import YAML
    destination = Path(path)
    yaml = YAML()
    yaml.preserve_quotes = True
    data = yaml.load(destination.read_text(encoding="utf-8")) if destination.exists() else {}
    data = data or {}
    data["agent"] = normalize_settings(settings)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".agent-settings-", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            yaml.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
