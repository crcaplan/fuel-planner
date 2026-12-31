import io
import json
import re
import struct
from datetime import datetime, timedelta

import pytest

from fuel_planner import create_app, db, engine, feed, recovery, sweat, weather, workouts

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


def variant(id, title, carbs=None, sodium=None, caffeine=None, single=False, per=None, serving="1 Packet", bundle=None, ing="", protein=None):
    fields = dict(carbohydrates=carbs, sodium=sodium, caffeine=caffeine, single_serving=str(single).lower(),
                  servings_per_container=per, serving_size=serving, ingredients=ing, protein=protein)
    content = [dict(variant_id=b[0], title=b[1], sku=f"s{b[0]}", quantity=b[2], handle=b[3]) for b in bundle or []]
    return {"id": f"gid://shopify/ProductVariant/{id}", "title": title, "sku": f"s{id}",
            "bundleContent": {"value": json.dumps(content)} if bundle else None,
            "metafields": [{"key": f"pim.{k}", "value": str(v)} for k, v in fields.items() if v is not None]}


def page_html(handle, title, kind, menu, variants, text=""):
    product = {"id": "gid://shopify/Product/1", "handle": handle, "title": title, "productType": kind, "vendor": "Acme",
               "tags": [f"Menu:{menu}"], "variants": variants}
    stream = "a:" + json.dumps({"product": product}, separators=(",", ":"))
    # The site splits its data stream at arbitrary points, so do the same here.
    chunks = [stream[:97], stream[97:]]
    return f"<p>{text}</p>" + "".join(f"<script>self.__next_f.push({json.dumps([1, c])})</script>" for c in chunks)


SHOP = {
    "acme-chews": page_html("acme-chews", "Acme Energy Chews", "Chews", "Carbs", [
        variant(1, "Lime / Single Packet", 23, 40, 0, True, 2, "6 Chews", ing="Glucose, fructose"),
        variant(2, "Cola (with Caffeine) / Single Packet", 20, 65, None, True, 2, "5 Chews"),
        variant(3, "Lime / Box of 12", 23, 40, 0, False, 24, "6 Chews"),
        variant(4, "Variety Pack / 6 Pack", bundle=[(1, "Lime", 4, "acme-chews"), (2, "Cola", 2, "acme-chews")]),
        variant(5, "Plum / Single Packet", single=True)]),
    "acme-hydration": page_html("acme-hydration", "Acme Hydration", "Hydration", "Hydration", [
        variant(10, "Single Serving", 17, 500, 0, True, 1), variant(11, "8 Servings", 17, 500, 0, False, 8),
        variant(12, "Box (18 Servings)", 17, 500, 0, False, 1), variant(13, "Mystery Box", 17, 500, 0),
        variant(14, "30 Servings", 17, 500, 0, False, 20),
        variant(15, "25 Pack + FREE Bottle", bundle=[(10, "Single", 25, "acme-hydration"), (90, "Acme Bottle", 1, "acme-bottle")])],
        "Dissolve 1 packet per 16oz of water"),
    "acme-bottle": page_html("acme-bottle", "Acme Bottle", "Gear", "Gear", [variant(90, "750ml")]),
    "acme-chews-mini": page_html("acme-chews-mini", "Acme Energy Chews Mini", "Chews", "Carbs", [variant(20, "Lime", 5, 5, 0, True, 1)]),
}


def shop(handle):
    if handle not in SHOP:
        raise feed.FeedError("gone")
    return feed.parse_page(SHOP[handle], handle)


def pack(handle, title):
    page = shop(handle)
    items, extras, problem = feed.contents(page, feed.find_variant(page, title), shop)
    return [(i["flavor"], n, i["carbs"]) for i, n in items], extras, problem


def test_pack_contents():
    # A packet that holds two label servings counts as one, with doubled nutrition.
    assert pack("acme-chews", "Lime / Single Packet") == ([("Lime", 1, 46)], [], "")
    assert pack("acme-chews", "Box of 12 / Lime") == ([("Lime", 12, 46)], [], "")
    assert pack("acme-chews", "Variety Pack / 6 Pack")[0] == [("Lime", 4, 46), ("Cola (with Caffeine)", 2, 40)]
    assert pack("acme-hydration", "8 Servings") == ([("", 8, 17)], [], "")
    assert pack("acme-hydration", "Box (18 Servings)") == ([("", 18, 17)], [], "")
    items, extras, problem = pack("acme-hydration", "25 Pack + FREE Bottle")
    assert items == [("", 25, 17)] and extras == ["1 × Acme Bottle"] and not problem


def test_doubtful_counts_and_labels_are_flagged():
    assert "doesn't say how many" in pack("acme-hydration", "Mystery Box")[2]
    assert "Check the count" in pack("acme-hydration", "30 Servings")[2]
    items = {i["flavor"]: i for i in feed.grabbable(shop("acme-chews"), shop)}
    assert not items["Plum"]["label_ok"] and not items["Cola (with Caffeine)"]["label_ok"]
    assert items["Lime"]["label_ok"] and items["Lime"]["dual_source"] == "yes" and items["Lime"]["serving_unit"] == "packet"
    assert feed.grabbable(shop("acme-hydration"), shop)[0]["mix_ml"] == 473


