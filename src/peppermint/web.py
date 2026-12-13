"""The web dashboard at /app: the same numbers Claude sees (every figure comes from
HealthService), for a person to look at.

Pages: Today (/app), Trends (/app/trends), Training (/app/training), Workouts (/app/workouts).
Sign-in uses the owner password. The session cookie is HMAC-signed and bound to the
current password hash and to a revocation epoch, so `set-password` and `revoke-all`
end every browser session too. 5 wrong passwords lock sign-in for 15 minutes.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import secrets
import threading
import time
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import analytics as A
from .auth import LOCKOUT_S, MAX_FAILS, verify_password
from .charts import data_table, legend, meter, segmented_bar, xy_chart

COOKIE = "pm_session"
SESSION_TTL = 30 * 86400

# ------------------------------------------------------------------ sessions
class WebAuth:
    def __init__(self, settings):
        self.s = settings
        self._lock = threading.Lock()
        self._fails: list[float] = []

    def _secret(self) -> bytes:
        sec = self.s.read_secrets()
        if not sec.get("web_secret"):
            self.s.update_secrets(web_secret=secrets.token_urlsafe(32))
            sec = self.s.read_secrets()
        return sec["web_secret"].encode()

    def _sig(self, exp: int, epoch: int, pw_hash: str) -> str:
        return hmac.new(self._secret(), f"{exp}.{epoch}.{pw_hash}".encode(), hashlib.sha256).hexdigest()

    def password_hash(self) -> str | None:
        return self.s.read_secrets().get("password_hash")  # read each time: set-password works at once

    def new_cookie(self) -> str:
        sec = self.s.read_secrets()
        exp, epoch = int(time.time() + SESSION_TTL), int(sec.get("web_epoch", 0))
        return f"{exp}.{epoch}.{self._sig(exp, epoch, sec.get('password_hash') or '')}"

    def valid(self, value: str | None) -> bool:
        if not value:
            return False
        try:
            exp_s, epoch_s, sig = value.split(".", 2)
            exp, epoch = int(exp_s), int(epoch_s)
        except ValueError:
            return False
        sec = self.s.read_secrets()
        if exp < time.time() or epoch != int(sec.get("web_epoch", 0)) or not sec.get("password_hash"):
            return False
        return hmac.compare_digest(sig, self._sig(exp, epoch, sec["password_hash"]))

    def locked_out(self) -> bool:
        with self._lock:
            now = time.time()
            self._fails = [t for t in self._fails if now - t < LOCKOUT_S]
            return len(self._fails) >= MAX_FAILS

    def try_password(self, pw: str) -> bool | None:
        """True/False for right/wrong; None when locked out. The attempt is counted as a
        failure BEFORE the slow hash runs, so parallel guesses cannot all slip past the
        lockout check while earlier ones are still hashing."""
        with self._lock:
            now = time.time()
            self._fails = [t for t in self._fails if now - t < LOCKOUT_S]
            if len(self._fails) >= MAX_FAILS:
                return None
            self._fails.append(now)
        h = self.password_hash()
        ok = bool(h) and verify_password(pw, h)
        if ok:
            with self._lock:
                self._fails.clear()
        return ok

    def check_password(self, pw: str) -> bool:
        return bool(self.try_password(pw))


# ------------------------------------------------------------------ page shell
CSS = """
:root{color-scheme:light;--bg:#f9f9f9;--card:#fff;--ink:#191919;--ink2:#666;--line:rgba(11,11,11,.10);
--grid:#e7e7e7;--axis:#c2c2c2;--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--other:#9c9c9c;
--pos:#257de0;--neg:#ec4647;--good:#0aac23;--warn:#fbb315;--bad:#dc3c3d;--accent:#0f766e}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#0b0b0b;--card:#191919;--ink:#efefef;--ink2:#9c9c9c;
--line:rgba(255,255,255,.10);--grid:#303030;--axis:#474747;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;
--other:#6b6b6b;--pos:#338ced;--neg:#eb6263;--accent:#2dd4bf}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:inherit}header{display:flex;align-items:center;gap:18px;flex-wrap:wrap;padding:14px 20px;
border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:5}
header .brand{font-weight:650}header nav{display:flex;gap:4px;flex-wrap:wrap}
header nav a{text-decoration:none;padding:6px 10px;border-radius:8px;color:var(--ink2)}
header nav a.on{background:var(--bg);color:var(--ink);font-weight:600}
header .right{margin-left:auto;display:flex;gap:12px;align-items:center;color:var(--ink2);font-size:13px}
main{max-width:1060px;margin:0 auto;padding:22px 20px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 10px}
.muted{color:var(--ink2)}.small{font-size:13px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-top:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px}
.hero{display:flex;gap:22px;align-items:center;flex-wrap:wrap}
.hero .big{font-size:56px;font-weight:650;line-height:1}
.pill{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:99px;border:1px solid var(--line);font-size:13px}
.dot{width:8px;height:8px;border-radius:50%}
.note{border-left:3px solid var(--s4);padding:8px 12px;background:var(--bg);border-radius:6px;margin-top:12px;font-size:14px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px}
.stat .v{font-size:22px;font-weight:600}.stat .k{color:var(--ink2);font-size:13px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);font-size:14px}
th{color:var(--ink2);font-weight:500;font-size:13px}table.num td,td.num{font-variant-numeric:tabular-nums}
.comp td{vertical-align:middle}.meter{min-width:120px}.track{height:8px;border-radius:99px;background:var(--grid)}
.fill{height:8px;border-radius:99px;background:var(--s1)}
.segbar{display:flex;gap:2px;height:28px;margin:6px 0 4px}.seg{border-radius:4px;color:#fff;font-size:12px;
display:flex;align-items:center;justify-content:center;white-space:nowrap;overflow:hidden}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--ink2);margin:2px 0 6px}
.lg{display:inline-flex;align-items:center;gap:6px}
svg.chart{width:100%;height:auto;display:block;touch-action:pan-y}
svg.chart .grid{stroke:var(--grid);stroke-width:1}svg.chart .axis{stroke:var(--axis);stroke-width:1}
svg.chart .tick{fill:var(--ink2);font-size:11px;font-variant-numeric:tabular-nums}
svg.chart .ln{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
svg.chart .ring{stroke:var(--card);stroke-width:2}
svg.chart .xh{stroke:var(--axis);stroke-width:1;visibility:hidden}svg.chart .hit{fill:transparent}
.tip{position:fixed;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:8px 10px;font-size:13px;box-shadow:0 4px 14px rgba(0,0,0,.12);display:none;z-index:20;min-width:140px}
.tip b{display:block;margin-bottom:4px}.tip .r{display:flex;align-items:center;gap:6px;justify-content:space-between}
.tip .sw{width:10px;height:10px;border-radius:2px;display:inline-block;margin-right:6px}
details.tv{margin-top:8px}details.tv summary{cursor:pointer;color:var(--ink2);font-size:13px}
.tscroll{max-height:260px;overflow:auto}.tabs{display:flex;gap:6px;margin:10px 0 0;flex-wrap:wrap}
.tabs a{text-decoration:none;padding:4px 10px;border:1px solid var(--line);border-radius:99px;font-size:13px;color:var(--ink2)}
.tabs a.on{background:var(--ink);color:var(--card);border-color:var(--ink)}
.flag{color:var(--bad);font-size:12px}.est{color:var(--ink2);font-size:12px}
form.inline{display:inline}button.link{background:none;border:0;color:var(--ink2);cursor:pointer;font:inherit;padding:0}
.login{max-width:380px;margin:12vh auto;padding:0 16px}.login input{width:100%;padding:12px;border-radius:10px;
border:1px solid var(--line);background:var(--card);color:var(--ink);font-size:16px;margin:8px 0}
.login button{width:100%;padding:12px;border-radius:10px;border:0;background:var(--accent);color:#fff;font-size:15px;cursor:pointer}
.err{color:var(--bad);font-size:14px}select{font:inherit;padding:5px 8px;border-radius:8px;border:1px solid var(--line);
background:var(--card);color:var(--ink)}
.banner{background:color-mix(in srgb,var(--bad) 12%,var(--card));border-bottom:1px solid var(--bad);
padding:10px 20px;font-size:14px}.banner code{font-size:12px}
.only-narrow{display:none}.cw{overflow-x:auto;-webkit-overflow-scrolling:touch}
@media (max-width:560px){.hero .big{font-size:44px}main{padding:16px 12px 40px}
header{position:static;padding:8px 12px;gap:6px 10px}header nav a{padding:5px 7px}header .right{margin-left:0;width:100%;justify-content:space-between}
.only-wide{display:none}.only-narrow{display:block;margin-top:6px}.comp td{padding:9px 4px}
svg.chart{min-width:600px}svg.chart .tick{font-size:14px}}
"""

JS = """
(()=>{for(const w of document.querySelectorAll('.cw'))w.scrollLeft=w.scrollWidth;
const tip=document.createElement('div');tip.className='tip';document.body.appendChild(tip);
const f=v=>v==null?'—':(Math.abs(v)>=100?Math.round(v).toLocaleString():(Math.round(v*10)/10).toString());
for(const svg of document.querySelectorAll('svg.chart[data-chart]')){
 const d=JSON.parse(svg.dataset.chart),xh=svg.querySelector('.xh'),hit=svg.querySelector('.hit');
 const show=e=>{const p=svg.createSVGPoint();p.x=e.clientX;p.y=e.clientY;
  const q=p.matrixTransform(svg.getScreenCTM().inverse());let i=Math.floor((q.x-d.ml)/d.band);
  i=Math.max(0,Math.min(d.x.length-1,i));const cx=d.ml+d.band*i+d.band/2;
  xh.setAttribute('x1',cx);xh.setAttribute('x2',cx);xh.style.visibility='visible';
  const el=(t,c,txt)=>{const n=document.createElement(t);if(c)n.className=c;if(txt!=null)n.textContent=txt;return n};
  tip.replaceChildren(el('b',null,d.x[i]));for(const s of d.s){const r=el('div','r'),a=el('span'),sw=el('span','sw');
  sw.style.background='var('+s.color+')';a.append(sw,s.name);r.append(a,el('span',null,f(s.values[i])+(s.values[i]==null?'':d.unit)));tip.append(r)}
  tip.style.display='block';const r=tip.getBoundingClientRect();
  let lx=e.clientX+14;if(lx+r.width>innerWidth-8)lx=e.clientX-r.width-14;tip.style.left=lx+'px';
  tip.style.top=Math.max(8,e.clientY-r.height-12)+'px'};
 const hide=()=>{tip.style.display='none';xh.style.visibility='hidden'};
 hit.addEventListener('pointermove',show);hit.addEventListener('pointerdown',show);hit.addEventListener('pointerleave',hide)}})();
"""

NAV = [("/app", "Today"), ("/app/trends", "Trends"), ("/app/training", "Training"), ("/app/workouts", "Workouts")]


def sport_name(t: Any) -> str:
    """'strength_training' -> 'Strength training' for people (Claude gets the raw key)."""
    t = A.sport(t) or "other"
    return t.replace("_", " ").capitalize()


def month_label(d: str, _with_year: bool = True) -> str:
    return dt.date.fromisoformat(d).strftime("%b %Y")


def compact(v: float) -> str:
    return f"{v / 1000:g}k" if abs(v) >= 1000 else f"{v:g}"


LOAD_NOTE_PEOPLE = ("Training load is estimated from each workout's average heart rate and duration "
                    "(Banister TRIMP), because Garmin does not share its own load number. It is on a similar "
                    "scale to Garmin's, but not the same, and it undercounts strength work.")


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _f(v: Any, digits: int = 0, unit: str = "") -> str:
    n = A.num(v)
    if n is None:
        return "—"
    return (f"{n:,.{digits}f}" if digits else f"{n:,.0f}") + unit


def _page(title: str, body: str, active: str = "", last_sync: str | None = None, nonce: str = "",
          warning: str | None = None) -> HTMLResponse:
    nav = "".join(f'<a href="{h}" class="{"on" if h == active else ""}">{n}</a>' for h, n in NAV)
    sync = ""
    if last_sync:
        sync = f'<span title="Last sync from Garmin">Synced {_e(str(last_sync).replace("T", " ")[:16])}</span>'
    head = (f'<header><span class="brand">Peppermint</span><nav>{nav}</nav><div class="right">{sync}'
            f'<form class="inline" method="post" action="/app/logout"><button class="link">Sign out</button></form>'
            f'</div></header>') if active else ""
    doc = (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
           f'initial-scale=1"><meta name="robots" content="noindex"><title>{_e(title)} · Peppermint</title>'
           f'<style>{CSS}</style><body>{head}{_banner(warning)}{body}<script nonce="{nonce}">{JS}</script></body></html>')
    return HTMLResponse(doc)


def _banner(warning: str | None) -> str:
    if not warning:
        return ""
    return (f'<div class="banner" role="alert"><b>Data may be out of date.</b> '
            f'{_e(warning.removeprefix("Data may be out of date: "))} '
            f'<span class="muted">Check with <code>peppermint service status</code> on the server.</span></div>')


def _secure(resp: Response, nonce: str) -> Response:
    resp.headers["Content-Security-Policy"] = (
        f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; img-src 'self' data:; "
        f"form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


def _rolling(vals: list[Any], n: int = 7) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(vals)):
        w = [A.num(v) for v in vals[max(0, i - n + 1): i + 1]]
        w = [v for v in w if v is not None]
        out.append(round(sum(w) / len(w), 2) if len(w) >= max(3, n // 2) else None)
    return out


def _range_tabs(path: str, current: int, options: list[int], extra: str = "") -> str:
    lab = lambda d: f"{d} days" if d < 365 else ("1 year" if d == 365 else f"{d // 365} years")
    return '<div class="tabs">' + "".join(
        f'<a href="{path}?days={d}{extra}" class="{"on" if d == current else ""}">{lab(d)}</a>' for d in options) + "</div>"


def _days(request: Request, default: int, options: list[int]) -> int:
    try:
        d = int(request.query_params.get("days", default))
    except ValueError:
        d = default
    return d if d in options else default


# ------------------------------------------------------------------ pages
def page_today(svc) -> tuple[str, str]:
    r, o = svc.readiness(None), svc.daily_overview(None)
    night, day, hrv, form = o["last_night_sleep"], o["day"], o["hrv"], o["training_form"]
    score = r.get("score")
    tone = {"ready to push": "--good", "normal training": "--good", "keep it easy": "--warn"}.get(r.get("label"), "--bad")
    flags = "".join(f'<li>{_e(f)}</li>' for f in r.get("flags") or [])
    trained = r.get("already_trained_today")
    if trained:
        trained["workouts"] = [sport_name(w.split(" ", 1)[0]) + " " + w.split(" ", 1)[1] for w in trained["workouts"]]
    trained_html = (f'<div class="note"><b>Already trained today:</b> {_e(", ".join(trained["workouts"]))} '
                    f'(load ≈ {trained["load"]}). The score is last night\'s recovery; today\'s training is not in it.</div>'
                    if trained else "")
    comps = r.get("components") or {}
    detail = {
        "hrv": lambda c: f"{_f(c.get('last_night'))} ms vs your 28-night mean {_f(c.get('baseline_mean'), 1)}",
        "resting_hr": lambda c: f"{_f(c.get('last_night'))} bpm vs your mean {_f(c.get('baseline_mean'), 1)}",
        "sleep": lambda c: f"{_f(c.get('hours'), 1)} h (your mean {_f(c.get('baseline_hours'), 1)} h), Garmin score {_f(c.get('garmin_sleep_score'))}",
        "training_form": lambda c: f"form (TSB) {_f(c.get('form_tsb'), 1)}",
    }
    names = {"hrv": "HRV", "resting_hr": "Resting HR", "sleep": "Sleep", "training_form": "Training form"}
    comp_rows = "".join(
        f'<tr><td>{names.get(k, k)}<div class="small muted">weight {int(c.get("weight", 0) * 100)}%</div></td>'
        f'<td style="width:38%">{meter(c.get("score"), names.get(k, k))}'
        f'<div class="small muted only-narrow">{_e(detail.get(k, lambda c: "")(c))}</div></td><td class="num">{_f(c.get("score"))}</td>'
        f'<td class="small muted only-wide">{_e(detail.get(k, lambda c: "")(c))}</td></tr>' for k, c in comps.items())

    if night.get("no_data"):
        sleep_html = '<p class="muted">No sleep recorded last night.</p>'
    else:
        stages = segmented_bar([("Deep", night.get("deep_min"), "--s1"), ("Light", night.get("light_min"), "--s2"),
                                ("REM", night.get("rem_min"), "--s3"), ("Awake", night.get("awake_min"), "--s4")],
                               lambda m: f"{int(m // 60)}h{int(m % 60):02d}" if m >= 60 else f"{m:.0f}m")
        sleep_html = (f'<div class="stats"><div class="stat"><div class="v">{_f(night.get("sleep_hours"), 1)} h</div><div class="k">asleep</div></div>'
                      f'<div class="stat"><div class="v">{_f(night.get("score"))}</div><div class="k">Garmin score {_e((night.get("quality") or "").title())}</div></div>'
                      f'<div class="stat"><div class="v">{_e(str(night.get("bedtime", ""))[11:16])}–{_e(str(night.get("wake_time", ""))[11:16])}</div><div class="k">bed – wake</div></div></div>'
                      f'<div style="margin-top:12px">{stages}</div>')
    hrv_html = ('<p class="muted">No HRV last night.</p>' if hrv.get("no_data") or hrv.get("last_night_avg") is None else
                f'<div class="stats"><div class="stat"><div class="v">{_f(hrv.get("last_night_avg"))} ms</div><div class="k">last night</div></div>'
                f'<div class="stat"><div class="v">{_f(hrv.get("weekly_avg"))} ms</div><div class="k">7-night average</div></div>'
                f'<div class="stat"><div class="v">{_f(hrv.get("baseline_low"))}–{_f(hrv.get("baseline_high"))}</div><div class="k">Garmin balanced range</div></div></div>'
                f'<p class="small muted" style="margin:10px 0 0">Garmin status: {_e((hrv.get("status") or "—").title())}</p>')
    day_html = ('<p class="muted">No daily summary yet.</p>' if day.get("no_data") else
                f'<div class="stats"><div class="stat"><div class="v">{_f(day.get("resting_hr"))}</div><div class="k">resting HR (bpm)</div></div>'
                f'<div class="stat"><div class="v">{_f(day.get("body_battery_now"))}</div><div class="k">Body Battery now (high {_f(day.get("body_battery_high"))}, low {_f(day.get("body_battery_low"))})</div></div>'
                f'<div class="stat"><div class="v">{_f(day.get("steps"))}</div><div class="k">steps</div></div>'
                f'<div class="stat"><div class="v">{_f(day.get("avg_stress"))}</div><div class="k">average stress</div></div>'
                f'<div class="stat"><div class="v">{_f(day.get("intensity_minutes"))}</div><div class="k">intensity minutes</div></div></div>')
    form_html = (f'<div class="stats"><div class="stat"><div class="v">{_f(form.get("fitness_ctl"), 1)}</div><div class="k">fitness (CTL)</div></div>'
                 f'<div class="stat"><div class="v">{_f(form.get("fatigue_atl"), 1)}</div><div class="k">fatigue (ATL)</div></div>'
                 f'<div class="stat"><div class="v">{_f(form.get("form_tsb"), 1)}</div><div class="k">form (TSB)</div></div>'
                 f'<div class="stat"><div class="v">{_f(form.get("acwr"), 2)}</div><div class="k">ACWR (0.8–1.3 is the usual range)</div></div></div>'
                 f'<p class="est" style="margin:10px 0 0">Load is estimated from heart rate: Garmin does not share its own number. '
                 f'<a href="/app/training">Training →</a></p>')
    ws = o.get("workouts") or []
    w_rows = "".join(_workout_row(w) for w in ws)
    w_html = (f'<table class="num"><thead><tr><th>Time</th><th>Sport</th><th>Duration</th><th>Avg HR</th><th>Load</th></tr></thead>'
              f'<tbody>{w_rows}</tbody></table>' if ws else '<p class="muted">No workouts yet today.</p>')

    body = f"""<main>
<div class="card"><div class="hero"><div><div class="muted small">Readiness · {_e(r.get("date"))}</div>
<div class="big">{_f(score)}</div></div><div><span class="pill"><span class="dot" style="background:var({tone})"></span>{_e((r.get("label") or "not enough data").capitalize())}</span>
<p class="small muted" style="margin:8px 0 0;max-width:460px">Last night's HRV, resting HR and sleep against your own previous
{_e(r.get("baseline_nights") or 0)} nights, plus training form. A heuristic, not medical advice.</p>
{f'<ul class="small">{flags}</ul>' if flags else ''}</div></div>{trained_html}
<table class="comp" style="margin-top:14px"><tbody>{comp_rows}</tbody></table></div>
<div class="grid2"><div class="card"><h2>Last night</h2>{sleep_html}</div><div class="card"><h2>HRV</h2>{hrv_html}</div>
<div class="card"><h2>Today</h2>{day_html}</div><div class="card"><h2>Training form</h2>{form_html}</div></div>
<div class="card" style="margin-top:16px"><h2>Workouts today</h2>{w_html}</div></main>"""
    return "Today", body


def _workout_row(w: dict, with_date: bool = False) -> str:
    est = ' <span class="est" title="Estimated from heart rate">est.</span>' if w.get("training_load_source") == "hr_trimp" else ""
    flags = "".join(f'<div class="flag">{_e(f.split(":")[0])}</div>' for f in w.get("flags") or [])
    start = str(w.get("start_local", ""))
    when = _e(start[:16] if with_date else start[11:16])
    dist = (f'<td>{_f(w.get("distance_km"), 2)} km</td>' if w.get("distance_km") else "<td>—</td>") if with_date else ""
    return (f'<tr><td>{when}</td><td>{_e(sport_name(w.get("type")))}{flags}</td><td>{_f(w.get("duration_min"))} min</td>'
            f'<td>{_f(w.get("avg_hr"))}</td><td>{_f(w.get("training_load"))}{est}</td>{dist}</tr>')


TREND_RANGES = [30, 90, 180, 365]


def page_trends(svc, days: int) -> tuple[str, str]:
    e = svc.day(None)
    s = svc.shift(e, -(days - 1))
    blocks = []
    specs = [
        ("hrv", "Overnight HRV", "ms", "Higher than your usual usually means better recovered.", "line"),
        ("resting_hr", "Resting heart rate", "bpm", "Lower is usually better; a jump of several bpm often means fatigue, illness or alcohol.", "line"),
        ("sleep_hours", "Sleep", "h", "Hours asleep, dated by the morning you woke.", "bar"),
        ("steps", "Steps", "", "Daily step count.", "bar"),
    ]
    for metric, name, unit, why, kind in specs:
        series = svc.metric_series(metric, s, e)
        dates = [d for d, _ in series]
        vals = [A.num(v) for _, v in series]
        avg7 = _rolling(vals, 7)
        t = A.trend(series)
        u = f" {unit}" if unit else ""
        digits = 1 if metric == "sleep_hours" else 0
        summary = (f'Last 7 days {_f(t.get("avg_last_7d"), digits)}{u} · last 28 days {_f(t.get("avg_last_28d"), digits)}{u} · '
                   f'range {_f(t.get("min"), digits)}–{_f(t.get("max"), digits)}{u}')
        main_s = {"name": "Nightly" if metric != "steps" else "Daily", "values": vals, "color": "--s1"}
        avg_s = {"name": "7-day average", "values": avg7, "color": "--s2"}
        chart = xy_chart(f"c-{metric}", dates, lines=[main_s, avg_s] if kind == "line" else [avg_s],
                         bars=[main_s] if kind == "bar" else [], unit=unit and f" {unit}", title=name,
                         fmt=compact if metric == "steps" else ((lambda v: f"{v:g}") if metric == "sleep_hours" else (lambda v: f"{v:.0f}")))
        leg = legend([(main_s["name"], "--s1", "line" if kind == "line" else "bar"), ("7-day average", "--s2", "line")])
        table = data_table(dates, [(f"{main_s['name']}{u}", vals), (f"7-day avg{u}", avg7)],
                           fmt=(lambda v: f"{v:,.1f}") if digits else (lambda v: f"{v:,.0f}"))
        blocks.append(f'<div class="card" style="margin-top:16px"><h2>{name}</h2><p class="small muted" style="margin:-6px 0 8px">'
                      f'{_e(why)}</p>{leg}{chart}<p class="small" style="margin:6px 0 0">{summary}</p>{table}</div>')
    body = (f'<main><h1>Trends</h1><p class="muted small">{s} to {e}. Hover or tap a chart for exact values.</p>'
            f'{_range_tabs("/app/trends", days, TREND_RANGES)}{"".join(blocks)}</main>')
    return "Trends", body


TRAIN_RANGES = [90, 180, 365]


def page_training(svc, days: int) -> tuple[str, str]:
    e = svc.day(None)
    s = svc.shift(e, -(days - 1))
    pmc = svc.pmc(s, e)
    dates = [p["date"] for p in pmc]
    ctl = [p["fitness_ctl"] for p in pmc]
    atl = [p["fatigue_atl"] for p in pmc]
    tsb = [p["form_tsb"] for p in pmc]
    today = pmc[-1] if pmc else {}
    c1 = xy_chart("c-ctl", dates, lines=[{"name": "Fitness (CTL)", "values": ctl, "color": "--s1"},
                                          {"name": "Fatigue (ATL)", "values": atl, "color": "--s2"}],
                  title="Fitness and fatigue", y_min=0)
    c2 = xy_chart("c-tsb", dates, bars=[{"name": "Form (TSB)", "values": tsb, "color": "--pos"}], diverging=True,
                  title="Form")
    tl = svc.training_load(s, e)
    weeks = tl["weekly_volume"]
    totals: dict[str, float] = {}
    for w in weeks:
        for sp, v in w["by_sport"].items():
            totals[sp] = totals.get(sp, 0) + (v.get("load") or 0)
    top = [sp for sp, _ in sorted(totals.items(), key=lambda kv: -kv[1])[:3]]  # 3 hues + Other
    wdates = [w["week_of"] for w in weeks]
    series = [{"name": sport_name(sp), "color": c,
               "values": [round(w["by_sport"].get(sp, {}).get("load", 0) or 0) for w in weeks]}
              for sp, c in zip(top, ["--s1", "--s2", "--s3"])]
    other = [round(sum((v.get("load") or 0) for sp, v in w["by_sport"].items() if sp not in top)) for w in weeks]
    if any(other):
        series.append({"name": "Other", "color": "--other", "values": other})
    c3 = xy_chart("c-weekly", wdates, bars=series, title="Weekly load by sport")
    partial = [w["week_of"] for w in weeks if w.get("partial_week")]
    m = tl["load_method"]
    body = f"""<main><h1>Training</h1><p class="muted small">{s} to {e}.</p>{_range_tabs("/app/training", days, TRAIN_RANGES)}
<div class="card" style="margin-top:16px"><div class="stats">
<div class="stat"><div class="v">{_f(today.get("fitness_ctl"), 1)}</div><div class="k">fitness (CTL, 42-day)</div></div>
<div class="stat"><div class="v">{_f(today.get("fatigue_atl"), 1)}</div><div class="k">fatigue (ATL, 7-day)</div></div>
<div class="stat"><div class="v">{_f(today.get("form_tsb"), 1)}</div><div class="k">form (TSB)</div></div>
<div class="stat"><div class="v">{_f(today.get("acwr"), 2)}</div><div class="k">ACWR</div></div></div>
<p class="est" style="margin:12px 0 0">{LOAD_NOTE_PEOPLE} Max heart rate used: {_f(m["max_hr_used"])} bpm, estimated from your
workout peaks{"" if "estimated" in (m.get("max_hr_from") or "") else " (set by you)"}.</p></div>
<div class="card" style="margin-top:16px"><h2>Fitness and fatigue</h2>{legend([("Fitness (CTL)", "--s1", "line"), ("Fatigue (ATL)", "--s2", "line")])}{c1}
{data_table(dates, [("Fitness", ctl), ("Fatigue", atl), ("Form", tsb)], fmt=lambda v: f"{v:.1f}")}</div>
<div class="card" style="margin-top:16px"><h2>Form (TSB)</h2><p class="small muted" style="margin:-6px 0 8px">Fitness minus fatigue,
going into each day. Below zero: carrying recent load. Well above zero: fresh, or losing fitness.</p>
{legend([("Fresher (positive)", "--pos", "bar"), ("More fatigued (negative)", "--neg", "bar")])}{c2}</div>
<div class="card" style="margin-top:16px"><h2>Weekly load by sport</h2>{legend([(x["name"], x["color"], "bar") for x in series])}{c3}
<p class="small muted" style="margin:6px 0 0">Weeks start on Monday.{" Partial weeks at the edges of the range: " + ", ".join(partial) + "." if partial else ""}</p>
{data_table(wdates, [(x["name"], x["values"]) for x in series])}</div></main>"""
    return "Training", body


WORKOUT_RANGES = [30, 90, 365, 730]


def page_workouts(svc, days: int, sport: str) -> tuple[str, str]:
    e = svc.day(None)
    s = svc.shift(e, -(days - 1))
    everything = svc.workouts(s, e, None, limit=0)["summary"]
    r = svc.workouts(s, e, sport or None, limit=200)
    sm = r["summary"]
    sports = sorted(everything.get("sports_in_range", {}).items(), key=lambda kv: -kv[1])
    opts = '<option value="">All sports</option>' + "".join(
        f'<option value="{_e(k)}"{" selected" if k == sport else ""}>{_e(sport_name(k))} ({v})</option>' for k, v in sports)
    months, d = [], dt.date.fromisoformat(s).replace(day=1)
    while d <= dt.date.fromisoformat(e):
        months.append(d.isoformat()[:7])
        d = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    counts = [sm["by_month"].get(mo, {}).get("count", 0) for mo in months]
    hours = [sm["by_month"].get(mo, {}).get("hours", 0) for mo in months]
    chart = xy_chart("c-months", [f"{mo}-01" for mo in months], bars=[{"name": "Workouts", "values": counts, "color": "--s1"}],
                     title="Workouts per month", x_label=month_label)
    edges = [m for m in {months[0], months[-1]} if A.month_is_partial(m, s, e)]
    partial_note = ("Partial month" + ("s" if len(edges) > 1 else "") + " at the edges of the range: "
                    + ", ".join(month_label(m + "-01") for m in sorted(edges)) + ".") if edges else ""
    rows = "".join(_workout_row(w, with_date=True) for w in r["workouts"])
    flagged = sm.get("flagged") or []
    without = sm.get("without_flagged")
    flag_note = (f'<p class="small muted">{len(flagged)} flagged session(s) are probably not real training '
                 f'(see the table). Without them: {without["count"]} workouts, {without["total_hours"]} h.</p>' if flagged else "")
    more = (f'<p class="small muted">Showing the {len(r["workouts"])} most recent of {sm["count"]}. '
            f'Pick a shorter range to see older ones.</p>' if r.get("workouts_note") else "")
    sport_q = f"&sport={quote(sport)}" if sport else ""
    body = f"""<main><h1>Workouts</h1><p class="muted small">{s} to {e}.</p>
<form method="get" action="/app/workouts" style="margin-top:10px"><input type="hidden" name="days" value="{days}">
<select name="sport" aria-label="Sport">{opts}</select> <button class="pill" type="submit">Filter</button></form>
{_range_tabs("/app/workouts", days, WORKOUT_RANGES, sport_q)}
<div class="card" style="margin-top:16px"><div class="stats">
<div class="stat"><div class="v">{sm["count"]}</div><div class="k">workouts</div></div>
<div class="stat"><div class="v">{_f(sm["total_hours"], 1)} h</div><div class="k">total time</div></div>
<div class="stat"><div class="v">{_f(sm["total_load"])}</div><div class="k">total load (est.)</div></div>
<div class="stat"><div class="v">{everything["count"]}</div><div class="k">all sports</div></div></div>{flag_note}</div>
<div class="card" style="margin-top:16px"><h2>Per month</h2>{chart}{f'<p class="small muted" style="margin:6px 0 0">{partial_note}</p>' if partial_note else ""}{data_table([f"{mo}-01" for mo in months], [("Workouts", counts), ("Hours", hours)], fmt=lambda v: f"{v:g}")}</div>
<div class="card" style="margin-top:16px"><h2>Sessions</h2>{more}<div class="tscroll" style="max-height:none">
<table class="num"><thead><tr><th>Start</th><th>Sport</th><th>Duration</th><th>Avg HR</th><th>Load</th><th>Distance</th></tr></thead>
<tbody>{rows}</tbody></table></div></div></main>"""
    return "Workouts", body


# ------------------------------------------------------------------ routes
def register_web(mcp, app) -> WebAuth:
    auth = WebAuth(app.settings)
    svc = app.service

    def nonce() -> str:
        return secrets.token_urlsafe(16)

    def signed_in(request: Request) -> bool:
        return auth.valid(request.cookies.get(COOKIE))

    def to_login(request: Request) -> RedirectResponse:
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/app/login?next={quote(nxt)}", 303)

    def render(title: str, body: str, active: str) -> Response:
        n = nonce()
        f = svc.freshness()
        return _secure(_page(title, body, active, f["last_sync"], n, f["warning"]), n)

    def guarded(builder, active: str):
        async def handler(request: Request):
            if not signed_in(request):
                return to_login(request)
            import anyio

            title, body = await anyio.to_thread.run_sync(lambda: builder(request))
            return render(title, body, active)
        return handler

    def login_form(error: str = "", nxt: str = "/app", status: int = 200) -> Response:
        n = nonce()
        no_pw = not auth.password_hash()
        msg = ('<p class="err">No owner password is set. On the server run: <code>peppermint set-password</code></p>'
               if no_pw else (f'<p class="err">{_e(error)}</p>' if error else ""))
        body = (f'<div class="login"><div class="card"><h1>Peppermint</h1><p class="muted small">Your health dashboard. '
                f'Sign in with the owner password.</p>{msg}<form method="post" action="/app/login">'
                f'<input type="hidden" name="next" value="{_e(nxt)}"><input type="password" name="password" '
                f'placeholder="Owner password" autocomplete="current-password" autofocus required>'
                f'<button type="submit">Sign in</button></form></div></div>')
        resp = _secure(_page("Sign in", body, nonce=n), n)
        resp.status_code = status
        return resp

    def safe_next(v: str | None) -> str:
        v = v or "/app"
        return v if v.startswith("/app") and not v.startswith("//") else "/app"

    @mcp.custom_route("/", methods=["GET"], include_in_schema=False)
    async def root(request: Request):
        return RedirectResponse("/app", 303)

    @mcp.custom_route("/app/login", methods=["GET", "POST"], include_in_schema=False)
    async def login(request: Request):
        if request.method == "GET":
            if signed_in(request):
                return RedirectResponse(safe_next(request.query_params.get("next")), 303)
            return login_form(nxt=safe_next(request.query_params.get("next")))
        form = await request.form()
        nxt = safe_next(str(form.get("next", "")))
        import anyio

        ok = await anyio.to_thread.run_sync(auth.try_password, str(form.get("password", "")))
        if ok is None:
            return login_form("Too many wrong passwords. Try again in 15 minutes.", nxt, 429)
        if not ok:
            return login_form("Wrong password.", nxt, 401)
        resp = RedirectResponse(nxt, 303)
        https = request.url.scheme == "https" or str(app.settings.public_url or "").startswith("https://")
        resp.set_cookie(COOKIE, auth.new_cookie(), max_age=SESSION_TTL, httponly=True, samesite="lax",
                        secure=https, path="/app")
        return resp

    @mcp.custom_route("/app/logout", methods=["POST"], include_in_schema=False)
    async def logout(request: Request):
        resp = RedirectResponse("/app/login", 303)
        resp.delete_cookie(COOKIE, path="/app")
        return resp

    for path, builder, active in [
        ("/app", lambda rq: page_today(svc), "/app"),
        ("/app/trends", lambda rq: page_trends(svc, _days(rq, 90, TREND_RANGES)), "/app/trends"),
        ("/app/training", lambda rq: page_training(svc, _days(rq, 180, TRAIN_RANGES)), "/app/training"),
        ("/app/workouts", lambda rq: page_workouts(svc, _days(rq, 365, WORKOUT_RANGES),
                                                   (rq.query_params.get("sport") or "").strip()[:40]), "/app/workouts"),
    ]:
        mcp.custom_route(path, methods=["GET"], include_in_schema=False)(guarded(builder, active))
    return auth
