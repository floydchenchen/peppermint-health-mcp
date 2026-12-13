"""Server-side SVG charts for the dashboard. No JavaScript library and no CDN: the page
loads nothing from third parties, so no one else sees that you opened your health data.

Follows the house data-viz rules: one y-axis per chart, 2px lines, bars <= 24px with a
4px rounded data end, hairline grid, a legend whenever there are 2+ series, colours by
role (CSS variables, light and dark steps), and a table view under every chart. A small
inline script (in web.py) adds the hover crosshair + tooltip from the data-* attributes.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import math
from typing import Any, Callable, Sequence

W, H = 720, 220
ML, MR, MT, MB = 14, 46, 12, 26  # y ticks sit on the RIGHT, next to the newest data (phones scroll there)

Fmt = Callable[[float], str]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def nice_ticks(lo: float, hi: float, n: int = 4) -> list[float]:
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks, t = [], start
    while t <= hi + step * 0.5:
        ticks.append(round(t, 6))
        t += step
    return ticks


def _fmt_default(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 100 or float(v).is_integer() else f"{v:,.1f}"


def _date_label(d: str, with_year: bool = False) -> str:
    x = dt.date.fromisoformat(d)
    return x.strftime("%b %-d" + (" %Y" if with_year else ""))


def legend(items: Sequence[tuple[str, str, str]]) -> str:
    """items: (label, css colour var, kind 'line' | 'bar' | 'dash')."""
    out = []
    for label, color, kind in items:
        sw = (f'<svg width="18" height="10" aria-hidden="true"><line x1="1" y1="5" x2="17" y2="5" stroke="var({color})" '
              f'stroke-width="2" stroke-linecap="round"{" stroke-dasharray=\"4 3\"" if kind == "dash" else ""}/></svg>'
              if kind in ("line", "dash") else
              f'<svg width="12" height="12" aria-hidden="true"><rect x="1" y="1" width="10" height="10" rx="2" fill="var({color})"/></svg>')
        out.append(f'<span class="lg">{sw}{html.escape(label)}</span>')
    return f'<div class="legend">{"".join(out)}</div>'


def xy_chart(
    chart_id: str,
    dates: list[str],
    *,
    lines: Sequence[dict] = (),
    bars: Sequence[dict] = (),
    fmt: Fmt = _fmt_default,
    unit: str = "",
    y_min: float | None = None,
    y_max: float | None = None,
    diverging: bool = False,
    title: str = "",
    x_label: Callable[[str, bool], str] | None = None,
) -> str:
    """One chart over dates. `lines`: [{name, values, color, dash?}], drawn on top.
    `bars`: [{name, values, color}] stacked in order (one series = plain bars).
    `diverging`: bars about zero, positive and negative coloured by sign (bars[0] only)."""
    n = len(dates)
    if n == 0:
        return '<p class="muted">No data in this range.</p>'
    pw, ph = W - ML - MR, H - MT - MB
    band = pw / n

    vals: list[float] = []
    for s in lines:
        vals += [v for v in map(_num, s["values"]) if v is not None]
    if bars:
        if diverging:
            vals += [v for v in map(_num, bars[0]["values"]) if v is not None] + [0.0]
        else:
            for i in range(n):
                vals.append(sum(_num(s["values"][i]) or 0 for s in bars))
            vals.append(0.0)
    if not vals:
        return '<p class="muted">No data in this range.</p>'
    lo = min(vals) if y_min is None else y_min
    hi = max(vals) if y_max is None else y_max
    if not bars and y_min is None:  # lines: pad so the line does not sit on the frame
        pad = (hi - lo) * 0.12 or 1
        lo, hi = lo - pad, hi + pad
    ticks = nice_ticks(lo, hi, 4 if bars else 5)
    lo, hi = min(ticks[0], lo), max(ticks[-1], hi)
    y = lambda v: MT + ph - (v - lo) / (hi - lo) * ph
    x = lambda i: ML + band * i + band / 2

    p: list[str] = []
    for t in ticks:  # hairline grid + y tick labels
        p.append(f'<line class="grid" x1="{ML}" x2="{W - MR}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>')
        p.append(f'<text class="tick" x="{W - MR + 6}" y="{y(t) + 4:.1f}" text-anchor="start">{html.escape(fmt(t))}</text>')
    if bars or diverging:
        p.append(f'<line class="axis" x1="{ML}" x2="{W - MR}" y1="{y(0):.1f}" y2="{y(0):.1f}"/>')

    span_days = (dt.date.fromisoformat(dates[-1]) - dt.date.fromisoformat(dates[0])).days
    step = max(1, round(n / 6))
    lab = x_label or _date_label
    for i in range(0, n, step):  # x tick labels; keep the edge ones inside the frame
        anchor = "start" if x(i) < ML + 24 else ("end" if x(i) > W - MR - 24 else "middle")
        p.append(f'<text class="tick" x="{x(i):.1f}" y="{H - 8}" text-anchor="{anchor}">'
                 f'{html.escape(lab(dates[i], span_days > 300))}</text>')

    bw = max(1.0, min(24.0, band * 0.72))
    r = 4 if bw >= 10 else (1.5 if bw >= 4 else 0)
    gap = 2 if bw >= 6 else 0
    for i in range(n):
        if diverging and bars:
            v = _num(bars[0]["values"][i])
            if v is None or v == 0:
                continue
            color = "--pos" if v > 0 else "--neg"
            y0, y1 = (y(v), y(0)) if v > 0 else (y(0), y(v))
            p.append(_bar(x(i) - bw / 2, y0, bw, y1 - y0, color, r, top=v > 0))
            continue
        base = 0.0
        segs = [(s, _num(s["values"][i]) or 0) for s in bars]
        segs = [(s, v) for s, v in segs if v > 0]
        for k, (s, v) in enumerate(segs):
            top_y, bot_y = y(base + v), y(base)
            last = k == len(segs) - 1
            h = bot_y - top_y - (0 if last else gap)  # 2px surface gap above each lower segment
            if h > 0.3:  # only the top segment gets the rounded data end
                p.append(_bar(x(i) - bw / 2, top_y + (0 if last else gap), bw, h, s["color"], r if last else 0))
            base += v

    for s in lines:
        d, pen = [], False
        for i, v in enumerate(s["values"]):
            v = _num(v)
            if v is None:
                pen = False
                continue
            d.append(f'{"L" if pen else "M"}{x(i):.1f},{y(v):.1f}')
            pen = True
        dash = ' stroke-dasharray="5 4"' if s.get("dash") else ""
        p.append(f'<path class="ln" d="{"".join(d)}" stroke="var({s["color"]})"{dash}/>')
        last = next(((i, _num(v)) for i, v in reversed(list(enumerate(s["values"]))) if _num(v) is not None), None)
        if last and not s.get("dash"):  # end dot: where the line stands now
            p.append(f'<circle cx="{x(last[0]):.1f}" cy="{y(last[1]):.1f}" r="4" fill="var({s["color"]})" class="ring"/>')

    series_meta = [{"name": s["name"], "color": s["color"], "values": [_num(v) for v in s["values"]]}
                   for s in [*bars, *lines]]
    data = html.escape(json.dumps({"x": dates, "s": series_meta, "unit": unit, "ml": ML, "band": band, "w": W}))
    label = html.escape(title or "chart")
    return (f'<div class="cw"><svg class="chart" id="{chart_id}" viewBox="0 0 {W} {H}" role="img" aria-label="{label}" '
            f'data-chart="{data}">{"".join(p)}<line class="xh" x1="0" x2="0" y1="{MT}" y2="{MT + ph}"/>'
            f'<rect class="hit" x="{ML}" y="{MT}" width="{pw}" height="{ph}"/></svg></div>')


def _bar(x0: float, y0: float, w: float, h: float, color: str, r: float, top: bool = True) -> str:
    """A bar with a rounded data end (top for positive, bottom for negative) and a square base."""
    if h <= 0:
        return ""
    r = min(r, w / 2, h)
    if r <= 0:
        return f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{w:.1f}" height="{h:.1f}" fill="var({color})"/>'
    x1, y1 = x0 + w, y0 + h
    if top:
        d = f"M{x0:.1f},{y1:.1f}V{y0 + r:.1f}Q{x0:.1f},{y0:.1f} {x0 + r:.1f},{y0:.1f}H{x1 - r:.1f}Q{x1:.1f},{y0:.1f} {x1:.1f},{y0 + r:.1f}V{y1:.1f}Z"
    else:
        d = f"M{x0:.1f},{y0:.1f}V{y1 - r:.1f}Q{x0:.1f},{y1:.1f} {x0 + r:.1f},{y1:.1f}H{x1 - r:.1f}Q{x1:.1f},{y1:.1f} {x1:.1f},{y1 - r:.1f}V{y0:.1f}Z"
    return f'<path d="{d}" fill="var({color})"/>'


def data_table(dates: list[str], cols: Sequence[tuple[str, Sequence[Any]]], fmt: Fmt = _fmt_default) -> str:
    """The table view under a chart (newest first), folded by default."""
    head = "".join(f"<th>{html.escape(c)}</th>" for c, _ in cols)
    rows = []
    for i in range(len(dates) - 1, -1, -1):
        cells = "".join(f"<td>{'' if _num(v[i]) is None else html.escape(fmt(_num(v[i])))}</td>" for _, v in cols)
        rows.append(f"<tr><td>{html.escape(str(dates[i]))}</td>{cells}</tr>")
    return (f'<details class="tv"><summary>Show data</summary><div class="tscroll"><table class="num"><thead><tr>'
            f'<th>Date</th>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div></details>')


def segmented_bar(parts: Sequence[tuple[str, float, str]], unit_fmt: Fmt) -> str:
    """One whole split into parts (e.g. sleep stages): 28px tall, 4px corners, a 2px gap
    between parts, the amount inside a part when it fits, and a legend below."""
    total = sum(v for _, v, _ in parts if v and v > 0)
    if not total:
        return ""
    out, legend_items = [], []
    for label, v, color in parts:
        if not v or v <= 0:
            continue
        pct = 100 * v / total
        inner = html.escape(unit_fmt(v)) if pct >= 12 else ""
        out.append(f'<div class="seg" style="flex:{v:.3f};background:var({color})" '
                   f'title="{html.escape(label)}: {html.escape(unit_fmt(v))} ({pct:.0f}%)">{inner}</div>')
        legend_items.append((f"{label} {unit_fmt(v)}", color, "bar"))
    return f'<div class="segbar">{"".join(out)}</div>{legend(legend_items)}'


def meter(score: float | None, label: str = "") -> str:
    """A thin 0-100 bar for a component score."""
    if score is None:
        return '<div class="meter"><span class="muted">n/a</span></div>'
    s = max(0.0, min(100.0, float(score)))
    return (f'<div class="meter" role="img" aria-label="{html.escape(label)} {s:.0f} of 100">'
            f'<div class="track"><div class="fill" style="width:{s:.1f}%"></div></div></div>')