def test_implausible_caffeine_needs_confirming():
    page = shop("acme-chews")
    page["variants"][1]["caffeine"] = 100.0     # two servings, so 200 mg a packet
    item = feed.contents(page, page["variants"][1], shop)[0][0][0]
    assert item["caffeine"] == 200 and not item["label_ok"]


def test_product_links():
    assert feed.handle_from_url("www.thefeed.com/collections/x/products/abc-1?variant=2") == "abc-1"
    for bad in ("https://evil.com/products/a", "javascript:alert(1)//thefeed.com/products/a", "https://thefeed.com.evil.com/products/a"):
        with pytest.raises(feed.FeedError):
            feed.handle_from_url(bad)


def test_page_without_product_data():
    with pytest.raises(feed.FeedError):
        feed.parse_page("<html>new site design</html>", "x")


ORDER = """SHIPPED ITEMS
Acme Steel Bottle - Blue / 22oz\t
Acme Steel Bottle
Blue / 22oz
x 1
Acme Energy Chews - Variety Pack / 6 Pack\t
Acme Energy Chews
Variety Pack / 6 Pack
x 2
Acme Cream - Extra Soft - 8oz Tube
Acme Cream - Extra Soft
8oz Tube
x 3
Acme Hydration - 8 Servings
Acme Hydration
8 Servings
$12.00
x 1
"""


def test_order_email():
    items = feed.parse_order(ORDER)
    assert [(i["name"], i["variant"], i["qty"]) for i in items] == [
        ("Acme Steel Bottle", "Blue / 22oz", 1), ("Acme Energy Chews", "Variety Pack / 6 Pack", 2),
        ("Acme Cream - Extra Soft", "8oz Tube", 3), ("Acme Hydration", "8 Servings", 1)]
    other = feed.parse_order("Acme Hydration\n8 Servings\nQty: 2\nAcme Gel × 3")
    assert [(i["name"], i["variant"], i["qty"]) for i in other] == [("Acme Hydration", "8 Servings", 2), ("Acme Gel", "", 3)]
    assert feed.parse_order("Hello there\nNo items") == []


def test_similar_product_is_not_accepted():
    line = {"name": "Acme Energy Chew Bites", "variant": "Lime", "qty": 1}
    assert feed.resolve_line(line, list(SHOP), shop)["status"] == "unknown"


# --- Through the browser-facing app --------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    def fake(lat, lon, start, hours):
        return [{"time": (start + timedelta(hours=h)).isoformat(), "temp": 25, "rh": 60, "wind": 5} for h in range(int(hours) + 2)]
    monkeypatch.setattr(weather, "hourly", fake)
    monkeypatch.setattr(weather, "geocode", lambda place: ("Boulder, Colorado, US", 40.01, -105.27))
    monkeypatch.setattr(feed, "fetch_page", shop)
    monkeypatch.setattr(feed, "fetch_handles", lambda: list(SHOP))
    monkeypatch.setattr(feed.time, "sleep", lambda s: None)
    app = create_app(tmp_path)
    app.testing = True
    c = app.test_client()
    token = re.search(r'name="csrf" value="(\w+)"', c.get("/pantry/new").text)[1]

    def post(path, files=None, **data):
        return c.post(path, data={**data, **(files or {}), "csrf": token}, content_type="multipart/form-data", follow_redirects=True)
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


def preview_id(r):
    return re.search(r'name="preview" value="(\d+)"', r.text)[1]


def fields(r, prefix):
    return dict(re.findall(rf'name="({prefix}_\d+)" value="([^"]*)"', r.text))


def test_order_import(client):
    r = client.send("/pantry/import", email=ORDER)
    counts = fields(r, "count")
    assert list(counts.values()) == ["8", "4", "8"]     # 2 × 4 lime, 2 × 2 cola, 8 hydration
    assert "Left out" in r.text and "Acme Cream" in r.text and stock(client) == {}
    r = client.send("/pantry/import", preview=preview_id(r), email=ORDER, **{**counts, "count_0": "7"})
    assert "Added 19 items" in r.text
    with client.app.app_context():
        items = {p["label"]: p for p in db.pantry()}
        assert items["Acme Energy Chews, Lime"]["stock"] == 7 and items["Acme Energy Chews, Lime"]["carbs"] == 46
        assert items["Acme Energy Chews, Cola (with Caffeine)"]["incomplete"]
        assert len(db.families(db.pantry())) == 2
    r = client.send("/pantry/import", email=ORDER)
    assert "count them twice" in r.text
    # A second delivery adds to the same flavors instead of creating duplicates.
    client.send("/pantry/import", preview=preview_id(r), **fields(r, "count"))
    with client.app.app_context():
        assert len(db.pantry()) == 3 and {p["label"]: p["stock"] for p in db.pantry()}["Acme Energy Chews, Lime"] == 15


def test_import_retry_with_link_and_rate_limit(client, monkeypatch):
    email = "Acme Old Name\n8 Servings\nx 1"
    assert "Couldn&#39;t match 1" in client.send("/pantry/import", email=email).text.replace("Couldn't", "Couldn&#39;t")
    r = client.send("/pantry/import", email=email, url_0="https://thefeed.com/products/acme-hydration")
    assert list(fields(r, "count").values()) == ["8"]

    def busy(handle):
        raise feed.FeedBusy("Slow down.")
    monkeypatch.setattr(feed, "fetch_page", busy)
    r = client.send("/pantry/import", email=ORDER)
    # Hydration was already saved from the first lookup; the rest waits, and nothing is guessed.
    assert "Slow down." in r.text and r.status_code == 200


