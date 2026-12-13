"""Settings. Everything lives in ONE data dir (PEPPERMINT_HOME, default ~/.peppermint),
and every setting can come from an environment variable, so the same build runs on a
Mac mini, a NAS, a VPS or a container platform: moving hosts = copying that folder."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_REDIRECT_PREFIXES = ["https://claude.ai/", "https://claude.com/", "http://localhost", "http://127.0.0.1"]


def _truthy(v) -> bool:
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_json_private(path: Path, data: dict) -> None:
    """Atomic write, owner-only (the file may hold secrets or hashes)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


@dataclass
class Settings:
    home: Path
    timezone: str | None = None
    public_url: str | None = None
    sync_interval_min: int = 30
    garmin_is_cn: bool = False
    allowed_redirect_prefixes: list[str] = field(default_factory=lambda: list(DEFAULT_REDIRECT_PREFIXES))
    source_priority: list[str] = field(default_factory=lambda: ["garmin", "apple_health"])
    max_hr: float | None = None  # for training load; None = estimate from workouts

    @property
    def db_path(self) -> Path:
        return self.home / "peppermint.sqlite3"

    @property
    def config_file(self) -> Path:
        return self.home / "config.json"

    @property
    def secrets_file(self) -> Path:
        return self.home / "secrets.json"

    @property
    def auth_state(self) -> Path:
        return self.home / "oauth_state.json"

    @classmethod
    def load(cls) -> "Settings":
        home = Path(os.environ.get("PEPPERMINT_HOME", "~/.peppermint")).expanduser()
        home.mkdir(parents=True, exist_ok=True)
        try:
            home.chmod(0o700)
        except OSError:
            pass
        cfg = read_json(home / "config.json")
        env = os.environ.get
        redirects = env("PEPPERMINT_ALLOWED_REDIRECTS")
        priority = env("PEPPERMINT_SOURCE_PRIORITY")
        return cls(
            home=home,
            timezone=env("PEPPERMINT_TIMEZONE", cfg.get("timezone")),
            public_url=env("PEPPERMINT_PUBLIC_URL", cfg.get("public_url")),
            sync_interval_min=int(env("PEPPERMINT_SYNC_MINUTES", cfg.get("sync_interval_min", 30))),
            max_hr=float(m) if (m := env("PEPPERMINT_MAX_HR", cfg.get("max_hr"))) else None,
            garmin_is_cn=_truthy(env("GARMIN_IS_CN", cfg.get("garmin_is_cn", False))),
            allowed_redirect_prefixes=(
                [p.strip() for p in redirects.split(",") if p.strip()]
                if redirects
                else cfg.get("allowed_redirect_prefixes", list(DEFAULT_REDIRECT_PREFIXES))
            ),
            source_priority=(
                [p.strip() for p in priority.split(",") if p.strip()]
                if priority
                else cfg.get("source_priority", ["garmin", "apple_health"])
            ),
        )

    # --- small helpers for config.json / secrets.json
    def read_config(self) -> dict:
        return read_json(self.config_file)

    def update_config(self, **kv) -> None:
        cfg = self.read_config()
        cfg.update(kv)
        write_json_private(self.config_file, cfg)

    def read_secrets(self) -> dict:
        return read_json(self.secrets_file)

    def update_secrets(self, **kv) -> None:
        s = self.read_secrets()
        s.update(kv)
        write_json_private(self.secrets_file, s)
