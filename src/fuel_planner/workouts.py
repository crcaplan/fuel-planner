"""Turn workout files and routes into a list of timed intensity segments.

A segment is {"s": seconds, "i0": start, "i1": end, "label": str}; intensity is a
fraction of threshold (1.0 = FTP / threshold pace / threshold heart rate).
"""
import io
import math

import fitdecode
from defusedxml import ElementTree

MAX_SEGMENTS = 2000
MAX_SECONDS = 48 * 3600
OPEN_STEP_SECONDS = 300
EASY = 0.65


class WorkoutError(ValueError):
    """The file can't be used; the message is shown to the user."""


def seg(seconds, i0, i1=None, label=""):
    return {"s": float(seconds), "i0": round(float(i0), 3),
            "i1": round(float(i0 if i1 is None else i1), 3), "label": label}


def total_seconds(segments):
    return sum(s["s"] for s in segments)


def intensity_at(segments, t):
    for s in segments:
        if t < s["s"]:
            return s["i0"] + (s["i1"] - s["i0"]) * t / s["s"]
        t -= s["s"]
    return segments[-1]["i1"] if segments else 0.0


def intensity_factor(segments):
    """Duration-weighted 4th-power mean, like normalized power / FTP."""
    total = total_seconds(segments)
    if not total:
        return 0.0
    acc = 0.0
    for s in segments:
        a, b = s["i0"], s["i1"]
        mean4 = sum((a + (b - a) * k / 4) ** 4 for k in range(5)) / 5
        acc += mean4 * s["s"]
    return (acc / total) ** 0.25


def _xml(data):
    try:
        return ElementTree.fromstring(data)
    except Exception as exc:
        raise WorkoutError("That file isn't valid XML, so it couldn't be read.") from exc


def _tag(el):
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def parse_workout(filename, data, profile):
    """Return {"name", "segments", "notes"}."""
    ext = filename.lower().rsplit(".", 1)[-1]
    if ext == "zwo":
        result = parse_zwo(data, profile)
    elif ext in ("erg", "mrc"):
        result = parse_erg(data, profile)
    elif ext == "fit":
        result = parse_fit(data, profile)
    elif ext == "gpx":
        raise WorkoutError("That's a GPX route. Put it in the route field instead.")
    else:
        raise WorkoutError("Workout files need to be .zwo, .erg, .mrc or .fit.")
    segs = [s for s in result["segments"] if s["s"] > 0]
    if not segs:
        raise WorkoutError("No workout steps were found in that file.")
    if len(segs) > MAX_SEGMENTS or total_seconds(segs) > MAX_SECONDS:
        raise WorkoutError("That workout is too long to be real (over 48 hours or 2,000 steps).")
    if any(not (0 <= s[k] < 5) or not math.isfinite(s["s"]) for s in segs for k in ("i0", "i1")):
        raise WorkoutError("That file has intensity targets that don't make sense.")
    result["segments"] = segs
    result["name"] = result["name"] or filename.rsplit(".", 1)[0]
    return result


def parse_zwo(data, profile):
    root = _xml(data)
    text = {_tag(e): (e.text or "").strip() for e in root}
    by_distance = text.get("durationType", "").lower() == "distance"
    body = next((e for e in root if _tag(e) == "workout"), None)
    if body is None:
        raise WorkoutError("That .zwo file has no <workout> section.")
    segs, notes = [], []

    def num(el, *names, default=None):
        for n in names:
            if el.get(n) is not None:
                try:
                    return float(el.get(n))
                except ValueError:
                    raise WorkoutError(f"Unreadable value for {n} in that .zwo file.")
        return default

    def secs(value, i):
        return value / (profile["run_threshold_mps"] * max(i, 0.3)) if by_distance else value

    for el in body:
        kind = _tag(el)
        d = num(el, "Duration", default=0)
        lo, hi = num(el, "PowerLow"), num(el, "PowerHigh")
        if kind in ("Warmup", "Cooldown", "Ramp"):
            lo = lo if lo is not None else 0.5
            hi = hi if hi is not None else 0.7
            if kind == "Warmup":
                lo, hi = min(lo, hi), max(lo, hi)
            elif kind == "Cooldown":
                lo, hi = max(lo, hi), min(lo, hi)
            segs.append(seg(secs(d, (lo + hi) / 2), lo, hi,
                            {"Warmup": "Warm-up", "Cooldown": "Cool-down"}.get(kind, "Ramp")))
        elif kind in ("SteadyState", "SolidState"):
            p = num(el, "Power")
            if p is None:
                p = (lo + hi) / 2 if lo is not None and hi is not None else EASY
            segs.append(seg(secs(d, p), p, label="Steady"))
        elif kind == "IntervalsT":
            def power(which):
                p = num(el, f"{which}Power")
                if p is None:
                    a, b = num(el, f"Power{which}Low"), num(el, f"Power{which}High")
                    p = (a + b) / 2 if a is not None and b is not None else None
                return p if p is not None else (1.0 if which == "On" else 0.5)
            on, off = power("On"), power("Off")
            reps = int(num(el, "Repeat", default=1))
            if reps > MAX_SEGMENTS:
                raise WorkoutError("That workout has too many repeats.")
            for _ in range(reps):
                segs.append(seg(secs(num(el, "OnDuration", default=0), on), on, label="Interval"))
                segs.append(seg(secs(num(el, "OffDuration", default=0), off), off, label="Recovery"))
        elif kind in ("FreeRide", "Freeride"):
            segs.append(seg(secs(d, EASY), EASY, label="Free ride"))
            notes.append("Free-ride blocks have no target, so they're treated as endurance pace.")
        elif kind == "MaxEffort":
            segs.append(seg(secs(d, 1.3), 1.3, label="Max effort"))
    return {"name": text.get("name", ""), "segments": segs, "notes": list(dict.fromkeys(notes))}


