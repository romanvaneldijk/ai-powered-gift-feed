"""Shop search helpers for /scout: search a shop with its own search page, without Claude.

Each shop gets a small recipe: the address of its search page, and how to read the results.
Two kinds of recipe exist:

- `shopify`: shops built on Shopify answer `/search/suggest.json?q=…` with clean JSON
  (name, price, photo, link, stock). This is the most reliable kind.
- `html`: an ordinary search page. The reader looks for product data in JSON-LD first, then
  cuts the page into one piece per product link and reads the name, price and photo from
  each piece, so one odd product tile cannot spoil the rest.

The built-in recipes cover the example shops. A user adds their own with a `search:` address
in `me/sources.md`, for example `- https://www.cookinglife.nl/ (search: https://www.cookinglife.nl/zoeken?q={q})`.

Search results are only leads: the prices and photos on a results page can be out of date.
A card still comes from the product page itself, read by `cli.py check`. Every request goes
through `scout.Fetcher`, so robots.txt is honoured and a shop is never asked twice at once.
Standard library only.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlsplit

import scout

# Search only a product's name, type, tags and brand (not its description), and skip sold-out ones.
SHOPIFY_OPTIONS = ("&resources[options][fields]=title,product_type,tag,vendor,variants.title"
                   "&resources[options][unavailable_products]=hide")

# Host (without www.) -> recipe. "checked" says when the recipe was last seen working.
RECIPES: dict[str, dict] = {
    # Shopify shops: the suggest.json search is public, and both shops' robots.txt allow it.
    "bonneuniform.com": {
        "name": "Bonne Uniform",
        "kind": "shopify",
        "search": "https://bonneuniform.com/search/suggest.json?q={q}&resources[type]=product&resources[limit]=10" + SHOPIFY_OPTIONS,
    },
    "cookinglife.nl": {
        "name": "Cookinglife",
        "kind": "shopify",
        "search": "https://www.cookinglife.nl/search/suggest.json?q={q}&resources[type]=product&resources[limit]=10" + SHOPIFY_OPTIONS,
    },
    # Magento shop: its search lives under /catalogsearch/, which its robots.txt disallows
    # ("Disallow: /catalogsearch/*"). So no recipe: /scout uses a web search there.
    "dille-kamille.nl": {
        "name": "Dille & Kamille",
        "search": None,
        "note": "Dille & Kamille asks scripts not to read its search pages: use a web search",
    },
    # bol.com's robots.txt has "Disallow: /*/s/", which is its search page. So no recipe:
    # /scout uses a web search (site:bol.com …) for bol.com instead.
    "bol.com": {
        "name": "bol.com",
        "search": None,
        "note": "bol.com asks scripts not to read its search pages: use a web search",
    },
}

INVISIBLE = re.compile("[\u0000-\u0008\u000b-\u001f\u007f-\u009f​-‏‪-‮⁠-⁯︀-️﻿]"
                       "|[\U000e0000-\U000e007f]")
PRICE_TEXT = re.compile(r"€\s*(\d{1,5}(?:[.\s]\d{3})*(?:[.,]\d{1,2}|,-)?)|(\d{1,5}(?:[.,]\d{2}))\s*€")
PRICE_ATTR = re.compile(r"""(?:data-price(?:-amount)?|itemprop=["']price["'][^>]*?content)\s*=\s*["']([\d.,]+)["']""", re.I)
TAG = re.compile(r"<[^>]+>")
HIDDEN_BLOCK = re.compile(r"<(script|style|template|noscript)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)
ANCHOR = re.compile(r"""<a\b[^>]*?\bhref\s*=\s*["']([^"']+)["'][^>]*>""", re.I)
IMG = re.compile(r"<img\b[^>]*>", re.I)
ATTR = re.compile(r"""([\w:-]+)\s*=\s*["']([^"']*)["']""")


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def clean(text) -> str:
    """Visible, single-line text: entities decoded, invisible characters removed."""
    return INVISIBLE.sub("", re.sub(r"\s+", " ", unescape(str(text or "")))).strip()


# ---------------------------------------------------------------- recipes from sources.md


def recipes_from_sources(text: str) -> dict[str, dict]:
    """The user's favourite websites, each with a recipe if one is known.

    A `search:` address in sources.md wins over the built-in recipe for that shop."""
    out: dict[str, dict] = {}
    section = ""
    for line in text.splitlines():
        if line.startswith("#"):
            section = line.lower()
            continue
        if section and not ("favourite" in section or "website" in section):
            continue  # Instagram and creator-shop lists are gift guides, not shops
        m = re.match(r"\s*[-*]\s*(https?://\S+?)\s*(?:\((?:search:\s*)?(https?://[^)\s]+)\))?\s*$", line)
        if not m:
            continue
        site, search = m.group(1), m.group(2)
        host = host_of(site)
        recipe = dict(RECIPES.get(host, {}))
        if search and "{q}" in search:
            recipe.update(search=search, kind="shopify" if "/search/suggest.json" in search else "html")
        recipe.setdefault("name", scout.shop_from_url(site))
        out[host] = recipe
    return out


def search_url(recipe: dict, query: str) -> str:
    return recipe["search"].replace("{q}", quote_plus(query.strip()))


# ---------------------------------------------------------------- reading results


def parse_shopify(body: str, base_url: str, shop: str | None = None) -> list[dict]:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return []
    products = (((data or {}).get("resources") or {}).get("results") or {}).get("products") or []
    out = []
    for p in products:
        if not isinstance(p, dict) or not p.get("url"):
            continue
        price = p.get("price")
        price = price / 100 if isinstance(price, int) and not isinstance(price, bool) else scout.parse_price(price)
        image = p.get("image")
        if not image and isinstance(p.get("featured_image"), dict):
            image = p["featured_image"].get("url")
        if isinstance(image, str) and image.startswith("//"):
            image = "https:" + image
        url = urljoin(base_url, p["url"]).split("?")[0]
        tags = p.get("tags") if isinstance(p.get("tags"), list) else []
        words = " ".join(str(x) for x in [p.get("title"), p.get("type"), p.get("vendor"), p.get("handle"), *tags] if x)
        out.append({"title": clean(p.get("title")), "price": price, "image": image or None, "url": url,
                    "in_stock": p["available"] if isinstance(p.get("available"), bool) else None, "shop": shop,
                    "_words": words})
    return out


# Words that say nothing about the product itself, so they never decide a match.
FILLER = {"cadeau", "cadeaus", "cadeautje", "gift", "gifts", "present", "voor", "for", "de", "het", "een", "en",
          "met", "van", "the", "and", "with", "a", "of", "set", "mooi", "mooie", "leuk", "leuke", "nice"}


def _fold(text: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def relevant(result: dict, query: str) -> bool:
    """True when a result's name (or, for Shopify, its type, tags, brand or handle) holds at least one
    real word of the search. Shop searches are fuzzy: "trui" can return trousers and candles.
    Substrings count, so "koffie" matches "koffiekopjes" and "trui" matches "truien"."""
    words = [w for w in re.findall(r"\w+", _fold(query)) if w not in FILLER and len(w) >= 3]
    if not words:
        return True
    hay = _fold(" ".join([result.get("title") or "", result.get("_words") or "",
                          urlsplit(result.get("url") or "").path.replace("-", " ")]))
    return any(w in hay for w in words)


def _jsonld_results(html: str, base_url: str, shop: str | None) -> list[dict]:
    page = scout.parse(html)
    out = []
    for obj in scout._jsonld_objects(page.jsonld):
        types = scout._types(obj)
        item = obj.get("item") if "listitem" in types and isinstance(obj.get("item"), dict) else obj
        if not scout._types(item) & {"product", "productgroup"}:
            continue
        url = item.get("url") or item.get("@id") or (obj.get("url") if item is not obj else None)
        if not isinstance(url, str) or not url.strip():
            continue
        price, currency, stock = scout._offer_facts(item.get("offers"))
        if currency and str(currency).upper() != "EUR":
            continue
        out.append({"title": clean(item.get("name")), "price": price, "image": scout._image(item.get("image")),
                    "url": urljoin(base_url, url.strip()).split("#")[0], "in_stock": stock, "shop": shop})
    return out


def _first_image(chunk: str, base_url: str) -> tuple[str | None, str]:
    for tag in IMG.findall(chunk):
        a = {k.lower(): unescape(v) for k, v in ATTR.findall(tag)}
        src = ""
        for key in ("data-src", "data-original", "data-lazy-src", "src", "data-srcset", "srcset"):
            v = a.get(key, "").strip()
            if v and not v.startswith("data:"):
                src = v.split(",")[0].strip().split(" ")[0]
                break
        if not src or re.search(r"(logo|icon|sprite|placeholder|spinner)[^/]*$|\.svg(\?|$)", src, re.I):
            continue
        return urljoin(base_url, src), clean(a.get("alt"))
    return None, ""


def _chunk_price(chunk: str) -> float | None:
    attr = [scout.parse_price(v) for v in PRICE_ATTR.findall(chunk)]
    attr = [p for p in attr if p]
    if attr:
        return min(attr)
    text = clean(TAG.sub(" ", chunk))
    found = [scout.parse_price((a or b).replace(",-", ",00").replace(" ", "")) for a, b in PRICE_TEXT.findall(text)]
    found = [p for p in found if p]
    return min(found) if found else None  # a sale price is the lower of two


def parse_html(html: str, base_url: str, shop: str | None = None, limit: int = 20) -> list[dict]:
    """Products on a search results page: JSON-LD first, then one chunk per product tile."""
    results = {r["url"]: r for r in _jsonld_results(html, base_url, shop)}
    if len(results) >= 3:
        return list(results.values())[:limit]

    visible = HIDDEN_BLOCK.sub(" ", html)
    wanted = {l["url"]: l["text"] for l in scout.extract_links(visible, base_url, limit=limit * 3)}
    first: dict[str, int] = {}
    texts: dict[str, list[str]] = {}
    for m in ANCHOR.finditer(visible):
        url = urljoin(base_url, unescape(m.group(1).strip())).split("#")[0]
        if url not in wanted:
            continue
        first.setdefault(url, m.start())
        end = visible.find("</a>", m.end())
        texts.setdefault(url, []).append(clean(TAG.sub(" ", visible[m.end():end if end > 0 else m.end()])))
    order = sorted(first, key=first.get)
    for i, url in enumerate(order):
        if url in results:
            continue
        stop = first[order[i + 1]] if i + 1 < len(order) else len(visible)
        chunk = visible[first[url]:min(stop, first[url] + 8000)]
        image, alt = _first_image(chunk, base_url)
        names = sorted((t for t in texts.get(url, []) if t and not PRICE_TEXT.search(t)), key=len, reverse=True)
        title = names[0] if names else alt or wanted[url]
        results[url] = {"title": title[:120], "price": _chunk_price(chunk), "image": image, "url": url,
                        "in_stock": None, "shop": shop}
    return [r for r in results.values() if r["title"]][:limit]


# ---------------------------------------------------------------- searching


def search_shop(fetcher: scout.Fetcher, host: str, recipe: dict, query: str, limit: int = 10) -> dict:
    url = search_url(recipe, query)
    base = {"shop": recipe.get("name") or host, "host": host, "query": query, "page": url}
    res = fetcher.get(url)
    if res["error"]:
        status = "blocked" if "robots" in res["error"] else "error"
        return base | {"status": status, "note": res["error"], "results": []}
    if scout.looks_blocked(res["status"], res["html"]):
        return base | {"status": "blocked", "note": f"HTTP {res['status']}, the shop blocks scripts", "results": []}
    if res["status"] >= 400:
        return base | {"status": "error", "note": f"HTTP {res['status']}", "results": []}
    body = res["html"] or ""
    if recipe.get("kind") == "shopify":
        found = parse_shopify(body, res["url"], base["shop"])
    else:
        found = parse_html(body, res["url"], base["shop"], limit=limit * 2)
    found = [r for r in found if host_of(r["url"]) == host or host_of(r["url"]).endswith("." + host)]
    matching = [r for r in found if relevant(r, query)]
    for r in found:
        r.pop("_words", None)
    out = base | {"status": "ok" if matching else "no-results", "results": matching[:limit]}
    if len(matching) < len(found):
        out["dropped"] = f"{len(found) - len(matching)} results without the search words"
    return out


def search_many(jobs: list[tuple[str, dict, str]], fetcher: scout.Fetcher | None = None,
                limit: int = 10, workers: int = scout.WORKERS) -> list[dict]:
    """Run (host, recipe, query) searches: shops in parallel, one page at a time per shop."""
    fetcher = fetcher or scout.Fetcher()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(lambda j: search_shop(fetcher, j[0], j[1], j[2], limit), jobs))


def load_recipes(sources: Path) -> dict[str, dict]:
    text = sources.read_text(encoding="utf-8") if sources.exists() else ""
    return recipes_from_sources(text)


# ---------------------------------------------------------------- more shops: the discovery list
#
# Favourite shops alone make a samey feed. These Dutch and EU shops are extra places /scout can
# search, grouped by theme. Nobody here has a hand-written recipe: the first time /scout uses a
# shop, `probe_shop` finds out how to search it (Shopify's suggest.json, or an ordinary search
# page), politely and within robots.txt, and remembers the answer in me/shops.json for a month.
# A shop that blocks scripts, needs JavaScript or forbids its search page gets a web search instead.
# Users switch shops off under "## Skip shops" in me/sources.md.

DISCOVERY: list[dict] = [
    # Home, living and design
    {"site": "https://www.klevering.nl/", "name": "&Klevering", "themes": ["home", "design", "kitchen", "fun"]},
    {"site": "https://www.flinders.nl/", "name": "Flinders", "themes": ["home", "design"]},
    {"site": "https://www.nordicnest.nl/", "name": "Nordic Nest", "themes": ["home", "design", "kitchen"]},
    {"site": "https://www.connox.nl/", "name": "Connox", "themes": ["home", "design"]},
    {"site": "https://www.hutspot.com/", "name": "Hutspot", "themes": ["home", "fashion", "design", "fun"]},
    {"site": "https://www.thegiftlabel.com/", "name": "The Gift Label", "themes": ["fun", "home", "stationery"]},
    {"site": "https://www.xenos.nl/", "name": "Xenos", "themes": ["home", "kitchen", "fun"]},
    {"site": "https://flyingtiger.com/nl-nl", "name": "Flying Tiger", "themes": ["fun", "home", "creative"]},
    # Kitchen, coffee, tea and food
    {"site": "https://www.kookpunt.nl/", "name": "Kookpunt", "themes": ["kitchen", "cooking"]},
    {"site": "https://www.simonlevelt.nl/", "name": "Simon Lévelt", "themes": ["coffee", "tea", "food"]},
    {"site": "https://www.bocca.nl/", "name": "Bocca", "themes": ["coffee"]},
    {"site": "https://www.lotsixtyonecoffee.com/", "name": "Lot Sixty One", "themes": ["coffee"]},
    {"site": "https://tonyschocolonely.com/nl/nl", "name": "Tony's Chocolonely", "themes": ["food", "fun"]},
    {"site": "https://www.beerwulf.com/nl-nl", "name": "Beerwulf", "themes": ["drinks", "food"]},
    # Books, games and music
    {"site": "https://www.bruna.nl/", "name": "Bruna", "themes": ["books", "stationery"]},
    {"site": "https://www.athenaeum.nl/", "name": "Athenaeum", "themes": ["books"]},
    {"site": "https://www.spellenrijk.nl/", "name": "Spellenrijk", "themes": ["games"]},
    {"site": "https://www.999games.nl/", "name": "999 Games", "themes": ["games"]},
    {"site": "https://www.platenzaak.nl/", "name": "Platenzaak", "themes": ["music"]},
    # Stationery and creative
    {"site": "https://www.studiostationery.com/", "name": "Studio Stationery", "themes": ["stationery", "design"]},
    {"site": "https://www.pipoos.nl/", "name": "Pipoos", "themes": ["creative"]},
    # Fashion and accessories
    {"site": "https://www.rains.com/", "name": "Rains", "themes": ["fashion", "outdoor"]},
    {"site": "https://www.kingsofindigo.com/", "name": "Kings of Indigo", "themes": ["fashion"]},
    {"site": "https://www.omoda.nl/", "name": "Omoda", "themes": ["fashion", "shoes"]},
    # Beauty and care
    {"site": "https://www.marie-stella-maris.com/", "name": "Marie-Stella-Maris", "themes": ["beauty", "home"]},
    {"site": "https://www.douglas.nl/", "name": "Douglas", "themes": ["beauty"]},
    # Plants and flowers
    {"site": "https://www.bloomon.nl/", "name": "Bloomon", "themes": ["plants"]},
    # Outdoor, sport and tech
    {"site": "https://www.bever.nl/", "name": "Bever", "themes": ["outdoor", "sport"]},
    {"site": "https://www.decathlon.nl/", "name": "Decathlon", "themes": ["sport", "outdoor"]},
    {"site": "https://www.coolblue.nl/", "name": "Coolblue", "themes": ["tech"]},
    {"site": "https://www.kamera-express.nl/", "name": "Kamera Express", "themes": ["tech", "photo"]},
]

THEMES = sorted({t for s in DISCOVERY for t in s["themes"]})

# Search addresses most shops answer, tried in this order. The Shopify one gives clean JSON.
GUESSES = [
    ("shopify", "/search/suggest.json?q={q}&resources[type]=product&resources[limit]=10" + SHOPIFY_OPTIONS),
    ("html", "/search?q={q}"),
    ("html", "/zoeken?q={q}"),
    ("html", "/search?query={q}"),
    ("html", "/zoeken?query={q}"),
]
SHOPIFY_MARKERS = ("cdn.shopify.com", "/cdn/shop/", "Shopify.theme", "shopify-section")
PROBE_WORD = "cadeau"   # every gift shop has something for "cadeau"
CACHE_DAYS = 30


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def probe_shop(fetcher: scout.Fetcher, shop: dict, today: str) -> dict:
    """Find out how to search a shop. Returns a recipe, or {"search": None, "note": why}.

    At most one home page and five search pages per shop, all through the polite fetcher."""
    host = host_of(shop["site"])
    base = {"name": shop.get("name") or scout.shop_from_url(shop["site"]), "checked": today}
    home = fetcher.get(shop["site"])
    if home["error"] and "robots" in home["error"]:
        return base | {"search": None, "note": "robots.txt asks scripts to stay away: use a web search"}
    if home["error"] or home["status"] >= 500:
        return base | {"search": None, "note": f"could not reach the shop ({home['error'] or home['status']}): use a web search"}
    if scout.looks_blocked(home["status"], home["html"]):
        return base | {"search": None, "note": "the shop blocks scripts: use a web search"}
    origin = _origin_of(home["url"] or shop["site"])
    # A shop with a country path (/nl-nl) keeps it for its search page.
    prefix = urlsplit(shop["site"]).path.rstrip("/")
    tried = []
    for kind, path in GUESSES:
        if kind == "shopify" and not any(m in (home["html"] or "") for m in SHOPIFY_MARKERS):
            continue  # not a Shopify shop: save it a request
        for start in ([prefix, ""] if prefix else [""]):
            template = origin + start + path
            res = search_shop(fetcher, host, {"name": base["name"], "kind": kind, "search": template}, PROBE_WORD, limit=10)
            tried.append(f"{start + path.split('?')[0]}: {res['status']}")
            if res["status"] == "blocked" and "robots" in (res.get("note") or ""):
                continue
            priced = [r for r in res["results"] if r.get("price") is not None]
            if res["status"] == "ok" and len(priced) >= 2:
                return base | {"kind": kind, "search": template}
    return base | {"search": None,
                   "note": "no search page a script can read (JavaScript, or forbidden): use a web search",
                   "tried": tried[:6]}


def load_cache(path: Path) -> dict[str, dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_cache(path: Path, cache: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def fresh(entry: dict | None, today: str) -> bool:
    from datetime import date
    try:
        return bool(entry) and (date.fromisoformat(today) - date.fromisoformat(entry["checked"])).days < CACHE_DAYS
    except (KeyError, ValueError):
        return False


def skipped_shops(text: str) -> set[str]:
    """Hosts listed under "## Skip shops" in sources.md (a URL or a bare host per line)."""
    out, section = set(), ""
    for line in text.splitlines():
        if line.startswith("#"):
            section = line.lower()
            continue
        if "skip" in section:
            m = re.match(r"\s*[-*]\s*(\S+)", line)
            if m:
                word = m.group(1)
                out.add(host_of(word if "//" in word else "https://" + word))
    return out


def pick_discovery(themes: list[str] | None, n: int, exclude: set[str], cards_per_host: dict[str, int],
                   cache: dict[str, dict], today: str, seed: str = "") -> list[dict]:
    """Up to n discovery shops for this run, most varied first.

    Shops matching the themes come first; among them the shops with the fewest cards so far, so
    every run brings shops the feed has not leaned on yet. Shops known to have no readable search
    (within the cache month) and skipped or favourite shops are left out. The seed (today's date)
    breaks ties differently each day, so the same few shops do not win every time."""
    import hashlib
    wanted = {t.lower() for t in themes or []}
    out = []
    for shop in DISCOVERY:
        host = host_of(shop["site"])
        if host in exclude:
            continue
        entry = cache.get(host)
        if fresh(entry, today) and not entry.get("search"):
            continue
        match = len(wanted & set(shop["themes"])) if wanted else 1
        if wanted and not match:
            continue
        tie = hashlib.sha1((seed + host).encode()).hexdigest()
        out.append((-match, cards_per_host.get(host, 0), tie, shop))
    out.sort(key=lambda x: x[:3])
    return [x[3] for x in out[:n]]


def discovery_recipes(fetcher: scout.Fetcher, shops: list[dict], cache: dict[str, dict], today: str,
                      workers: int = scout.WORKERS) -> dict[str, dict]:
    """Recipes for the chosen discovery shops, probing (in parallel) the ones not known yet.

    Updates the cache in place; returns host -> recipe (with search None when there is none)."""
    todo = [s for s in shops if not fresh(cache.get(host_of(s["site"])), today)]
    if todo:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for shop, recipe in zip(todo, pool.map(lambda s: probe_shop(fetcher, s, today), todo)):
                cache[host_of(shop["site"])] = recipe | {"site": shop["site"]}
    return {host_of(s["site"]): cache[host_of(s["site"])] for s in shops}
