"""Source attribution for independently editable prose and address forms."""
from copy import deepcopy

_TEXT = ("self", "anchor", "content", "core_anchor", "base_prompt", "style_constraint")


def _units(fields, lengths=None):
    for key in _TEXT:
        if key == "self" and lengths is not None:
            start = 0
            for size in lengths:
                yield key, fields[key][start:start + size]
                start += size
            continue
        for line in fields.get(key, "").splitlines(keepends=True):
            yield key, line
    for item in (fields.get("address_forms") or {}).get("forms", ()):
        yield "forms", item


def _same(left, right):
    # Appending a paragraph adds a newline to the previously final line.
    return left == right or (isinstance(left, str) and isinstance(right, str)
                             and left.strip("\r\n") == right.strip("\r\n"))


def _sources(draft):
    refs = draft["refs"]
    parts = draft.get("parts")
    for i, (key, value) in enumerate(_units(draft["fields"], draft.get("self_lengths"))):
        yield key, value, refs if parts is None else [refs[j] for j in parts[i]]


def _bind(draft, groups):
    refs, parts = [], []
    for group in groups:
        indices = []
        for ref in group:
            if ref not in refs:
                refs.append(ref)
            indices.append(refs.index(ref))
        parts.append(indices)
    draft.update(refs=refs, parts=parts)


def edited_body(prior, draft, changes, evidence):
    """Carry the sources of untouched ranges through an exact replace or insertion."""
    body = prior["fields"]["self"]
    old, rest = [], []
    offset = 0
    for key, value, refs in _sources(prior):
        if key == "self":
            old.append((offset, offset + len(value), refs))
            offset += len(value)
        else:
            rest.append(refs)
    pieces = []

    def copy(start, stop):
        for left, right, refs in old:
            if left < stop and right > start:
                pieces.append((body[max(left, start):min(right, stop)], refs))

    offset = 0
    for start, end, text in changes:
        copy(offset, start)
        sources = list(evidence)
        for left, right, refs in old:
            if left < end and start < right and refs:
                carried = body[max(start, left):min(end, right)].strip()
                if carried and carried in text:
                    sources.extend(ref for ref in refs if ref not in sources)
        pieces.append((text, sources))
        offset = end
    copy(offset, len(body))
    draft["fields"]["self"] = "".join(text for text, _ in pieces)
    draft["self_lengths"] = [len(text) for text, _ in pieces]
    _bind(draft, [refs for _, refs in pieces] + rest)


def attribute(prior, draft, evidence, *, lines=None, forms=None):
    """Carry unchanged units forward. Manual additions have no generated sources."""
    previous = list(_sources(prior))
    groups = []
    if draft["fields"].get("self") != prior["fields"].get("self"):
        # A manual edit can change one sentence inside a line containing several
        # independent AI edits. Keep the boundaries of intact cited passages.
        text = draft["fields"].get("self", "")
        offsets = {0, len(text)}
        next_at = {}
        for key, passage, refs in previous:
            if key != "self" or not refs:
                continue
            passage = passage.strip("\r\n")
            if not passage:
                continue
            # Paragraphs may move. Only repeated identical passages share a cursor.
            start = text.find(passage, next_at.get(passage, 0))
            if start >= 0:
                next_at[passage] = start + len(passage)
                offsets.update((start, next_at[passage]))
        boundaries = sorted(offsets)
        draft["self_lengths"] = [b - a for a, b in zip(boundaries, boundaries[1:])]
    line = 0
    for key, value in _units(draft["fields"], draft.get("self_lengths")):
        same = None
        for index, (k, v, refs) in enumerate(previous):
            if k == key and _same(v, value):
                same = refs
                previous.pop(index)
                break
        if key == "content" and value.strip():
            line += 1
        if key != "forms" and not value.strip():
            groups.append([])
        elif same is not None:
            groups.append(same)
        elif key == "forms":
            groups.append((forms or {}).get((value.get("direction"), value["form"]), evidence))
        else:
            sources = list((lines or {}).get(line, evidence))
            # A verbatim passage remains tied to its sources when a model
            # expands it on the same line.
            if evidence:
                for k, old, refs in previous:
                    if k == key and old.strip() and old.strip() in value:
                        sources.extend(r for r in refs if r not in sources)
            groups.append(sources)
    _bind(draft, groups)


def inherit_history(draft, ancestors):
    """Use only uninterrupted, identical passages. Older texts have no line citations."""
    if "parts" in draft or not draft["refs"]:
        return draft
    units = list(_units(draft["fields"]))
    unresolved = set(range(len(units)))
    groups = [draft["refs"]] * len(units)
    for prior in ancestors:
        previous = list(_sources(prior))
        for index in tuple(unresolved):
            key, value = units[index]
            refs = next((refs for k, v, refs in previous if k == key and _same(v, value)), None)
            if refs is None or any(r not in groups[index] for r in refs):
                unresolved.remove(index)
            else:
                groups[index] = refs
        if not unresolved or "parts" in prior:
            break
    result = dict(draft)
    _bind(result, groups)
    return result


def project(draft, verify):
    """Remove only unsupported units. Never publish withdrawn drafts' commentary."""
    if "parts" not in draft or not verify:
        return None
    units = list(_sources(draft))
    valid = verify({i: refs for i, (_, _, refs) in enumerate(units) if refs})
    result = deepcopy(draft)
    for key in ("independent", "account", "let_go"):
        result.pop(key, None)
    fields = result["fields"]
    for key in _TEXT:
        if key in fields:
            fields[key] = ""
    if "address_forms" in fields:
        fields["address_forms"]["forms"] = []
    groups = []
    if "self_lengths" in result:
        result["self_lengths"] = []
    for i, (key, value, refs) in enumerate(units):
        if refs and i not in valid:
            continue
        if key == "forms":
            fields["address_forms"]["forms"].append(value)
        else:
            fields[key] += value
            if key == "self" and "self_lengths" in result:
                result["self_lengths"].append(len(value))
        groups.append(refs)
    if "address_forms" in fields and not (fields["address_forms"].get("forms") or fields["address_forms"].get("stopped")):
        del fields["address_forms"]
    _bind(result, groups)
    return result