def test_add_by_link_and_fix_label(client):
    r = client.send("/pantry/add", url="https://thefeed.com/products/acme-chews")
    client.send("/pantry/add", preview=preview_id(r), count_2="3")
    p = next(iter(stock(client).values()))
    assert p["flavor"] == "Plum" and p["stock"] == 3 and p["incomplete"]
    assert "neither" in client.send(f"/pantry/{p['id']}", name=p["name"], type="chew", carbs="0", sodium="0").text
    client.send(f"/pantry/{p['id']}", name=p["name"], flavor="Plum", type="chew", carbs="44", sodium="80", stock="3")
    r = client.send("/pantry/add", url="https://thefeed.com/products/acme-chews")
    client.send("/pantry/add", preview=preview_id(r), count_2="1")
    p = next(iter(stock(client).values()))
    assert p["stock"] == 4 and p["carbs"] == 44 and not p["incomplete"]   # hand-entered label survives
    assert "belong in the pantry" in client.send("/pantry/add", url="https://thefeed.com/products/acme-bottle").text


def test_counts_and_reorder(client):
    for flavor, n in (("Lime", 3), ("Plum", 3)):
        client.send("/pantry/new", name="Gel", flavor=flavor, type="gel", carbs="25", sodium="10", stock=str(n))
    with client.app.app_context():
        assert db.families(db.pantry())[0]["status"] == "ok"     # 6 in total, above the default of 4
    client.send("/pantry", was_1="3", count_1="1", was_2="3", count_2="3", family="Gel", reorder_0="4")
    with client.app.app_context():
        f = db.families(db.pantry())[0]
        assert f["stock"] == 4 and f["status"] == "low"
        db.move(1, 40, "restock")
        db.move(1, -28, "used")
        db.get().commit()
        assert db.families(db.pantry())[0]["days_left"] == pytest.approx(16)
    assert "below zero" in client.send("/pantry", was_1="13", count_1="-2").text


def test_old_database_is_upgraded(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "fuel.db")
    conn.executescript(db.SCHEMA)
    conn.execute("INSERT INTO products (name, type, carbs, reorder_at) VALUES ('Gel', 'gel', 25, 7), ('Empty', 'gel', 0, 4)")
    conn.commit()
    conn.close()
    for _ in range(2):  # starting twice must be harmless
        app = create_app(tmp_path)
    with app.app_context():
        assert {p["name"]: p["incomplete"] for p in db.pantry()} == {"Gel": False, "Empty": True}
        assert {f["name"]: f["reorder_at"] for f in db.families(db.pantry())}["Gel"] == 7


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


def test_icons_are_served(client):
    links = re.findall(r'<link rel="(?:apple-touch-)?icon" href="([^"]+)"', client.get("/").text)
    links += ["/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"]
    assert len(links) == 6 and all(client.get(u).mimetype.startswith("image/") for u in links)


def test_security_basics(client):
    assert client.post("/pantry/new", data={"name": "x"}).status_code == 400
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert "product link" in client.send("/pantry/new", name="x", type="gel", carbs="1", sodium="1", feed_url="javascript:alert(1)").text


def test_cold_sessions_still_use_drink_mix():
    r = engine.build_plan(inputs(1.5, i=.65, temp=1, carbs=80), P, [product(1, "gel", 25), product(2, "drink", 40, 200, unit="packet")], [])
    assert any(i["id"] == 2 for i in r["items"])
    assert r["totals"]["fluid_ml"] / 1000 <= 0.8 * r["totals"]["sweat_l"] + 1e-6


QUIZ = ["amount", "heat", "thirst", "salt", "headache", "gut", "cramps", "dizzy", "sting"]


def test_sodium_scale():
    def score(v):
        return sweat.estimate(dict.fromkeys(QUIZ, v))
    assert (score(0), score(1), score(2)) == (350, 900, 1800)
    mixed = sweat.estimate({**dict.fromkeys(QUIZ, 1), "salt": 2})
    assert 900 < mixed <= 1000     # one answer can't swing it far


def test_salt_chews_are_not_mixed_into_bottles():
    page = {**shop("acme-hydration"), "title": "Acme Salt Chews"}
    assert feed.item_type(page, 2, "packet") == "capsule"


def make_plan(client, **extra):
    client.send("/plans/new", sport="cycling", start_at="2099-06-01T08:00", bike_minutes="180", carbs="60",
                weather_mode="manual", temp="75", rh="50", product=["1", "2"], **extra)
    with client.app.app_context():
        return json.loads(db.one("SELECT result FROM plans ORDER BY id DESC")["result"])["totals"]


