"""Query + analytics service. The ONE place numbers are computed: MCP tools and the web
dashboard both call these functions, so Claude and the dashboard always agree."""

from __future__ import annotations

import datetime as dt
import statistics
from typing import Any, Callable

from . import analytics as A
from .store import Store

MAX_RANGE_DAYS = 400
STALE_HOURS = 2  # sync runs every 30 min; past this, say so
KEY_WARN_DAYS = 14
WORKOUT_RANGE_DAYS = 1100  # ~3 years: list_workouts summarizes, so long ranges stay small
PMC_WARMUP_DAYS = 365  # CTL (42-day EWMA) needs ~1 year to forget its zero start

TREND_METRICS: dict[str, tuple[str, str]] = {
    "resting_hr": ("sleep", "resting_hr"),
    "hrv": ("sleep", "hrv_avg"),
    "sleep_hours": ("sleep", "sleep_hours"),
    "sleep_score": ("sleep", "score"),
    "deep_sleep_min": ("sleep", "deep_min"),
    "rem_sleep_min": ("sleep", "rem_min"),
    "steps": ("daily", "steps"),
    "avg_stress": ("daily", "avg_stress"),
    "body_battery_high": ("daily", "body_battery_high"),
    "calories_active": ("daily", "calories_active"),
    "intensity_minutes": ("daily", "intensity_minutes"),
    "training_load": ("load", "load"),
    "weight_kg": ("body", "weight_kg"),
}


