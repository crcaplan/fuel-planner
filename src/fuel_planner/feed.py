"""The Feed: find products, read their data, and turn an order into pantry items.

A pantry item is one thing you'd grab (a gel, a packet) in one flavor. The Feed's product
pages embed data for every flavor and size, including exactly what each multipack contains,
so counts come from there. Whatever can't be established is flagged, never guessed.
"""
import difflib
import html as htmllib
import json
import re
import time
from urllib.parse import urlparse

import requests

MAX_BYTES = 6_000_000
HANDLE = r"[A-Za-z0-9_-]+"
HEADERS = {"User-Agent": "fuel-planner/0.2 (personal use)"}


class FeedError(RuntimeError):
    pass


class FeedBusy(FeedError):
    """The Feed asked us to slow down; stop sending requests."""


# --- Reading product pages -----------------------------------------------------------------

def handle_from_url(url):
    url = url.strip()
    p = urlparse(url if "://" in url else "https://" + url)
    m = re.search(rf"/products/({HANDLE})", p.path)
    if p.scheme not in ("http", "https") or p.hostname not in ("thefeed.com", "www.thefeed.com") or not m:
        raise FeedError("That needs to be a product link, like https://thefeed.com/products/maurten-gel-100")
    return m[1].lower()


def product_url(handle):
    return f"https://thefeed.com/products/{handle}"


def _download(url, limit):
    try:
        with requests.get(url, timeout=15, stream=True, allow_redirects=False, headers=HEADERS) as r:
            if r.status_code == 429:
                raise FeedBusy("The Feed is limiting requests right now. Wait a few minutes and try again.")
            if r.status_code != 200:
                raise FeedError("The Feed no longer lists that product.")
            body = bytearray()
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > limit:
                    raise FeedError("That page is larger than expected, so it wasn't read.")
            return body.decode("utf-8", "replace")
    except requests.RequestException as exc:
        raise FeedError("The Feed couldn't be reached.") from exc


def fetch_page(handle):
    return parse_page(_download(product_url(handle), MAX_BYTES), handle)


def fetch_handles():
    """Every product address on The Feed, from its sitemap."""
    found = set()
    for part in ("short", "medium", "long"):
        xml = _download(f"https://thefeed.com/sitemap-products-{part}.xml", 60_000_000)
        found.update(re.findall(rf"<loc>https://thefeed\.com/products/({HANDLE})</loc>", xml))
    if not found:
        raise FeedError("The Feed's product list couldn't be read.")
    return sorted(found)


def parse_page(page, handle):
    """Reduce a product page to {"handle", "title", "brand", "kind", "fuel", "mix_ml", "variants"}."""
    stream = []
    for m in re.finditer(r"self\.__next_f\.push\((\[.*?\])\)</script>", page, re.S):
        try:
            part = json.loads(m[1])
        except ValueError:
            continue
        if len(part) > 1 and isinstance(part[1], str):
            stream.append(part[1])
    stream = "".join(stream)
    product, decoder = None, json.JSONDecoder()
    for m in re.finditer(r'\{"id":"gid://shopify/Product/', stream):
        try:
            obj, _ = decoder.raw_decode(stream, m.start())
        except ValueError:
            continue
        if isinstance(obj.get("variants"), list) and obj["variants"] and obj.get("title"):
            if obj.get("handle", handle) == handle:
                product = obj
                break
    if product is None:
        raise FeedError("That page's product data couldn't be read. The Feed may have changed its site.")
    tags = [t for t in product.get("tags") or [] if isinstance(t, str)]
    menus = {t[5:] for t in tags if t.startswith("Menu:")}
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", page))
    return {"handle": handle, "title": product["title"].strip(), "brand": product.get("vendor") or "",
            "kind": product.get("productType") or "", "drink": "Carbs>Drinks" in menus,
            "fuel": bool(menus & {"Carbs", "Hydration"}), "mix_ml": _mix_volume(text), "scoops": _scoop_facts(text),
            "recovery": not menus & {"Carbs", "Hydration"} and bool(menus & {"Protein", "Supplements>Recovery"}),
            "variants": [_variant(v) for v in product["variants"]]}


