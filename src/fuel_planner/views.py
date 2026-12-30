import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from . import db, engine, feed, recovery, sweat as sweat_model, units, weather, workouts
from .chart import history_chart, profile_chart
from .engine import build_plan

bp = Blueprint("main", __name__)
REPO = "https://github.com/crcaplan/fuel-planner"
TYPES = {"gel": "Gel", "chew": "Chews", "solid": "Bar or solid", "drink": "Carb drink mix",
         "electrolyte": "Electrolyte mix", "capsule": "Salt capsule or chew", "recovery": "Recovery"}
EFFORTS = [(0.55, "Recovery"), (0.65, "Endurance"), (0.75, "Steady / long-course race"), (0.83, "Tempo"),
           (0.92, "Hard / Olympic-distance race"), (1.0, "Threshold / short race")]
SPORTS = {"cycling": "Cycling", "running": "Running", "triathlon": "Triathlon", "swimming": "Swim"}
ENERGY = ["bonked", "flat", "okay", "good", "strong throughout"]
GUT = ["had to stop", "rough", "some discomfort", "minor", "no issues"]
SOURCES = [("drink", "Mostly drink"), ("half", "Half and half"), ("food", "Mostly food")]
LEGS = {"cycling": ["bike"], "running": ["run"], "triathlon": ["swim", "bike", "run"]}
LEG_SPORT = {"swim": "swimming", "bike": "cycling", "run": "running"}


class FormError(ValueError):
    pass


@bp.app_context_processor
def constants():
    return {"TYPES": TYPES, "EFFORTS": EFFORTS, "SPORTS": SPORTS, "ENERGY": ENERGY, "GUT": GUT, "SOURCES": SOURCES, "REPO": REPO}


def num(name, label=None, lo=0, hi=1e6, default=None, kind=None, required=False):
    """Read a number from the form, convert it to metric and check its range."""
    raw = request.form.get(name, "").strip()
    label = label or name.replace("_", " ").capitalize()
    if not raw:
        if required:
            raise FormError(f"{label} is required.")
        return default
    try:
        value = float(raw)
    except ValueError:
        raise FormError(f"{label} needs to be a number.") from None
    if kind:
        value = units.store(value, kind, db.profile()["units"])
    if not lo - 1e-6 <= value <= hi + 1e-6:  # also rejects NaN
        raise FormError(f"{label} is outside the range that makes sense.")
    return value


def text(name, limit=200):
    return request.form.get(name, "").strip()[:limit]


def choice(name, options, default=None):
    value = request.form.get(name, default)
    if value not in options:
        raise FormError(f"Pick a valid {name.replace('_', ' ')}.")
    return value


def when(name="start_at"):
    try:
        return datetime.strptime(request.form.get(name, "")[:16], "%Y-%m-%dT%H:%M")
    except ValueError:
        raise FormError("Enter a start date and time.") from None


def day(name):
    try:
        return date.fromisoformat(request.form.get(name, "")).isoformat()
    except ValueError:
        raise FormError("Enter a valid date.") from None


@bp.get("/favicon.ico")
@bp.get("/apple-touch-icon.png")
@bp.get("/apple-touch-icon-precomposed.png")
def icon():
    """Safari asks for icons at these fixed addresses, whatever the page says."""
    return current_app.send_static_file("favicon.ico" if request.path == "/favicon.ico" else "icon-180.png")


# --- Home ----------------------------------------------------------------------------------

@bp.get("/")
def home():
    today = datetime.now()
    now = today.isoformat()
    plans = db.rows("SELECT * FROM plans WHERE status = 'planned' ORDER BY start_at")
    for p in plans:
        p["totals"] = json.loads(p["result"])["totals"]
    pantry = db.pantry()
    upcoming = [p for p in plans if p["start_at"] >= now]
    days = (datetime.fromisoformat(upcoming[0]["start_at"]).date() - today.date()).days if upcoming else None
    logs = history_rows()
    lately = [r for r in logs if r["start_at"] >= (today - timedelta(days=28)).isoformat()]
    hours = sum(r["fuel_hours"] for r in lately)
    month = {"sessions": len(lately), "minutes": sum(r["minutes"] for r in lately),
             "rate": sum(r["carbs"] for r in lately) / hours if hours else 0}
    return render_template("home.html", upcoming=upcoming, month=month, best=best_intake(logs),
                           countdown={0: "today", 1: "tomorrow"}.get(days, f"in {days} days"),
                           ready=sum(max(0, p["free"]) for p in pantry if not p["incomplete"]),
                           to_log=[p for p in plans if p["start_at"] < now], pantry=pantry,
                           reorder=[f for f in db.families(pantry) if f["status"] != "ok"], recent=logs[:4],
                           tests=db.one("SELECT COUNT(*) n FROM sweat_tests")["n"])


@bp.get("/about")
def about():
    # The numbers come from the engine, so this page can't drift from what plans really do.
    return render_template("about.html", E=engine, R=recovery, SOURCE=sweat_model.SOURCE, pantry=db.pantry(),
                           carbs={"short": engine.suggest_carbs(1, 0.7), "long": engine.suggest_carbs(4, 0.7)})