def test_questionnaire_feeds_plans_and_lab_test_wins(client):
    add_products(client)
    base = make_plan(client)
    assert client.send("/sweat/estimate", amount="2").status_code == 400
    r = client.send("/sweat/estimate", **dict.fromkeys(QUIZ, "2"))
    assert "1800" in r.json["html"]
    salty = make_plan(client)
    assert salty["sodium_conc"] == 1800 and salty["sweat_l"] == pytest.approx(base["sweat_l"] * 1.4)
    assert 'value="2" required checked' in client.get("/sweat").text
    client.send("/sweat", date="2026-12-01", sport="cycling", minutes="60", pre="155", post="153.5", temp="70", rh="50", sodium="700")
    tested = make_plan(client)
    assert tested["sodium_conc"] == 700 and tested["sodium_from"] == "your sweat test"
    client.send("/sweat/estimate/clear")
    with client.app.app_context():
        assert db.profile()["sodium_est"] is None and db.profile()["sweat_level"] is None


def test_setup_list(client):
    assert client.get("/").text.count('class="box"') == 3 and "✓" not in client.get("/").text
    add_products(client)
    assert client.get("/").text.count("✓") == 1
    assert "Finish setting up" not in client.send("/setup/hide").text
    assert "Finish setting up" in client.send("/setup/show").text
    client.send("/sweat/estimate", **dict.fromkeys(QUIZ, "1"))
    client.send("/profile", weight="160", ftp="260", lthr="168", max_hr="188", pace="7:30", bike_speed="18",
                bike_bottles="2", bike_size="26", run_bottles="1", run_size="17")
    assert "Finish setting up" not in client.get("/").text


def test_demo_pantry(client):
    assert stock(client) == {} and "Load a demo pantry" in client.get("/").text
    client.send("/pantry/demo")
    with client.app.app_context():
        items = db.pantry()
        assert len(items) >= 10 and all(p["demo"] and not p["incomplete"] and p["stock"] > 0 for p in items)
        assert {p["type"] for p in items} == {"gel", "chew", "solid", "drink", "electrolyte", "capsule", "recovery"}
        ids = [str(p["id"]) for p in items]
    assert "already has products" in client.send("/pantry/demo").text
    r = client.send("/plans/new", sport="cycling", start_at="2099-06-01T08:00", bike_minutes="180", carbs="80", product=ids,
                    weather_mode="indoor")
    assert "Pack this" in r.text and "short of your" not in r.text
    client.send("/pantry/new", name="Mine", type="gel", carbs="25", sodium="1", stock="3")
    client.send("/pantry/demo/remove")
    assert list(stock(client)) == ["Mine"]
    for url in ("/", "/plans/1", "/plans/1/log", "/pantry"):
        assert client.get(url).status_code == 200


def test_importing_a_demo_product_makes_it_real(client, monkeypatch):
    client.send("/pantry/demo")
    with client.app.app_context():
        p = db.pantry()[0]
        db.get().execute("UPDATE products SET sku = 's1' WHERE id = ?", (p["id"],))
        db.get().commit()
    r = client.send("/pantry/import", email="Acme Energy Chews\nLime / Single Packet\nx 2")
    client.send("/pantry/import", preview=preview_id(r), **fields(r, "count"))
    with client.app.app_context():
        p = next(x for x in db.pantry() if x["sku"] == "s1")
        assert p["stock"] == 2 and not p["demo"]


def test_delete_buttons(client):
    add_products(client)
    make_plan(client)
    assert 'aria-label="Delete Cycling on Jun 1"' in client.get("/").text
    assert '<button class="btn danger">Delete plan</button>' in client.get("/plans/1").text
    assert "Plan deleted." in client.send("/plans/1/delete").text


def test_labels_name_the_maker_once():
    def label(brand, name, flavor="", sku=""):
        return db.label({"brand": brand, "name": name, "flavor": flavor, "sku": sku})
    assert label("Science in Sport", "SiS Beta Fuel Gel", "Orange", "x") == "SiS Beta Fuel Gel, Orange"
    assert label("Maurten", "Maurten Drink Mix", "Drink Mix 320", "x") == "Maurten Drink Mix 320"
    assert label("Acme", "Gel", "Lime") == "Acme Gel, Lime"
    assert label("", "Gel") == "Gel"
    assert label("LMNT", "LMNT", "Watermelon Salt", "x") == "LMNT, Watermelon Salt"


def test_dashboard_and_history_figures(client):
    assert "No upcoming plans" in client.get("/").text and "No sessions yet" in client.get("/history").text
    add_products(client)
    day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%dT08:00")
    client.send("/plans/new", sport="cycling", start_at=day, bike_minutes="120", carbs="60", product=["1", "2"], weather_mode="indoor")
    assert "Ready to log" in client.get("/").text
    client.send("/plans/1/log", minutes="120", fluid="40", used_1="4", energy="5", gut="4", symptom="Thirst")
    home = client.get("/").text
    assert "Ready to log" not in home and "2h 00m logged" in home and '50 <small>g/h</small>' in home   # 4 gels of 25 g in 2 h
    history = client.get("/history").text
    assert "<b>4/5</b> minor" in history and "strong throughout" in history and "Highest with a happy gut" in history
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT08:00")
    client.send("/plans/new", sport="cycling", start_at=tomorrow, bike_minutes="60", weather_mode="indoor")
    assert "Next session · tomorrow" in client.get("/").text


