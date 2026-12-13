"""The unified data layer: one SQLite file, the same tables for every source.

Every row carries `source` ("garmin", "apple_health", ...). Writing the same record from
the same source again overwrites it (upsert), so re-syncing is always safe. Reads merge
sources: for each day/field the first non-empty value in `source_priority` wins, and
the same workout recorded by two sources is returned once.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS daily (
  source TEXT NOT NULL, date TEXT NOT NULL,
  steps INTEGER, distance_m REAL, calories_total REAL, calories_active REAL,
  resting_hr REAL, min_hr REAL, max_hr REAL, avg_stress REAL, max_stress REAL,
  body_battery_high REAL, body_battery_low REAL, body_battery_now REAL,
  intensity_min_moderate REAL, intensity_min_vigorous REAL, floors_up REAL,
  avg_spo2 REAL, lowest_spo2 REAL, avg_respiration REAL,
  updated_at REAL NOT NULL, PRIMARY KEY (source, date));
CREATE TABLE IF NOT EXISTS sleep (
  source TEXT NOT NULL, date TEXT NOT NULL,
  bedtime TEXT, wake_time TEXT, sleep_s REAL, deep_s REAL, light_s REAL, rem_s REAL, awake_s REAL,
  score REAL, quality TEXT, hrv_avg REAL, resting_hr REAL, avg_respiration REAL, avg_spo2 REAL,
  avg_sleep_stress REAL, body_battery_change REAL,
  updated_at REAL NOT NULL, PRIMARY KEY (source, date));
CREATE TABLE IF NOT EXISTS hrv (
  source TEXT NOT NULL, date TEXT NOT NULL,
  last_night_avg REAL, last_night_5min_high REAL, weekly_avg REAL,
  baseline_low REAL, baseline_high REAL, status TEXT,
  updated_at REAL NOT NULL, PRIMARY KEY (source, date));
CREATE TABLE IF NOT EXISTS workout (
  source TEXT NOT NULL, source_id TEXT NOT NULL,
  type TEXT, name TEXT, start_local TEXT, date TEXT, duration_s REAL, moving_s REAL, distance_m REAL,
  avg_hr REAL, max_hr REAL, calories REAL, training_load REAL, aerobic_te REAL, anaerobic_te REAL,
  elevation_gain_m REAL, avg_speed_mps REAL, hr_zones_s TEXT, extra TEXT,
  updated_at REAL NOT NULL, PRIMARY KEY (source, source_id));
CREATE INDEX IF NOT EXISTS workout_date ON workout(date);
CREATE TABLE IF NOT EXISTS body (
  source TEXT NOT NULL, ts TEXT NOT NULL, date TEXT NOT NULL,
  weight_kg REAL, body_fat_pct REAL, muscle_mass_kg REAL, bone_mass_kg REAL, bmi REAL, body_water_pct REAL,
  updated_at REAL NOT NULL, PRIMARY KEY (source, ts));
CREATE TABLE IF NOT EXISTS sample (
  source TEXT NOT NULL, metric TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
  PRIMARY KEY (source, metric, ts));
CREATE TABLE IF NOT EXISTS raw (
  source TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, fetched_at REAL NOT NULL, json TEXT NOT NULL,
  PRIMARY KEY (source, kind, key));
CREATE TABLE IF NOT EXISTS sync_state (
  source TEXT NOT NULL, key TEXT NOT NULL, value TEXT, updated_at REAL NOT NULL,
  PRIMARY KEY (source, key));
"""

TABLE_COLUMNS: dict[str, list[str]] = {}
KEYS = {"daily": ["source", "date"], "sleep": ["source", "date"], "hrv": ["source", "date"],
        "workout": ["source", "source_id"], "body": ["source", "ts"]}