@bp.post("/setup/<action>")
def setup(action):
    if action not in ("hide", "show"):
        abort(404)
    db.save_settings({"hide_setup": int(action == "hide")})
    db.get().commit()
    if action == "hide":
        flash("Setup checklist cleared. You can bring it back from your profile.")
    return redirect(url_for(".home"))


# --- Plans ---------------------------------------------------------------------------------

@bp.route("/plans/new", methods=["GET", "POST"])
def new_plan():
    if request.method == "POST":
        try:
            return redirect(url_for(".plan", plan_id=create_plan()))
        except (FormError, workouts.WorkoutError) as exc:
            flash(str(exc), "error")
    default = (datetime.now() + timedelta(days=1)).replace(hour=8, minute=0).strftime("%Y-%m-%dT%H:%M")
    return render_template("plan_form.html", pantry=db.pantry(), form=request.form, default_start=default), \
        (400 if request.method == "POST" else 200)


def leg_settings(leg, prefix):
    if leg == "swim":
        return {"bottles": 0, "bottle_ml": 500, "refills": 0, "plain": 0, "carbs_per_hour": None}
    p = db.profile()
    who = "Bike" if leg == "bike" else "Run"
    return {"bottles": int(num(f"{prefix}bottles", f"{who} bottles", 0, 10, p[f"{leg}_bottles"])),
            "bottle_ml": num(f"{prefix}bottle_size", f"{who} bottle size", 100, 3000, p[f"{leg}_bottle_ml"], "volume"),
            "refills": int(num(f"{prefix}refills", f"{who} refills", 0, 20, 0)),
            "plain": int(num(f"{prefix}plain", f"{who} plain-water bottles", 0, 10, 0)),
            "carbs_per_hour": num(f"{prefix}carbs", f"{who} carbs per hour", 0, 150)}


def upload(name):
    f = request.files.get(name)
    return (f.filename, f.read()) if f and f.filename else None


def create_plan():
    profile = db.profile()
    sport = choice("sport", LEGS)
    start = when()
    legs = []
    for leg in LEGS[sport]:
        prefix = leg + "_"
        minutes = num(prefix + "minutes", f"{leg.capitalize()} duration", 1, 2880)
        intensity = num(prefix + "effort", "Effort", 0.3, 1.3, 0.65)
        workout_file, route_file = (upload(prefix + "workout"), upload(prefix + "route")) if leg != "swim" else (None, None)
        if sport == "triathlon" and not (minutes or workout_file or route_file):
            continue  # leaving a leg blank turns this into a brick or a duathlon
        workout = workouts.parse_workout(*workout_file, profile) if workout_file else None
        route = workouts.parse_gpx(route_file[1]) if route_file else None
        if route:
            typed = num(prefix + "climb", "Climbing", 0, 20000, None, "elev")
            if typed is not None:
                route["gain_m"] = typed
        segments, notes = workouts.combine(LEG_SPORT[leg], workout, route, minutes, intensity, profile)
        if workouts.total_seconds(segments) < 60:
            raise FormError("That session is shorter than a minute.")
        legs.append({"sport": LEG_SPORT[leg], "segments": segments, "route": route, "notes": notes,
                     "workout_name": workout["name"] if workout else "", **leg_settings(leg, prefix)})
    if not legs:
        raise FormError("Fill in at least one leg.")

    title = text("title", 120) or next(
        (n for x in legs for n in (x["workout_name"], (x["route"] or {}).get("name")) if n),
        f"{SPORTS[sport]} on {start:%b} {start.day}")
    inputs = {"start_at": start.isoformat(), "legs": legs, "carbs_per_hour": num("carbs", "Carbs per hour", 0, 150),
              "caffeine": "caffeine" in request.form, "product_ids": picked_products(),
              "carb_source": choice("carb_source", dict(SOURCES), "drink"),
              "recovery": "recovery" in request.form, "place": text("place", 100)}
    inputs["weather"] = read_weather(inputs)
    result = compute(inputs)
    conn = db.get()
    cur = conn.execute("INSERT INTO plans (title, sport, start_at, inputs, result) VALUES (?,?,?,?,?)",
                       (title[:120], sport, inputs["start_at"], json.dumps(inputs), json.dumps(result)))
    conn.commit()
    return cur.lastrowid


def picked_products():
    return [int(i) for i in request.form.getlist("product") if i.isdigit()]


