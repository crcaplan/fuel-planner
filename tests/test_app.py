import io
import json
import re
import struct
from datetime import datetime, timedelta

import pytest

from fuel_planner import create_app, db, engine, feed, weather, workouts

P = {**db.DEFAULTS, "ftp": 250.0}
ZWO = b"""<workout_file><name>Over Unders</name><sportType>bike</sportType><workout>
<Warmup Duration="600" PowerLow="0.5" PowerHigh="0.75"/>
<IntervalsT Repeat="3" OnDuration="480" OffDuration="240" OnPower="1.0" OffPower="0.5"/>
<Cooldown Duration="600" PowerLow="0.7" PowerHigh="0.4"/></workout></workout_file>"""


def gpx(ele=True, n=40):
    pts = "".join(f'<trkpt lat="{40 + i * .01:.4f}" lon="-105.2">' + (f"<ele>{i * 10}</ele>" if ele else "") + "</trkpt>"
                  for i in range(n))
    return f'<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><name>Loop</name><trkseg>{pts}</trkseg></trk></gpx>'.encode()


def fit_crc(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def fit_file(steps):
    """A minimal FIT workout: steps are (dur_type, dur, target_type, target, lo, hi, intensity)."""
    body = struct.pack("<BBBHB", 0x40, 0, 0, 26, 1) + bytes([4, 1, 0]) + bytes([0, 2])
    fields = [(1, 1, 0), (2, 4, 0x86), (3, 1, 0), (4, 4, 0x86), (5, 4, 0x86), (6, 4, 0x86), (7, 1, 0)]
    body += struct.pack("<BBBHB", 0x41, 0, 0, 27, len(fields)) + b"".join(bytes(f) for f in fields)
    for s in steps:
        body += b"\x01" + struct.pack("<BIBIIIB", *s)
    head = struct.pack("<BBHI4s", 14, 0x10, 2100, len(body), b".FIT")
    head += struct.pack("<H", fit_crc(head))
    return head + body + struct.pack("<H", fit_crc(head + body))


def test_zwo():
    w = workouts.parse_workout("x.zwo", ZWO, P)
    assert w["name"] == "Over Unders" and len(w["segments"]) == 8
    assert workouts.total_seconds(w["segments"]) == 600 + 3 * 720 + 600
    assert w["segments"][-1]["i0"] == 0.7


def test_erg_watts_and_mrc_percent():
    erg = b"[COURSE HEADER]\nMINUTES WATTS\n[END COURSE HEADER]\n[COURSE DATA]\n0 125\n10 125\n10 250\n20 250\n[END COURSE DATA]"
    s = workouts.parse_workout("a.erg", erg, P)["segments"]
    assert [x["i0"] for x in s] == [0.5, 1.0]
    mrc = erg.replace(b"WATTS", b"PERCENT").replace(b"125", b"50").replace(b"250", b"100")
    assert [x["i0"] for x in workouts.parse_workout("a.mrc", mrc, P)["segments"]] == [0.5, 1.0]


def test_fit_with_repeats():
    data = fit_file([(0, 600_000, 4, 0, 50, 60, 2),          # 10 min at 50-60% FTP
                     (0, 300_000, 4, 0, 1240, 1260, 5),      # 5 min at 240-260 W
                     (0, 120_000, 4, 0, 50, 50, 4),
                     (6, 1, 2, 4, 0, 0, 0),                  # repeat from step 1, 4 times
                     (0, 300_000, 2, 0, 0, 0, 3)])
    s = workouts.parse_workout("a.fit", data, P)["segments"]
    assert len(s) == 1 + 4 * 2 + 1
    assert s[0]["i0"] == 0.55 and s[1]["i0"] == 1.0
    assert workouts.total_seconds(s) == 600 + 4 * 420 + 300


@pytest.mark.parametrize("name,data", [("a.zwo", b"nope"), ("a.fit", b"nope"), ("a.erg", b""), ("a.pdf", b""),
                                       ("a.zwo", b'<!DOCTYPE a [<!ENTITY b "c">]><workout_file>&b;</workout_file>')])
def test_bad_files(name, data):
    with pytest.raises(workouts.WorkoutError):
        workouts.parse_workout(name, data, P)


def test_gpx_and_combining():
    r = workouts.parse_gpx(gpx())
    assert r["gain_m"] == 390 and 43000 < r["distance_m"] < 44000
    assert workouts.parse_gpx(gpx(False))["gain_m"] is None
    w = workouts.parse_workout("x.zwo", ZWO, P)
    segs, notes = workouts.combine("cycling", w, r, 120, 0.65, P)
    assert workouts.total_seconds(segs) == pytest.approx(7200) and segs[-1]["label"] == "Rest of the session"
    segs, _ = workouts.combine("cycling", None, r, None, 0.65, P)
    assert 5000 < workouts.total_seconds(segs) < 8000


def product(id, type, carbs, sodium=0, caffeine=0, available=20, unit="serving", mix=500, dual="yes"):
    return dict(id=id, type=type, carbs=carbs, sodium=sodium, caffeine=caffeine, available=available, label=f"{type}{id}",
                serving_unit=unit, mix_ml=mix, dual_source=dual)


def inputs(hours=3, i=0.7, carbs=80, temp=22, bottles=2, sport="cycling", refills=1):
    return {"start_at": "2027-01-01T08:00:00", "carbs_per_hour": carbs, "caffeine": True,
            "weather": {"mode": "manual", "hours": [{"time": "2027-01-01T08:00", "temp": temp, "rh": 50, "wind": 0}]},
            "legs": [{"sport": sport, "segments": [workouts.seg(hours * 3600, i)], "bottles": bottles, "bottle_ml": 700,
                      "refills": refills, "plain": 0, "carbs_per_hour": None}]}


@pytest.mark.parametrize("hours", [1, 2, 3, 5])
@pytest.mark.parametrize("carbs", [30, 60, 90])
@pytest.mark.parametrize("sport", ["cycling", "running"])
def test_plan_hits_target_within_stock(hours, carbs, sport):
    pantry = [product(1, "gel", 25), product(2, "drink", 40, 300, unit="packet"), product(3, "solid", 40),
              product(4, "gel", 25, caffeine=100), product(5, "capsule", 0, 215, unit="capsule")]
    r = engine.build_plan(inputs(hours, carbs=carbs, sport=sport), P, pantry, [])
    assert r["totals"]["carbs"] == pytest.approx(carbs * hours, abs=20)
    assert r["totals"]["caffeine"] <= 3 * P["weight_kg"]
    assert all(i["n"] <= 20 for i in r["items"])
    # What gets packed is exactly what the bottles and schedule use.
    packed = sum(i["n"] * i["carbs"] for i in r["items"])
    assert packed == pytest.approx(r["totals"]["carbs"])
    assert r["totals"]["fluid_ml"] / 1000 < r["totals"]["sweat_l"]


def test_shortages_are_reported():
    r = engine.build_plan(inputs(4, temp=32, bottles=1, refills=0), P, [product(1, "gel", 25, available=2)], [])
    kinds = [w["kind"] for w in r["warnings"]]
    assert "fluid" in kinds and any("short of your" in w.get("text", "") for w in r["warnings"])


def test_food_avoids_hard_intervals():
    segs = [workouts.seg(1200, .6)] + [workouts.seg(s, i) for _ in range(6) for s, i in ((600, 1.0), (600, .5))]
    spec = inputs(carbs=60)
    spec["legs"][0]["segments"] = segs
    events = engine.build_plan(spec, P, [product(1, "gel", 25)], [])["legs"][0]["events"]
    hard = [e for e in events if workouts.intensity_at(segs, e["t"] + 60) > .92]
    assert events and len(hard) <= len(events) / 4


def test_sweat_scaling():
    t = dict(temp=20, rh=50, intensity=.7, indoor=0, sport="cycling", rate=1.0)
    same = engine.sweat_rate("cycling", 20, 50, .7, False, 70, [t])
    assert same == pytest.approx(1.0)
    assert engine.sweat_rate("cycling", 32, 80, .7, False, 70, [t]) > 1.3
    assert engine.sweat_rate("cycling", 5, 50, .7, False, 70, [t]) < .8


PAGE = """<html><head><title>Test Drink Mix</title><script>var x='Serving Size:'</script></head><body>
<h3>Nutrition Facts</h3><b>Drink 160 Single</b><p>Serving Size:</p><p>1 Packet</p><p>Calories</p><p>160</p><p>Sodium</p><p>210mg</p>
<p>Total Carbohydrate</p><p>41g</p><p>Caffeine</p><p>0mg</p><p>* Percent Daily Values</p><p>Ingredients:</p>
<p>Maltodextrin, Fructose</p><p>Mix with 500 ml of water</p></body></html>"""


def test_feed_page_and_links():
    p = feed.parse_product(PAGE)
    assert (p["carbs"], p["sodium"], p["type"], p["serving_unit"], p["dual_source"]) == (41, 210, "drink", "packet", "yes")
    assert feed.canonical_url("www.thefeed.com/collections/x/products/abc-1?variant=2") == "https://thefeed.com/products/abc-1"
    for bad in ("https://evil.com/products/a", "javascript:alert(1)//thefeed.com/products/a", "https://thefeed.com.evil.com/products/a"):
        with pytest.raises(feed.FeedError):
            feed.canonical_url(bad)


@pytest.mark.parametrize("email", [
    "Order #123456\nMaurten Gel 100 × 2\nBox of 12\n$90.00\nSiS Hydro × 1\nBerry / Box of 6\n$9.00\nSubtotal\n$99.00",
    "Order number: 123456\nMaurten Gel 100\nBox of 12\nQty: 2\n$90.00\nSiS Hydro\nBerry / Box of 6\nQty: 1\n$9.00\nTotal $99.00",
    "Order 123456\n2 x Maurten Gel 100\nBox of 12\n1 x SiS Hydro\nBerry / Box of 6"])
def test_order_email(email):
    ref, items = feed.parse_order(email)
    assert ref == "123456"
    assert [(i["name"], i["qty"], i["pack"]) for i in items] == [("Maurten Gel 100", 2, 12), ("SiS Hydro", 1, 6)]


# --- Through the browser-facing app --------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    def fake(lat, lon, start, hours):
        return [{"time": (start + timedelta(hours=h)).isoformat(), "temp": 25, "rh": 60, "wind": 5} for h in range(int(hours) + 2)]
    monkeypatch.setattr(weather, "hourly", fake)
    monkeypatch.setattr(weather, "geocode", lambda place: ("Boulder, Colorado, US", 40.01, -105.27))
    app = create_app(tmp_path)
    app.testing = True
    c = app.test_client()
    token = re.search(r'name="csrf" value="(\w+)"', c.get("/pantry/new").text)[1]

    def post(url, files=None, **data):
        return c.post(url, data={**data, **(files or {}), "csrf": token}, content_type="multipart/form-data", follow_redirects=True)
    c.send = post
    c.app = app
    return c


def stock(client):
    with client.app.app_context():
        return {p["name"]: p for p in db.pantry()}


def add_products(c):
    c.send("/pantry/new", name="Gel", type="gel", carbs="25", sodium="20", stock="20", serving_unit="gel", reorder_at="5")
    c.send("/pantry/new", name="Mix", type="drink", carbs="40", sodium="300", stock="10", serving_unit="packet", mix="17")


def test_full_flow(client):
    add_products(client)
    r = client.send("/plans/new", sport="cycling", start_at="2099-06-01T08:00", bike_minutes="180", carbs="70",
                    product=["1", "2"], bike_bottles="3", bike_bottle_size="24",
                    files={"bike_workout": (io.BytesIO(ZWO), "x.zwo"), "bike_route": (io.BytesIO(gpx()), "r.gpx")})
    assert r.status_code == 200 and "Over Unders" in r.text and "Pack this" in r.text and "Forecast for Loop" in r.text
    before = stock(client)
    assert before["Gel"]["held"] > 0 and before["Gel"]["stock"] == 20
    r = client.send("/plans/1/adjust", start_at="2099-06-01T09:00", carbs="50", product="1", weather_mode="manual", temp="50", rh="40")
    assert "Plan updated" in r.text and "50°F" in r.text
    assert stock(client)["Mix"]["held"] == 0

    log = dict(minutes="175", fluid="60", used_1="4", used_2="1", rpe="6", energy="4", gut="5", symptom="Thirst",
               notes="<script>x</script>", pre="154", post="152", sweat="on")
    r = client.send("/plans/1/log", **log)
    assert "Your pantry is up to date" in r.text
    assert stock(client)["Gel"]["stock"] == 16 and stock(client)["Mix"]["stock"] == 9
    client.send("/plans/1/log", **{**log, "used_1": "6"})   # editing replaces, not adds
    assert stock(client)["Gel"]["stock"] == 14
    h = client.get("/history").text
    assert "Over Unders" in h and "&lt;script&gt;" in h and "<script>x" not in h
    assert client.get("/sweat").text.count("from a log") == 1
    for url in ("/", "/pantry", "/profile", "/plans/1", "/plans/1/log", "/pantry/1", "/pantry/import"):
        assert client.get(url).status_code == 200
    client.send("/plans/1/delete")
    assert stock(client)["Gel"]["stock"] == 20


def test_triathlon_and_brick(client):
    add_products(client)
    r = client.send("/plans/new", sport="triathlon", start_at="2099-06-01T07:00", swim_minutes="35", bike_minutes="75",
                    run_minutes="50", carbs="60", run_carbs="30", product=["1", "2"])
    assert all(x in r.text for x in ("Swim <small>", "Bike <small>", "Run <small>"))
    with client.app.app_context():
        legs = json.loads(db.one("SELECT result FROM plans")["result"])["legs"]
    assert legs[0]["carbs"] == 0 and legs[2]["target_per_hour"] == 30
    r = client.send("/plans/new", sport="triathlon", start_at="2099-06-01T07:00", bike_minutes="75", run_minutes="50")
    assert "Swim <small>" not in r.text


def test_reorder_from_usage_and_level(client):
    client.send("/pantry/new", name="Gel", type="gel", carbs="25", stock="6", reorder_at="5")
    assert stock(client)["Gel"]["status"] == "ok"
    client.send("/pantry/1", name="Gel", type="gel", carbs="25", stock="4", reorder_at="5")
    assert stock(client)["Gel"]["status"] == "low" and "Time to reorder" in client.get("/").text
    client.send("/pantry/1/restock", servings="24")
    with client.app.app_context():
        db.move(1, -20, "used")
        db.get().commit()
    p = stock(client)["Gel"]
    assert p["stock"] == 8 and p["days_left"] < 12


def test_order_import_twice_warns(client):
    email = "Order #555123\nMaurten Gel 100 × 2\nBox of 12\n$90.00"
    r = client.send("/pantry/import", email=email)
    assert 'value="24"' in r.text
    client.send("/pantry/import", count="1", ref="555123", target_0="new", name_0="Maurten Gel 100", servings_0="24")
    assert stock(client)["Maurten Gel 100"]["incomplete"]
    r = client.send("/pantry/import", email=email)
    assert "already imported" in r.text and re.search(r'<option value="1" selected', r.text)


def test_profile_units_and_validation(client):
    good = dict(weight="160", ftp="260", lthr="168", max_hr="188", pace="7:30", bike_speed="18", bike_bottles="2",
                bike_size="26", run_bottles="1", run_size="17", place="Boulder, CO")
    assert "Profile saved" in client.send("/profile", **good).text
    client.send("/profile/units", units="metric")
    page = client.get("/profile").text
    assert 'value="72.6"' in page and 'value="4:40"' in page
    assert "outside the range" in client.send("/profile", **{**good, "pace": "4:40", "weight": "9999"}).text
    assert "outside the range" in client.send("/plans/new", sport="cycling", start_at="2099-06-01T07:00", bike_minutes="nan").text


def test_forecast_failure_still_makes_a_plan(client, monkeypatch):
    def down(*a):
        raise weather.WeatherError("The weather service is down.")
    monkeypatch.setattr(weather, "hourly", down)
    client.send("/profile/units", units="metric")
    r = client.send("/plans/new", sport="running", start_at="2099-06-01T07:00", run_minutes="60", place="X")
    assert "service is down" in r.text and "Pack this" in r.text


def test_security_basics(client):
    assert client.post("/pantry/new", data={"name": "x"}).status_code == 400
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert "product link" in client.send("/pantry/new", name="x", type="gel", feed_url="javascript:alert(1)").text


def test_cold_sessions_still_use_drink_mix():
    r = engine.build_plan(inputs(1.5, i=.65, temp=1, carbs=80), P, [product(1, "gel", 25), product(2, "drink", 40, 200, unit="packet")], [])
    assert any(i["id"] == 2 for i in r["items"])
    assert r["totals"]["fluid_ml"] / 1000 <= 0.8 * r["totals"]["sweat_l"] + 1e-6
