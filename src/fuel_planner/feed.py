"""The Feed: read one product page on request, and read pasted order emails."""
import difflib
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests

MAX_BYTES = 4_000_000


class FeedError(RuntimeError):
    pass


def canonical_url(url):
    p = urlparse(url.strip() if "://" in url else "https://" + url.strip())
    m = re.search(r"/products/([A-Za-z0-9_-]+)", p.path)
    if p.scheme not in ("http", "https") or p.hostname not in ("thefeed.com", "www.thefeed.com") or not m:
        raise FeedError("That needs to be a product link, like https://thefeed.com/products/maurten-gel-100")
    return f"https://thefeed.com/products/{m[1]}"


def fetch_product(url):
    url = canonical_url(url)
    try:
        with requests.get(url, timeout=15, stream=True, allow_redirects=False,
                          headers={"User-Agent": "fuel-planner/0.1 (personal use)"}) as r:
            if r.status_code == 429:
                raise FeedError("The Feed is limiting requests right now. Try again in a few minutes, "
                                "or fill in the label by hand.")
            if r.status_code != 200:
                raise FeedError(f"The Feed didn't return that product (status {r.status_code}). "
                                "Check the link, or fill in the label by hand.")
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    raise FeedError("That page is larger than expected, so it wasn't read.")
    except requests.RequestException as exc:
        raise FeedError("The Feed couldn't be reached. Fill in the label by hand for now.") from exc
    product = parse_product(body.decode("utf-8", "replace"))
    product["feed_url"] = url
    if not product["name"]:
        product["name"] = url.rsplit("/", 1)[-1].replace("-", " ").title()
    return product


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tokens, self.title, self._skip, self._in_title = [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        self._in_title = tag == "title"

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        text = " ".join(data.split())
        if not text or self._skip:
            return
        if self._in_title and not self.title:
            self.title = text
        self.tokens.append(text)


def parse_product(html):
    p = _Text()
    p.feed(html)
    tokens = p.tokens
    out = {"name": re.split(r"\s+\|\s+", p.title)[0], "carbs": None, "sodium": None, "caffeine": None,
           "serving_unit": "serving", "dual_source": "", "mix_ml": 500, "variant": "", "found": False}
    start = next((i for i, t in enumerate(tokens) if t.startswith("Serving Size")), None)
    ingredients = serving = ""
    if start is not None:
        panel = tokens[start:start + 120]
        end = next((i for i, t in enumerate(panel) if "Percent Daily" in t), len(panel))

        def amount(*labels):
            for i, t in enumerate(panel[:end - 1]):
                if t.rstrip(":").lower() in labels:
                    m = re.match(r"<?\s*([\d.]+)", panel[i + 1])
                    return float(m[1]) if m else None
            return None

        out["carbs"] = amount("total carbohydrate", "total carbohydrates", "total carbs")
        out["sodium"] = amount("sodium")
        out["caffeine"] = amount("caffeine")
        out["found"] = out["carbs"] is not None or out["sodium"] is not None
        serving = panel[1] if len(panel) > 1 else ""
        if start and tokens[start - 1] != "Nutrition Facts":
            out["variant"] = tokens[start - 1][:80]
        ing = next((i for i, t in enumerate(panel) if t.startswith("Ingredients")), None)
        if ing is not None:
            ingredients = " ".join(panel[ing:ing + 2]).lower()
    m = re.search(r"\b(gel|packet|sachet|stick|scoop|bar|waffle|chew|tablet|capsule|bottle|pouch)", serving, re.I)
    if m:
        out["serving_unit"] = m[1].lower()
    out["type"] = guess_type(out["name"], out["serving_unit"], out["carbs"])
    if ingredients and out["carbs"]:
        fructose = re.search(r"fructose|sucrose|sugar|honey|syrup", ingredients)
        glucose = re.search(r"glucose|dextrin|dextrose|sucrose|sugar|honey|syrup|starch", ingredients)
        out["dual_source"] = "yes" if fructose and glucose else "no"
    if out["type"] in ("drink", "electrolyte"):
        text = " ".join(tokens)
        ml = re.search(r"\b(\d{3,4})\s*ml\b(?=[^.]{0,20}water)", text, re.I)
        oz = re.search(r"\b(\d{1,2})(?:\s*-\s*\d{1,2})?\s*(?:fl\.?\s*)?(?:oz|ounces)\b(?=[^.]{0,20}water)", text, re.I)
        if ml and 100 <= int(ml[1]) <= 1500:
            out["mix_ml"] = int(ml[1])
        elif oz and 4 <= int(oz[1]) <= 48:
            out["mix_ml"] = round(int(oz[1]) * 29.5735)
    return out


def guess_type(name, unit, carbs):
    n = f"{name} {unit}".lower()
    if re.search(r"capsule|\bpill|salt ?stick caps", n):
        return "capsule"
    if re.search(r"chew|gumm|blok|bean", n):
        return "chew"
    if re.search(r"\bbar\b|waffle|solid|cake|bite|cookie", n):
        return "solid"
    if re.search(r"\bgels?\b", n):
        return "gel"
    if re.search(r"drink|mix|hydrat|hydro|electrolyte|tablet|packet|scoop|stick|sachet", n):
        return "drink" if (carbs or 0) >= 10 else "electrolyte"
    return "gel"


PACK = re.compile(r"(?:box|pack|bag|case) of (\d+)|(\d+)\s*[- ]?\s*(?:pack|servings?|ct|count|packets?|gels?|sticks?|bars?)\b", re.I)
PRICE = re.compile(r"^[-−]?\s*(?:US)?\$?\s*\d[\d,]*\.\d{2}(?:\s*USD)?$", re.I)
NOISE = re.compile(r"^(sub-?total|total|shipping|tax(es)?|discount|order (summary|number|#)|view (your )?order|"
                   r"payment|billing|customer|delivery|free|thank|hi\b|you saved|sales tax)", re.I)


def parse_order(text):
    """Return (order_ref, [{"name", "variant", "qty", "pack"}])."""
    ref = re.search(r"order\s*(?:number|no\.?)?\s*[:#]*\s*#?\s*([A-Z]{0,6}-?\d{4,})", text, re.I)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    items, used = [], set()

    def usable(i):
        return (0 <= i < len(lines) and i not in used and not PRICE.match(lines[i])
                and not NOISE.match(lines[i]) and re.search(r"[A-Za-z]{3}", lines[i]))

    def quantity_line(s):
        return re.match(r"^(?:qty|quantity)\s*[:.]?\s*(\d{1,3})\b", s, re.I) or re.match(r"^[×x]\s*(\d{1,3})$", s, re.I)

    for i, line in enumerate(lines):
        if NOISE.match(line):
            continue
        name = variant = None
        after = re.match(r"^(.*\S)\s+(?:[×x]\s*|(?:qty|quantity)\s*:?\s*)(\d{1,3})(?:\s+\$?[\d.,]+)?$", line, re.I)
        before = re.match(r"^(\d{1,3})\s*[×x]\s+(.+?)(?:\s+\$?\d[\d,]*\.\d{2})?$", line, re.I)
        alone = quantity_line(line)
        if alone:
            qty = int(alone[1])
            above = [j for j in range(i - 1, max(-1, i - 4), -1) if usable(j)]
            if not above:
                continue
            top = above[0]
            # A size/flavor line sits between the product name and the quantity.
            if len(above) > 1 and (PACK.search(lines[top]) or " / " in lines[top]
                                   or re.search(r"single serving", lines[top], re.I)):
                variant, used_top = lines[top], top
                used.add(used_top)
                top = above[1]
            name = lines[top]
            used.add(top)
        elif after or before:
            name, qty = (after[1], int(after[2])) if after else (before[2], int(before[1]))
            if usable(i + 1) and not re.search(r"\s[×x]\s*\d{1,3}$|^\d{1,3}\s*[×x]\s", lines[i + 1], re.I) \
                    and not quantity_line(lines[i + 1]) \
                    and (PACK.search(lines[i + 1]) or " / " in lines[i + 1]
                         or re.search(r"single serving", lines[i + 1], re.I)):
                variant = lines[i + 1]
                used.add(i + 1)
        else:
            continue
        used.add(i)
        if qty < 1:
            continue
        m = PACK.search(variant or "") or PACK.search(name)
        items.append({"name": name[:120], "variant": (variant or "")[:120], "qty": qty,
                      "pack": int(m[1] or m[2]) if m else 1})
    return (ref[1] if ref else ""), items


def best_match(name, products):
    """The pantry product this order line most likely is, or None."""
    def words(s):
        return set(re.findall(r"[a-z0-9]+", s.lower()))
    target, best, score = words(name), None, 0.0
    for p in products:
        mine = words(f"{p['brand']} {p['name']}")
        overlap = len(target & mine) / max(1, len(target | mine))
        ratio = difflib.SequenceMatcher(None, name.lower(), f"{p['brand']} {p['name']}".strip().lower()).ratio()
        s = (overlap + ratio) / 2
        if s > score:
            best, score = p, s
    return best if score >= 0.6 else None
