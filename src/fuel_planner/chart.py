"""Inline SVG of a session's intensity, with fueling points marked above it."""
from datetime import datetime

from markupsafe import Markup, escape

from .workouts import total_seconds

W, H, LEFT, RIGHT, TOP, BASE = 900, 230, 44, 22, 48, 200


def profile_chart(segments, events):
    total = total_seconds(segments)
    top = max(1.1, max(max(s["i0"], s["i1"]) for s in segments) * 1.05)

    def x(t):
        return LEFT + (W - LEFT - RIGHT) * t / total

    def y(i):
        return BASE - (BASE - TOP) * i / top

    out = [f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" '
           f'aria-label="Intensity over time with {len(events)} fueling points; the schedule below lists each one">']
    for level in (0.5, 1.0):
        out.append(f'<line class="grid" x1="{LEFT}" x2="{W - RIGHT}" y1="{y(level):.1f}" y2="{y(level):.1f}"/>'
                   f'<text class="tick" x="{LEFT - 6}" y="{y(level) + 4:.1f}" text-anchor="end">{level:.0%}</text>')
    pts, t = [f"{x(0):.1f},{BASE}"], 0.0
    hits = []
    for s in segments:
        a, b = x(t), x(t + s["s"])
        pts += [f"{a:.1f},{y(s['i0']):.1f}", f"{b:.1f},{y(s['i1']):.1f}"]
        level = f"{s['i0']:.0%}" if s["i0"] == s["i1"] else f"{s['i0']:.0%} to {s['i1']:.0%}"
        tip = f"{_clock(t)} to {_clock(t + s['s'])} · {s['label'] or 'Step'} at {level}"
        hits.append(f'<rect class="hit" x="{a:.1f}" y="{TOP}" width="{max(b - a, .5):.1f}" height="{BASE - TOP}" '
                    f'data-tip="{escape(tip)}"/>')
        t += s["s"]
    pts.append(f"{x(total):.1f},{BASE}")
    out.append(f'<polygon class="effort" points="{" ".join(pts)}"/><line class="axis" x1="{LEFT}" x2="{W - RIGHT}" y1="{BASE}" y2="{BASE}"/>')
    step = next(s for s in (300, 600, 900, 1800, 3600, 7200, 14400, 28800) if total / s <= 9 or s == 28800)
    for k in range(int(total // step) + 1):
        out.append(f'<text class="tick" x="{x(k * step):.1f}" y="{BASE + 18}" text-anchor="middle">{_clock(k * step)}</text>')
    out += hits
    for e in events:
        ex = x(e["t"])
        tip = f"{_clock(e['t'])} · {e['name']}" + (f" · {e['carbs']:g} g carbs" if e["carbs"] else "")
        out.append(f'<g data-tip="{escape(tip)}"><line class="stem" x1="{ex:.1f}" x2="{ex:.1f}" y1="26" y2="{BASE}"/>'
                   f'<circle class="fuel{"" if e["carbs"] else " salt"}" cx="{ex:.1f}" cy="20" r="7"/><circle class="hit" cx="{ex:.1f}" cy="20" r="16"/></g>')
    out.append("</svg>")
    return Markup("".join(out))


def _clock(s):
    return f"{int(s) // 3600}:{int(s) % 3600 // 60:02d}"


def history_chart(logs):
    """Carbs per hour for each logged session, oldest first: a bar for what you had, a line for the plan."""
    w, left, right, top, base = 900, 44, 14, 24, 190
    high = max(max(r["rate"], r["totals"]["carbs_per_hour"]) for r in logs)
    step = next(s for s in (10, 20, 30, 50, 100, 200) if high / s <= 5 or s == 200)
    ceiling = step * max(1, -(-high // step))
    slot = (w - left - right) / len(logs)
    bar = min(44, slot * 0.55)

    def y(v):
        return base - (base - top) * v / ceiling

    out = [f'<svg class="chart" viewBox="0 0 {w} 236" role="img" '
           f'aria-label="Carbs per hour in your last {len(logs)} sessions; each one is listed below">']
    for k in range(int(ceiling // step) + 1):
        out.append(f'<line class="grid" x1="{left}" x2="{w - right}" y1="{y(k * step):.1f}" y2="{y(k * step):.1f}"/>'
                   f'<text class="tick" x="{left - 8}" y="{y(k * step) + 4:.1f}" text-anchor="end">{k * step}</text>')
    best = max(logs, key=lambda r: r["rate"])
    for i, r in enumerate(logs):
        mid, plan = left + slot * (i + 0.5), r["totals"]["carbs_per_hour"]
        day = datetime.fromisoformat(r["start_at"])
        x0, y0, radius = mid - bar / 2, y(r["rate"]), min(4, base - y(r["rate"]))
        gut = f"Gut {r['gut']}/5" if r["gut"] else ""
        tip = f"{r['title']} · had {r['rate']:.0f} g/h, planned {plan:.0f} g/h" + (f" · {gut}" if gut else "")
        out.append(f'<g data-tip="{escape(tip)}"><rect class="hit" x="{mid - slot / 2:.1f}" y="{top}" width="{slot:.1f}" height="{230 - top}"/>'
                   f'<path class="had" d="M{x0:.1f},{base}V{y0 + radius:.1f}q0,-{radius:.1f} {radius:.1f},-{radius:.1f}'
                   f'H{x0 + bar - radius:.1f}q{radius:.1f},0 {radius:.1f},{radius:.1f}V{base}Z"/>'
                   f'<line class="planned" x1="{x0 - 5:.1f}" x2="{x0 + bar + 5:.1f}" y1="{y(plan):.1f}" y2="{y(plan):.1f}"/>'
                   f'<text class="tick" x="{mid:.1f}" y="{base + 18}" text-anchor="middle">{day:%b} {day.day}</text>'
                   f'<text class="tick{" trouble" if (r["gut"] or 5) <= 2 else ""}" x="{mid:.1f}" y="{base + 35}" text-anchor="middle">'
                   f'{"▲ " if (r["gut"] or 5) <= 2 else ""}{gut}</text>')
        if r is best or i == len(logs) - 1:
            out.append(f'<text class="value" x="{mid:.1f}" y="{min(y0, y(plan)) - 7:.1f}" text-anchor="middle">{r["rate"]:.0f}</text>')
        out.append("</g>")
    return Markup("".join(out) + "</svg>")
