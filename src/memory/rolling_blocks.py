"""Plan bounded, independently repairable rolling-summary inputs."""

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
        label = ("用户" if row["role"] == "user" else row.get("sender") or persona_name)[:200] + ": "
        room = remaining - len(label) - bool(parts)
        if room <= 0:
            break
        digest = message_hash(content)
        start = offset["offset"] if (offset.get("id") == row["id"] and offset.get("content_hash") == digest) else 0
        end = min(len(content), start + room)
        remaining -= len(label) + end - start + bool(parts)
        parts.append(label + content[start:end])
        originals.append(row)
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


def combine(data, blocks, max_chars, max_input):
    """Use a single prompt segment. Only request synthesis when concatenation won't fit."""
    if any(b["dirty"] for b in blocks):
        return None
    texts = [b["text"] for b in blocks if b["text"]]
    joined = "\n".join(texts)
    if len(joined) <= max_chars:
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
    # Always consume at least one (bounded) digest, including after config changes.
    while end < len(texts) and (end == start or size + len(texts[end]) <= max_input):
        size += len(texts[end]) + 1
        end += 1
    return fold.get("text", ""), "\n".join(texts[start:end]), end, len(texts)