def _variant(v):
    fields = {m["key"]: m.get("value") for m in v.get("metafields") or [] if isinstance(m, dict) and "key" in m}

    def number(name):
        try:
            return float(fields.get(f"pim.{name}"))
        except (TypeError, ValueError):
            return None

    bundle = []
    try:
        for part in json.loads((v.get("bundleContent") or {}).get("value") or "[]"):
            bundle.append({"id": str(part["variant_id"]), "sku": part.get("sku") or "", "title": part["title"],
                           "qty": int(part["quantity"]), "handle": part["handle"]})
    except (ValueError, KeyError, TypeError, AttributeError):
        bundle = []
    return {"id": str(v.get("id", "")).rsplit("/", 1)[-1], "sku": v.get("sku") or "", "title": v.get("title") or "",
            "single": fields.get("pim.single_serving") == "true", "bundle": bundle,
            "serving": fields.get("pim.serving_size") or "", "per_container": number("servings_per_container"),
            "carbs": number("carbohydrates"), "sodium": number("sodium"), "caffeine": number("caffeine"),
            "protein": number("protein"), "ingredients": (fields.get("pim.ingredients") or "")[:2000]}


COUNTS = {w: n for n, w in enumerate("one two three four five six seven eight nine ten".split(), 1)}


def _scoop_facts(text):
    """Grams of carbs per scoop wherever the page's own words give it: "7 scoops ... 100 grams of carbs"."""
    found = set()
    for m in re.finditer(rf"\b(\d+(?:\.\d+)?|{'|'.join(COUNTS)})\s+scoops?\b[^.]{{0,70}}?\b(\d+)\s*(?:g|grams)\b[^.]{{0,8}}carb",
                         text, re.I):
        n = COUNTS.get(m[1].lower()) or float(m[1])
        if n and 3 <= int(m[2]) / n <= 80:
            found.add((n, int(m[2])))
    return sorted(found)


def wanted(page):
    """Belongs in the pantry: workout fuel, or something for recovery."""
    return page["fuel"] or page["recovery"]


def _mix_volume(text):
    """Water per serving in ml, or None when the page doesn't say."""
    near = r"(?=[^.]{0,20}(?:water|bottle))"
    m = re.search(rf"\b(\d{{3,4}})\s*ml\b{near}", text, re.I)
    if m and 200 <= int(m[1]) <= 1000:
        return int(m[1])
    m = re.search(rf"\b(\d{{1,2}})(?:\s*-\s*\d{{1,2}})?\s*(?:fl\.?\s*)?(?:oz|ounces?)\b{near}", text, re.I)
    if m and 8 <= int(m[1]) <= 34:
        return round(int(m[1]) * 29.5735)
    return None


# --- From variants to things you'd grab ----------------------------------------------------

SIZE = re.compile(r"single|\b\d+\s*x?\s*[- ]?(?:pack|servings?|ct|count|packets?|gels?|sticks?|bars?|chews?|tubes?|boxes)\b|"
                  r"(?:box|pack|bag|case|boxes) of \d+|default title|\bbox\b|\b\d+ bags?\b", re.I)
SCOOPS = re.compile(r"(\d+(?:\.\d+)?)\s*scoops?\b", re.I)
WEIGHT = re.compile(r"\d+(?:\.\d+)?\s*g(?:rams?)?$", re.I)


def parts(title):
    return [p.strip() for p in title.split(" / ") if p.strip()]


def flavor_of(title):
    return " / ".join(p for p in parts(title) if not SIZE.search(p))


def title_count(title):
    """Items in a pack according to its name, or None."""
    for part in parts(title):
        m = re.search(r"(\d+)\s*x\s*boxes of (\d+)", part, re.I)
        if m:
            return int(m[1]) * int(m[2])
        if re.search(r"\d+\s*x\b", part, re.I):
            return None  # "18x this + 6x that" is a mixture, not a count
        m = (re.search(r"(?:box|pack|bag|case) of (\d+)", part, re.I)
             or re.search(r"(\d+)\s*[- ]?\s*(?:pack|servings?|ct|count|packets?|gels?|sticks?|bars?)\b", part, re.I))
        if m:
            return int(m[1])
    return None


