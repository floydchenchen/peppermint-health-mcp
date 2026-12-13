"""Background sync. One daemon thread, no Redis/Celery, so it runs anywhere a single
process runs. Hosts that put idle apps to sleep can instead call POST /internal/sync."""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from typing import Callable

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
                except (GarminPersonalError, Exception) as e:  # keep the loop alive whatever happens
                    log.exception("garmin sync failed")
                    self.store.set_state("garmin", "last_error", f"{dt.datetime.now():%Y-%m-%d %H:%M} {e}")
                    out["garmin"] = f"error: {e}"
            self._check_key_expiry()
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

    def _check_key_expiry(self) -> None:
        exp = self.settings.read_config().get("garmin_key_expires")
        self.store.set_state("garmin", "key_expires", exp)
        if exp:
            left = (dt.date.fromisoformat(exp) - self.today()).days
            if left <= 14:
                log.warning("Garmin Personal API key expires in %s days (%s). Make a new one and run: peppermint garmin set-key", left, exp)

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
