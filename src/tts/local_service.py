"""On-demand startup for the configured local GPT-SoVITS Windows bundle."""
import asyncio
import logging
import os
from pathlib import Path
import socket
import subprocess
from urllib.parse import urlsplit

import yaml

from src.utils.paths import get_project_root

logger = logging.getLogger(__name__)
LOCAL = ("127.0.0.1", "localhost")


class VoiceStartupError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def local_request(request):
    client = request.client
    if not client or client.host not in (*LOCAL, "::1"):
        return False
    origin = request.headers.get("origin")
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
        return (parsed.scheme in ("http", "https") and parsed.hostname in (*LOCAL, "::1")
                and parsed.netloc.lower() == request.headers.get("host", "").lower())
    except ValueError:
        return False


def endpoint(options):
    return options.get("host", "127.0.0.1"), int(options.get("port", 9880))


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=.4):
            return True
    except OSError:
        return False


def bundle_dir(options):
    if os.name != "nt" or not options.get("dir"):
        return None
    directory = Path(options["dir"]).resolve()
    if not directory.drive or directory.drive.startswith("\\\\"):
        return None
    if all((directory / name).is_file() for name in ("runtime/python.exe", "api_v2.py")):
        return directory
    return None


def half_launch_args(config, root):
    options = config.tts_config.get("gpt_sovits") or {}
    if not options.get("half_precision"):
        return None
    if endpoint(options)[0] not in LOCAL:
        raise ValueError("FP16 launch requires a local GPT-SoVITS service")
    directory = Path(options.get("dir") or "tools/GPT-SoVITS").resolve()
    python = directory / "runtime/python.exe"
    original = directory / "GPT_SoVITS/configs/tts_infer.yaml"
    if not all(p.is_file() for p in (python, directory / "api_v2.py", original)):
        raise ValueError("GPT-SoVITS API v2, bundled Python and tts_infer.yaml required")
    data = yaml.safe_load(original.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("custom"), dict):
        raise ValueError("Missing GPT-SoVITS custom configuration")
    if str(data["custom"].get("device", "")).split(":")[0] != "cuda":
        raise ValueError("FP16 requires a CUDA engine configuration")
    data["custom"]["is_half"] = True
    target = Path(root) / "data" / "voice" / "tts_fp16.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    port = str(endpoint(options)[1])
    return [str(python), "api_v2.py", "-a", "127.0.0.1", "-p", port, "-c", str(target)], directory


def spawn_bundle(config, directory):
    port = endpoint(config.tts_config["gpt_sovits"])[1]
    launch = half_launch_args(config, get_project_root())
    args = launch[0] if launch else [
        str(directory / "runtime/python.exe"), "api_v2.py", "-a", "127.0.0.1", "-p", str(port)]
    return subprocess.Popen(args, cwd=directory, shell=False, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def stop_owned(app):
    proc = getattr(app.state, "local_voice_process", None)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)


async def ensure_local(request, options, *, starting=None, timeout=60):
    """Join a pending start without cancelling it when one utterance is stopped.

    Return False for unmanaged endpoints. Never launch an executable supplied
    by a preview, a profile override, a remote client or a different origin.
    """
    host, port = endpoint(options)
    if host not in LOCAL or not local_request(request):
        return False
    app = request.scope["app"]
    saved = app.state.config.tts_config.get("gpt_sovits") or {}
    if (host, port) != endpoint(saved):
        return False
    if not hasattr(app.state, "local_voice_lock"):
        app.state.local_voice_lock = asyncio.Lock()
    async with app.state.local_voice_lock:
        if await asyncio.to_thread(listening, port):
            return True
        directory = bundle_dir(saved)
        if not directory:
            return False
        proc = getattr(app.state, "local_voice_process", None)
        if not proc or proc.poll() is not None:
            try:
                proc = spawn_bundle(app.state.config, directory)
            except (ValueError, OSError, yaml.YAMLError) as exc:
                logger.warning("Local speech launch failed (%s)", type(exc).__name__)
                raise VoiceStartupError("voice_start_failed") from exc
            app.state.local_voice_process = proc
            app.state.local_voice_port = port
        elif app.state.local_voice_port != port:
            raise VoiceStartupError("voice_port_changed")
    if starting is not None:
        await starting()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await asyncio.to_thread(listening, port):
            return True
        if proc.poll() is not None:
            logger.warning("Local speech process exited with code %s", proc.returncode)
            raise VoiceStartupError("voice_start_failed")
        await asyncio.sleep(.5)
    raise VoiceStartupError("voice_start_timeout")
