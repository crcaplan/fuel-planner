"""The fueling engine: sweat estimate, targets, bottles and a timed intake schedule.

These are rules of thumb from general sports-nutrition practice, not a medical model.
The tunable numbers are the constants below.
"""
import math
from datetime import datetime, timedelta

from . import recovery, sweat
from .weather import average
from .workouts import intensity_at, intensity_factor, total_seconds

DEFAULT_SODIUM = 950       # mg per litre of sweat, a typical adult value
MAX_LOSS = 0.02            # body-mass loss the fluid plan tries to stay within
MIN_REPLACE, MAX_REPLACE = 0.5, 0.8   # share of sweat to drink; always below 100%
FUELING_FLUID = 0.4        # L/h to aim for with 45+ g/h of carbs, which need water to absorb
MIX_STRENGTH = 1.4         # strongest a packet may be mixed, relative to the label (packets don't split)
SCOOP_SLACK = 1.1          # the same for scoops, just enough to round to a half
DRINK_SHARE = {"drink": 1.0, "half": 0.5, "food": 0.25}   # of the carbs, by the choice made on the plan
FLUID_CAP = {"cycling": 1.0, "running": 0.75}   # litres per hour
CAFFEINE_PER_KG = 3        # mg/kg session ceiling (the profile can lower it)
HARD = 0.92                # avoid eating above this intensity when a gap is near
STEP = 300                 # schedule resolution, seconds
FOOD = ("gel", "chew", "solid")


def sweat_factor(temp, rh, intensity, indoor=False):
    felt = temp + max(0, rh - 50) * 0.08 * (1 if temp > 15 else 0) + (4 if indoor else 0)
    heat = min(2.0, max(0.55, 1 + 0.035 * (felt - 15)))
    return heat * min(1.6, max(0.5, intensity / 0.7))


def sweat_rate(sport, temp, rh, intensity, indoor, weight_kg, tests, level=None):
    """Litres per hour, scaled from the most comparable sweat tests. Without any, `level` (0 to 2)
    is how much the athlete says they sweat."""
    now = sweat_factor(temp, rh, intensity, indoor)
    if tests:
        total = weight = 0.0
        for t in tests:
            w = math.exp(-((t["temp"] - temp) / 8) ** 2 - ((t["intensity"] - intensity) / 0.15) ** 2)
            w = (w + 0.01) * (1 if t["sport"] == sport else 0.4)
            then = sweat_factor(t["temp"], t["rh"], t["intensity"], bool(t["indoor"]))
            total += w * t["rate"] * now / then
            weight += w
        rate = total / weight
    else:
        rate = 0.75 * (weight_kg / 70) ** 0.7 * now * (1.1 if sport == "running" else 1)
        if level is not None:
            rate *= sweat.SWEAT_SCALE[int(level)]
    return min(3.0, max(0.2, rate))


def suggest_carbs(hours, intensity):
    if hours < 0.75:
        return 0
    base = 30 if hours < 1.25 else 60 if hours < 2.5 else 80
    if intensity < 0.6:
        base *= 0.75
    elif intensity > 0.85 and hours >= 1.25:
        base += 10
    return int(5 * round(base / 5))


def _step(product):
    return 1.0 if product["serving_unit"] in ("packet", "sachet", "stick", "tablet", "capsule") else 0.5


def _floor(value, step):
    return math.floor(value / step + 1e-6) * step


def _room(p, fill):
    """The most scoops or packets that may go in `fill` ml: your own limit if there is one, else the label's."""
    if p.get("strong_ml"):
        return fill * 1.02 / p["strong_ml"]
    return fill * (SCOOP_SLACK if p.get("bag_servings") else MIX_STRENGTH) / (p["mix_ml"] or 500)


def _even(p, want, count, fill, left, cap_left):
    """Half scoops for each of `count` bottles, so they all taste the same."""
    most = min(_room(p, fill), left / count)
    if p["caffeine"]:
        most = min(most, max(0, cap_left) / p["caffeine"] / count)
    return max(0.0, min(_floor(most, 0.5), math.floor(want / count * 2 + 0.5) / 2))