def test_failed_plan_keeps_what_you_typed(client):
    add_products(client)
    r = client.send("/plans/new", sport="cycling", start_at="2099-06-01T08:00", bike_bottle_size="21", product="2", weather_mode="indoor")
    assert r.status_code == 400 and 'role="alert"' in r.text and 'data-start="1"' in r.text
    assert 'name="bike_bottle_size" type="number" value="21"' in r.text
    assert re.findall(r'name="product" value="(\d)" (checked)?', r.text) == [("1", ""), ("2", "checked")]
    assert re.search(r'value="indoor" checked', r.text)


# --- Bags of powder ------------------------------------------------------------------------

BAGS = page_html("acme-carb-mix", "Acme Carb Mix (Non-Caffeinated)", "Hydration", "Hydration", [
    variant(30, "Lemon / Single Serving", 50, 200, 0, True, 1), variant(31, "Lemon / 16 Serving Bag", 50, 200, 0, False, 16, "2 Scoops"),
    variant(32, "Lemon / Box of 8", 50, 200, 0, False, 8), variant(33, "Plum / 16 Serving Bag", serving=""),
    variant(34, "Lemon / 2 Bags", bundle=[(31, "Lemon / 16 Serving Bag", 2, "acme-carb-mix")]),
    variant(35, "Lemon / 18 Servings", 60, 380, 0, False, 20, "64g")], "Mix 1 serving in 16oz of water")


def bag(id=1, carbs=25, sodium=100, available=32, mix=236.5, **more):
    return {**product(id, "drink", carbs, sodium, available=available, unit="scoop", mix=mix), "bag_servings": 16,
            "serving_scoops": 2, "strong_ml": 0, **more}


def test_bags_are_told_apart_from_packets():
    page = feed.parse_page(BAGS, "acme-carb-mix")

    def held(title):
        items, _, problem = feed.contents(page, feed.find_variant(page, title), None)
        return items[0][0], items[0][1], problem
    item, n, problem = held("Lemon / 16 Serving Bag")
    assert (n, problem, item["bag_servings"], item["serving_scoops"], item["serving_unit"]) == (1, "", 16, 2, "scoop")
    assert (item["carbs"], item["sodium"], item["mix_ml"], item["flavor"], item["label_ok"]) == (25, 100, 236.5, "Lemon", 1)
    assert held("Lemon / 2 Bags")[1] == 2 and held("Lemon / 2 Bags")[0]["bag_servings"] == 16
    assert held("Lemon / Box of 8")[1] == 8 and not held("Lemon / Box of 8")[0]["bag_servings"]
    assert held("Plum / 16 Serving Bag")[0]["serving_scoops"] == 2 and not held("Plum / 16 Serving Bag")[0]["label_ok"]
    item, _, problem = held("Lemon / 18 Servings")
    assert "says 18 servings, but the label says 20" in problem and "by weight (64g)" in item["label_note"]


@pytest.mark.parametrize("hours,carbs,temp,bottles", [(1.5, 40, 15, 1), (3, 60, 22, 2), (3, 90, 30, 3), (5, 80, 25, 2)])
def test_scoops_are_even_and_within_the_limit(hours, carbs, temp, bottles):
    for limit in (0, 120, 400):
        r = engine.build_plan(inputs(hours, carbs=carbs, temp=temp, bottles=bottles), P, [bag(strong_ml=limit)], [])
        mixed = [(b["ml"], b["contents"][0]["n"]) for b in r["legs"][0]["bottles"] if b["contents"]]
        assert len(mixed) == len(r["legs"][0]["bottles"]) and len({n for _, n in mixed}) == 1
        ml, n = mixed[0]
        assert n * 2 == int(n * 2) and n * (limit or 236.5 / 1.1) <= ml * 1.05
        assert sum(n for _, n in mixed) <= 32
        assert r["totals"]["carbs"] <= carbs * hours + 0.25 * 25 * len(mixed) + 1


def test_a_higher_limit_allows_more_and_is_suggested():
    label = engine.build_plan(inputs(3, carbs=90), P, [bag(mix=473)], [])
    strong = engine.build_plan(inputs(3, carbs=90), P, [bag(mix=473, strong_ml=100)], [])
    assert strong["totals"]["carbs"] > label["totals"]["carbs"] * 1.5
    assert any("raise the strongest mix" in w.get("text", "") for w in label["warnings"])
    assert not any("raise the strongest mix" in w.get("text", "") for w in strong["warnings"])


def test_carb_source_changes_the_mix():
    def drunk(source, pantry):
        r = engine.build_plan({**inputs(3, carbs=60), "carb_source": source}, P, pantry, [])
        return sum(b["carbs"] for b in r["legs"][0]["bottles"]), r["totals"]["carbs"]
    pantry = [bag(), product(2, "gel", 25)]
    drink, half, food = (drunk(s, pantry) for s in ("drink", "half", "food"))
    assert drink[0] > half[0] > food[0]
    assert all(total == pytest.approx(180, abs=20) for _, total in (drink, half, food))
    # With no food to make up the difference, bottles carry it all.
    assert drunk("food", [bag()]) == drunk("drink", [bag()])