def parse_erg(data, profile):
    lines = data.decode("utf-8-sig", errors="replace").splitlines()
    name, ftp, percent, in_data, points = "", None, None, False, []
    for raw in lines:
        line = raw.strip()
        upper = line.upper()
        if "[COURSE DATA]" in upper:
            in_data = True
        elif "[END COURSE DATA]" in upper:
            in_data = False
        elif in_data:
            parts = line.replace(",", " ").split()
            if len(parts) >= 2:
                try:
                    points.append((float(parts[0]) * 60, float(parts[1])))
                except ValueError:
                    continue
        elif upper.startswith("MINUTES"):
            percent = "PERCENT" in upper
        elif "=" in line:
            key, value = (p.strip() for p in line.split("=", 1))
            if key.upper() == "DESCRIPTION":
                name = value
            elif key.upper() == "FTP":
                try:
                    ftp = float(value)
                except ValueError:
                    pass
    if len(points) < 2:
        raise WorkoutError("No [COURSE DATA] points were found in that file.")
    notes = []
    scale = 100.0
    if not percent:
        scale = ftp or profile["ftp"]
        if not ftp:
            notes.append(f"Watts were converted using your FTP of {profile['ftp']:.0f} W.")
    segs = [seg(b[0] - a[0], a[1] / scale, b[1] / scale, "Step")
            for a, b in zip(points, points[1:]) if b[0] > a[0]]
    return {"name": name, "segments": segs, "notes": notes}


POWER_ZONES = [0.5, 0.65, 0.83, 0.98, 1.13, 1.35, 1.6]
HR_ZONES = [0.55, 0.68, 0.8, 0.92, 1.02]
# FIT "intensity" enum: active, rest, warmup, cooldown, recovery, interval
FIT_KIND = {0: ("Steady", 0.75), 1: ("Rest", 0.5), 2: ("Warm-up", 0.6),
            3: ("Cool-down", 0.55), 4: ("Recovery", 0.5), 5: ("Interval", 0.95)}


def hr_to_intensity(bpm, profile):
    return min(1.1, max(0.4, 1 - 1.9 * (1 - bpm / profile["lthr"])))


def parse_fit(data, profile):
    steps, name, sport, notes, activity = [], "", None, [], False
    try:
        with fitdecode.FitReader(io.BytesIO(data)) as reader:
            for frame in reader:
                if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                    continue
                if frame.global_mesg_num not in (20, 26, 27):
                    continue
                values = {}
                for f in frame.fields:
                    # Key on the field number in the file: sub-field names vary by device.
                    if f.field_def is not None:
                        values[f.field_def.def_num] = f.raw_value
                if frame.global_mesg_num == 27:
                    steps.append(values)
                elif frame.global_mesg_num == 26:
                    sport = values.get(4)
                    label = values.get(8)
                    name = label.decode("utf-8", "replace") if isinstance(label, bytes) else (label or "")
                else:
                    activity = True
                    if not steps and len(steps) == 0 and activity:
                        # A recorded activity can hold hours of samples; no need to read on.
                        break
    except fitdecode.FitError as exc:
        raise WorkoutError("That .fit file is damaged or isn't a FIT file.") from exc
    if not steps:
        if activity:
            raise WorkoutError("That .fit file is a recorded activity, not a planned workout. "
                               "Export the workout itself, or enter duration and intensity by hand.")
        raise WorkoutError("That .fit file has no workout steps in it.")

    items = []  # (step index, [segments])
    for idx, st in enumerate(steps):
        dur_type, dur = st.get(1), st.get(2)
        if dur_type == 6:  # repeat from step `dur`, `target_value` times
            start, reps = dur or 0, max(1, st.get(4) or 1)
            body = [s for i, ss in items if i >= start for s in ss]
            if len(body) * reps > MAX_SEGMENTS:
                raise WorkoutError("That workout has too many repeats.")
            items = [(i, ss) for i, ss in items if i < start]
            items.append((start, [dict(s) for _ in range(reps) for s in body]))
            continue
        label, fallback = FIT_KIND.get(st.get(7), ("Step", 0.7))
        lo, hi = _fit_target(st, sport, fallback, profile, notes)
        mid = max((lo + hi) / 2, 0.3)
        if dur_type == 0 and dur:
            seconds = dur / 1000
        elif dur_type == 1 and dur:
            metres = dur / 100
            speed = (profile["run_threshold_mps"] * mid if sport == 1
                     else profile["bike_kph"] / 3.6)
            seconds = metres / speed
        else:
            seconds = OPEN_STEP_SECONDS
            notes.append("Steps that end on a lap press or heart rate are counted as 5 minutes each.")
        items.append((idx, [seg(seconds, mid, label=label)]))
    return {"name": name, "segments": [s for _, ss in items for s in ss],
            "notes": list(dict.fromkeys(notes))}