def _same(a, b):
    return a.casefold().split() == b.casefold().split()


def find_variant(page, title):
    """Match an order's option text; The Feed doesn't always list the options in the same order."""
    want = sorted(p.casefold() for p in parts(title))
    for v in page["variants"]:
        if sorted(p.casefold() for p in parts(v["title"])) == want:
            return v
    if not want and len(page["variants"]) == 1:
        return page["variants"][0]
    return None


def item_type(page, carbs, unit):
    if page["recovery"]:
        return "recovery"
    kind = f"{page['kind']} {page['title']}".lower()
    if re.search(r"capsule|\bpills?\b", f"{kind} {unit}"):
        return "capsule"
    if "hydration" in page["kind"].lower() and re.search(r"chew|gumm", kind):
        return "capsule"  # salt chews are eaten, not mixed into a bottle
    if re.search(r"\bgels?\b", kind):
        return "gel"  # before drinks, because some are called drink gels
    if "hydration" in page["kind"].lower() or page["drink"] or re.search(r"drink|powder|tablet", kind):
        return "drink" if (carbs or 0) >= 10 else "electrolyte"
    if re.search(r"chew|gumm|blok", kind):
        return "chew"
    if re.search(r"bar\b|bars\b|waffle|solid|cake|bite|cookie|food|snack", kind):
        return "solid"
    return "gel"


def make_item(page, v, per_item=None):
    """The pantry entry for one grabbable unit of variant `v`."""
    if per_item is None:
        per_item = (v["per_container"] or 1) if v["single"] else 1
    notes, ok = [], v["carbs"] is not None

    def amount(key):
        return round(v[key] * per_item, 1 if per_item >= 1 else 3) if v[key] is not None else 0

    if not ok:
        notes.append("The Feed doesn't list nutrition for this one. Copy it from the package.")
    elif v["sodium"] is None:
        notes.append("Sodium isn't listed.")
    says_caffeine = re.search(r"(?<!non-)(?<!non )(?<!de)caffeinated|with caffeine|\+ ?caffeine", f"{page['title']} {v['title']}", re.I)
    if ok and says_caffeine and not v["caffeine"]:
        ok = False
        notes.append("It says caffeinated, but The Feed lists no amount. Check the package.")
    if per_item > 1 and v["carbs"] is not None:
        notes.append(f"{per_item:g} label servings of {v['serving'] or 'one serving'}.")
    if amount("caffeine") > 150:
        ok = False  # more than almost any single gel or packet, so more likely a data mistake
        notes.append(f"{amount('caffeine'):g} mg of caffeine is a lot for one. Check the package.")
    size = " ".join(p for p in parts(v["title"]) if SIZE.search(p))
    m = (re.match(r"1\s+(gel|packet|sachet|stick|bar|waffle|tablet|capsule|pouch|scoop)s?\b", v["serving"], re.I)
         or re.search(r"\b(packet|gel|stick|bar|pouch)\b", size, re.I))
    unit = m[1].lower() if m else "serving"
    kind = item_type(page, amount("carbs"), unit)
    if unit == "serving" and v["single"]:
        unit = {"gel": "gel", "solid": "bar", "capsule": "capsule"}.get(kind, "packet")
    ing = v["ingredients"].lower()
    dual = ""
    if ing and v["carbs"]:
        both = re.search(r"sucrose|sugar|honey|syrup", ing)
        dual = "yes" if both or ("fructose" in ing and re.search(r"glucose|dextrin|dextrose|starch", ing)) else "no"
    return {"sku": v["sku"] or f"variant-{v['id']}", "name": page["title"], "flavor": flavor_of(v["title"]),
            "brand": page["brand"], "type": kind, "serving_unit": unit, "carbs": amount("carbs"),
            "sodium": amount("sodium"), "caffeine": amount("caffeine"), "protein": amount("protein"), "dual_source": dual,
            "mix_ml": page["mix_ml"] or 500, "bag_servings": 0, "serving_scoops": 1, "feed_url": product_url(page["handle"]),
            "label_ok": int(ok), "label_note": " ".join(notes)}