def read_weather(inputs):
    mode = choice("weather_mode", ("forecast", "manual", "indoor"), "forecast")
    start = datetime.fromisoformat(inputs["start_at"])
    note = ""
    if mode == "forecast":
        try:
            spot = locate(inputs)
            hours = sum(workouts.total_seconds(x["segments"]) for x in inputs["legs"]) / 3600
            return {"mode": mode, "hours": weather.hourly(spot[1], spot[2], start, hours),
                    "label": f"Forecast for {spot[0]}", "note": ""}
        except weather.WeatherError as exc:
            note = f"{exc} This plan assumes {68 if db.profile()['units'] == 'imperial' else 20}° and 50% humidity. " \
                   "Enter the conditions under Adjust this plan."
    temp = num("temp", "Temperature", -40, 55, 20.0, "temp") if mode != "forecast" else 20.0
    rh = num("rh", "Humidity", 0, 100, 50.0) if mode != "forecast" else 50.0
    label = {"manual": "Conditions you entered", "indoor": "Indoors"}.get(mode, "Assumed conditions")
    return {"mode": mode, "label": label, "note": note,
            "hours": [{"time": inputs["start_at"], "temp": temp, "rh": rh, "wind": 0}]}


def locate(inputs):
    if inputs.get("place"):
        spot = weather.geocode(inputs["place"])
        if not spot:
            raise weather.WeatherError(f"No place called “{inputs['place']}” was found.")
        return spot
    route = next((x["route"] for x in inputs["legs"] if x.get("route")), None)
    if route:
        return route["name"] or "your route", route["lat"], route["lon"]
    p = db.profile()
    if p["lat"] is None:
        raise weather.WeatherError("There's no location for the forecast. Add a home location in your profile, or a GPX route.")
    return p["place"], p["lat"], p["lon"]


def compute(inputs, plan_id=None):
    chosen = set(inputs["product_ids"])
    products = [p for p in db.pantry(plan_id) if p["id"] in chosen]
    return build_plan(inputs, db.profile(), products, db.rows("SELECT * FROM sweat_tests"))


def load_plan(plan_id):
    p = db.one("SELECT * FROM plans WHERE id = ?", (plan_id,)) or abort(404)
    p["inputs"], p["result"] = json.loads(p["inputs"]), json.loads(p["result"])
    return p


@bp.get("/plans/<int:plan_id>")
def plan(plan_id):
    p = load_plan(plan_id)
    charts = [profile_chart(spec["segments"], leg["events"])
              for spec, leg in zip(p["inputs"]["legs"], p["result"]["legs"])]
    log = next((r for r in history_rows() if r["plan_id"] == plan_id), None)
    stage = "results" if log else "log" if p["start_at"] < datetime.now().isoformat() else "session"
    return render_template("plan.html", plan=p, charts=charts, pantry=db.pantry(plan_id), log=log, stage=stage)


@bp.post("/plans/<int:plan_id>/adjust")
def adjust_plan(plan_id):
    p = load_plan(plan_id)
    if p["status"] != "planned":
        abort(409, "This plan is already logged, so it can't be changed.")
    inputs = p["inputs"]
    try:
        for i, leg in enumerate(inputs["legs"]):
            kind = {v: k for k, v in LEG_SPORT.items()}[leg["sport"]]
            leg.update(leg_settings(kind, f"leg{i}_"))
        inputs.update(start_at=when().isoformat(), carbs_per_hour=num("carbs", "Carbs per hour", 0, 150),
                      carb_source=choice("carb_source", dict(SOURCES), inputs.get("carb_source", "drink")),
                      recovery="recovery" in request.form,
                      caffeine="caffeine" in request.form, product_ids=picked_products(), place=text("place", 100))
        inputs["weather"] = read_weather(inputs)
        result = compute(inputs, plan_id)
        db.get().execute("UPDATE plans SET title = ?, start_at = ?, inputs = ?, result = ? WHERE id = ?",
                         (text("title", 120) or p["title"], inputs["start_at"], json.dumps(inputs),
                          json.dumps(result), plan_id))
        db.get().commit()
        flash("Plan updated.")
    except FormError as exc:
        flash(str(exc), "error")
    return redirect(url_for(".plan", plan_id=plan_id))


@bp.post("/plans/<int:plan_id>/delete")
def delete_plan(plan_id):
    logged = db.one("SELECT id FROM logs WHERE plan_id = ?", (plan_id,))
    db.get().execute("DELETE FROM plans WHERE id = ?", (plan_id,))
    db.get().commit()
    flash("Plan and its log deleted. What you used is back in your pantry." if logged else "Plan deleted.")
    return redirect(url_for(".home"))


# --- Logging and history -------------------------------------------------------------------

@bp.route("/plans/<int:plan_id>/log", methods=["GET", "POST"])
def log_plan(plan_id):
    p = load_plan(plan_id)
    log = db.one("SELECT * FROM logs WHERE plan_id = ?", (plan_id,))
    planned = {i["id"]: i for i in p["result"]["items"]}
    actual = {i["id"]: i for i in json.loads(log["items"])} if log else planned
    products = db.rows("SELECT * FROM products ORDER BY name, flavor")
    for q in products:
        q["label"] = db.label(q)
        q["planned"] = planned.get(q["id"], {}).get("n", 0)
        q["n"] = actual.get(q["id"], {}).get("n", 0)
        q["listed"] = bool(q["planned"] or q["n"])
    products = [q for q in products if q["listed"] or not q["archived"]]
    if request.method == "POST":
        try:
            save_log(p, log, products)
            flash("Logged. Your pantry is up to date.")
            return redirect(url_for(".plan", plan_id=plan_id))
        except FormError as exc:
            flash(str(exc), "error")
    return render_template("log_form.html", plan=p, log=log, products=products, form=request.form)


