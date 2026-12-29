import json
from datetime import date, datetime, timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import db, feed, units, weather, workouts
from .chart import profile_chart
from .engine import build_plan

bp = Blueprint("main", __name__)
TYPES = {"gel": "Gel", "chew": "Chews", "solid": "Bar or solid", "drink": "Carb drink mix",
         "electrolyte": "Electrolyte mix", "capsule": "Capsule"}
EFFORTS = [(0.55, "Recovery"), (0.65, "Endurance"), (0.75, "Steady / long-course race"), (0.83, "Tempo"),
           (0.92, "Hard / Olympic-distance race"), (1.0, "Threshold / short race")]
SPORTS = {"cycling": "Cycling", "running": "Running", "triathlon": "Triathlon", "swimming": "Swim"}
LEGS = {"cycling": ["bike"], "running": ["run"], "triathlon": ["swim", "bike", "run"]}
LEG_SPORT = {"swim": "swimming", "bike": "cycling", "run": "running"}


class FormError(ValueError):
    pass


@bp.app_context_processor
def constants():
    return {"TYPES": TYPES, "EFFORTS": EFFORTS, "SPORTS": SPORTS}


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


# --- Home ----------------------------------------------------------------------------------

@bp.get("/")
def home():
    now = datetime.now().isoformat()
    plans = db.rows("SELECT * FROM plans WHERE status = 'planned' ORDER BY start_at")
    for p in plans:
        p["totals"] = json.loads(p["result"])["totals"]
    pantry = db.pantry()
    return render_template("home.html", upcoming=[p for p in plans if p["start_at"] >= now],
                           to_log=[p for p in plans if p["start_at"] < now], pantry=pantry,
                           reorder=[p for p in pantry if p["status"] != "ok"], recent=history_rows()[:4],
                           tests=db.one("SELECT COUNT(*) n FROM sweat_tests")["n"])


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
              "place": text("place", 100)}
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
    return render_template("plan.html", plan=p, charts=charts, pantry=db.pantry(plan_id),
                           log=db.one("SELECT id FROM logs WHERE plan_id = ?", (plan_id,)))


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
    db.get().execute("DELETE FROM plans WHERE id = ?", (plan_id,))
    db.get().commit()
    flash("Plan deleted. Anything it used is back in your pantry.")
    return redirect(url_for(".home"))


# --- Logging and history -------------------------------------------------------------------