def bag_label(page, v):
    """For a bag or tub of loose powder, the serving size on its label ("2 Scoops", "64g"), else None."""
    if v["single"] or v["bundle"] or item_type(page, 10, "") not in ("drink", "recovery"):
        return None
    if SCOOPS.search(v["serving"]) or page["fuel"] and WEIGHT.match(v["serving"].strip()):
        return v["serving"]
    if not v["serving"]:  # an unfinished listing: go by another flavor sold in the same size
        size = [p for p in parts(v["title"]) if SIZE.search(p)]
        return next((x["serving"] for x in page["variants"] if size and x["serving"] and bag_label(page, x)
                     and [p for p in parts(x["title"]) if SIZE.search(p)] == size), None)
    return None


def make_bag(page, v):
    """(item, problem) for a bag of powder. Everything about the item is per scoop."""
    label = bag_label(page, v)
    m = SCOOPS.search(label)
    scoops = float(m[1]) if m and float(m[1]) > 0 else 1
    named, listed = title_count(v["title"]), v["per_container"]
    item, problem = make_item(page, v, 1 / scoops), ""
    notes = [item["label_note"]] if item["label_note"] else []
    if not named and not listed:
        item["label_ok"], problem = 0, "The Feed doesn't say how many servings are in this bag."
        notes.append("Enter the servings per bag.")
    elif named and listed and named != listed:
        problem = f"The name says {named} servings, but the label says {listed:g}. Check the bag."
    if not m:
        notes.append(f"The label measures by weight ({label}). Enter how many scoops that is.")
    if not page["mix_ml"]:
        notes.append("The Feed doesn't say how much water to use. Check the bag.")
    each = (v["carbs"] or 0) / scoops
    odd = next((f for f in page["scoops"] if m and each and abs(f[1] / f[0] / each - 1) > 0.15), None)
    if odd:
        item["label_ok"] = 0
        problem = problem or "The Feed gives two different scoop sizes for this. Check the bag."
        notes.append(f"The Feed's data works out to {each:g} g of carbs a scoop, but its page also says {odd[0]:g} "
                     f"scoop{'s' if odd[0] != 1 else ''} {'is' if odd[0] == 1 else 'are'} {odd[1]} g. Copy the numbers from your bag.")
    # The page gives one amount of water. When a packet holds several bag servings, it's for the packet.
    single = next((x["carbs"] for x in page["variants"] if x["single"] and x["carbs"]), None)
    times = single / v["carbs"] if single and v["carbs"] else 1
    times = times if times >= 2 and abs(times - round(times)) < 0.05 else 1
    item.update(serving_unit="scoop" if m else "serving", bag_servings=named or listed or 1, serving_scoops=scoops,
                type=item_type(page, v["carbs"], "scoop"), mix_ml=round((page["mix_ml"] or 500) / scoops / times, 1),
                label_note=" ".join(notes))
    return item, problem


def guess(page, v, get_page):
    """For a pack whose contents The Feed doesn't list: what its other packs hold, with counts to fill in."""
    def kind(title):
        return re.sub(r"[\dx×]+", " ", title.casefold()).split()
    packs = [x for x in page["variants"] if x["bundle"]]
    same = [x for x in packs if kind(x["title"]) == kind(v["title"])]
    # A combo could hold anything its page sells. Any other name we don't recognize isn't worth guessing at.
    packs = same or (packs if re.search(r"variety|combo|assort|sampler", v["title"], re.I) else [])
    seen = {}
    for x in packs:
        for item, _ in contents(page, x, get_page)[0]:
            seen.setdefault(item["sku"], (item, 0))
    return list(seen.values())


def unlisted(page, v):
    """A pack The Feed sells without saying what's in it."""
    pack = page["kind"] == "Pack" or re.search(r"variety|combo|assort|sampler", v["title"], re.I)
    return bool(pack and not v["bundle"] and not v["single"] and v["carbs"] is None)


