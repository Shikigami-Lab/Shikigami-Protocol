"""Source attribution for independently editable prose and address forms."""
from copy import deepcopy

_TEXT = ("self", "anchor", "content", "core_anchor", "base_prompt", "style_constraint")


def _units(fields):
    for key in _TEXT:
        for line in fields.get(key, "").splitlines(keepends=True):
            yield key, line
    for item in (fields.get("address_forms") or {}).get("forms", ()):
        yield "forms", item


def _same(left, right):
    # Appending a paragraph adds a newline to the previously final line.
    return left == right or (isinstance(left, str) and isinstance(right, str)
                             and left.rstrip("\r\n") == right.rstrip("\r\n"))


def _sources(draft):
    refs = draft["refs"]
    parts = draft.get("parts")
    for i, (key, value) in enumerate(_units(draft["fields"])):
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


def attribute(prior, draft, evidence, *, lines=None, forms=None):
    """Carry unchanged units forward. Manual additions have no generated sources."""
    previous = list(_sources(prior))
    groups = []
    for key, value in _units(draft["fields"]):
        same = next((refs for k, v, refs in previous if k == key and _same(v, value)), None)
        if key != "forms" and not value.strip():
            groups.append([])
        elif same is not None:
            groups.append(same)
        elif key == "forms":
            groups.append((forms or {}).get((value.get("direction"), value["form"]), evidence))
        else:
            sources = list((lines or {}).get(value.strip(), evidence))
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
    for i, (key, value, refs) in enumerate(units):
        if refs and i not in valid:
            continue
        if key == "forms":
            fields["address_forms"]["forms"].append(value)
        else:
            fields[key] += value
        groups.append(refs)
    if "address_forms" in fields and not (fields["address_forms"].get("forms") or fields["address_forms"].get("stopped")):
        del fields["address_forms"]
    _bind(result, groups)
    return result
