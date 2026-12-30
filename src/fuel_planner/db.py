import json
import sqlite3
from datetime import date, datetime, timedelta

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY, brand TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, type TEXT NOT NULL,
  serving_unit TEXT NOT NULL DEFAULT 'serving', carbs REAL NOT NULL DEFAULT 0, sodium REAL NOT NULL DEFAULT 0,
  caffeine REAL NOT NULL DEFAULT 0, dual_source TEXT NOT NULL DEFAULT '', mix_ml REAL NOT NULL DEFAULT 500,
  pack_size INTEGER NOT NULL DEFAULT 1, reorder_at REAL NOT NULL DEFAULT 4, feed_url TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS plans (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, sport TEXT NOT NULL, start_at TEXT NOT NULL,
  inputs TEXT NOT NULL, result TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'planned');
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL UNIQUE REFERENCES plans(id) ON DELETE CASCADE,
  items TEXT NOT NULL, minutes REAL NOT NULL, fluid_ml REAL NOT NULL, carbs REAL NOT NULL, sodium REAL NOT NULL,
  caffeine REAL NOT NULL, rpe INTEGER, energy INTEGER, gut INTEGER, symptoms TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '', pre_kg REAL, post_kg REAL);
CREATE TABLE IF NOT EXISTS stock_moves (
  id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  delta REAL NOT NULL, reason TEXT NOT NULL, log_id INTEGER REFERENCES logs(id) ON DELETE CASCADE,
  day TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sweat_tests (
  id INTEGER PRIMARY KEY, date TEXT NOT NULL, sport TEXT NOT NULL, indoor INTEGER NOT NULL DEFAULT 0,
  minutes REAL NOT NULL, temp REAL NOT NULL, rh REAL NOT NULL, intensity REAL NOT NULL,
  pre_kg REAL NOT NULL, post_kg REAL NOT NULL, fluid_ml REAL NOT NULL DEFAULT 0, urine_ml REAL NOT NULL DEFAULT 0,
  rate REAL NOT NULL, sodium REAL, log_id INTEGER REFERENCES logs(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS orders (ref TEXT PRIMARY KEY, day TEXT NOT NULL);
"""

# Applied in order, once each. They only add things, so an older running copy keeps working.
# products.pack_size and products.reorder_at are no longer used: see `families`.
MIGRATIONS = ["""
ALTER TABLE products ADD COLUMN flavor TEXT NOT NULL DEFAULT '';
ALTER TABLE products ADD COLUMN sku TEXT NOT NULL DEFAULT '';
ALTER TABLE products ADD COLUMN label_ok INTEGER NOT NULL DEFAULT 1;
ALTER TABLE products ADD COLUMN label_note TEXT NOT NULL DEFAULT '';
UPDATE products SET label_ok = 0 WHERE carbs = 0 AND sodium = 0;
CREATE UNIQUE INDEX product_sku ON products(sku) WHERE sku != '';
CREATE TABLE families (name TEXT PRIMARY KEY, reorder_at REAL NOT NULL DEFAULT 4);
INSERT INTO families SELECT name, MAX(reorder_at) FROM products GROUP BY name;
CREATE TABLE feed_pages (handle TEXT PRIMARY KEY, day TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE previews (id INTEGER PRIMARY KEY, data TEXT NOT NULL);
""", """
ALTER TABLE products ADD COLUMN demo INTEGER NOT NULL DEFAULT 0;
""", """
ALTER TABLE products ADD COLUMN bag_servings REAL NOT NULL DEFAULT 0;
ALTER TABLE products ADD COLUMN serving_scoops REAL NOT NULL DEFAULT 1;
ALTER TABLE products ADD COLUMN strong_ml REAL NOT NULL DEFAULT 0;
""", """
ALTER TABLE products ADD COLUMN protein REAL NOT NULL DEFAULT 0;
ALTER TABLE products ADD COLUMN own_label INTEGER NOT NULL DEFAULT 0;
"""]
# own_label marks numbers you typed in yourself, which a later import must not replace.
# A bag or tub of powder has bag_servings > 0. Its stock, nutrition and mix_ml are all for one scoop,
# and serving_scoops says how many scoops make a label serving. strong_ml is the least water per scoop
# or packet you'd accept; 0 means go by the label.

# Everything is stored in metric; `units` only changes what is shown.
DEFAULTS = {"units": "imperial", "weight_kg": 70.0, "ftp": 200.0, "lthr": 165.0, "max_hr": 185.0,
            "run_threshold_mps": 1609.344 / 480, "bike_kph": 27.0, "place": "", "lat": None, "lon": None,
            "bike_bottles": 2, "bike_bottle_ml": 24 * 29.5735, "run_bottles": 2, "run_bottle_ml": 17 * 29.5735,
            "caffeine_cap": 0.0, "lead_days": 10, "saved": 0,
            # From the sweat questionnaire; None and "" until it's answered.
            "sodium_est": None, "sweat_level": None, "sweat_answers": "", "hide_setup": 0}


def get():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close(_exc=None):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def init(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for n, script in enumerate(MIGRATIONS[version:], version + 1):
        conn.executescript(f"BEGIN; {script} PRAGMA user_version = {n}; COMMIT;")
    conn.close()


def rows(sql, args=()):
    return [dict(r) for r in get().execute(sql, args)]


def one(sql, args=()):
    r = get().execute(sql, args).fetchone()
    return dict(r) if r else None


def profile():
    p = dict(DEFAULTS)
    for r in rows("SELECT key, value FROM settings"):
        if r["key"] in ("units", "place", "sweat_answers"):
            p[r["key"]] = r["value"]
        elif r["key"] in p:
            p[r["key"]] = float(r["value"]) if r["value"] is not None else None
    for k in ("bike_bottles", "run_bottles", "lead_days"):
        p[k] = int(p[k])
    return p


def save_settings(values):
    get().executemany("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                      [(k, None if v is None else str(v)) for k, v in values.items()])


def move(product_id, delta, reason, log_id=None, day=None):
    if delta:
        get().execute("INSERT INTO stock_moves (product_id, delta, reason, log_id, day) VALUES (?,?,?,?,?)",
                      (product_id, delta, reason, log_id, day or date.today().isoformat()))


def label(p):
    name, brand = p["name"], p["brand"]
    # The Feed's titles already name the maker, often shortened ("SiS" for Science in Sport).
    if not p.get("sku") and not name.lower().startswith(brand.lower()):
        name = f"{brand} {name}"
    bare = name[len(brand):].strip() if name.lower().startswith(brand.lower()) else name
    if bare and p["flavor"].lower().startswith(bare.lower()):  # "Drink Mix" in "Drink Mix 320"
        return name[:len(name) - len(bare)] + p["flavor"]
    return f"{name}, {p['flavor']}" if p["flavor"] else name


def pantry(exclude_plan=None):
    """Active products with stock and amounts held for upcoming plans. Reorder status is per
    product line (`name`), adding up its flavors."""
    held = {}
    cutoff = (datetime.now() - timedelta(days=2)).isoformat()
    for plan in rows("SELECT id, result FROM plans WHERE status = 'planned' AND start_at >= ?", (cutoff,)):
        if plan["id"] != exclude_plan:
            for item in json.loads(plan["result"])["items"]:
                held[item["id"]] = held.get(item["id"], 0) + item["n"]
    since = (date.today() - timedelta(days=28)).isoformat()
    out = rows("""SELECT p.*, COALESCE(SUM(m.delta), 0) AS stock,
                  COALESCE(-SUM(CASE WHEN m.reason = 'used' AND m.day >= ? THEN m.delta END), 0) AS used28
                  FROM products p LEFT JOIN stock_moves m ON m.product_id = p.id
                  WHERE p.archived = 0 GROUP BY p.id ORDER BY p.name, p.flavor""", (since,))
    for p in out:
        p["label"] = label(p)
        p["held"] = held.get(p["id"], 0)
        p["available"] = p["stock"] - p["held"]
        p["incomplete"] = not p["label_ok"]
        # Scoops become label servings, so a bag and a box of packets can be counted together.
        per = p["serving_scoops"] if p["bag_servings"] else 1
        p["servings"], p["free"] = p["stock"] / per, p["available"] / per
    return out


def families(items):
    """Group pantry rows into product lines with a reorder status for each."""
    lead = profile()["lead_days"]
    levels = {r["name"]: r["reorder_at"] for r in rows("SELECT * FROM families")}
    groups = {}
    for p in items:
        groups.setdefault(p["name"], []).append(p)
    out = []
    for name, flavors in groups.items():
        f = {"name": name, "flavors": flavors, "reorder_at": levels.get(name, 4),
             "feed_url": next((p["feed_url"] for p in flavors if p["feed_url"]), ""),
             **{k: sum(p[k] / (p["serving_scoops"] if p["bag_servings"] else 1) for p in flavors)
                for k in ("stock", "held", "available", "used28")}}
        f["days_left"] = f["available"] / (f["used28"] / 28) if f["used28"] > 0 else None
        soon = f["days_left"] is not None and f["days_left"] <= lead
        f["status"] = "out" if f["available"] <= 0 else "low" if f["available"] <= f["reorder_at"] or soon else "ok"
        out.append(f)
    return out


def set_reorder(name, level):
    get().execute("INSERT INTO families VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET reorder_at = excluded.reorder_at",
                  (name, level))