def test_salt_from_a_bag_is_even_too():
    salt = {**bag(3, carbs=0, sodium=500, mix=500), "type": "electrolyte"}
    r = engine.build_plan(inputs(3, carbs=60), P, [salt, product(2, "gel", 25)], [])
    amounts = {tuple(c["n"] for c in b["contents"]) for b in r["legs"][0]["bottles"]}
    assert len(amounts) == 1 and amounts != {()}


def test_bag_from_import_to_empty(client, monkeypatch):
    monkeypatch.setitem(SHOP, "acme-carb-mix", BAGS)
    r = client.send("/pantry/import", email="Acme Carb Mix (Non-Caffeinated)\nLemon / 16 Serving Bag\nx 1")
    assert "Bag of 16 servings, 2 scoops each" in r.text and fields(r, "count") == {"count_0": "1"}
    client.send("/pantry/import", preview=preview_id(r), count_0="1")
    name = "Acme Carb Mix (Non-Caffeinated)"
    assert stock(client)[name]["stock"] == 32 and stock(client)[name]["servings"] == 16
    assert "<b>16</b> of 16 servings left" in client.get("/pantry").text
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT08:00")
    r = client.send("/plans/new", sport="cycling", start_at=day, bike_minutes="120", carbs="50", product="1", weather_mode="indoor")
    assert "scoops Acme Carb Mix" in r.text and "Label strength" in r.text
    client.send("/plans/1/log", minutes="120", fluid="40", used_1="4.5")
    assert stock(client)[name]["stock"] == 27.5
    assert "<b>13.8</b> of 16 servings left" in client.get("/pantry").text

    # The form speaks in servings; saving it untouched changes nothing.
    page = client.get("/pantry/1").text
    form = dict(re.findall(r'<input name="(\w+)"[^>]*? value="([^"]*)"', page))
    form.update(type="drink", bag="yes", dual_source="yes")
    assert form["carbs"] == "50.0" and form["stock"] == "13.75" and form["mix"] == "16.0"
    client.send("/pantry/1", **form)
    p = stock(client)[name]
    assert (p["stock"], p["carbs"], p["serving_scoops"], p["bag_servings"], p["strong_ml"]) == (27.5, 25, 2, 16, 0)
    client.send("/pantry/1", **{**form, "stock": "8", "strongest": "4"})
    p = stock(client)[name]
    assert p["stock"] == 16 and p["strong_ml"] == pytest.approx(24 * 29.5735 / 4)
    client.send("/pantry", was_1="16", count_1="0")
    assert stock(client)[name]["stock"] == 0
    assert "Only drink, electrolyte" in client.send("/pantry/new", name="X", type="gel", carbs="5", sodium="5", bag="yes").text


def test_unmatched_bag_of_powder_is_not_gear():
    for variant, status in (("Lime / 16 Serving Bag", "unknown"), ("1 Bag", "unknown"), ("Musette Bag", "gear")):
        assert feed.resolve_line({"name": "Gone", "variant": variant, "qty": 1}, [], None)["status"] == status


def test_history_chart(client):
    add_products(client)
    for n, gut in ((1, 2), (2, 4)):
        client.send("/plans/new", sport="cycling", start_at=f"2026-06-0{n}T08:00", bike_minutes="120", carbs="60",
                    product=["1", "2"], weather_mode="indoor")
        client.send(f"/plans/{n}/log", minutes="120", fluid="40", used_1=str(2 * n), gut=str(gut))
        assert ('class="had"' in client.get("/history").text) == (n == 2)
    page = client.get("/history").text
    assert page.count('class="had"') == 2 and "▲ Gut 2/5" in page and page.index("Jun 1</text>") < page.index("Jun 2</text>")
    client.send("/plans/1/log", minutes="120", fluid="40")
    client.send("/plans/2/log", minutes="120", fluid="40")
    assert client.get("/history").status_code == 200   # nothing eaten at all


# --- Packs and recovery --------------------------------------------------------------------

PACKS = {
    "acme-shake": page_html("acme-shake", "Acme Recovery Mix", "Protein", "Protein", [
        variant(40, "Cocoa / Single Serving", 34, 250, 0, True, 1, protein=20),
        variant(41, "Cocoa / 12 Servings", 34, 250, 0, False, 12, "2 Scoops", protein=20)], "Mix with 12oz of water"),
    "acme-monday": page_html("acme-monday", "Acme Cyber Monday Packs", "Pack", "Deals", [
        variant(50, "24x Gels", bundle=[(1, "Lime / Single Packet", 16, "acme-chews"), (2, "Cola", 8, "acme-chews")]),
        variant(51, "6x Gels"), variant(52, "12x Combo Pack"),
        variant(53, "3 Pack", bundle=[(11, "8 Servings", 1, "acme-hydration"), (41, "Cocoa / 12 Servings", 1, "acme-shake"),
                                      (90, "Acme Bottle", 1, "acme-bottle")]),
        variant(54, "2 Bottles", bundle=[(90, "Acme Bottle", 2, "acme-bottle")])]),
    "acme-big-scoop": page_html("acme-big-scoop", "Acme Big Mix", "Hydration", "Hydration", [
        variant(60, "Lime / 16 Serving Bag", 50, 200, 0, False, 16, "2 Scoops")],
        "Per seven scoops of this product, there is 100 grams of carbs. Mix with 16oz of water"),
}


