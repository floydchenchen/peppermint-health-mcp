"""Background sync. One daemon thread, no Redis/Celery, so it runs anywhere a single
process runs. Hosts that put idle apps to sleep can instead call POST /internal/sync."""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from typing import Callable

from . import alerts
from .config import Settings
from .sources.garmin_personal import GarminPersonalClient, GarminPersonalError, GarminPersonalSync
from .store import Store

log = logging.getLogger(__name__)


def garmin_client(settings: Settings, transport=None) -> GarminPersonalClient | None:
    key = settings.read_secrets().get("garmin_personal_api_key")
    if not key:
        return None
    return GarminPersonalClient(
        key,
        is_cn=settings.garmin_is_cn,
        token_cache=lambda: settings.read_secrets().get("garmin_token") or {},
        save_token=lambda tok: settings.update_secrets(garmin_token=tok),
        transport=transport,
    )


class SyncRunner:
    def __init__(self, settings: Settings, store: Store, today: Callable[[], dt.date], transport=None):
        self.settings = settings
        self.store = store
        self.today = today
        self.transport = transport
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def _garmin(self) -> GarminPersonalSync | None:
        c = garmin_client(self.settings, self.transport)
        return GarminPersonalSync(c, self.store, self.today) if c else None

    def run_once(self) -> dict:
        """Sync every configured source now. Safe to call from several places at once."""
        if not self._lock.acquire(blocking=False):
            return {"status": "a sync is already running"}
        try:
            out: dict = {}
            g = self._garmin()
            if g is None:
                out["garmin"] = "not configured (run: peppermint garmin set-key)"
            else:
                try:
                    out["garmin"] = g.sync_recent()
                    self.store.set_state("garmin", "last_error", None)
                    self._sync_ok()
                    self._maybe_brief()
                except (GarminPersonalError, Exception) as e:  # keep the loop alive whatever happens
                    log.exception("garmin sync failed")
                    self.store.set_state("garmin", "last_error", f"{dt.datetime.now():%Y-%m-%d %H:%M} {e}")
                    out["garmin"] = f"error: {e}"
                    self._sync_failed(e)
            self._check_key_expiry()
            alerts.heartbeat(self.settings)  # "still alive" for an outside watchdog, even if Garmin failed
            return out
        finally:
            self._lock.release()

    def backfill(self, start: dt.date, end: dt.date) -> dict:
        g = self._garmin()
        if g is None:
            raise RuntimeError("Garmin not configured (run: peppermint garmin set-key)")
        with self._lock:
            counts = g.sync_days(start, end)
        self.store.set_state("garmin", "last_sync", dt.datetime.now().isoformat(timespec="seconds"))
        self.store.set_state("garmin", "last_counts", counts)
        self._check_key_expiry()
        return counts

    def _maybe_brief(self) -> None:
        svc = getattr(self, "service", None)  # set by App; the brief needs the shared numbers
        if svc is None:
            return
        try:
            from . import brief

            brief.maybe_send(self.settings, self.store, svc, self.now())
        except Exception:  # noqa: BLE001 - a brief problem must never break syncing
            log.exception("morning brief failed")

    def now(self) -> dt.datetime:
        tz = self.settings.timezone
        if tz:
            from zoneinfo import ZoneInfo

            return dt.datetime.now(ZoneInfo(tz)).replace(tzinfo=None)
        return dt.datetime.now()

    def _sync_failed(self, err: Exception) -> None:
        streak = int(self.store.get_state("garmin", "fail_streak") or 0) + 1
        self.store.set_state("garmin", "fail_streak", streak)
        if streak == alerts.FAIL_STREAK_ALERT:  # once per outage, not every 30 minutes
            alerts.notify(self.settings, "Peppermint: Garmin sync is failing",
                          f"{streak} syncs in a row failed. Claude and the dashboard are showing older data. "
                          f"Last error: {str(err)[:200]}")

    def _sync_ok(self) -> None:
        streak = int(self.store.get_state("garmin", "fail_streak") or 0)
        if streak >= alerts.FAIL_STREAK_ALERT:
            alerts.notify(self.settings, "Peppermint: Garmin sync works again",
                          f"Synced after {streak} failed attempts. Data is current again.")
        if streak:
            self.store.set_state("garmin", "fail_streak", 0)

    def _check_key_expiry(self) -> None:
        exp = self.settings.read_config().get("garmin_key_expires")
        self.store.set_state("garmin", "key_expires", exp)
        if exp:
            left = (dt.date.fromisoformat(exp) - self.today()).days
            if left <= 14:
                log.warning("Garmin Personal API key expires in %s days (%s). Make a new one and run: peppermint garmin set-key", left, exp)
            mark = left if left in alerts.KEY_ALERT_DAYS else ("expired" if left < 0 else None)
            if mark is not None and self.store.get_state("garmin", "key_alert_sent") != f"{exp}:{mark}":
                self.store.set_state("garmin", "key_alert_sent", f"{exp}:{mark}")
                alerts.notify(self.settings, "Peppermint: Garmin key " + ("expired" if left < 0 else "expires soon"),
                              (f"The Garmin Personal API key expired on {exp}." if left < 0 else
                               f"The Garmin Personal API key expires in {left} days ({exp}).") +
                              " Make a new key in Garmin Connect, then run: peppermint garmin set-key --expires <date>")

    def start(self) -> None:
        if self._thread or self.settings.sync_interval_min <= 0:
            return

        def loop():
            time.sleep(5)
            while not self._stop.is_set():
                self.run_once()
                self._stop.wait(self.settings.sync_interval_min * 60)

        self._thread = threading.Thread(target=loop, name="peppermint-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