def _fit_target(st, sport, fallback, profile, notes):
    kind, zone, lo, hi = st.get(3), st.get(4), st.get(5), st.get(6)
    custom = bool(lo or hi)
    lo, hi = lo or hi or 0, hi or lo or 0
    if kind == 4:
        if custom:
            def conv(v):
                return (v - 1000) / profile["ftp"] if v > 1000 else v / 100
            return conv(lo), conv(hi)
        if zone and 1 <= zone <= 7:
            return (POWER_ZONES[zone - 1],) * 2
    elif kind == 1:
        if custom:
            def conv(v):
                bpm = v - 100 if v > 100 else v / 100 * profile["max_hr"]
                return hr_to_intensity(bpm, profile)
            return conv(lo), conv(hi)
        if zone and 1 <= zone <= 5:
            return (HR_ZONES[zone - 1],) * 2
    elif kind == 0 and custom:
        if sport == 1:
            return tuple(v / 1000 / profile["run_threshold_mps"] for v in (lo, hi))
        notes.append("Speed targets on the bike were treated by step type, not speed.")
    return fallback, fallback


def _haversine(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 6371000 * 2 * math.asin(min(1, math.sqrt(h)))


def parse_gpx(data):
    """Return {"name", "distance_m", "gain_m" (None if no elevation), "lat", "lon"}."""
    root = _xml(data)
    if _tag(root) != "gpx":
        raise WorkoutError("That route file isn't a GPX file.")
    points, name = [], ""
    for wanted in ("trkpt", "rtept"):
        for el in root.iter():
            if _tag(el) == wanted:
                try:
                    pos = float(el.get("lat")), float(el.get("lon"))
                except (TypeError, ValueError):
                    continue
                ele = next((c.text for c in el if _tag(c) == "ele"), None)
                try:
                    ele = float(ele) if ele else None
                except ValueError:
                    ele = None
                points.append((pos, ele))
        if points:
            break
    if len(points) < 2:
        raise WorkoutError("That GPX file has no track or route points.")
    for el in root.iter():
        if _tag(el) == "name" and el.text:
            name = el.text.strip()
            break
    distance = sum(_haversine(a[0], b[0]) for a, b in zip(points, points[1:]))
    gain, ref = None, None
    if sum(e is not None for _, e in points) > len(points) / 2:
        gain = 0.0
        for _, e in points:
            if e is None:
                continue
            if ref is None or e < ref:
                ref = e
            elif e - ref >= 3:  # ignore GPS jitter under 3 m
                gain += e - ref
                ref = e
    return {"name": name, "distance_m": distance, "gain_m": gain,
            "lat": points[0][0][0], "lon": points[0][0][1]}


def estimate_seconds(sport, route, intensity, profile):
    gain = route.get("gain_m") or 0
    if sport == "running":
        return (route["distance_m"] + 7 * gain) / (profile["run_threshold_mps"] * intensity)
    speed = profile["bike_kph"] / 3.6 * (intensity / 0.7) ** 0.4
    # Typical speed already includes rolling terrain; only extra climbing adds time.
    extra = max(0, gain - 0.007 * route["distance_m"])
    return route["distance_m"] / speed + extra / 900 * 3600


def combine(sport, workout, route, minutes, intensity, profile):
    """Merge any mix of workout file, route and typed values into (segments, notes)."""
    notes = list(workout["notes"]) if workout else []
    target = minutes * 60 if minutes else None
    if target is None and route:
        pace = intensity_factor(workout["segments"]) if workout else intensity
        target = estimate_seconds(sport, route, max(0.4, min(pace, 1.1)), profile)
        notes.append(f"The route should take about {fmt_minutes(target / 60)} at this effort. "
                     "Enter a duration if you know better.")
    if workout:
        segs = [dict(s) for s in workout["segments"]]
        length = total_seconds(segs)
        if target and target > length * 1.03:
            segs.append(seg(target - length, min(intensity, EASY), label="Rest of the session"))
            notes.append(f"The workout is {fmt_minutes(length / 60)}; the remaining "
                         f"{fmt_minutes((target - length) / 60)} is planned as easy {sport}.")
        elif target and target < length * 0.95:
            notes.append(f"The workout ({fmt_minutes(length / 60)}) is longer than the time available "
                         f"({fmt_minutes(target / 60)}), so the plan covers the whole workout.")
        return segs, notes
    if not target:
        raise WorkoutError("Add a workout file, a route or a duration.")
    if target > MAX_SECONDS:
        raise WorkoutError("Plans can cover up to 48 hours.")
    return [seg(target, intensity, label="Steady")], notes


def fmt_minutes(m):
    m = int(round(m))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"
