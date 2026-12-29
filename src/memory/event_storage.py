"""Store optional per-fact metadata in the state carried by legacy writers."""
import hashlib
import json


def _fingerprint(row):
    fields = (row.get("id"), row.get("content"), row.get("event_date"), row.get("event_status"),
              row.get("subject", "user"), row.get("evidence", []), row.get("kind"))
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def encode(rows, state):
    metadata = {}
    for row in rows:
        if row.get("timeline") or row.get("change_type"):
            metadata[row["id"]] = dict(version=_fingerprint(row), timeline=row.pop("timeline", {}),
                                       change_type=row.pop("change_type", ""))
    if metadata:
        return {**state, "event_details": metadata}
    return state


def decode(rows, state):
    metadata = state.pop("event_details", {})
    if not isinstance(metadata, dict):
        return
    for row in rows:
        saved = metadata.get(row.get("id"))
        if not isinstance(saved, dict) or saved.get("version") != _fingerprint(row):
            continue
        event = saved.get("timeline")
        if isinstance(event, dict) and isinstance(event.get("topic"), str):
            # A manually assigned topic does not require a structured event.
            row["timeline"] = {"topic": event["topic"]}
            metrics = event.get("metrics")
            if all(isinstance(event.get(k), str) for k in ("id", "activity")) and isinstance(metrics, list) and all(
                isinstance(m,dict) and isinstance(m.get("name"),str) and isinstance(m.get("unit"),str)
                and type(m.get("value")) in (int,float) for m in metrics
            ):
                row["timeline"] = event
        if saved.get("change_type") in ("change","progress","correction"):
            row["change_type"] = saved["change_type"]
