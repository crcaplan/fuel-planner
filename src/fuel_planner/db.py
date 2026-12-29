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

# Everything is stored in metric; `units` only changes what is shown.
DEFAULTS = {"units": "imperial", "weight_kg": 70.0, "ftp": 200.0, "lthr": 165.0, "max_hr": 185.0,
            "run_threshold_mps": 1609.344 / 480, "bike_kph": 27.0, "place": "", "lat": None, "lon": None,
            "bike_bottles": 2, "bike_bottle_ml": 24 * 29.5735, "run_bottles": 2, "run_bottle_ml": 17 * 29.5735,
            "caffeine_cap": 0.0, "lead_days": 10, "saved": 0}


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
    conn.close()


def rows(sql, args=()):
    return [dict(r) for r in get().execute(sql, args)]


def one(sql, args=()):
    r = get().execute(sql, args).fetchone()
    return dict(r) if r else None


def profile():
    p = dict(DEFAULTS)
    for r in rows("SELECT key, value FROM settings"):
        if r["key"] in ("units", "place"):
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


def pantry(exclude_plan=None):
    """Active products with stock, amounts held for upcoming plans, and reorder status."""
    import json
    held = {}
    cutoff = (datetime.now() - timedelta(days=2)).isoformat()
    for plan in rows("SELECT id, result FROM plans WHERE status = 'planned' AND start_at >= ?", (cutoff,)):
        if plan["id"] != exclude_plan:
            for item in json.loads(plan["result"])["items"]:
                held[item["id"]] = held.get(item["id"], 0) + item["n"]
    since = (date.today() - timedelta(days=28)).isoformat()
    lead = profile()["lead_days"]
    out = rows("""SELECT p.*, COALESCE(SUM(m.delta), 0) AS stock,
                  COALESCE(-SUM(CASE WHEN m.reason = 'used' AND m.day >= ? THEN m.delta END), 0) AS used28
                  FROM products p LEFT JOIN stock_moves m ON m.product_id = p.id
                  WHERE p.archived = 0 GROUP BY p.id ORDER BY p.brand, p.name""", (since,))
    for p in out:
        p["label"] = f"{p['brand']} {p['name']}".strip()
        p["held"] = held.get(p["id"], 0)
        p["available"] = p["stock"] - p["held"]
        p["days_left"] = p["available"] / (p["used28"] / 28) if p["used28"] > 0 else None
        p["incomplete"] = not (p["carbs"] or p["sodium"])
        if p["available"] <= 0:
            p["status"] = "out"
        elif p["available"] <= p["reorder_at"] or (p["days_left"] is not None and p["days_left"] <= lead):
            p["status"] = "low"
        else:
            p["status"] = "ok"
    return out
