"""vlm.py — Vision Language Model endpoints

POST /vlm
    Describe a screenshot using a vision-capable LLM.
    Accepts base64-encoded image; returns plain-text description.
    Used in two scenarios:
      - Chat: user attaches screenshot before sending a message (source="chat")
      - ASE: heartbeat_speak requests a screenshot before proactive speech (source="ase")

POST /sessions/{session_id}/screenshot
    Frontend uploads a screenshot for ASE to read.
    Stores base64 in session.last_screenshot_b64 (in-memory, no persistence).
"""
import base64
import binascii
from src.usage.context import attributed
import logging
import time
import traceback
from string import Template

from src.config.prompt_loader import get_prompt
from src.llm.openai_compat import _normalize_base_url

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.utils.debug_logger import (
    log_error,
    log_vlm_error,
    log_vlm_request,
    log_vlm_result,
    log_vlm_screenshot_upload,
    log_secondary_llm_call,
    log_secondary_llm_response,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class VlmRequest(BaseModel):
    session_id: str = ""
    image_b64: str          # base64-encoded image (no data: URI prefix needed)
    source: str = "chat"    # "chat" | "ase"
    image_type: str = "screenshot"  # "screenshot" | "upload" — only for source="chat"; screenshot=屏幕截图, upload=用户上传的任意图片


class ScreenshotUploadRequest(BaseModel):
    image_b64: str
    capture_id: str = ""
    triggered_by: str = "user"   # "user" | "ase"


@router.get("/sessions/{session_id}/screen-status")
async def screen_status(session_id: str, request: Request, details: bool = False):
    """Read-only: never capture, query the foreground window, or invoke a provider."""
    from src.core.screen_observation import observer
    headers = {"Cache-Control": "no-store"}
    if not request.client or request.client.host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return JSONResponse({"state": "local_only"}, headers=headers)
    session = request.app.state.session_manager.get_current()
    if not session or session.id != session_id or session.profile_id != session_id:
        return JSONResponse({"state": "inactive"}, headers=headers)
    data = observer(request.app).status(session, details)
    return JSONResponse(data, headers=headers)


@router.post("/vlm")
async def describe_image(body: VlmRequest, request: Request):
    """Describe a screenshot image using the configured vision LLM.

    Returns {"description": "..."} or {"description": "", "error": "..."}.
    If vlm.enabled=false, returns {"description": ""} immediately.
    """
    config = request.app.state.config
    vlm_cfg = config.get_vlm_config()

    if not vlm_cfg.get("enabled"):
        logger.debug("[VLM] vlm.enabled=false, returning empty description")
        return {"description": ""}

    preset_name = vlm_cfg.get("model_preset", "Gemini-3.0")
    # 特殊值："__none__"=不使用 VLM；"__active__"=使用激活聊天模型
    if preset_name == "__none__":
        logger.debug("[VLM] model_preset='__none__', returning empty description")
        return {"description": ""}
    preset = config.get_vlm_model_preset()
    if not preset or not preset.get("api_key"):
        return JSONResponse(
            status_code=503,
            content={"description": "", "error": "VLM preset not configured or missing api_key"},
        )

    model = preset.get("model", "gemini-2.5-flash")
    # Rough byte-size estimate (base64 overhead ~33%)
    image_bytes = len(body.image_b64) * 3 // 4

    log_vlm_request(
        session_id=body.session_id,
        source=body.source,
        image_bytes=image_bytes,
        model=model,
    )

    image_type = body.image_type if body.source == "chat" else "screenshot"
    t0 = time.time()
    try:
        from src.usage.context import diagnostic_scope
        with diagnostic_scope(body.source == "ase"):
            description = await _call_vlm(preset, body.image_b64, session_id=body.session_id, image_type=image_type)
        duration_ms = int((time.time() - t0) * 1000)
        log_vlm_result(
            session_id=body.session_id,
            source=body.source,
            description_len=len(description),
            description_preview=description,
            duration_ms=duration_ms,
        )
        logger.debug("[VLM] description ready (source=%s, %d chars, %dms)",
                     body.source, len(description), duration_ms)
        return {"description": description}
    except Exception as e:
        logger.error("[VLM] describe_image error: %s", e)
        log_vlm_error(session_id=body.session_id, source=body.source, error=str(e))
        log_error("vlm", str(e), {"session_id": body.session_id, "source": body.source}, traceback_str=traceback.format_exc())
        return JSONResponse(
            status_code=503,
            content={"description": "", "error": str(e)},
        )


@router.post("/sessions/{session_id}/screenshot")
async def upload_screenshot(session_id: str, body: ScreenshotUploadRequest,
                            request: Request):
    """Frontend uploads a base64 screenshot for ASE to read.

    The screenshot is stored in session.last_screenshot_b64 (in-memory).
    ASE will read it after waiting ase_wait_seconds.
    """
    sm = request.app.state.session_manager
    session = sm.get_by_id(session_id)
    if session is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "session not found"})

    if body.triggered_by == "ase":
        from src.core.screen_observation import screen_mode
        if sm.get_current() is not session or screen_mode(request.app) != "legacy":
            return JSONResponse(status_code=409, content={"ok": False})
    if body.capture_id or body.triggered_by == "foreground":
        from src.core.screen_observation import observer
        if (request.client is None or request.client.host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
                or not observer(request.app).accept(session, body.capture_id, body.image_b64)):
            return JSONResponse(status_code=409, content={"ok": False})
        return {"ok": True}
    session.last_screenshot_b64 = body.image_b64
    image_bytes = len(body.image_b64) * 3 // 4

    log_vlm_screenshot_upload(
        session_id=session_id,
        image_bytes=image_bytes,
        triggered_by=body.triggered_by,
    )
    logger.debug("[VLM] screenshot uploaded session=%s triggered_by=%s size~%d bytes",
                 session_id, body.triggered_by, image_bytes)
    return {"ok": True}