def _mix(drinks, target, count, fill, sodium_conc, left, cap_left):
    """Choose what goes in each of `count` equal bottles: a list of (product, amount) or None."""
    salt = sodium_conc * fill / 1000

    def miss(mix):
        # Carbs matter most, then landing near the sodium this much sweat carries.
        carbs, sodium = (sum(n * (p[k] or 0) for p, n in filter(None, mix)) for k in ("carbs", "sodium"))
        return abs(target - carbs) / max(target, 1) + 0.5 * abs(salt * count - sodium) / (salt * count)

    options = []
    for p in (p for p in drinks if p.get("bag_servings")):
        n = _even(p, target / p["carbs"], count, fill, left[p["id"]], cap_left)
        if n > 0:
            options.append([(p, n)] * count)

    stock, packets, carbs, spare = dict(left), [], 0.0, cap_left
    for k in range(count):
        share, best = (target - carbs) / (count - k), None
        for p in (p for p in drinks if not p.get("bag_servings")):
            n = _floor(min(_room(p, fill), (target - carbs) / p["carbs"] + 0.25, stock[p["id"]]), _step(p))
            if p["caffeine"]:
                n = _floor(min(n, max(0, spare) / p["caffeine"]), _step(p))
            if n > 0:
                off = (abs(share - n * p["carbs"]) / max(share, 1) + 0.5 * abs(salt - n * (p["sodium"] or 0)) / salt)
                if best is None or off < best[0]:
                    best = off, p, n
        if best:
            _, p, n = best
            stock[p["id"]] -= n
            spare -= n * (p["caffeine"] or 0)
            carbs += n * p["carbs"]
        packets.append(best and best[1:])
    if any(packets):
        options.append(packets)
    return min(options, key=miss, default=[None] * count)