@bp.route("/plans/<int:plan_id>/log", methods=["GET", "POST"])
def log_plan(plan_id):
    p = load_plan(plan_id)
    log = db.one("SELECT * FROM logs WHERE plan_id = ?", (plan_id,))
    planned = {i["id"]: i for i in p["result"]["items"]}
    actual = {i["id"]: i for i in json.loads(log["items"])} if log else planned
    products = db.rows("SELECT * FROM products ORDER BY brand, name")
    for q in products:
        q["label"] = f"{q['brand']} {q['name']}".strip()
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
                          "carbs": q["carbs"], "sodium": q["sodium"], "caffeine": q["caffeine"]})
    minutes = num("minutes", "Duration", 1, 2880, required=True)
    fluid = num("fluid", "Fluid", 0, 30000, 0, "volume")
    pre, post = (num(k, "Weight", 25, 300, None, "weight") for k in ("pre", "post"))
    scores = {k: num(k, lo=1, hi=hi) for k, hi in (("rpe", 10), ("energy", 5), ("gut", 5))}
    scores = {k: int(v) if v is not None else None for k, v in scores.items()}
    row = {"plan_id": p["id"], "items": json.dumps(items), "minutes": minutes, "fluid_ml": fluid,
           **{k: sum(i["n"] * (i[k] or 0) for i in items) for k in ("carbs", "sodium", "caffeine")}, **scores,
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
        hours = max(r["minutes"] / 60 - swim, r["minutes"] / 120)
        r["rate"] = r["carbs"] / hours
    return out


@bp.get("/history")
def history():
    logs = history_rows()
    good = [r for r in logs if (r["gut"] or 0) >= 4 and r["minutes"] >= 60]
    bad = [r for r in logs if r["gut"] and r["gut"] <= 2]
    return render_template("history.html", logs=logs, best=max(good, key=lambda r: r["rate"], default=None),
                           worst=min(bad, key=lambda r: r["rate"], default=None))


# --- Pantry --------------------------------------------------------------------------------

@bp.get("/pantry")
def pantry():
    return render_template("pantry.html", pantry=db.pantry(),
                           archived=db.rows("SELECT * FROM products WHERE archived = 1 ORDER BY name"))


BLANK = {"brand": "", "name": "", "type": "gel", "serving_unit": "serving", "carbs": "", "sodium": "", "caffeine": 0,
         "dual_source": "", "mix_ml": 500, "pack_size": 1, "reorder_at": 4, "feed_url": "", "notes": "", "stock": 0}


@bp.route("/pantry/new", methods=["GET", "POST"])
@bp.route("/pantry/<int:product_id>", methods=["GET", "POST"])
def product(product_id=None):
    p = dict(BLANK)
    if product_id:
        p = db.one("""SELECT p.*, COALESCE((SELECT SUM(delta) FROM stock_moves WHERE product_id = p.id), 0) AS stock
                      FROM products p WHERE id = ?""", (product_id,)) or abort(404)
    imported = None
    if request.method == "POST" and "lookup" in request.form:
        try:
            imported = feed.fetch_product(request.form.get("feed_url", ""))
            for k in ("name", "type", "serving_unit", "carbs", "sodium", "caffeine", "dual_source", "mix_ml", "feed_url"):
                if imported.get(k) is not None and not (k == "name" and p["name"]):
                    p[k] = imported[k]
        except feed.FeedError as exc:
            flash(str(exc), "error")
            p["feed_url"] = text("feed_url", 300)
    elif request.method == "POST":
        try:
            product_id = save_product(product_id, p["stock"])
            flash("Saved to your pantry.")
            return redirect(url_for(".pantry"))
        except (FormError, feed.FeedError) as exc:
            flash(str(exc), "error")
            p.update({k: v for k, v in request.form.items() if k in p})
            if request.form.get("mix"):  # typed in display units
                try:
                    p["mix_ml"] = units.store(float(request.form["mix"]), "volume", db.profile()["units"])
                except ValueError:
                    p["mix_ml"] = 500
    return render_template("product_form.html", p=p, product_id=product_id, imported=imported)


def save_product(product_id, stock):
    row = {"brand": text("brand", 60), "name": text("name", 120), "type": choice("type", TYPES),
           "serving_unit": text("serving_unit", 20).lower() or "serving",
           "carbs": num("carbs", "Carbs", 0, 200, 0), "sodium": num("sodium", "Sodium", 0, 5000, 0),
           "caffeine": num("caffeine", "Caffeine", 0, 500, 0), "dual_source": choice("dual_source", ("", "yes", "no"), ""),
           "mix_ml": num("mix", "Water per serving", 50, 3000, 500, "volume"),
           "pack_size": int(num("pack_size", "Servings per pack", 1, 500, 1)),
           "reorder_at": num("reorder_at", "Reorder level", 0, 500, 4),
           "feed_url": feed.canonical_url(text("feed_url", 300)) if text("feed_url") else "",
           "notes": text("notes", 1000)}
    if not row["name"]:
        raise FormError("Give the product a name.")
    counted = num("stock", "Servings on hand", 0, 5000, stock)
    if product_id:
        db.get().execute(f"UPDATE products SET {', '.join(k + ' = ?' for k in row)} WHERE id = ?",
                         (*row.values(), product_id))
    else:
        product_id = insert("products", row)
    db.move(product_id, counted - stock, "count")
    db.get().commit()
    return product_id


@bp.post("/pantry/<int:product_id>/restock")
def restock(product_id):
    p = db.one("SELECT * FROM products WHERE id = ?", (product_id,)) or abort(404)
    try:
        n = num("servings", "Servings", 1, 1000, required=True)
        db.move(product_id, n, "restock")
        db.get().commit()
        flash(f"Added {n:g} to {p['name']}.")
    except FormError as exc:
        flash(str(exc), "error")
    return redirect(url_for(".pantry"))


@bp.post("/pantry/<int:product_id>/archive")
def archive(product_id):
    db.get().execute("UPDATE products SET archived = 1 - archived WHERE id = ?", (product_id,))
    db.get().commit()
    return redirect(url_for(".pantry"))


@bp.route("/pantry/import", methods=["GET", "POST"])
def import_order():
    lines, ref, seen = None, "", None
    products = db.pantry()
    if request.method == "POST" and "email" in request.form:
        ref, lines = feed.parse_order(request.form["email"][:200_000])
        for line in lines:
            match = feed.best_match(line["name"], products)
            line["match"] = match["id"] if match else None
            if match and line["pack"] == 1 and not line["variant"]:
                line["pack"] = match["pack_size"]
        seen = db.one("SELECT day FROM orders WHERE ref = ?", (ref,)) if ref else None
        if not lines:
            flash("No products were found in that text. Copy the whole email, including names and quantities.", "error")
    elif request.method == "POST":
        try:
            count = save_order(products)
            flash(f"Added {count} item{'s' if count != 1 else ''} to your pantry. "
                  "New products need their label details before they can be used in a plan.")
            return redirect(url_for(".pantry"))
        except FormError as exc:
            flash(str(exc), "error")
    return render_template("import.html", lines=lines, ref=ref, seen=seen, products=products)


def save_order(products):
    known, count = {str(p["id"]) for p in products}, 0
    for i in range(int(num("count", "Item count", 0, 200, 0))):
        target = request.form.get(f"target_{i}", "skip")
        if target == "skip":
            continue
        n = num(f"servings_{i}", "Servings", 1, 2000, required=True)
        if target == "new":
            name = text(f"name_{i}", 120)
            if not name:
                raise FormError("Every new product needs a name.")
            target = insert("products", {"name": name, "type": feed.guess_type(name, "", 0)})
        elif target not in known:
            raise FormError("Pick a pantry product for each item.")
        db.move(int(target), n, "order")
        count += 1
    if count and text("ref", 40):
        db.get().execute("INSERT OR IGNORE INTO orders VALUES (?, ?)", (text("ref", 40), date.today().isoformat()))
    db.get().commit()
    return count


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
    return render_template("sweat.html", tests=db.rows("SELECT * FROM sweat_tests ORDER BY date DESC"),
                           form=request.form, today=date.today().isoformat())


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