def _screen_prompt(ocr_prefix: str) -> str:
    """Prompt for screen screenshot: 应用/窗口、画面内容、用户活动、屏幕文字谨慎识别。"""
    return ocr_prefix + get_prompt("vlm.screenshot")


def _upload_image_prompt() -> str:
    """Prompt for user-uploaded image: 通用图片描述，不假定是屏幕。"""
    return get_prompt("vlm.upload_image")


@attributed("vision", lambda preset, image_b64, session_id="", *a, **kw: session_id)
async def _call_vlm(
    preset: dict,
    image_b64: str,
    session_id: str = "",
    ocr_text: str = "",
    image_type: str = "screenshot",
    automatic: bool = False,
) -> str:
    """Call the vision-capable model to describe the image.

    image_type: "screenshot" = 屏幕截图（应用/窗口/用户活动/文字谨慎）；"upload" = 用户上传的任意图片（通用描述）。
    The provider is selected explicitly. A failed request never switches gateways.
    """
    if automatic:
        from src.usage.context import exclude_diagnostics
        exclude_diagnostics()
    ptype = (preset.get("type") or "openai_compat").strip()
    model = preset.get("model", "gemini-2.5-flash")
    try:
        image = base64.b64decode(image_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Invalid base64 image") from exc
    if not image:
        raise ValueError("Empty image")
    mime = "image/jpeg"
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        mime = "image/webp"
    elif image.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"

    _ocr_prefix = ""
    if ocr_text and ocr_text.strip():
        _ocr_prefix = Template(get_prompt(
            "vlm.ocr_prefix",
            default="以下为 OCR 识别的屏幕文字（供参考，涉及具体字句请以之为准）：\n$ocr_text\n\n",
        )).safe_substitute(ocr_text=ocr_text.strip())

    if image_type == "upload":
        _text_prompt = _upload_image_prompt()
    else:
        _text_prompt = _screen_prompt(_ocr_prefix)

    limit = preset.get("max_tokens")
    token_options = {"max_tokens": int(limit)} if limit is not None else {}

    # Log call — skip the base64 image block to avoid huge log entries
    _log_messages = [{"role": "user", "content": f"[image ~{len(image_b64)*3//4} bytes, {mime}] {_text_prompt}"}]
    log_secondary_llm_call(
        role="vlm",
        messages=_log_messages,
        model=model,
        gen_kwargs=token_options,
        session_id=session_id,
    )

    _t0 = time.time()
    if ptype == "gemini":
        from src.llm.gemini_native import GeminiNativeProvider

        provider = GeminiNativeProvider(**({**preset, "single_attempt": True} if automatic else preset))
        description = await provider.describe_image(image, mime, _text_prompt, **token_options)
    else:
        from openai import AsyncOpenAI
        from src.llm.openai_compat import _HttpClient
        from src.usage.recorder import observe_retry, send

        client = AsyncOpenAI(
            http_client=_HttpClient(event_hooks={"request":[observe_retry]}),
            api_key=preset.get("api_key", "sk-placeholder"),
            base_url=_normalize_base_url(preset.get("base_url")) or None,
            **({"max_retries": 0} if automatic else {}),
        )
        messages = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
            {"type": "text", "text": _text_prompt},
        ]}]
        try:
            from src.usage.recorder import attempt
            with attempt(model, "vision") as meter:
                result = await send(meter, client.chat.completions.create(
                    model=model, messages=messages, stream=False, **token_options,
                ))
                meter.observe(result)
                description = result.choices[0].message.content.strip()
        finally:
            if automatic:
                await client.close()
    log_secondary_llm_response(
        role="vlm",
        response="[screen description omitted]" if automatic else description,
        model=model,
        session_id=session_id,
        duration_ms=int((time.time() - _t0) * 1000),
    )
    return description
