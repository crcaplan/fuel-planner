"""Hourly weather from Open-Meteo (free, no account)."""
from datetime import datetime, timedelta

import requests


class WeatherError(RuntimeError):
    pass


def _get(url, params):
    try:
        r = requests.get(url, params=params, timeout=10)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        raise WeatherError("The weather service couldn't be reached, or doesn't cover that date.") from exc


def geocode(place):
    """Return (label, lat, lon) or None. Accepts a city name or postal code."""
    # The service matches on the name only, so use "Austin, TX" -> "Austin" and filter by region.
    name, _, region = (p.strip() for p in place.partition(","))
    results = _get("https://geocoding-api.open-meteo.com/v1/search",
                   {"name": name, "count": 20}).get("results") or []
    if region and results:
        want = US_STATES.get(region.upper(), region).lower()
        results = [r for r in results if want in (
            str(r.get(k, "")).lower() for k in ("admin1", "country", "country_code"))]
    if not results:
        return None
    r = results[0]
    label = ", ".join(x for x in (r["name"], r.get("admin1"), r.get("country_code")) if x)
    return label, r["latitude"], r["longitude"]


def hourly(lat, lon, start: datetime, hours: float):
    """Hourly rows covering the session, in local time at the location."""
    end = start + timedelta(hours=hours + 1)
    data = _get("https://api.open-meteo.com/v1/forecast", {
        # About 1 km precision is plenty, and avoids sending an exact start point.
        "latitude": round(lat, 2), "longitude": round(lon, 2),
        "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m",
        "start_date": start.date().isoformat(), "end_date": end.date().isoformat(),
        "timezone": "auto"}).get("hourly", {})
    rows = [{"time": t, "temp": c, "rh": h, "wind": w}
            for t, c, h, w in zip(data.get("time", []), data.get("temperature_2m", []),
                                  data.get("relative_humidity_2m", []), data.get("wind_speed_10m", []))
            if c is not None and h is not None]
    rows = [r for r in rows
            if start - timedelta(hours=1) < datetime.fromisoformat(r["time"]) <= end]
    if not rows:
        raise WeatherError("No forecast is available for that date yet (it goes about 15 days out).")
    return rows


def average(rows, start: datetime, end: datetime):
    inside = [r for r in rows
              if start - timedelta(minutes=30) <= datetime.fromisoformat(r["time"]) <= end + timedelta(minutes=30)]
    inside = inside or rows
    return {k: sum(r[k] or 0 for r in inside) / len(inside) for k in ("temp", "rh", "wind")}


US_STATES = dict(p.split(":") for p in (
    "AL:Alabama|AK:Alaska|AZ:Arizona|AR:Arkansas|CA:California|CO:Colorado|CT:Connecticut|DE:Delaware|"
    "DC:District of Columbia|FL:Florida|GA:Georgia|HI:Hawaii|ID:Idaho|IL:Illinois|IN:Indiana|IA:Iowa|"
    "KS:Kansas|KY:Kentucky|LA:Louisiana|ME:Maine|MD:Maryland|MA:Massachusetts|MI:Michigan|MN:Minnesota|"
    "MS:Mississippi|MO:Missouri|MT:Montana|NE:Nebraska|NV:Nevada|NH:New Hampshire|NJ:New Jersey|"
    "NM:New Mexico|NY:New York|NC:North Carolina|ND:North Dakota|OH:Ohio|OK:Oklahoma|OR:Oregon|"
    "PA:Pennsylvania|RI:Rhode Island|SC:South Carolina|SD:South Dakota|TN:Tennessee|TX:Texas|UT:Utah|"
    "VT:Vermont|VA:Virginia|WA:Washington|WV:West Virginia|WI:Wisconsin|WY:Wyoming").split("|"))