def save_log(p, log, products):
    items = []
    for q in products:
        n = num(f"used_{q['id']}", q["label"], 0, 100, 0)
        if n:
            items.append({"id": q["id"], "name": q["label"], "unit": q["serving_unit"], "n": n,
                          "carbs": q["carbs"], "sodium": q["sodium"], "caffeine": q["caffeine"],
                          "recovery": q["type"] == "recovery"})
    minutes = num("minutes", "Duration", 1, 2880, required=True)
    fluid = num("fluid", "Fluid", 0, 30000, 0, "volume")
    pre, post = (num(k, "Weight", 25, 300, None, "weight") for k in ("pre", "post"))
    scores = {k: num(k, lo=1, hi=hi) for k, hi in (("rpe", 10), ("energy", 5), ("gut", 5))}
    scores = {k: int(v) if v is not None else None for k, v in scores.items()}
    row = {"plan_id": p["id"], "items": json.dumps(items), "minutes": minutes, "fluid_ml": fluid,
           # Recovery comes out of the pantry, but isn't part of what you took during the session.
           **{k: sum(i["n"] * (i[k] or 0) for i in items if not i["recovery"]) for k in ("carbs", "sodium", "caffeine")}, **scores,
           "symptoms": ", ".join(s[:40] for s in request.form.getlist("symptom")), "notes": text("notes", 4000),
           "pre_kg": pre, "post_kg": post}
    test = None
    if "sweat" in request.form:
        if not (pre and post):
            raise FormError("Enter your weight before and after to save a sweat test.")
        legs, t = p["result"]["legs"], p["result"]["totals"]
        rate = sweat_from(pre, post, fluid, 0, minutes)
        test = {"date": p["start_at"][:10], "sport": p["sport"],
                "indoor": int(p["inputs"]["weather"]["mode"] == "indoor"), "minutes": minutes,
                "temp": sum(x["weather"]["temp"] * x["seconds"] for x in legs) / sum(x["seconds"] for x in legs),
                "rh": sum(x["weather"]["rh"] * x["seconds"] for x in legs) / sum(x["seconds"] for x in legs),
                "intensity": t["intensity"], "pre_kg": pre, "post_kg": post, "fluid_ml": fluid, "rate": rate}
    conn = db.get()
    if log:
        # Stock moves and any sweat test hang off the log, so this undoes them too.
        conn.execute("DELETE FROM logs WHERE id = ?", (log["id"],))
    log_id = insert("logs", row)
    for i in items:
        db.move(i["id"], -i["n"], "used", log_id, p["start_at"][:10])
    if test:
        insert("sweat_tests", {**test, "log_id": log_id})
    conn.execute("UPDATE plans SET status = 'done' WHERE id = ?", (p["id"],))
    conn.commit()


def insert(table, row):
    # Table and column names come from the code above, never from the request.
    return db.get().execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                            tuple(row.values())).lastrowid


def history_rows():
    out = db.rows("""SELECT l.*, p.title, p.sport, p.start_at, p.result FROM logs l
                     JOIN plans p ON p.id = l.plan_id ORDER BY p.start_at DESC""")
    for r in out:
        r["totals"] = json.loads(r.pop("result"))["totals"]
        r["items"] = json.loads(r["items"])
        swim = r["totals"]["hours"] - r["totals"]["fuel_hours"]
        r["fuel_hours"] = max(r["minutes"] / 60 - swim, r["minutes"] / 120)
        r["rate"] = r["carbs"] / r["fuel_hours"]
    return out


def best_intake(logs):
    """The session with the most carbs per hour that still sat well."""
    good = [r for r in logs if (r["gut"] or 0) >= 4 and r["minutes"] >= 60]
    return max(good, key=lambda r: r["rate"], default=None)


@bp.get("/history")
def history():
    logs = history_rows()
    bad = [r for r in logs if r["gut"] and r["gut"] <= 2]
    return render_template("history.html", logs=logs, chart=history_chart(logs[:12][::-1]) if len(logs) > 1 else None, best=best_intake(logs),
                           worst=min(bad, key=lambda r: r["rate"], default=None))


# --- Pantry --------------------------------------------------------------------------------

@bp.route("/pantry", methods=["GET", "POST"])
def pantry():
    items = db.pantry()
    if request.method == "POST":
        try:
            save_counts(items)
            flash("Counts saved.")
            return redirect(url_for(".pantry"))
        except FormError as exc:
            flash(str(exc), "error")
    archived = db.rows("SELECT * FROM products WHERE archived = 1 ORDER BY name, flavor")
    for p in archived:
        p["label"] = db.label(p)
    return render_template("pantry.html", families=db.families(items), archived=archived)