@pytest.fixture
def shopper(client, monkeypatch):
    for handle, page in PACKS.items():
        monkeypatch.setitem(SHOP, handle, page)
    return client


def test_cyber_monday_pack_from_an_email(shopper):
    r = shopper.send("/pantry/import", email="Acme Cyber Monday Packs - 24x Gels\nAcme Cyber Monday Packs\n24x Gels\nx 2")
    assert "Acme Energy Chews, Lime" in r.text and fields(r, "count") == {"count_0": "32", "count_1": "16"}
    r = shopper.send("/pantry/import", email="Acme Cyber Monday Packs - 3 Pack\nAcme Cyber Monday Packs\n3 Pack\nx 1")
    assert "Left out: 1 × Acme Bottle" in r.text
    shopper.send("/pantry/import", preview=preview_id(r), **fields(r, "count"))
    shake = stock(shopper)["Acme Recovery Mix"]
    assert (shake["type"], shake["protein"], shake["stock"], shake["servings"]) == ("recovery", 10, 24, 12)
    r = shopper.send("/pantry/import", email="Acme Cyber Monday Packs - 2 Bottles\nAcme Cyber Monday Packs\n2 Bottles\nx 1")
    assert "Nothing in this pack" in r.text


def test_pack_without_listed_contents_asks_for_counts(shopper):
    page = shop("acme-monday")
    items, _, problem = feed.contents(page, feed.find_variant(page, "6x Gels"), shop)
    assert [(i["flavor"], n) for i, n in items] == [("Lime", 0), ("Cola (with Caffeine)", 0)] and "doesn't list" in problem
    assert len(feed.contents(page, feed.find_variant(page, "12x Combo Pack"), shop)[0]) == 4   # anything the other packs hold


def test_pack_by_link(shopper):
    url = "https://thefeed.com/products/acme-monday?utm_source=x"
    r = shopper.send("/pantry/add", url=url)
    assert "Which pack did you get?" in r.text and 'name="preview"' not in r.text
    r = shopper.send("/pantry/add", url=url, pack="50", packs="1")
    assert fields(r, "count") == {"count_0": "16", "count_1": "8"}
    assert "Added 24" in shopper.send("/pantry/add", preview=preview_id(r), **fields(r, "count")).text


def test_conflicting_scoop_sizes_and_your_own_label(shopper):
    email = "Acme Big Mix\nLime / 16 Serving Bag\nx 1"
    r = shopper.send("/pantry/import", email=email)
    assert "two different scoop sizes" in r.text and "7 scoops are 100 g" in r.text
    shopper.send("/pantry/import", preview=preview_id(r), count_0="1")
    assert stock(shopper)["Acme Big Mix"]["incomplete"]
    shopper.send("/pantry/1", name="Acme Big Mix", flavor="Lime", type="drink", bag="yes", bag_servings="8", serving_scoops="7",
                 carbs="100", sodium="400", stock="8", mix="20", strongest="7")
    p = stock(shopper)["Acme Big Mix"]
    assert (p["stock"], p["incomplete"]) == (56, False) and p["carbs"] == pytest.approx(100 / 7)
    # Buying another bag keeps the corrected label and adds a bag of that size.
    r = shopper.send("/pantry/import", email=email)
    assert "Bag of 8 servings, 7 scoops each" in r.text
    shopper.send("/pantry/import", preview=preview_id(r), count_0="1")
    p = stock(shopper)["Acme Big Mix"]
    assert (p["stock"], p["serving_scoops"]) == (112, 7)


def test_recovery_is_planned_held_and_logged_apart(client):
    add_products(client)
    client.send("/pantry/new", name="Shake", type="recovery", carbs="34", sodium="250", protein="20", stock="6", serving_unit="packet")
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT08:00")
    form = dict(sport="cycling", start_at=day, bike_minutes="180", carbs="60", product=["1", "2", "3"], weather_mode="indoor")
    r = client.send("/plans/new", **form)
    assert "Recovery <small>" not in r.text and stock(client)["Shake"]["held"] == 0
    r = client.send("/plans/new", **form, recovery="on")
    assert "Recovery <small>" in r.text and "To make up the rest" in r.text
    assert "Shake" not in r.text.split("Pack this")[1].split("</section>")[0]
    assert stock(client)["Shake"]["held"] == 1
    client.send("/plans/2/log", minutes="180", fluid="60", used_1="4", used_3="1")
    with client.app.app_context():
        assert db.one("SELECT carbs FROM logs")["carbs"] == 100       # the gels, not the shake
    assert stock(client)["Shake"]["stock"] == 5
    assert "Recovery <small>" not in client.send("/plans/1/adjust", **form).text


@pytest.mark.parametrize("weight", [50, 70, 95])
def test_recovery_targets(weight):
    goal = recovery.targets(weight, 3, 0.7, 3.0, 1500, 900)
    assert goal["carbs"] == pytest.approx(0.8 * weight) and 20 <= goal["protein"] <= 40 and goal["fluid_ml"] == 1875
    assert goal["sodium"] == pytest.approx(1350)
    assert recovery.targets(weight, 8, 0.7, 9.0, 3000, 900)["fluid_ml"] == 2000
    assert recovery.targets(weight, 1, 0.6, 1.0, 1200, 900)["fluid_ml"] == 0
    plan = recovery.build(goal, [], {})
    assert not plan["items"] and len(plan["foods"]) == 3
    assert all(f["protein"] >= 15 for f in plan["foods"])


