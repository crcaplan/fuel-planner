"""What to have in the first hour or two after a session.

General sports-nutrition guidance, sized by body weight: about 0.8 g/kg of carbs with 0.3 g/kg of protein
soon after exercise (ISSN position stand on nutrient timing, 2017), and a bit more fluid than was lost.
"""
import math

CARBS, CARBS_LIGHT = 0.8, 0.5   # g/kg; the lower one after short, easy sessions
PROTEIN = 0.3                   # g/kg, kept between 20 and 40 g
REPLACE = 1.25                  # litres to drink per litre of sweat not yet replaced
MAX_FLUID = 2000                # ml over about two hours; the rest can come with meals
SCOOPS = ("scoop", "serving")

# Rough values for ordinary portions: name, g carbs, g protein.
FOODS = [
    ("16 oz (500 ml) of low-fat chocolate milk", 52, 16),
    ("Greek yogurt (1 cup) with a banana and a spoon of honey", 52, 25),
    ("A turkey sandwich and a piece of fruit", 55, 27),
    ("Two eggs on two slices of toast with a glass of juice", 54, 20),
    ("Rice and beans (about 2 cups)", 85, 20),
    ("Tofu rice bowl (1.5 cups of rice, 6 oz of tofu)", 70, 24),
    ("A bagel with peanut butter and a glass of milk", 75, 24),
    ("Greek yogurt (1 cup)", 9, 24), ("Two boiled eggs", 1, 12), ("A glass of milk", 12, 8),
    ("A can of tuna", 0, 27), ("Edamame (1 cup, shelled)", 14, 18),
    ("A banana", 27, 1), ("A bagel", 55, 11), ("Two slices of toast with jam", 42, 5), ("A cup of cooked rice", 45, 4),
]


def targets(weight_kg, hours, intensity, sweat_l, fluid_ml, sodium_conc):
    hard = hours >= 1.5 or (hours >= 1 and intensity >= 0.8)
    lost = max(0.0, sweat_l * 1000 - fluid_ml)
    return {"carbs": weight_kg * (CARBS if hard else CARBS_LIGHT), "protein": min(40, max(20, PROTEIN * weight_kg)),
            "fluid_ml": min(MAX_FLUID, lost * REPLACE), "sodium": min(MAX_FLUID, lost) * sodium_conc / 1000}


def _off(carbs, protein, want_carbs, want_protein):
    """How far a snack is from the target. Going over counts half as much as falling short."""
    def side(have, want):
        gap = (want - have) / max(want, 10)
        return gap if gap > 0 else -gap / 2
    return side(carbs, want_carbs) + side(protein, want_protein)


def build(goal, products, left, caffeine_ok=True):
    """Choose one recovery product and an amount, then foods for whatever is missing."""
    best = (_off(0, 0, goal["carbs"], goal["protein"]), None, 0)
    for p in products:
        if p["type"] != "recovery" or not (p["carbs"] or p.get("protein")) or (p["caffeine"] and not caffeine_ok):
            continue
        # At most two label servings, in halves for scoops and whole ones otherwise.
        step = 0.5 if p.get("bag_servings") and p["serving_unit"] in SCOOPS else 1
        most = min(left.get(p["id"], 0), 2 * (p["serving_scoops"] if p.get("bag_servings") else 1))
        for k in range(1, math.floor(most / step + 1e-6) + 1):
            n = k * step
            off = _off(n * p["carbs"], n * (p.get("protein") or 0), goal["carbs"], goal["protein"])
            if off < best[0] - 1e-9:
                best = off, p, n
    _, p, n = best
    items = [{"id": p["id"], "name": p["label"], "unit": p["serving_unit"], "n": n, "carbs": p["carbs"] or 0,
              "sodium": p["sodium"] or 0, "caffeine": p["caffeine"] or 0, "protein": p.get("protein") or 0,
              "water_ml": n * p["mix_ml"] if p.get("bag_servings") else 0, "recovery": True}] if p else []
    got = {k: sum(i["n"] * i[k] for i in items) for k in ("carbs", "protein", "sodium")}
    gap = {k: max(0.0, goal[k] - got[k]) for k in ("carbs", "protein", "sodium")}
    foods = []
    if gap["carbs"] > 12 or gap["protein"] > 6:
        ranked = sorted(FOODS, key=lambda f: _off(f[1], f[2], gap["carbs"], gap["protein"]))
        foods = [{"name": f[0], "carbs": f[1], "protein": f[2]} for f in ranked[:3]]
    return {**goal, "items": items, "got": got, "gap": gap, "foods": foods}