def save_counts(items):
    for p in items:
        was, now = (num(f"{k}_{p['id']}", p["label"], -5000, 5000) for k in ("was", "count"))
        if was is not None and now is not None and now != was:
            if now < 0:
                raise FormError("Counts can't be below zero.")
            # Apply the change you made, so a page left open doesn't undo a workout logged since.
            db.move(p["id"], now - was, "count")
    for i, name in enumerate(request.form.getlist("family")):
        level = num(f"reorder_{i}", "Reorder level", 0, 500)
        if level is not None:
            db.set_reorder(name[:120], level)
    db.get().commit()


@bp.post("/pantry/demo")
def load_demo():
    if db.pantry():
        flash("The demo is for an empty pantry, and yours already has products.", "error")
        return redirect(url_for(".pantry"))
    for item in json.loads(Path(__file__).with_name("demo_pantry.json").read_text()):
        if not db.one("SELECT id FROM products WHERE sku = ?", (item["sku"],)):
            stock_item(item, item["count"], "demo", demo=1)
    db.get().commit()
    flash("Demo pantry loaded. Try building a plan with it.")
    return redirect(url_for(".pantry"))


@bp.post("/pantry/demo/remove")
def remove_demo():
    db.get().execute("DELETE FROM products WHERE demo = 1")
    db.get().commit()
    flash("Demo products removed.")
    return redirect(url_for(".pantry"))


def feed_pages():
    """Page lookups backed by a saved copy that's reused for three days."""
    fresh = (date.today() - timedelta(days=3)).isoformat()

    def load(handle):
        row = db.one("SELECT data FROM feed_pages WHERE handle = ? AND day >= ?", (handle, fresh))
        page = json.loads(row["data"]) if row else None
        return page if page and "scoops" in page else None  # saved before we read this much from a page

    def save(handle, page):
        db.get().execute("INSERT OR REPLACE INTO feed_pages VALUES (?, ?, ?)",
                         (handle, date.today().isoformat(), json.dumps(page)))
        db.get().commit()

    return feed.Pages(load, save)


def feed_handles():
    """The Feed's product list, refreshed weekly. An old copy beats none."""
    path = Path(current_app.config["DATABASE"]).with_name("feed_products.txt")
    if path.exists() and datetime.now().timestamp() - path.stat().st_mtime < 7 * 86400:
        return path.read_text().split()
    try:
        handles = feed.fetch_handles()
    except feed.FeedError:
        if path.exists():
            return path.read_text().split()
        raise
    path.write_text("\n".join(handles))
    return handles


ITEM_FIELDS = ("name", "flavor", "brand", "type", "serving_unit", "carbs", "sodium", "caffeine", "dual_source", "mix_ml",
               "feed_url", "label_ok", "label_note", "bag_servings", "serving_scoops", "protein")


def with_own_labels(items):
    """Where you've typed in a product's label yourself, use your numbers instead of The Feed's."""
    out = []
    for item in items:
        mine = db.one("SELECT * FROM products WHERE sku = ? AND own_label = 1", (item["sku"],))
        out.append({**item, **{k: mine[k] for k in ITEM_FIELDS}} if mine else item)
    return out


def stock_item(item, count, reason, demo=0):
    """Add `count` of a looked-up item, creating it or refreshing its label. Bags are counted in bags."""
    item = {"bag_servings": 0, "serving_scoops": 1, "protein": 0, **item}
    known = db.one("SELECT * FROM products WHERE sku = ?", (item["sku"],))
    size = known if known and known["bag_servings"] and not item["label_ok"] else item  # whichever label is kept below
    if size["bag_servings"]:
        count *= size["bag_servings"] * size["serving_scoops"]
    if known:
        product_id = known["id"]
        if known["demo"]:  # now it's really yours, so drop the pretend stock
            db.get().execute("DELETE FROM stock_moves WHERE product_id = ?", (product_id,))
            db.get().execute("UPDATE products SET demo = 0 WHERE id = ?", (product_id,))
        # Never replace numbers with a page that lists none: they may have been typed in from the package.
        if item["label_ok"]:
            if known["serving_scoops"] != item["serving_scoops"]:  # keep the same amount of powder
                have = db.one("SELECT COALESCE(SUM(delta), 0) n FROM stock_moves WHERE product_id = ?", (product_id,))["n"]
                db.move(product_id, have * (item["serving_scoops"] / known["serving_scoops"] - 1), "count")
            db.get().execute(f"UPDATE products SET archived = 0, {', '.join(k + ' = ?' for k in ITEM_FIELDS)} WHERE id = ?",
                             (*(item[k] for k in ITEM_FIELDS), product_id))
        else:
            db.get().execute("UPDATE products SET archived = 0 WHERE id = ?", (product_id,))
    else:
        product_id = insert("products", {"sku": item["sku"], "demo": demo, **{k: item[k] for k in ITEM_FIELDS}})
    db.get().execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (item["name"],))
    db.move(product_id, count, reason)


def keep_preview(data):
    db.get().execute("DELETE FROM previews")
    preview_id = insert("previews", {"data": json.dumps(data)})
    db.get().commit()
    return preview_id


