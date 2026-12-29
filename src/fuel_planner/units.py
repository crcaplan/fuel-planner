"""Convert between stored metric values and what the user sees."""
LABELS = {"imperial": {"temp": "°F", "weight": "lb", "volume": "oz", "elev": "ft", "dist": "mi",
                       "speed": "mph", "wind": "mph", "pace": "min/mi"},
          "metric": {"temp": "°C", "weight": "kg", "volume": "ml", "elev": "m", "dist": "km",
                     "speed": "km/h", "wind": "km/h", "pace": "min/km"}}
FACTOR = {"weight": 2.20462, "volume": 1 / 29.5735, "elev": 3.28084, "dist": 1 / 1609.344,
          "speed": 1 / 1.609344, "wind": 1 / 1.609344}


def show(value, kind, units):
    if value is None:
        return None
    if kind == "temp":
        return value * 9 / 5 + 32 if units == "imperial" else value
    if units == "imperial":
        return value * FACTOR[kind]
    return value / 1000 if kind == "dist" else value


def store(value, kind, units):
    if value is None or units != "imperial":
        return value
    return (value - 32) * 5 / 9 if kind == "temp" else value / FACTOR[kind]


def pace_text(mps, units):
    secs = round((1609.344 if units == "imperial" else 1000) / mps)
    return f"{secs // 60}:{secs % 60:02d}"


def parse_pace(text, units):
    minutes, _, seconds = text.strip().partition(":")
    total = int(minutes) * 60 + int(seconds or 0)
    if not 120 <= total <= 1200:
        raise ValueError
    return (1609.344 if units == "imperial" else 1000) / total