class Store:
    def __init__(self, path: Path | str, source_priority: list[str] | None = None):
        self.path = str(path)
        self.priority = source_priority or ["garmin", "apple_health"]
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            for t in KEYS:
                TABLE_COLUMNS[t] = [r[1] for r in self._conn.execute(f"PRAGMA table_info({t})")]
        try:
            Path(self.path).chmod(0o600)
        except OSError:
            pass

    # ------------------------------------------------------------ writes
    def upsert(self, table: str, rows: Iterable[dict]) -> int:
        cols_all = TABLE_COLUMNS[table]
        n = 0
        now = time.time()
        with self._lock, self._conn:
            for row in rows:
                row = {k: v for k, v in row.items() if k in cols_all}
                row["updated_at"] = now
                for k in ("hr_zones_s", "extra"):
                    if k in row and not isinstance(row[k], (str, type(None))):
                        row[k] = json.dumps(row[k])
                cols = list(row)
                keys = KEYS[table]
                # merge: a later write never erases a field with NULL
                updates = ", ".join(f"{c}=COALESCE(excluded.{c}, {table}.{c})" for c in cols if c not in keys)
                self._conn.execute(
                    f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                    f"ON CONFLICT({','.join(keys)}) DO UPDATE SET {updates}",
                    [row[c] for c in cols],
                )
                n += 1
        return n

    def remove_workouts_not_in(self, source: str, start: str, end: str, keep_ids: set[str]) -> list[str]:
        """Delete this source's workouts dated start..end whose id is not in keep_ids (the
        source no longer has them: deleted or merged by the user). Returns the removed ids."""
        with self._lock, self._conn:
            ids = [r[0] for r in self._conn.execute(
                "SELECT source_id FROM workout WHERE source=? AND date BETWEEN ? AND ?", (source, start, end))]
            gone = [i for i in ids if i not in keep_ids]
            for i in gone:
                self._conn.execute("DELETE FROM workout WHERE source=? AND source_id=?", (source, i))
                self._conn.execute("DELETE FROM raw WHERE source=? AND kind='activity' AND key=?", (source, i))
        return gone

    def put_samples(self, source: str, metric: str, points: Iterable[tuple[int, float]]) -> int:
        pts = [(source, metric, int(ts), float(v)) for ts, v in points if v is not None]
        with self._lock, self._conn:
            self._conn.executemany("INSERT OR REPLACE INTO sample VALUES (?,?,?,?)", pts)
        return len(pts)

    def put_raw(self, source: str, kind: str, key: str, data: Any) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO raw VALUES (?,?,?,?,?)",
                               (source, kind, key, time.time(), json.dumps(data, default=str)))

    def set_state(self, source: str, key: str, value: Any) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO sync_state VALUES (?,?,?,?)",
                               (source, key, json.dumps(value, default=str), time.time()))

    def get_state(self, source: str, key: str, default: Any = None) -> Any:
        with self._lock:
            r = self._conn.execute("SELECT value FROM sync_state WHERE source=? AND key=?", (source, key)).fetchone()
        return json.loads(r["value"]) if r else default

    # ------------------------------------------------------------ reads
    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args)]

    def _rank(self, source: str) -> int:
        return self.priority.index(source) if source in self.priority else len(self.priority)

    def merged_by_date(self, table: str, start: str, end: str, source: str | None = None) -> dict[str, dict]:
        """{date: row} where each field comes from the highest-priority source that has it.
        `_sources` records which source supplied which field."""
        q = f"SELECT * FROM {table} WHERE date BETWEEN ? AND ?"
        args: tuple = (start, end)
        if source:
            q += " AND source=?"
            args += (source,)
        out: dict[str, dict] = {}
        for r in sorted(self._rows(q, args), key=lambda r: self._rank(r["source"])):
            d = r["date"]
            cur = out.setdefault(d, {"date": d, "_sources": {}})
            for k, v in r.items():
                if k in ("source", "date", "updated_at") or v is None:
                    continue
                if cur.get(k) is None:
                    cur[k] = v
                    cur["_sources"][k] = r["source"]
        for row in out.values():
            srcs = set(row.pop("_sources").values())
            row["sources"] = sorted(srcs, key=self._rank)
        return out

    def workouts(self, start: str, end: str, source: str | None = None, include_duplicates: bool = False) -> list[dict]:
        q = "SELECT * FROM workout WHERE date BETWEEN ? AND ?"
        args: tuple = (start, end)
        if source:
            q += " AND source=?"
            args += (source,)
        rows = self._rows(q + " ORDER BY start_local", args)
        for r in rows:
            for k in ("hr_zones_s", "extra"):
                if r.get(k):
                    try:
                        r[k] = json.loads(r[k])
                    except ValueError:
                        pass
        return rows if include_duplicates else dedupe_workouts(rows, self._rank)

    def workout(self, source: str, source_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM workout WHERE source=? AND source_id=?", (source, source_id))
        return rows[0] if rows else None

    def body(self, start: str, end: str) -> list[dict]:
        return self._rows("SELECT * FROM body WHERE date BETWEEN ? AND ? ORDER BY ts", (start, end))

    def samples(self, metric: str, start_ts: int, end_ts: int, source: str | None = None) -> list[tuple[int, float]]:
        q = "SELECT ts, value, source FROM sample WHERE metric=? AND ts BETWEEN ? AND ?"
        rows = self._rows(q + " ORDER BY ts", (metric, start_ts, end_ts))
        if source:
            rows = [r for r in rows if r["source"] == source]
        elif rows:  # one source per metric: the highest-priority one that has data
            best = min({r["source"] for r in rows}, key=self._rank)
            rows = [r for r in rows if r["source"] == best]
        return [(r["ts"], r["value"]) for r in rows]

    def raw(self, source: str, kind: str, key: str) -> Any:
        rows = self._rows("SELECT json FROM raw WHERE source=? AND kind=? AND key=?", (source, kind, key))
        return json.loads(rows[0]["json"]) if rows else None

    def coverage(self) -> list[dict]:
        out = []
        for table in ("daily", "sleep", "hrv", "workout", "body"):
            for r in self._rows(
                f"SELECT source, COUNT(*) n, MIN(date) first, MAX(date) last, MAX(updated_at) upd FROM {table} GROUP BY source"
            ):
                out.append({
                    "table": table, "source": r["source"], "rows": r["n"], "first_date": r["first"], "last_date": r["last"],
                    "last_written": dt.datetime.fromtimestamp(r["upd"]).strftime("%Y-%m-%d %H:%M") if r["upd"] else None,
                })
        return out


def _close(a: float | None, b: float | None, rel: float) -> bool:
    if not a or not b:
        return True
    return abs(a - b) <= rel * max(a, b)


def dedupe_workouts(rows: list[dict], rank) -> list[dict]:
    """Same session from two sources: start within 5 min and duration within 10%.
    Keeps the higher-priority source and lists the others in `also_from`."""
    def start_min(r):
        try:
            return dt.datetime.fromisoformat(str(r["start_local"]).replace("T", " ")[:19]).timestamp() / 60
        except (TypeError, ValueError):
            return None

    kept: list[dict] = []
    for r in sorted(rows, key=lambda r: rank(r["source"])):
        sm = start_min(r)
        dup_of = None
        for k in kept:
            if k["source"] == r["source"]:
                continue
            km = start_min(k)
            if sm is not None and km is not None and abs(sm - km) <= 5 and _close(r.get("duration_s"), k.get("duration_s"), 0.10):
                dup_of = k
                break
        if dup_of:
            dup_of.setdefault("also_from", []).append(r["source"])
            for f, v in r.items():  # fill gaps from the duplicate
                if dup_of.get(f) is None and v is not None:
                    dup_of[f] = v
        else:
            kept.append(dict(r))
    return sorted(kept, key=lambda r: str(r.get("start_local") or ""))
