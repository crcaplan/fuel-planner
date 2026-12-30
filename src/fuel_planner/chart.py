"""Inline SVG of a session's intensity, with fueling points marked above it."""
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