class HealthService:
    def __init__(self, store: Store, today: Callable[[], dt.date] = dt.date.today, tz: str | None = None,
                 max_hr: float | None = None):
        self.store = store
        self.today = today
        self.max_hr_setting = max_hr
        if tz:
            from zoneinfo import ZoneInfo

            self.zone = ZoneInfo(tz)
        else:
            self.zone = dt.datetime.now().astimezone().tzinfo

    # ------------------------------------------------------------ date helpers
    def day(self, date: str | None) -> str:
        if not date:
            return self.today().isoformat()
        return dt.date.fromisoformat(date).isoformat()

    def span(self, start: str | None, end: str | None, default_days: int = 7, max_days: int = MAX_RANGE_DAYS) -> tuple[str, str]:
        e = dt.date.fromisoformat(self.day(end))
        s = dt.date.fromisoformat(start) if start else e - dt.timedelta(days=default_days - 1)
        if s > e:
            s, e = e, s
        if (e - s).days + 1 > max_days:
            raise ValueError(f"Range is {(e - s).days + 1} days; the limit here is {max_days}. Narrow start/end.")
        return s.isoformat(), e.isoformat()

    @staticmethod
    def shift(date: str, days: int) -> str:
        return (dt.date.fromisoformat(date) + dt.timedelta(days=days)).isoformat()

    @staticmethod
    def dates(start: str, end: str) -> list[str]:
        s, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
        return [(s + dt.timedelta(days=i)).isoformat() for i in range((e - s).days + 1)]

    # ------------------------------------------------------------ row shaping
    @staticmethod
    def sleep_view(r: dict | None, date: str) -> dict:
        if not r or not r.get("sleep_s"):
            return {"date": date, "no_data": True}
        return A.drop_none({
            "date": date,
            "sleep_hours": A.secs_to_h(r.get("sleep_s")),
            "deep_min": A.secs_to_min(r.get("deep_s")), "light_min": A.secs_to_min(r.get("light_s")),
            "rem_min": A.secs_to_min(r.get("rem_s")), "awake_min": A.secs_to_min(r.get("awake_s")),
            "bedtime": r.get("bedtime"), "wake_time": r.get("wake_time"),
            "score": r.get("score"), "quality": r.get("quality"),
            "hrv_avg": A.rnd(r.get("hrv_avg"), 0), "resting_hr": r.get("resting_hr"),
            "avg_respiration": A.rnd(r.get("avg_respiration")), "avg_spo2": A.rnd(r.get("avg_spo2")),
            "avg_sleep_stress": A.rnd(r.get("avg_sleep_stress")), "body_battery_change": r.get("body_battery_change"),
            "sources": r.get("sources"),
        })

    @staticmethod
    def daily_view(r: dict | None, date: str) -> dict:
        if not r:
            return {"date": date, "no_data": True}
        v = {k: (A.rnd(x, 1) if isinstance(x, float) else x) for k, x in r.items() if x is not None and k != "date"}
        if "distance_m" in v:
            v["distance_km"] = A.rnd(v.pop("distance_m") / 1000, 2)
        mod, vig = r.get("intensity_min_moderate"), r.get("intensity_min_vigorous")
        if mod is not None or vig is not None:
            v["intensity_minutes"] = (mod or 0) + 2 * (vig or 0)
        return {"date": date, **v}

    @staticmethod
    def workout_view(w: dict) -> dict:
        dist = A.is_distance_sport(w.get("type"))
        pace = dist and any(k in str(w.get("type")).lower() for k in A.PACE_SPORTS)
        out = {
            "id": f"{w['source']}:{w['source_id']}", "type": A.sport(w.get("type")), "name": w.get("name"),
            "start_local": w.get("start_local"), "duration_min": A.secs_to_min(w.get("duration_s")),
            "moving_min": A.secs_to_min(w.get("moving_s")) if dist else None,
            "distance_km": A.rnd(w["distance_m"] / 1000, 2) if dist and w.get("distance_m") else None,
            "avg_pace_min_km": A.pace_min_per_km(w.get("avg_speed_mps")) if pace and w.get("distance_m") else None,
            "avg_hr": A.rnd(w.get("avg_hr"), 0), "max_hr": A.rnd(w.get("max_hr"), 0),
            "calories": A.rnd(w.get("calories"), 0),
            "training_load": A.rnd(w.get("load", w.get("training_load")), 0),
            "training_load_source": w.get("load_source"),
            "aerobic_te": A.rnd(w.get("aerobic_te")), "anaerobic_te": A.rnd(w.get("anaerobic_te")),
            "elevation_gain_m": A.rnd(w.get("elevation_gain_m"), 0),
            "hr_zone_min": [A.secs_to_min(z) or 0 for z in w["hr_zones_s"]] if isinstance(w.get("hr_zones_s"), list) else None,
            "source": w["source"], "also_from": w.get("also_from"),
            "flags": A.workout_flags(w) or None,
        }
        return A.drop_none(out)

    # ------------------------------------------------------------ queries
    def sleep_nights(self, start: str, end: str, source: str | None = None) -> list[dict]:
        rows = self.store.merged_by_date("sleep", start, end, source)
        hrv = self.store.merged_by_date("hrv", start, end, source)
        daily = self.store.merged_by_date("daily", start, end, source)
        out = []
        for d in self.dates(start, end):
            r = rows.get(d)
            # The Personal API's sleep response has no overnight HRV or resting HR:
            # take them from the same day's HRV and daily rows.
            if r and r.get("hrv_avg") is None and hrv.get(d, {}).get("last_night_avg") is not None:
                r = {**r, "hrv_avg": hrv[d]["last_night_avg"]}
            if r and r.get("resting_hr") is None and daily.get(d, {}).get("resting_hr") is not None:
                r = {**r, "resting_hr": daily[d]["resting_hr"]}
            out.append(self.sleep_view(r, d))
        return out

    def daily_rows(self, start: str, end: str, source: str | None = None) -> list[dict]:
        rows = self.store.merged_by_date("daily", start, end, source)
        return [self.daily_view(rows.get(d), d) for d in self.dates(start, end)]

    def load_basis(self) -> dict:
        """The max HR and resting-HR fallback that estimated loads are computed with."""
        if self.max_hr_setting:
            mx, how = float(self.max_hr_setting), "set by you (PEPPERMINT_MAX_HR or config max_hr)"
        else:
            vals = [r["max_hr"] for r in self.store._rows("SELECT max_hr FROM workout WHERE max_hr IS NOT NULL")]
            mx, how = A.estimate_max_hr(vals), f"estimated: 98th percentile of max HR over {len(vals)} workouts"
        rests = [r["resting_hr"] for r in self.store._rows("SELECT resting_hr FROM daily WHERE resting_hr IS NOT NULL")]
        return {"max_hr": mx, "max_hr_from": how,
                "resting_hr_fallback": statistics.median(rests) if rests else None}

    def with_loads(self, ws: list[dict], basis: dict | None = None) -> list[dict]:
        """Set w['load'] / w['load_source'] on each workout: Garmin's training load when the
        source gave one, else Banister TRIMP from avg HR, duration and that day's resting HR."""
        if not ws:
            return ws
        basis = basis or self.load_basis()
        dates = [w["date"] for w in ws if w.get("date")]
        rest = self.store.merged_by_date("daily", min(dates), max(dates)) if dates else {}
        for w in ws:
            if w.get("training_load") is not None:
                w["load"], w["load_source"] = float(w["training_load"]), "garmin"
                continue
            r = (rest.get(w.get("date")) or {}).get("resting_hr") or basis["resting_hr_fallback"]
            t = A.banister_trimp(w.get("duration_s"), w.get("avg_hr"), r, basis["max_hr"])
            w["load"], w["load_source"] = (round(t, 1), "hr_trimp") if t is not None else (None, None)
        return ws

    def daily_loads(self, start: str, end: str) -> dict[str, float]:
        loads: dict[str, float] = {}
        for w in self.with_loads(self.store.workouts(start, end)):
            if w.get("load") is not None:
                loads[w["date"]] = loads.get(w["date"], 0.0) + w["load"]
        return loads

    def pmc(self, start: str, end: str) -> list[dict]:
        warm = self.shift(start, -PMC_WARMUP_DAYS)  # long enough that results do not depend on the range asked
        series = A.pmc(self.daily_loads(warm, end), warm, end)
        return [p for p in series if p["date"] >= start]

    # ------------------------------------------------------------ the tool-level API
    def daily_overview(self, date: str | None = None) -> dict:
        d = self.day(date)
        return {
            "date": d,
            "day": self.daily_rows(d, d)[0],
            "last_night_sleep": self.sleep_nights(d, d)[0],
            "hrv": self.hrv(d, d)["nights"][0],
            "training_form": {**self.pmc(d, d)[-1], "load_note": A.LOAD_NOTE},
            "workouts": [self.workout_view(w) for w in self.with_loads(self.store.workouts(d, d))],
        }

    def readiness(self, date: str | None = None) -> dict:
        d = self.day(date)
        nights = self.sleep_nights(self.shift(d, -28), d)
        today = nights[-1]
        hist = nights[:-1]
        conv = lambda n: {**n, "avg_overnight_hrv": n.get("hrv_avg")}
        form = self.pmc(d, d)[-1]["form_tsb"]
        result = A.compute_readiness(conv(today), [conv(n) for n in hist], form)
        result["date"] = d
        result["last_night"] = today
        done = [w for w in self.with_loads(self.store.workouts(d, d)) if not A.workout_flags(w)]
        if done:
            result["already_trained_today"] = {
                "workouts": [f"{A.sport(w.get('type'))} {A.secs_to_min(w.get('duration_s'))} min at "
                             f"{str(w.get('start_local'))[11:16]}" for w in done],
                "load": round(sum(w.get("load") or 0 for w in done)),
                "note": "The score is last night's recovery (morning readiness). Today's training is not in it: "
                        "weigh it in before advising another hard session today.",
            }
        return result

    def sleep(self, start=None, end=None, source=None) -> dict:
        s, e = self.span(start, end)
        nights = self.sleep_nights(s, e, source)
        ok = [n for n in nights if not n.get("no_data")]
        return {
            "nights": nights,
            "averages": {k: A.mean(n.get(k) for n in ok) for k in ("sleep_hours", "score", "hrv_avg", "resting_hr", "deep_min", "rem_min")},
        }

    def hrv(self, start=None, end=None, source=None) -> dict:
        s, e = self.span(start, end)
        rows = self.store.merged_by_date("hrv", s, e, source)
        sl = self.store.merged_by_date("sleep", s, e, source)
        nights = []
        for d in self.dates(s, e):
            r = rows.get(d) or {}
            v = A.drop_none({
                "date": d,
                "last_night_avg": r.get("last_night_avg") or (sl.get(d) or {}).get("hrv_avg"),
                "last_night_5min_high": r.get("last_night_5min_high"), "weekly_avg": r.get("weekly_avg"),
                "baseline_low": r.get("baseline_low"), "baseline_high": r.get("baseline_high"), "status": r.get("status"),
            })
            nights.append(v if len(v) > 1 else {"date": d, "no_data": True})
        return {"nights": nights}

    def daily_metrics(self, start=None, end=None, source=None) -> dict:
        s, e = self.span(start, end)
        return {"days": self.daily_rows(s, e, source)}

    def intraday_heart_rate(self, date: str | None = None, bucket_minutes: int = 30) -> dict:
        d = self.day(date)
        day0 = dt.datetime.fromisoformat(d).replace(tzinfo=self.zone)
        lo = int(day0.timestamp() * 1000)
        pts = self.store.samples("heart_rate", lo, lo + 24 * 3600_000 - 1)
        buckets: dict[int, list[float]] = {}
        for t, v in pts:
            buckets.setdefault((t - lo) // (bucket_minutes * 60_000), []).append(v)
        rows = [{"time": (day0 + dt.timedelta(minutes=b * bucket_minutes)).strftime("%H:%M"),
                 "avg": round(statistics.fmean(vs), 1), "min": min(vs), "max": max(vs)} for b, vs in sorted(buckets.items())]
        return {"date": d, "heart_rate": rows, "note": "local time; only recently synced days keep intraday data"}

    def workouts(self, start=None, end=None, workout_type=None, source=None, limit: int = 30) -> dict:
        s, e = self.span(start, end, default_days=14, max_days=WORKOUT_RANGE_DAYS)
        ws = self.with_loads(self.store.workouts(s, e, source))
        short = [w for w in ws if A.is_very_short(w)]
        ws = [w for w in ws if not A.is_very_short(w)]  # misclicks: out of every count and list
        all_sports: dict[str, int] = {}
        for w in ws:
            k = A.sport(w.get("type")) or "other"
            all_sports[k] = all_sports.get(k, 0) + 1
        if workout_type:
            ws = [w for w in ws if A.sport_matches(w.get("type"), workout_type)]
            short = [w for w in short if A.sport_matches(w.get("type"), workout_type)]
        flagged = [w for w in ws if A.workout_flags(w)]
        by_month: dict[str, dict] = {}
        for w in ws:
            m = by_month.setdefault(str(w["date"])[:7], {"count": 0, "hours": 0.0, "load": 0.0})
            m["count"] += 1
            m["hours"] += (w.get("duration_s") or 0) / 3600
            m["load"] += w.get("load") or 0
        hours = lambda xs: round(sum((w.get("duration_s") or 0) for w in xs) / 3600, 1)
        load = lambda xs: round(sum(w.get("load") or 0 for w in xs))
        summary = {
            "count": len(ws), "total_hours": hours(ws), "total_load": load(ws),
            "by_month": {k: {"count": v["count"], "hours": round(v["hours"], 1), "load": round(v["load"]),
                             **({"partial_month": True} if A.month_is_partial(k, s, e) else {})}
                         for k, v in sorted(by_month.items())},
        }
        if flagged:
            summary["flagged"] = [{"id": f"{w['source']}:{w['source_id']}", "date": w["date"],
                                   "flag": A.workout_flags(w)[0]} for w in flagged[:10]]
            ok = [w for w in ws if not A.workout_flags(w)]
            summary["without_flagged"] = {"count": len(ok), "total_hours": hours(ok), "total_load": load(ok)}
        if short:
            summary["left_out_very_short"] = len(short)
        summary["sports_in_range"] = all_sports  # so a near miss (e.g. table_tennis) is visible
        shown = list(reversed(ws[-limit:])) if limit else []
        out = {"start": s, "end": e, "summary": summary, "workouts": [self.workout_view(w) for w in shown]}
        if len(shown) < len(ws):
            out["workouts_note"] = (f"Showing the most recent {len(shown)} of {len(ws)}, newest first. The summary "
                                    f"covers all of them; narrow start/end or raise limit to list others.")
        return out

    def workout(self, workout_id: str) -> dict:
        source, _, sid = workout_id.partition(":")
        w = self.store.workout(source, sid) if sid else None
        if not w:
            raise ValueError(f"No workout {workout_id!r}. Use list_workouts to get ids like 'garmin:123'.")
        import json as _j
        for k in ("hr_zones_s", "extra"):
            if isinstance(w.get(k), str):
                w[k] = _j.loads(w[k])
        out = {"summary": self.workout_view(self.with_loads([w])[0])}
        if w.get("extra"):
            out["more"] = w["extra"]
        return out

    def training_load(self, start=None, end=None) -> dict:
        s, e = self.span(start, end, default_days=28, max_days=366)
        series = self.pmc(s, e)
        basis = self.load_basis()
        ws = self.with_loads(self.store.workouts(s, e), basis)
        ws = [w for w in ws if not A.is_very_short(w)]
        weeks: dict[str, dict[str, dict]] = {}
        d0 = dt.date.fromisoformat(s)
        wk = d0 - dt.timedelta(days=d0.weekday())
        while wk <= dt.date.fromisoformat(e):  # every week, so a week off shows as 0
            weeks[wk.isoformat()] = {}
            wk += dt.timedelta(days=7)
        missing = 0
        for w in ws:
            d = dt.date.fromisoformat(w["date"])
            key = (d - dt.timedelta(days=d.weekday())).isoformat()
            b = weeks[key].setdefault(A.sport(w.get("type")) or "other", {"count": 0, "hours": 0.0, "km": 0.0, "load": 0.0})
            b["count"] += 1
            b["hours"] += (w.get("duration_s") or 0) / 3600
            b["km"] += (w.get("distance_m") or 0) / 1000 if A.is_distance_sport(w.get("type")) else 0
            b["load"] += w.get("load") or 0
            missing += w.get("load") is None
        weekly = []
        for key, by in sorted(weeks.items()):
            days_in = [x for x in self.dates(key, self.shift(key, 6)) if s <= x <= e]
            row = {"week_of": key, "total_hours": round(sum(v["hours"] for v in by.values()), 1),
                   "total_load": round(sum(v["load"] for v in by.values())),
                   "by_sport": {sp: {k: round(x, 1) if isinstance(x, float) else x for k, x in v.items() if x}
                                for sp, v in by.items()}}
            if len(days_in) < 7:
                row["partial_week"] = f"{len(days_in)} of 7 days in range"
            weekly.append(row)
        long_range = len(series) > 42
        out = {"today": series[-1] if series else None,
               "daily" if not long_range else "weekly_form": series if not long_range else
               [p for p in series if dt.date.fromisoformat(p["date"]).weekday() == 6 or p["date"] == e],
               "weekly_volume": weekly, "workouts_without_load": missing,
               "load_method": {
                   "garmin": sum(w.get("load_source") == "garmin" for w in ws),
                   "hr_trimp": sum(w.get("load_source") == "hr_trimp" for w in ws),
                   "max_hr_used": basis["max_hr"], "max_hr_from": basis["max_hr_from"],
                   "about": A.LOAD_NOTE + " If max_hr_used looks wrong, set PEPPERMINT_MAX_HR.",
               },
               "how_to_read": "fitness=CTL (42-day avg load), fatigue=ATL (7-day), form=TSB=fitness-fatigue; "
                              "ACWR 0.8-1.3 is the usual sweet spot."}
        if long_range:
            out["form_note"] = "Range over 42 days: fitness/fatigue/form shown once a week (Sundays and the last day)."
        return out

    def body(self, start=None, end=None) -> dict:
        s, e = self.span(start, end, default_days=90)
        rows = [A.drop_none({k: (A.rnd(v, 1) if k in ("bmi", "body_fat_pct", "body_water_pct") else v)
                             for k, v in r.items() if k not in ("updated_at", "ts")}) for r in self.store.body(s, e)]
        return {"measurements": rows, "count": len(rows)}

    def metric_series(self, metric: str, start: str, end: str) -> list[tuple[str, Any]]:
        if metric not in TREND_METRICS:
            raise ValueError(f"Unknown metric '{metric}'. Choose one of: {', '.join(TREND_METRICS)}")
        kind, field = TREND_METRICS[metric]
        ds = self.dates(start, end)
        if kind == "sleep":
            rows = {n["date"]: n for n in self.sleep_nights(start, end)}
        elif kind == "daily":
            rows = {r["date"]: r for r in self.daily_rows(start, end)}
        elif kind == "load":
            loads = self.daily_loads(start, end)
            return [(d, loads.get(d, 0.0)) for d in ds]
        else:  # body: last measurement per day
            rows = {}
            for r in self.store.body(start, end):
                rows[r["date"]] = r
        return [(d, (rows.get(d) or {}).get(field)) for d in ds]

    def trend(self, metric: str, days: int = 28, end: str | None = None) -> dict:
        e = self.day(end)
        s = self.shift(e, -(days - 1))
        return {"metric": metric, **A.trend(self.metric_series(metric, s, e))}

    def compare_periods(self, metric: str, a_start: str, a_end: str, b_start: str, b_end: str) -> dict:
        def stats(s, e):
            vals = [A.num(v) for _, v in self.metric_series(metric, *self.span(s, e))]
            vals = [v for v in vals if v is not None]
            return {"start": s, "end": e, "days_with_data": len(vals), "mean": A.mean(vals),
                    "median": round(statistics.median(vals), 2) if vals else None,
                    "min": min(vals) if vals else None, "max": max(vals) if vals else None}
        a, b = stats(a_start, a_end), stats(b_start, b_end)
        diff = None if a["mean"] is None or b["mean"] is None else round(b["mean"] - a["mean"], 2)
        pct = None if diff is None or not a["mean"] else round(100 * diff / a["mean"], 1)
        out = {"metric": metric, "period_a": a, "period_b": b, "change_b_minus_a": diff, "change_pct": pct}
        if metric == "training_load":
            out["note"] = "Daily training load (rest days count as 0). x7 for a weekly figure. " + A.LOAD_NOTE
        return out

    def freshness(self) -> dict:
        """Is the data current? Claude and the dashboard both show `warning` when it is not,
        so a broken sync is never silent (stale numbers look just like fresh ones)."""
        st = self.store
        last, err, exp = st.get_state("garmin", "last_sync"), st.get_state("garmin", "last_error"), st.get_state("garmin", "key_expires")
        hours = None
        problems: list[str] = []
        if last:
            hours = round((dt.datetime.now() - dt.datetime.fromisoformat(last)).total_seconds() / 3600, 1)
            if hours > STALE_HOURS:
                problems.append(f"the last successful Garmin sync was {hours:.0f} hours ago ({last[:16].replace('T', ' ')}), "
                                f"so the newest data may be missing")
        else:
            problems.append("Garmin has never synced on this server")
        streak = int(st.get_state("garmin", "fail_streak") or 0)
        needs_action = bool(err) and ("key" in err.lower() or "refused" in err.lower())
        if err and (streak >= 2 or needs_action or (hours or 0) > STALE_HOURS):  # one blip that the next sync fixes is noise
            problems.append(f"the last sync failed: {err}")
        days_left = None
        if exp:
            days_left = (dt.date.fromisoformat(exp) - self.today()).days
            if days_left < 0:
                problems.append(f"the Garmin API key expired on {exp}; make a new one and run: peppermint garmin set-key")
            elif days_left <= KEY_WARN_DAYS:
                problems.append(f"the Garmin API key expires in {days_left} days ({exp}); make a new one soon")
        return {"last_sync": last, "hours_since_sync": hours, "key_days_left": days_left,
                "warning": ("Data may be out of date: " + "; ".join(problems) + ".") if problems else None}

    def coverage(self) -> dict:
        st = self.store
        return {
            "freshness": self.freshness(),
            "tables": st.coverage(),
            "garmin": {k: st.get_state("garmin", k) for k in ("last_sync", "last_counts", "key_expires", "last_error")},
            "server_today": self.today().isoformat(),
        }