def take_preview():
    row = db.one("SELECT data FROM previews WHERE id = ?", (int(num("preview", "Preview", 0, 1e12, 0)),))
    if not row:
        raise FormError("That preview is out of date. Look it up again.")
    return json.loads(row["data"])


def save_preview(items, reason):
    """Save the counts on a preview page. Labels come from our copy, not the form."""
    total = 0
    for i, item in enumerate(items):
        count = num(f"count_{i}", db.label(item), 0, 2000, 0)
        if count:
            stock_item(item, count, reason)
            total += count
    return total


@bp.route("/pantry/add", methods=["GET", "POST"])
def add_from_feed():
    items, preview, packs, pack, url = None, None, [], None, request.form.get("url", "").strip()[:300]
    if request.method == "POST":
        try:
            if "preview" in request.form:
                total = save_preview(take_preview()["items"], "restock")
                if not total:
                    raise FormError("Enter how many you have of at least one flavor.")
                db.get().execute("DELETE FROM previews")
                db.get().commit()
                flash(f"Added {total:g} to your pantry.")
                return redirect(url_for(".pantry"))
            pages = feed_pages()
            page = pages(feed.handle_from_url(url))
            items = feed.grabbable(page, pages) if feed.wanted(page) else []
            packs = [] if items else [v for v in page["variants"] if v["bundle"] or feed.unlisted(page, v)]
            chosen = next((v for v in packs if v["id"] == request.form.get("pack")), None)
            if chosen:
                line = feed.resolve_line({"name": page["title"], "variant": chosen["title"], "qty": int(num("packs", "Packs", 1, 50, 1))},
                                         [], pages, page["handle"])
                items, pack = line["items"], line
                if not items:
                    raise feed.FeedError(line["message"])
            elif not items and not packs:
                raise feed.FeedError(f"The Feed files {page['title']} under {page['kind'] or 'something other than fuel'}, "
                                     "so it doesn't belong in the pantry.")
            if items:
                items = with_own_labels(items)
                preview = keep_preview({"items": items})
        except (FormError, feed.FeedError) as exc:
            db.get().rollback()
            flash(str(exc), "error")
    return render_template("add.html", items=items, preview=preview, url=url, packs=packs, pack=pack)


BLANK = {"brand": "", "name": "", "flavor": "", "type": "gel", "serving_unit": "gel", "carbs": "", "sodium": "", "caffeine": 0,
         "dual_source": "", "mix_ml": 500, "bag_servings": 0, "serving_scoops": 1, "strong_ml": 0, "protein": 0, "feed_url": "", "notes": "", "stock": 0, "label_ok": 1, "label_note": "",
         "archived": 0}


@bp.route("/pantry/new", methods=["GET", "POST"])
@bp.route("/pantry/<int:product_id>", methods=["GET", "POST"])
def product(product_id=None):
    p, typed = dict(BLANK), {}
    if product_id:
        p = db.one("""SELECT p.*, COALESCE((SELECT SUM(delta) FROM stock_moves WHERE product_id = p.id), 0) AS stock
                      FROM products p WHERE id = ?""", (product_id,)) or abort(404)
    if request.method == "POST":
        try:
            save_product(product_id, p["stock"])
            flash("Saved to your pantry.")
            return redirect(url_for(".pantry"))
        except (FormError, feed.FeedError) as exc:
            flash(str(exc), "error")
            # Show exactly what was typed, which is already per label serving.
            typed = request.form
    # For a bag the form speaks in label servings, as the package does. We store scoops.
    per = p["serving_scoops"] if p["bag_servings"] else 1
    f = {**p, "stock": round(p["stock"] / per, 2), "bag": "yes" if p["bag_servings"] else "", "bag_servings": p["bag_servings"] or "",
         "mix": round(units.show(p["mix_ml"] * per, "volume", db.profile()["units"]), 1),
         "strongest": round(db.profile()["bike_bottle_ml"] / p["strong_ml"], 2) if p["strong_ml"] else ""}
    for k in ("carbs", "sodium", "caffeine", "protein"):
        f[k] = round(p[k] * per, 1) if p[k] != "" and (p["label_ok"] or p[k]) else ""
    f.update({k: v for k, v in typed.items() if k in f})
    return render_template("product_form.html", p=f, product_id=product_id)


