"""Compact, explicitly sampled waveform views. Raw observations stay untouched."""
from collections import Counter
from copy import deepcopy


def summarize_wave(raw, *, failure_time=None):
    result = deepcopy(raw)
    rows = raw.get("rows", [])
    keys = list(dict.fromkeys(k for row in rows for k in row if k != "t"))
    counts = {k: Counter(row.get(k) for row in rows) for k in keys}
    changes = {k: sum(a.get(k) != b.get(k) for a, b in zip(rows, rows[1:])) for k in keys}
    indexes = set()
    if rows:
        indexes = {0, len(rows) - 1}
        if failure_time is not None:
            nearest = min(range(len(rows)), key=lambda i: abs(rows[i]["t"] - failure_time))
            indexes.update(i for i in (nearest - 1, nearest, nearest + 1) if 0 <= i < len(rows))
        # Rare values/low-frequency changes precede busy clocks. Both sides of
        # each selected transition are kept, so a one-sample pulse remains visible.
        events = []
        for i in range(1, len(rows)):
            changed = [k for k in keys if rows[i].get(k) != rows[i - 1].get(k)]
            if changed:
                rank = min((min(counts[k][rows[i].get(k)], counts[k][rows[i - 1].get(k)]), changes[k]) for k in changed)
                events.append((rank, i))
        for _, i in sorted(events):
            proposed = indexes | {i - 1, i}
            if len(proposed) <= 12:
                indexes = proposed
        for i in range(len(rows)):
            if len(indexes) >= 12:
                break
            indexes.add(i)
    columns = ["t", *keys]
    result.update(columns=columns, rows=[[rows[i].get(k) for k in columns] for i in sorted(indexes)],
        row_encoding="columns", displayed_row_count=len(indexes), omitted_row_count=len(rows) - len(indexes),
        summary_truncated=len(indexes) < len(rows),
        signal_summary={k: {"first": rows[0].get(k), "last": rows[-1].get(k), "observed_changes": changes[k]} for k in keys},
        summary_basis={"scope": "returned_rows", "returned_row_count": len(rows),
                       "source_truncated": bool(raw.get("truncated")),
                       "observed_time_range": [rows[0]["t"], rows[-1]["t"]] if rows else None},
        expand_hint='Use read_wave_observation(observation_id, offset, limit), or repeat with detail="full". '
                    'Pages cover stored query rows only; source_truncated requires a narrower/new time query.')
    return result
