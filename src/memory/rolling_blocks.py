"""Plan bounded, independently repairable rolling-summary inputs."""

from src.utils.memory_time import source_time

from .extraction_batches import is_memory_turn, message_hash


def load_blocks(data):
    if "blocks" in data:
        return data["blocks"]
    covered = data.get("covered_up_to_id", 0)
    pending = data.get("pending_message")
    if not covered and not pending:
        return []
    # A valid pre-upgrade summary is an opaque checkpoint. Do not replay it.
    return [dict(first=1, last=pending["id"] if pending else covered, text=data.get("summary", ""),
                 cursor=covered, pending=pending, dirty=bool(pending), legacy=True)]


def next_input(store, blocks, covered, target, max_input, persona_name):
    """Return one source span. Existing dirty ranges keep their original boundaries."""
    block = next((b for b in blocks if b["dirty"]), None)
    if block is None:
        rows = store.rolling_batch_after(covered, target)
        if not rows:
            return None
        block = dict(first=rows[0]["id"], last=rows[-1]["id"], cursor=covered,
                     dirty=True, pending=None, text="")
        blocks.append(block)
    elif block.get("legacy"):
        # No trustworthy start ID for old versions. Never cross a reset
        # boundary to recreate an opaque checkpoint.
        rows = store.rolling_batch_after(block["cursor"], block["last"])
    else:
        rows = store.rolling_range(block["cursor"] + 1, block["last"])

    parts, originals = [], []
    remaining = max_input
    offset = block.get("pending") or {}
    block["pending"] = None
    for row in rows:
        content = row.get("content", "")
        if not is_memory_turn(row) or not content:
            block["cursor"] = row["id"]
            continue
        stamp = source_time(row.get("timestamp"))
        speaker = ("用户" if row["role"] == "user" else row.get("sender") or persona_name)[:200]
        label = f"[{stamp}] {speaker}: "
        room = remaining - len(label) - bool(parts)
        if room <= 0:
            break
        digest = message_hash(content)
        start = offset["offset"] if (offset.get("id") == row["id"] and offset.get("content_hash") == digest) else 0
        end = min(len(content), start + room)
        remaining -= len(label) + end - start + bool(parts)
        parts.append(label + content[start:end])
        originals.append(row)
        if stamp != "unknown" and not block.get("legacy"):
            day = stamp[:10]
            block["start_day"] = min(block.get("start_day", day), day)
            block["end_day"] = max(block.get("end_day", day), day)
        if end < len(content):
            block["pending"] = dict(id=row["id"], offset=end, content_hash=digest)
            break
        block["cursor"] = row["id"]
    else:
        # A contiguous ID range can have holes after deletion.
        if len(rows) < 256:
            block["cursor"] = block["last"]
    block["dirty"] = block["cursor"] < block["last"]
    return block, "\n".join(parts), originals


def day_span(blocks, store=None, *, describe=False):
    """Recover missing endpoint dates for older blocks, never from the refresh time."""
    if not blocks:
        return ""

    def endpoint(block, field, key):
        if block.get(field):
            return block[field]
        if store is None or block.get("dirty") or (key == "first" and block.get("legacy")):
            return None
        row = store.get_memory_source_message(block[key])
        stamp = source_time((row or {}).get("timestamp"))
        return stamp[:10] if stamp != "unknown" else None

    start = endpoint(blocks[0], "start_day", "first")
    end = endpoint(blocks[-1], "end_day", "last")
    if not end or (start and start > end):
        return ""
    if not start:
        return f"截至 {end}，起点未知" if describe else f"≤ {end}"
    span = start if start == end else f"{start} – {end}"
    return f"日期 {span}" if describe else span


def dated_digest(text, blocks, store=None):
    span = day_span(blocks, store)
    return f"[{span}]\n{text}" if span and text else text


def combine(data, blocks, max_chars, max_input, store=None):
    """Use a single prompt segment. Only request synthesis when concatenation won't fit."""
    if any(b["dirty"] for b in blocks):
        return None
    sources = [b for b in blocks if b["text"]]
    texts = [dated_digest(b["text"], [b]) for b in sources]
    joined = "\n".join(texts)
    # A complete response is never sliced or sent back for a second pass by itself.
    if len(sources) <= 1 or len(joined) <= max_chars:
        if len(sources) == 1:
            joined = sources[0]["text"]
        data.update(summary=joined, merge_pending=False)
        data.pop("fold", None)
        return None
    # A saved reduction cursor makes even a large rebuild resumable. Only
    # independent digests, never original chat or an invalidated aggregate.
    fold = data.get("fold") or {}
    start = fold.get("count", 0)
    end = start
    size = 0
    # A digest may itself be longer than a small configured raw-text budget.
    # Always consume at least one whole digest, including after config changes.
    while end < len(texts) and (end == start or size + len(texts[end]) <= max_input):
        size += len(texts[end]) + 1
        end += 1
    previous = dated_digest(fold.get("text", ""), sources[:start], store)
    return previous, "\n".join(texts[start:end]), end, len(texts)
