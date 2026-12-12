"""Import history from a portable JSONL file (one record per line):

    {"table": "daily",   "row": {"source": "garmin", "date": "2024-05-01", "steps": 9000, ...}}
    {"table": "sleep",   "row": {"source": "garmin", "date": "2024-05-01", "sleep_s": 26000, ...}}
    {"table": "hrv",     "row": {...}}
    {"table": "workout", "row": {"source": "garmin", "source_id": "123", "start_local": "...", ...}}
    {"table": "body",    "row": {"source": "garmin", "ts": "...", "date": "...", "weight_kg": 74.5}}

Columns are the store's own (see store.SCHEMA); unknown keys are ignored. This is the
format used to migrate history out of another service (e.g. athletedata) before cancelling.
"""

from __future__ import annotations

import json
from pathlib import Path

from .store import KEYS, Store


def import_jsonl(store: Store, path: Path | str) -> dict[str, int]:
    counts: dict[str, int] = {}
    batches: dict[str, list[dict]] = {}
    bad = 0
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                table, row = rec["table"], rec["row"]
            except (ValueError, KeyError, TypeError):
                bad += 1
                continue
            if table not in KEYS or any(row.get(k) in (None, "") for k in KEYS[table]):
                bad += 1
                continue
            if table == "workout" and not row.get("date") and row.get("start_local"):
                row["date"] = str(row["start_local"])[:10]
            batches.setdefault(table, []).append(row)
    for table, rows in batches.items():
        counts[table] = store.upsert(table, rows)
    if bad:
        counts["skipped_lines"] = bad
    return counts