def save_product(product_id, stock):
    url = text("feed_url", 300)
    bag = "bag" in request.form and request.form["bag"] == "yes"
    row = {"brand": text("brand", 60), "name": text("name", 120), "flavor": text("flavor", 80), "type": choice("type", TYPES),
           "serving_unit": text("serving_unit", 20).lower() or "serving",
           "carbs": num("carbs", "Carbs", 0, 200, required=True), "sodium": num("sodium", "Sodium", 0, 5000, required=True),
           "caffeine": num("caffeine", "Caffeine", 0, 500, 0), "dual_source": choice("dual_source", ("", "yes", "no"), ""),
           "mix_ml": num("mix", "Water per serving", 50, 3000, 500, "volume"),
           "feed_url": feed.product_url(feed.handle_from_url(url)) if url else "",
           "notes": text("notes", 1000), "protein": num("protein", "Protein", 0, 200, 0),
           "label_ok": 1, "label_note": "", "own_label": 1}
    if not row["name"]:
        raise FormError("Give the product a name.")
    if row["type"] != "recovery" and not row["carbs"] and not row["sodium"]:
        raise FormError("Enter carbs or sodium from the label. A product with neither can't be used in a plan.")
    per = 1
    if row["type"] in ("drink", "electrolyte"):
        most = num("strongest", "Strongest mix", 0.25, 20)
        row["strong_ml"] = db.profile()["bike_bottle_ml"] / most if most else 0
    elif bag and row["type"] != "recovery":
        raise FormError("Only drink, electrolyte and recovery mixes can be a bag of powder. Change the type, or the way it comes.")
    row["bag_servings"], row["serving_scoops"] = 0, 1
    if bag:
        per = num("serving_scoops", "Scoops per serving", 0.25, 20, 1)
        row.update(bag_servings=num("bag_servings", "Servings in a full bag", 1, 1000, required=True), serving_scoops=per,
                   serving_unit="scoop", mix_ml=row["mix_ml"] / per, **{k: row[k] / per for k in ("carbs", "sodium", "caffeine", "protein")})
    counted = num("stock", "On hand", 0, 5000)
    # The form rounds what it shows, so leave the count alone unless it was really changed.
    counted = stock if counted is None or abs(counted * per - stock) < 0.02 * per else counted * per
    if product_id:
        db.get().execute(f"UPDATE products SET {', '.join(k + ' = ?' for k in row)} WHERE id = ?",
                         (*row.values(), product_id))
    else:
        product_id = insert("products", row)
    db.get().execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (row["name"],))
    db.move(product_id, counted - stock, "count")
    db.get().commit()


@bp.post("/pantry/<int:product_id>/archive")
def archive(product_id):
    db.get().execute("UPDATE products SET archived = 1 - archived WHERE id = ?", (product_id,))
    db.get().commit()
    return redirect(url_for(".pantry"))


@bp.route("/pantry/import", methods=["GET", "POST"])
def import_order():
    email, lines, preview, seen = request.form.get("email", "")[:200_000], None, None, None
    if request.method == "POST":
        try:
            if "preview" in request.form:
                saved = take_preview()
                total = save_preview([i for line in saved["lines"] for i in line["items"]], "order")
                if not total:
                    raise FormError("There's nothing to add. Enter a count for at least one item.")
                db.get().execute("INSERT OR IGNORE INTO orders VALUES (?, ?)", (saved["ref"], date.today().isoformat()))
                db.get().execute("DELETE FROM previews")
                db.get().commit()
                flash(f"Added {total:g} items to your pantry.")
                return redirect(url_for(".pantry"))
            lines, ref = look_up_order(email)
            seen = db.one("SELECT day FROM orders WHERE ref = ?", (ref,))
            preview = keep_preview({"lines": lines, "ref": ref})
        except (FormError, feed.FeedError) as exc:
            db.get().rollback()
            flash(str(exc), "error")
    return render_template("import.html", email=email, lines=lines, preview=preview, seen=seen)


def look_up_order(email):
    parsed = feed.parse_order(email)
    if not parsed:
        raise FormError("No items were found in that text. Copy the part of the email that lists items and quantities.")
    if len(parsed) > 60:
        raise FormError("That's more than 60 items. Paste one order at a time.")
    # The Feed's emails don't always include an order number, so recognize a repeat by its contents.
    ref = hashlib.sha256(json.dumps(sorted((x["name"], x["variant"], x["qty"]) for x in parsed)).encode()).hexdigest()[:16]
    handles, pages, lines, busy = feed_handles(), feed_pages(), [], None
    for i, line in enumerate(parsed):
        url, result = text(f"url_{i}", 300), None
        if not busy:
            try:
                result = feed.resolve_line(line, handles, pages, feed.handle_from_url(url) if url else None)
            except feed.FeedBusy as exc:
                busy = str(exc)
            except feed.FeedError as exc:
                result = {**line, "status": "unknown", "items": [], "extras": [], "url": "", "message": str(exc)}
        if result:
            result["items"] = with_own_labels(result["items"])
        lines.append(result or {**line, "status": "unknown", "items": [], "extras": [], "url": "",
                                "message": "Not checked yet. " + busy})
    return lines, ref


# --- Sweat tests and profile ---------------------------------------------------------------

def sweat_from(pre, post, fluid_ml, urine_ml, minutes):
    rate = (pre - post + (fluid_ml - urine_ml) / 1000) / (minutes / 60)
    if not 0.05 <= rate <= 5:
        raise FormError(f"Those numbers give a sweat rate of {rate:.1f} L/h, which isn't realistic. Check the weights and fluid.")
    return rate