def contents(page, v, get_page):
    """What one purchase of variant `v` holds: ([(item, count)], extras left out, problem or "")."""
    if unlisted(page, v):
        found = guess(page, v, get_page)
        return found, [], ("The Feed doesn't list what's in this pack. " + (
            "Enter how many of each you got. Add anything that's missing by its own link." if found else
            "Go to Add a product and add each thing in it by its own link."))
    if v["bundle"]:
        items, extras, doubts = [], [], []
        for part in v["bundle"]:
            try:
                inner = page if part["handle"] == page["handle"] else get_page(part["handle"])
            except FeedBusy:
                raise
            except FeedError:
                if GEAR.search(part["title"]):
                    extras.append(f"{part['qty']} × {part['title']}")
                    continue
                return items, extras, f"This pack includes {part['title']}, which The Feed no longer lists."
            if not wanted(inner):
                extras.append(f"{part['qty']} × {part['title']}")
                continue
            iv = next((x for x in inner["variants"] if x["id"] == part["id"]), None)
            if iv is None:
                return items, extras, f"This pack includes {part['title']}, which The Feed no longer describes."
            if bag_label(inner, iv):
                bag, doubt = make_bag(inner, iv)
                items.append((bag, part["qty"]))
                doubts += [f"{bag['name']}: {doubt}"] if doubt else []
            elif (iv["single"] or iv["bundle"] or not title_count(iv["title"])):
                items.append((make_item(inner, iv), part["qty"]))
            else:
                sub, _, problem = contents(inner, iv, get_page)
                if problem:
                    return items, extras, problem
                items += [(i, n * part["qty"]) for i, n in sub]
        return items, extras, " ".join(doubts)
    if v["single"]:
        return [(make_item(page, v), 1)], [], ""
    if bag_label(page, v):
        item, problem = make_bag(page, v)
        return [(item, 1)], [], problem  # counted in bags here, and in scoops once it's in the pantry

    named, listed = title_count(v["title"]), v["per_container"]
    single = next((x for x in page["variants"] if x["single"] and not x["bundle"]
                   and _same(flavor_of(x["title"]), flavor_of(v["title"]))), None)
    if single:
        each = single["per_container"] or 1
        counted = listed / each if listed else None
        # A container count of 1 on a box is The Feed describing one packet, not the box.
        count = named or (counted if counted and counted > 1 else None)
        if not count:
            return [(make_item(page, single), 1)], [], "The Feed doesn't say how many are in this pack."
        problem = ""
        if named and counted and counted > 1 and abs(counted - named) > 0.01:
            problem = f"The name says {named}, but the label works out to {counted:g}. Check the count."
        return [(make_item(page, single), count)], [], problem
    if named and listed and listed > named and listed % named == 0:
        return [(make_item(page, v, listed / named), named)], [], ""
    count = named or listed
    if not count:
        return [(make_item(page, v), 1)], [], "The Feed doesn't say how many are in this pack."
    return [(make_item(page, v), count)], [], ""


def grabbable(page, get_page):
    """Every distinct flavor on a page, for adding by link."""
    seen = {}
    for v in page["variants"]:
        if v["bundle"] or unlisted(page, v) or not (v["sku"] or v["single"]):
            continue
        for item, _ in contents(page, v, get_page)[0]:
            seen.setdefault(item["sku"], item)
    return list(seen.values())


# --- Order emails --------------------------------------------------------------------------

QTY = re.compile(r"^(?:qty|quantity)?\s*[:.]?\s*[×x]?\s*(\d{1,3})$", re.I)
PRICE = re.compile(r"^[-−]?\s*(?:US)?\$\s*\d[\d,]*\.\d{2}(?:\s*USD)?$", re.I)


def parse_order(text):
    """Return [{"name", "variant", "qty", "sure"}].

    The Feed's emails give each item as: "Name - Variant", "Name", "Variant", "x N". Because the first
    line must equal the next two joined, names that contain " - " are still split correctly.
    """
    items, block = [], []
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if not line or PRICE.match(line):
            continue
        m = QTY.match(line)
        if not (m and re.search(r"[×xq]", line, re.I)):
            inline = re.match(r"^(.*[A-Za-z].*?)\s+[×x]\s*(\d{1,3})$", line)
            if not inline:
                block.append(line)
                continue
            block.append(inline[1])
            m = re.match(r"(\d+)", inline[2])
        if block and int(m[1]) > 0:
            items.append({**_split_name(block), "qty": int(m[1])})
        block = []
    return items


