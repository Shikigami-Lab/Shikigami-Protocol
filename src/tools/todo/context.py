"""A shared prompt allowance for complete todo entries. Full records stay in todo_list."""
import json

from src.memory.extraction_batches import MAX_SLICE_CHARS


def prompt_rows(rows):
    remaining = MAX_SLICE_CHARS
    for row in rows:
        cost = len(json.dumps(row, ensure_ascii=False)) + 2
        if cost > remaining:
            continue
        remaining -= cost
        yield row
