"""MCP tools: thin wrappers over HealthService (the dashboard calls the same service)."""

from __future__ import annotations

import functools
import json
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .service import TREND_METRICS, HealthService
from .sync import SyncRunner, garmin_client

DateArg = Annotated[str | None, Field(description="YYYY-MM-DD. Defaults to today.")]
StartArg = Annotated[str | None, Field(description="YYYY-MM-DD, inclusive. Defaults to 7 days before end.")]
EndArg = Annotated[str | None, Field(description="YYYY-MM-DD, inclusive. Defaults to today.")]
SourceArg = Annotated[str | None, Field(description="Only this source, e.g. 'garmin' or 'apple_health'. Omit to merge all.")]
RAW_MAX_CHARS = 40_000


def register_tools(server: Any, svc: HealthService, runner: SyncRunner) -> None:
    def tool(read_only: bool = True, **kw):
        def deco(fn):
            @functools.wraps(fn)
            async def wrapped(*a, **k):
                try:
                    out = await fn(*a, **k)
                except ValueError as e:
                    raise ToolError(str(e)) from e
                if isinstance(out, dict):  # a stale or failing sync is never silent
                    warning = svc.freshness()["warning"]
                    if warning:
                        out = {"data_warning": warning, **out}
                return out

            kw.setdefault("annotations", ToolAnnotations(readOnlyHint=read_only, openWorldHint=not read_only))
            return server.tool(**kw)(wrapped)

        return deco

    @tool(title="Daily overview")
    async def get_daily_overview(date: DateArg = None) -> dict:
        """One-call snapshot of a day: steps, calories, resting HR, stress, Body Battery, last night's
        sleep and HRV, training form, and that day's workouts. Start here for 'how am I today?'."""
        return svc.daily_overview(date)

    @tool(title="Readiness")
    async def get_readiness(date: DateArg = None) -> dict:
        """'Should I train hard today?' A transparent 0-100 morning-readiness score: last night's HRV,
        resting HR and sleep vs your own previous 28 nights, plus training form. Lists each component
        and red flags. If you already trained today, already_trained_today says so (the score does not
        include it).
        A heuristic, not medical advice."""
        return svc.readiness(date)

    @tool(title="Sleep")
    async def get_sleep(start: StartArg = None, end: EndArg = None, source: SourceArg = None) -> dict:
        """Nightly sleep, dated by the morning you woke: duration, stages, score, bed/wake time,
        overnight HRV, resting HR, respiration, SpO2, plus averages."""
        return svc.sleep(start, end, source)

    @tool(title="HRV")
    async def get_hrv(start: StartArg = None, end: EndArg = None, source: SourceArg = None) -> dict:
        """Nightly heart-rate variability with weekly average, Garmin's balanced baseline band
        (baseline_low/high) and Garmin's status (from the live API; older imported nights have
        only the nightly average)."""
        return svc.hrv(start, end, source)

    @tool(title="Daily metrics")
    async def get_daily_metrics(start: StartArg = None, end: EndArg = None, source: SourceArg = None) -> dict:
        """Per-day steps, distance, calories, resting/min/max HR, stress, Body Battery,
        intensity minutes, SpO2, respiration. Each row lists the sources it came from."""
        return svc.daily_metrics(start, end, source)

    @tool(title="Intraday heart rate")
    async def get_intraday_heart_rate(
        date: DateArg = None,
        bucket_minutes: Annotated[int, Field(ge=5, le=120)] = 30,
    ) -> dict:
        """Heart rate through one day in buckets (local time). Only recent days keep intraday data."""
        return svc.intraday_heart_rate(date, bucket_minutes)

    @tool(title="List workouts")
    async def list_workouts(
        start: StartArg = None, end: EndArg = None,
        workout_type: Annotated[str | None, Field(description="Sport, e.g. tennis, running, strength. Matches the "
                                                              "sport and its sub-types, not look-alikes (tennis != table_tennis).")] = None,
        source: SourceArg = None,
        limit: Annotated[int, Field(ge=0, le=200, description="How many workouts to list (most recent). 0 = summary only.")] = 30,
    ) -> dict:
        """Workouts in a range (up to ~3 years), the same session from two sources shown once.
        `summary` covers every match: count, hours, load, per-month counts. Use it for
        'how many / how much' questions. `workouts` lists the most recent ones in detail
        (type, duration, distance/pace for distance sports, HR, load, HR-zone minutes, flags
        for sessions that are probably not real training)."""
        return svc.workouts(start, end, workout_type, source, limit)

    @tool(title="Workout detail")
    async def get_workout(workout_id: Annotated[str, Field(description="Id from list_workouts, e.g. garmin:123")]) -> dict:
        """Everything stored about one workout."""
        return svc.workout(workout_id)

    @tool(title="Training load & form")
    async def get_training_load(start: StartArg = None, end: EndArg = None) -> dict:
        """Fitness (CTL), fatigue (ATL), form (TSB) and ACWR from each workout's training load,
        plus weekly hours/load by sport. Defaults to the last 28 days. Load is Garmin's when
        available, else estimated (Banister TRIMP from avg HR); see load_method in the result."""
        return svc.training_load(start, end)

    @tool(title="Body composition")
    async def get_body_composition(start: StartArg = None, end: EndArg = None) -> dict:
        """Weight, body fat %, muscle/bone mass, BMI. Defaults to the last 90 days."""
        return svc.body(start, end)

    @tool(title="Trend of one metric")
    async def get_trend(
        metric: Annotated[str, Field(description="One of: " + ", ".join(TREND_METRICS))],
        days: Annotated[int, Field(ge=7, le=400)] = 28,
        end: EndArg = None,
    ) -> dict:
        """Daily series of one metric with 7/28-day averages and slope per week."""
        return svc.trend(metric, days, end)

    @tool(title="Compare two periods")
    async def compare_periods(
        metric: Annotated[str, Field(description="One of: " + ", ".join(TREND_METRICS))],
        a_start: str, a_end: str, b_start: str, b_end: str,
    ) -> dict:
        """Mean/median/min/max of one metric in period A vs period B and the change,
        e.g. this month vs last month."""
        return svc.compare_periods(metric, a_start, a_end, b_start, b_end)

    @tool(title="Data coverage & sync status")
    async def get_data_coverage() -> dict:
        """Which sources have how much data, last sync time, last error, Garmin key expiry."""
        return svc.coverage()

    @tool(title="Sync now", read_only=False)
    async def sync_now() -> dict:
        """Pull the latest data from every connected source right now (normally automatic every 30 min)."""
        return await anyio.to_thread.run_sync(runner.run_once)

    @tool(title="Raw Garmin GET (read-only)")
    async def garmin_raw(
        path: Annotated[str, Field(description="Personal API path, e.g. /hrv-service/hrv/2026-12-10")],
        params: Annotated[dict[str, str] | None, Field(description="Query parameters")] = None,
    ) -> dict:
        """Escape hatch: GET any Garmin Personal API path and see the raw JSON (truncated to ~40k
        characters). Read-only. Prefer the dedicated tools."""
        if not path.startswith("/") or ".." in path or "://" in path:
            raise ValueError("path must be an absolute API path like /hrv-service/hrv/2026-12-10")
        c = garmin_client(runner.settings, runner.transport)
        if c is None:
            raise ValueError("Garmin is not configured. On the server run: peppermint garmin set-key")
        data = await anyio.to_thread.run_sync(lambda: c.get(path, params or {}))
        if isinstance(data, bytes):
            return {"path": path, "binary_bytes": len(data)}
        text = json.dumps(data, default=str)
        return {"path": path, "truncated": len(text) > RAW_MAX_CHARS, "json": text[:RAW_MAX_CHARS]}