def test_recovery_powder_comes_in_half_scoops():
    mix = {**bag(4, carbs=17, sodium=125, available=5), "type": "recovery", "protein": 10}
    plan = recovery.build(recovery.targets(70, 3, 0.7, 2, 1000, 900), [mix], {4: 5})
    n = plan["items"][0]["n"]
    assert n * 2 == int(n * 2) and 0 < n <= 4 and plan["got"]["protein"] == 10 * n


def test_drink_gels_are_gels():
    page = feed.parse_page(page_html("x", "Acme Drink Gel", "Gels", "Carbs", [variant(1, "Cola / Single Serving", 30, 200, 80, True, 1, "1 Gel")]), "x")
    item = feed.make_item(page, page["variants"][0])
    assert (item["type"], item["serving_unit"]) == ("gel", "gel")


def test_a_doubtful_bag_does_not_hide_the_rest_of_a_pack(shopper, monkeypatch):
    monkeypatch.setitem(SHOP, "acme-mixed", page_html("acme-mixed", "Acme Mixed Pack", "Pack", "Deals", [
        variant(70, "2 Pack", bundle=[(60, "Lime / 16 Serving Bag", 1, "acme-big-scoop"), (1, "Lime", 6, "acme-chews")]),
        variant(71, "8x Waffles")]))
    page = shop("acme-mixed")
    items, _, problem = feed.contents(page, page["variants"][0], shop)
    assert [n for _, n in items] == [1, 6] and "Acme Big Mix: The Feed gives two" in problem
    items, _, problem = feed.contents(page, page["variants"][1], shop)
    assert not items and "by its own link" in problem


# --- Getting around ------------------------------------------------------------------------

def current_tab(text):
    return re.search(r"aria-current=(page|true)><svg.*?</svg>(\w+)<", text).groups()


def test_about_page_uses_the_real_numbers(client):
    r = client.get("/about")
    assert r.status_code == 200 and current_tab(r.text) == ("page", "About")
    assert f"average of {engine.DEFAULT_SODIUM} mg" in r.text and f"about {recovery.CARBS} g of carbs" in r.text
    assert "load the demo pantry" in r.text
    add_products(client)
    assert "load the demo pantry" not in client.get("/about").text


def test_every_page_says_where_it_sits(client):
    add_products(client)
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT08:00")
    client.send("/plans/new", sport="cycling", start_at=day, bike_minutes="120", carbs="60", product=["1", "3"], weather_mode="indoor")
    for url, tab in {"/pantry/add": "Pantry", "/pantry/import": "Pantry", "/pantry/1": "Pantry", "/plans/1": "Home", "/plans/1/log": "Home"}.items():
        text = client.get(url).text
        assert current_tab(text) == ("true", tab) and 'aria-label="Breadcrumb"' in text, url


def test_a_session_keeps_one_page_from_plan_to_results(client):
    add_products(client)
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT08:00")
    client.send("/plans/new", sport="cycling", start_at=day, bike_minutes="120", carbs="60", product=["1", "3"], weather_mode="indoor")
    before = client.get("/plans/1").text
    assert "How it went" not in before and 'id="plan"' not in before
    after = client.send("/plans/1/log", minutes="120", fluid="40", used_1="2", gut="4").text   # lands on the results
    assert "How it went" in after and "4/5" in after and 'id="plan"' in after and "Pack this" in after
    assert current_tab(after) == ("true", "History")


def test_missing_page_keeps_the_menu(client):
    r = client.get("/plans/99")
    assert r.status_code == 404 and "Page not found" in r.text and "Go to Home" in r.text
    assert "<nav" not in client.get("/", headers={"Host": "evil.example"}).text


def test_salt_mix_is_not_blamed_for_single_source_carbs(client):
    add_products(client)
    client.send("/pantry/new", name="Salty", type="electrolyte", carbs="1", sodium="1000", stock="6", serving_unit="packet")
    day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT08:00")
    text = client.send("/plans/new", sport="cycling", start_at=day, bike_minutes="180", carbs="80", product=["1", "2", "3", "4"], weather_mode="indoor").text
    assert "Not marked that way: Salty" not in text and ", Salty." not in text


# --- Icons ---------------------------------------------------------------------------------

def test_every_menu_item_nutrient_sport_and_product_type_has_an_icon(client):
    from fuel_planner import views
    with client.app.test_request_context():
        art = client.app.jinja_env.get_template("_icons.html").module.ART
    needed = {"home", "pantry", "history", "sweat", "profile", "about", "carbs", "fluid", "sodium", "caffeine", "protein"}
    needed |= set(views.TYPES) | set(views.SPORTS) - {"triathlon"}      # drawn as its three sports
    assert set(art) == needed
    page = client.get("/plans/new").text
    assert page.split('value="triathlon"')[1].split("</label>")[0].count("<svg") == 3
    nav = page.split('aria-label="Main"')[1].split("</nav>")[0]
    assert nav.count("<svg") == nav.count("<a ") == 6 and "&lt;svg" not in page and "&lt;path" not in page