@bp.route("/sweat", methods=["GET", "POST"])
def sweat():
    if request.method == "POST":
        try:
            minutes = num("minutes", "Duration", 10, 1440, required=True)
            pre, post = (num(k, "Weight", 25, 300, None, "weight", True) for k in ("pre", "post"))
            fluid, urine = (num(k, k.capitalize(), 0, 20000, 0, "volume") for k in ("fluid", "urine"))
            insert("sweat_tests", {
                "date": day("date"), "sport": choice("sport", ("cycling", "running")), "indoor": int("indoor" in request.form),
                "minutes": minutes, "temp": num("temp", "Temperature", -40, 55, None, "temp", True),
                "rh": num("rh", "Humidity", 0, 100, required=True), "intensity": num("effort", "Effort", 0.3, 1.3, 0.65),
                "pre_kg": pre, "post_kg": post, "fluid_ml": fluid, "urine_ml": urine,
                "rate": sweat_from(pre, post, fluid, urine, minutes), "sodium": num("sodium", "Sweat sodium", 100, 3000)})
            db.get().commit()
            flash("Sweat test saved. New and adjusted plans will use it.")
            return redirect(url_for(".sweat"))
        except FormError as exc:
            flash(str(exc), "error")
    return render_template("sweat.html", QUESTIONS=sweat_model.QUESTIONS, SOURCE=sweat_model.SOURCE, **sodium_status(), tests=db.rows("""SELECT s.*, l.plan_id FROM sweat_tests s LEFT JOIN logs l ON l.id = s.log_id
                                            ORDER BY s.date DESC"""),
                           form=request.form, today=date.today().isoformat())


def sodium_status():
    p = db.profile()
    return {"lab": db.one("SELECT sodium, date FROM sweat_tests WHERE sodium IS NOT NULL ORDER BY date DESC"),
            "answers": json.loads(p["sweat_answers"] or "{}"), "estimate": p["sodium_est"]}


@bp.post("/sweat/estimate")
def estimate_sodium():
    """Called by the popup, so a half-typed sweat test on the page behind it isn't lost."""
    answers = {}
    for key, _, options in sweat_model.QUESTIONS:
        value = request.form.get(key, "")
        if value not in ("0", "1", "2"):
            return {"error": "Answer every question to get an estimate."}, 400
        answers[key] = int(value)
    db.save_settings({"sodium_est": sweat_model.estimate(answers), "sweat_level": answers["amount"],
                      "sweat_answers": json.dumps(answers)})
    db.get().commit()
    return {"html": render_template("_sodium.html", **sodium_status())}


@bp.post("/sweat/estimate/clear")
def clear_estimate():
    db.save_settings({"sodium_est": None, "sweat_level": None, "sweat_answers": ""})
    db.get().commit()
    return redirect(url_for(".sweat"))


@bp.post("/sweat/<int:test_id>/delete")
def delete_sweat(test_id):
    db.get().execute("DELETE FROM sweat_tests WHERE id = ?", (test_id,))
    db.get().commit()
    return redirect(url_for(".sweat"))


@bp.route("/profile", methods=["GET", "POST"])
def profile():
    if request.method == "POST":
        try:
            save_profile()
            return redirect(url_for(".profile"))
        except FormError as exc:
            flash(str(exc), "error")
    return render_template("profile.html")


@bp.post("/profile/units")
def set_units():
    db.save_settings({"units": choice("units", units.LABELS)})
    db.get().commit()
    return redirect(url_for(".profile"))


def save_profile():
    old = db.profile()
    try:
        pace = units.parse_pace(request.form.get("pace", ""), old["units"])
    except ValueError:
        raise FormError("Enter your run threshold pace as minutes:seconds, like 8:00.") from None
    values = {"weight_kg": num("weight", "Weight", 25, 300, None, "weight", True), "ftp": num("ftp", "FTP", 50, 600, required=True),
              "lthr": num("lthr", "Threshold heart rate", 90, 220, required=True),
              "max_hr": num("max_hr", "Max heart rate", 100, 240, required=True), "run_threshold_mps": pace,
              "bike_kph": num("bike_speed", "Bike speed", 8, 60, None, "speed", True),
              "bike_bottles": int(num("bike_bottles", "Bike bottles", 0, 10, 2)),
              "bike_bottle_ml": num("bike_size", "Bike bottle size", 100, 3000, None, "volume", True),
              "run_bottles": int(num("run_bottles", "Run bottles", 0, 10, 0)),
              "run_bottle_ml": num("run_size", "Run bottle size", 100, 3000, None, "volume", True),
              "caffeine_cap": num("caffeine_cap", "Caffeine limit", 0, 1000, 0),
              "lead_days": int(num("lead_days", "Reorder lead time", 0, 90, 10)), "saved": 1}
    place = text("place", 100)
    message, level = "Profile saved.", "message"
    if place != old["place"]:
        spot = None
        try:
            spot = weather.geocode(place) if place else None
            if place and not spot:
                message, level = f"Saved, but no place called “{place}” was found.", "error"
        except weather.WeatherError:
            message, level = "Saved, except your location: the weather service couldn't be reached.", "error"
        if spot:
            values.update(place=spot[0], lat=spot[1], lon=spot[2])
        elif not place:
            values.update(place="", lat=None, lon=None)
    db.save_settings(values)
    db.get().commit()
    flash(message, level)