def _split_name(block):
    if len(block) >= 3 and _same(block[-3], f"{block[-2]} - {block[-1]}"):
        return {"name": block[-2], "variant": block[-1], "sure": True}
    if len(block) >= 2 and _same(block[-2], block[-1]):
        return {"name": block[-1], "variant": "", "sure": True}
    if " - " in block[-1]:
        name, variant = block[-1].rsplit(" - ", 1)
        return {"name": name, "variant": variant, "sure": False}
    if len(block) >= 2 and (SIZE.search(block[-1]) or " / " in block[-1]):
        return {"name": block[-2], "variant": block[-1], "sure": False}
    return {"name": block[-1], "variant": "", "sure": False}


def _squash(s):
    return re.sub(r"[^a-z0-9]", "", s.lower().replace("&", "and"))


def candidates(name, handles, limit=3):
    """Likely product addresses for a name, best first."""
    target, scored = _squash(name), []
    match = difflib.SequenceMatcher(b=target, autojunk=False)
    for h in handles:
        match.set_seq1(_squash(h))
        if match.real_quick_ratio() > 0.6 and match.quick_ratio() > 0.6:
            score = match.ratio()
            if score > 0.6:
                scored.append((score, h))
    return [h for _, h in sorted(scored, reverse=True)[:limit]]


GEAR = re.compile(r"\b(bottle|flask|cream|cap|socks?|(?<!\d )(?<!serving )(?<!servings )bag(?! of \d)|shirt|jersey|belt|towel|shaker)\b", re.I)


def resolve_line(line, handles, get_page, handle=None):
    """Work out what an order line is. Adds "status": ok, check, gear, or unknown."""
    out = {**line, "status": "unknown", "items": [], "extras": [], "message": "", "url": ""}
    page = None
    if handle:
        page = get_page(handle)
    else:
        for h in candidates(line["name"], handles):
            try:
                found = get_page(h)
            except FeedBusy:
                raise
            except FeedError:
                continue
            # Only an exact title counts: similar names can be quite different products.
            if _squash(found["title"]) == _squash(line["name"]):
                page = found
                break
    if page is None:
        if GEAR.search(f"{line['name']} {line['variant']}"):
            return {**out, "status": "gear", "message": "Looks like gear, and isn't on The Feed's site now."}
        return {**out, "message": "No product with this exact name is on The Feed now."}
    out["url"] = product_url(page["handle"])
    pack = page["kind"] == "Pack" or any(v["bundle"] for v in page["variants"])
    if not wanted(page) and not pack:
        return {**out, "status": "gear", "message": f"The Feed files this under {page['kind'] or 'something other than fuel'}."}
    variant = find_variant(page, line["variant"])
    if variant is None:
        return {**out, "message": f"“{line['variant'] or 'No option'}” isn't one of the flavors or sizes on The Feed now."}
    found, extras, problem = contents(page, variant, get_page)
    out["items"] = [{**item, "per_pack": n, "count": n * line["qty"]} for item, n in found]
    out["extras"] = extras
    out["status"] = "check" if problem else "ok"
    out["message"] = problem
    if found:
        return out
    if problem:
        return {**out, "status": "unknown"}
    return {**out, "status": "gear", "message": "Nothing in this pack is fuel or recovery nutrition."}


class Pages:
    """Fetches pages politely, reusing any already saved. `load` and `save` persist them."""

    def __init__(self, load, save, pause=0.5):
        self.load, self.save, self.pause, self.failed, self.last = load, save, pause, {}, 0.0

    def __call__(self, handle):
        page = self.load(handle)
        if page:
            return page
        if handle in self.failed:
            raise self.failed[handle]
        time.sleep(max(0, self.pause - (time.monotonic() - self.last)))
        try:
            page = fetch_page(handle)
        except FeedError as exc:
            if not isinstance(exc, FeedBusy):
                self.failed[handle] = exc
            raise
        finally:
            self.last = time.monotonic()
        self.save(handle, page)
        return page