def build_plan(inputs, profile, products, tests):
    """`products` are the selected pantry rows, each with an `available` count."""
    start = datetime.fromisoformat(inputs["start_at"])
    weather = inputs["weather"]
    caffeine_ok = inputs["caffeine"]
    usable = [p for p in products if p["available"] > 0 and (p["carbs"] or p["sodium"])
              and (caffeine_ok or not p["caffeine"])]
    left = {p["id"]: float(p["available"]) for p in usable}
    warnings, legs = [], []

    # --- Conditions and sweat for each leg -------------------------------------------------
    offset = 0.0
    for spec in inputs["legs"]:
        secs = total_seconds(spec["segments"])
        intensity = intensity_factor(spec["segments"])
        wx = average(weather["hours"], start + timedelta(seconds=offset),
                     start + timedelta(seconds=offset + secs))
        drinks = spec["sport"] != "swimming"
        rate = (sweat_rate(spec["sport"], wx["temp"], wx["rh"], intensity, weather["mode"] == "indoor",
                           profile["weight_kg"], tests, profile["sweat_level"]) if drinks else 0.3)
        legs.append({"sport": spec["sport"], "seconds": secs, "offset": offset, "intensity": intensity,
                     "weather": wx, "sweat_lph": rate, "events": [], "bottles": [], "spec": spec,
                     "drinks": drinks})
        offset += secs
    session_h = offset / 3600
    session_if = intensity_factor([s for leg in inputs["legs"] for s in leg["segments"]])
    suggested = suggest_carbs(session_h, session_if)
    overall = inputs["carbs_per_hour"] if inputs["carbs_per_hour"] is not None else suggested

    sweat_total = sum(leg["sweat_lph"] * leg["seconds"] / 3600 for leg in legs)
    drinkable = sum(leg["sweat_lph"] * leg["seconds"] / 3600 for leg in legs if leg["drinks"])
    needed = max(0.0, sweat_total - MAX_LOSS * profile["weight_kg"])
    share = 0.4 if session_h < 1.25 else min(MAX_REPLACE, max(MIN_REPLACE, needed / drinkable if drinkable else 0))

    sodium_test = next((t["sodium"] for t in sorted(tests, key=lambda t: t["date"], reverse=True) if t["sodium"]), None)
    sodium_conc = sodium_test or profile["sodium_est"] or DEFAULT_SODIUM
    sodium_from = "your sweat test" if sodium_test else "your answers" if profile["sodium_est"] else "an average athlete"
    cap = CAFFEINE_PER_KG * profile["weight_kg"]
    if profile["caffeine_cap"]:
        cap = min(cap, profile["caffeine_cap"])
    state = {"caffeine": 0.0, "last": None}
    used = {}

    def take(p, n):
        left[p["id"]] -= n
        used[p["id"]] = used.get(p["id"], 0) + n
        state["caffeine"] += n * (p["caffeine"] or 0)

    for leg in legs:
        spec, hours = leg["spec"], leg["seconds"] / 3600
        if not leg["drinks"]:
            leg.update(fluid_target=0, fluid_ml=0, carb_target=0, sodium_target=0, carbs=0, sodium=0,
                       carbs_per_hour=0, target_per_hour=0)
            continue
        per_hour = spec["carbs_per_hour"] if spec["carbs_per_hour"] is not None else overall
        carb_target = per_hour * hours

        # --- Bottles -----------------------------------------------------------------------
        size = spec["bottle_ml"]
        lph = leg["sweat_lph"] * share
        if per_hour >= 45:
            lph = max(lph, min(FUELING_FLUID, leg["sweat_lph"] * MAX_REPLACE))
        want = min(lph, FLUID_CAP.get(leg["sport"], 1.0)) * hours * 1000
        capacity = spec["bottles"] * size * (1 + spec["refills"])
        fluid = min(want, capacity)
        count = math.ceil(fluid / size - 0.05) if fluid > 0 else 0
        count = max(count, 1) if fluid > 0 else 0
        fill = fluid / count if count else 0
        plain = min(spec["plain"], count)
        bottles = [{"ml": round(fill / 10) * 10, "contents": [], "carbs": 0.0, "sodium": 0.0,
                    "plain": i >= count - plain,
                    "refill": i >= spec["bottles"]} for i in range(count)]
        carbs = sodium = 0.0
        mixed = [b for b in bottles if not b["plain"]]
        # Lighter bottles only make sense if there's food to make up the difference.
        food = sum(left[p["id"]] * p["carbs"] for p in usable if p["type"] in FOOD and p["carbs"])
        drink_target = max(carb_target * DRINK_SHARE[inputs.get("carb_source", "drink")], carb_target - food)
        at_limit = set()

        def pour(b, p, n):
            nonlocal carbs, sodium
            take(p, n)
            b["contents"].append({"id": p["id"], "name": p["label"], "n": n, "unit": p["serving_unit"],
                                  "strength": n * (p["mix_ml"] or 500) / fill})
            b["carbs"] += n * (p["carbs"] or 0)
            b["sodium"] += n * (p["sodium"] or 0)
            carbs += n * (p["carbs"] or 0)
            sodium += n * (p["sodium"] or 0)

        if mixed:
            drinks = [p for p in usable if p["type"] == "drink" and p["carbs"]]
            choice = _mix(drinks, drink_target, len(mixed), fill, sodium_conc, left, cap - state["caffeine"])
            for b, pick in zip(mixed, choice):
                if pick:
                    pour(b, *pick)
                    if pick[1] + 0.5 > _room(pick[0], fill):
                        at_limit.add(pick[0]["label"])

        # --- Food on a timeline ------------------------------------------------------------
        first = 600 if leg["offset"] else 900
        ticks = list(range(first, int(leg["seconds"]) - 600 + 1, STEP))
        food_target, eaten = max(0.0, carb_target - carbs), 0.0
        waited = 0
        for k, t in enumerate(ticks):
            final = k == len(ticks) - 1
            due = food_target * (k + 1) / len(ticks) - eaten
            for _ in range(3):
                effort = _mean_intensity(spec["segments"], t, t + STEP)
                p = _pick(usable, left, leg, t, offset, effort, state, cap, due if final else None)
                # In a recovery just before a hard block, eat a little early rather than mid-interval.
                soon = _mean_intensity(spec["segments"], t + STEP, t + 3 * STEP)
                ready = 0.2 if effort <= HARD < soon else 0.5
                if p is None or due < ready * p["carbs"]:
                    break
                if effort > HARD and waited < 3 and not final:
                    waited += 1
                    break
                waited = 0
                take(p, 1)
                state["last"] = p["id"]
                eaten += p["carbs"]
                due -= p["carbs"]
                sodium += p["sodium"] or 0
                leg["events"].append({"t": t, "id": p["id"], "name": p["label"], "type": p["type"],
                                      "unit": p["serving_unit"], "n": 1, "carbs": p["carbs"],
                                      "sodium": p["sodium"] or 0, "caffeine": p["caffeine"] or 0})
        carbs += eaten

        # --- Sodium top-up -----------------------------------------------------------------
        sodium_target = min(sodium_conc * fluid / 1000, 1500 * hours) if session_h >= 1 else 0
        salts = sorted((p for p in usable if p["type"] == "electrolyte" and p["sodium"]), key=lambda p: -left[p["id"]])
        even = None
        for p in (p for p in salts if p.get("bag_servings") and mixed):
            n = _even(p, (sodium_target - sodium) / p["sodium"], len(mixed), fill, left[p["id"]], cap - state["caffeine"])
            if n > 0:
                even = p, n
                break
        for b in mixed:
            if even:
                pour(b, *even)
                continue
            for p in (p for p in salts if not p.get("bag_servings")):
                n = _floor(min(_room(p, fill), (sodium_target - sodium) / p["sodium"] + 0.5, left[p["id"]]), _step(p))
                if p["caffeine"] and state["caffeine"] + n * p["caffeine"] > cap:
                    continue
                if n > 0:
                    pour(b, p, n)
                    break
        for p in (p for p in usable if p["type"] == "capsule" and p["sodium"]):
            n = int(min((sodium_target - sodium) / p["sodium"] + 0.5, left[p["id"]], hours * 2))
            for j in range(max(0, n)):
                t = int((j + 1) * leg["seconds"] / (n + 1) // STEP * STEP)
                leg["events"].append({"t": t, "id": p["id"], "name": p["label"], "type": "capsule",
                                      "unit": p["serving_unit"], "n": 1, "carbs": p["carbs"] or 0,
                                      "sodium": p["sodium"], "caffeine": p["caffeine"] or 0})
                take(p, 1)
                sodium += p["sodium"]
                carbs += p["carbs"] or 0
        leg["events"].sort(key=lambda e: e["t"])
        leg.update(bottles=bottles, fluid_target=want, fluid_ml=fluid, carb_target=carb_target, carbs=carbs,
                   sodium=sodium, sodium_target=sodium_target, target_per_hour=per_hour,
                   carbs_per_hour=carbs / hours if hours else 0)

        # --- Warnings ----------------------------------------------------------------------
        place = f" on the {'bike' if leg['sport'] == 'cycling' else 'run'}" if len(legs) > 1 else ""
        if want > capacity * 1.05:
            short = want - capacity
            warnings.append({"kind": "fluid", "leg": place, "short_ml": short,
                             "refills": math.ceil(want / size) - spec["bottles"] * (1 + spec["refills"])})
        if carb_target and carbs < carb_target * 0.9:
            warnings.append({"kind": "text", "text":
                f"The selected products reach {carbs / hours:.0f} g/h{place}, short of your {per_hour:.0f} g/h target. "
                f"Add about {carb_target - carbs:.0f} g of carbs from other products"
                + (f", or raise the strongest mix you'd accept for {' and '.join(sorted(at_limit))}." if at_limit else ".")})
        if sodium_target and sodium < sodium_target * 0.7:
            warnings.append({"kind": "text", "text":
                f"Sodium comes to {sodium:.0f} mg{place} against a target near {sodium_target:.0f} mg. "
                "An electrolyte mix or capsule would close the gap."})
        if per_hour > 60:
            # A salt mix with a gram or two of carbs isn't where the carbs come from.
            single = {p["label"] for p in usable if used.get(p["id"]) and p["dual_source"] != "yes"
                      and used[p["id"]] * (p["carbs"] or 0) >= 10}
            if single:
                warnings.append({"kind": "text", "text":
                    "Above 60 g/h, most people need products that combine glucose and fructose. "
                    f"Not marked that way: {', '.join(sorted(single))}."})

    if session_h >= 0.75 and overall > 90:
        warnings.append({"kind": "text", "text":
            "More than 90 g/h needs gut training. Build up to it in training before using it in a race."})
    hottest = max(leg["weather"]["temp"] for leg in legs)
    if hottest >= 30:
        warnings.append({"kind": "text", "text":
            "It will be hot. Start well hydrated, slow down if needed, and pre-chill your bottles."})
    if min(leg["weather"]["temp"] for leg in legs) <= 0:
        warnings.append({"kind": "text", "text":
            "It will be freezing. Keep gels against your body and use insulated bottles."})
    if not tests:
        warnings.append({"kind": "text", "text":
            "Fluid targets are estimated from how much you say you sweat. A weigh-in before and after a session is more accurate."
            if profile["sweat_level"] is not None else
            "Fluid targets use an average sweat rate because you haven't added a sweat test."})

    after = None
    if inputs.get("recovery"):
        goal = recovery.targets(profile["weight_kg"], session_h, session_if, sweat_total,
                                sum(leg["fluid_ml"] for leg in legs), sodium_conc)
        after = recovery.build(goal, [p for p in products if p["available"] > 0], {p["id"]: p["available"] for p in products},
                               caffeine_ok)

    out_legs = [{k: v for k, v in leg.items() if k != "spec"} for leg in legs]
    by_id = {p["id"]: p for p in usable}
    totals = {k: sum(leg[k] for leg in legs) for k in
              ("carbs", "sodium", "fluid_ml", "fluid_target", "carb_target", "sodium_target")}
    fuel_h = sum(leg["seconds"] for leg in legs if leg["drinks"]) / 3600
    totals.update(hours=session_h, fuel_hours=fuel_h, caffeine=state["caffeine"], intensity=session_if,
                  sweat_l=sweat_total, sodium_conc=sodium_conc, sodium_from=sodium_from,
                  carbs_per_hour=totals["carbs"] / fuel_h if fuel_h else 0,
                  target_per_hour=totals["carb_target"] / fuel_h if fuel_h else 0, suggested=suggested,
                  loss_pct=100 * max(0, sweat_total - totals["fluid_ml"] / 1000) / profile["weight_kg"])
    return {"legs": out_legs, "totals": totals, "warnings": warnings, "recovery": after,
            "items": [{"id": i, "name": by_id[i]["label"], "unit": by_id[i]["serving_unit"], "n": n,
                       "carbs": by_id[i]["carbs"] or 0, "sodium": by_id[i]["sodium"] or 0,
                       "caffeine": by_id[i]["caffeine"] or 0} for i, n in used.items()] + (after["items"] if after else [])}


def _mean_intensity(segments, a, b):
    return sum(intensity_at(segments, a + (b - a) * (k + 0.5) / 5) for k in range(5)) / 5


def _pick(usable, left, leg, t, session_seconds, effort, state, cap, must_fit):
    best, best_score = None, None
    progress = (leg["offset"] + t) / session_seconds
    for p in usable:
        if p["type"] not in FOOD or not p["carbs"] or left[p["id"]] < 1:
            continue
        if must_fit is not None and must_fit < 0.5 * p["carbs"]:
            continue
        score = 0.02 * min(left[p["id"]], 20)
        if p["caffeine"]:
            # Save caffeine for the second half of the session.
            if state["caffeine"] + p["caffeine"] > cap or progress < 0.5:
                continue
            score += 2
        if p["type"] == "solid":
            easy = effort <= 0.78 and t < 0.65 * leg["seconds"] and leg["sport"] == "cycling"
            score += 1 if easy else -5
        elif p["type"] == "chew" and (leg["sport"] == "running" or effort > 0.85):
            score -= 1
        if p["id"] == state["last"]:
            score -= 0.6
        if best is None or score > best_score:
            best, best_score = p, score
    return best
