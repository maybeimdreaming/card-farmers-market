"""What Card Farm asks of Steam: badges (drops left), inventories, market prices, gem values, and
the two actions (list on the market, turn into gems)."""
import calendar
import html
import json
import re
import threading
import time
import urllib.parse

from . import files
from .http import HttpError, get_json, post_json, request
from .http import paused_until as http_paused_until

COMMUNITY = "https://steamcommunity.com"
CARDS = (753, 6)  # the Steam inventory's Community context, where cards live

# Steam's currency ids (ECurrencyCode) and the ISO codes they stand for. Amounts in every currency
# are counted in hundredths, as cents are, yen and won included.
CURRENCIES = {1: "USD", 2: "GBP", 3: "EUR", 4: "CHF", 5: "RUB", 6: "PLN", 7: "BRL", 8: "JPY", 9: "NOK",
              10: "IDR", 11: "MYR", 12: "PHP", 13: "SGD", 14: "THB", 15: "VND", 16: "KRW", 17: "TRY",
              18: "UAH", 19: "MXN", 20: "CAD", 21: "AUD", 22: "NZD", 23: "CNY", 24: "INR", 25: "CLP",
              26: "PEN", 27: "COP", 28: "ZAR", 29: "HKD", 30: "TWD", 31: "SAR", 32: "AED", 34: "ARS",
              35: "ILS", 37: "KZT", 38: "KWD", 39: "QAR", 40: "CRC", 41: "UYU"}
USD = 1
SACK = "753-Sack of Gems"


def currency_code(currency):
    return CURRENCIES.get(currency, f"#{currency}")


def money(cents, currency=USD):
    """An amount for the log: $1.50 in dollars, "1.50 EUR" in any other wallet currency."""
    if currency == USD:
        return f"${cents / 100:.2f}"
    return f"{cents / 100:.2f} {currency_code(currency)}"


# --- badges -------------------------------------------------------------------------------
def parse_badges(page):
    """Game rows of one badges page: [{appid, name, drops (left), earned (in all)}]. Only the owner
    sees drops; the playtime box there is usually blank, so hours aren't read."""
    games = []
    for row in page.split('class="badge_row is_link"')[1:]:
        app = re.search(r"/gamecards/(\d+)/", row)
        if not app:
            continue
        title = re.search(r'class="badge_title">\s*(.*?)\s*(?:&nbsp;|<)', row, re.S)
        drops = re.search(r"(\d+) card drops? remaining", row)
        earned = re.search(r"Card drops earned:\s*(\d+)", row)
        left = int(drops[1]) if drops else 0
        games.append({"appid": int(app[1]), "name": html.unescape(title[1].strip()) if title else app[1],
                      "drops": left, "earned": int(earned[1]) if earned else left})
    return games


def page_count(page):
    return max([int(p) for p in re.findall(r"badges/\?p=(\d+)", page)] or [1])


def badges(session):
    base = f"{COMMUNITY}/profiles/{session.steamid}/badges/?l=english"
    status, first = request(base, cookies=session.cookies())
    if status != 200:  # a 429 here makes the farm's loop back off
        raise HttpError(status, first[:300], base)
    if "g_steamID = false" in first:
        raise RuntimeError("Steam says we're signed out; sign in again")
    games = parse_badges(first)
    for p in range(2, page_count(first) + 1):
        time.sleep(1)
        url = f"{base}&p={p}"
        status, page = request(url, cookies=session.cookies())
        if status != 200:  # half the list would look like games gone and drops missed: all of it, or again later
            raise HttpError(status, page[:300], url)
        games += parse_badges(page)
    seen, out = set(), []
    for g in games:
        if g["appid"] not in seen:
            seen.add(g["appid"]); out.append(g)
    return out


def playtime(session):
    """Minutes played per owned game ({appid: minutes}), from Steam's own record."""
    q = urllib.parse.urlencode({"access_token": session.access_token, "steamid": session.steamid,
                                "include_played_free_games": 1, "include_appinfo": 0})
    games = get_json(f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?{q}").get("response", {}).get("games", [])
    return {g["appid"]: g.get("playtime_forever", 0) for g in games}


def owned_names(session):
    """Every game on the account, by name ({appid: name}) - free-to-play ones included."""
    q = urllib.parse.urlencode({"access_token": session.access_token, "steamid": session.steamid,
                                "include_played_free_games": 1, "include_appinfo": 1})
    games = get_json(f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?{q}").get("response", {}).get("games", [])
    return {g["appid"]: g.get("name", "") for g in games}


def owned_apps(session):
    """Every app the account owns, DLC included ({appid}) - the store's own list, which the
    owned-games list above leaves DLC out of."""
    d = get_json(f"{STORE}/dynamicstore/userdata/", cookies=session.store_cookies())
    return set(d.get("rgOwnedApps") or [])


def store_search(term):
    """The store's search ([(appid, name)], best first) - games and DLC."""
    q = urllib.parse.urlencode({"term": term, "l": "english", "cc": "US"})
    return [(i["id"], i.get("name", "")) for i in get_json(f"{STORE}/api/storesearch/?{q}").get("items") or []]


def free_to_play(appid):
    """Whether the store sells the game as free to play (a game the store no longer lists: False)."""
    d = get_json(f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic").get(str(appid)) or {}
    return bool(d.get("success") and (d.get("data") or {}).get("is_free"))


# --- inventories ----------------------------------------------------------------------------
def tags(desc):
    return {t["category"]: t for t in desc.get("tags", [])}


def _inventory(session, appid, context):
    """[(asset, description)] for one inventory, every page of it."""
    url = f"{COMMUNITY}/inventory/{session.steamid}/{appid}/{context}?l=english&count=2000"
    assets, descs, start = [], {}, None
    while True:
        d = _patient(lambda: get_json(url + (f"&start_assetid={start}" if start else ""), cookies=session.cookies()))
        assets += d.get("assets", [])
        for x in d.get("descriptions", []):
            descs[(x["classid"], x["instanceid"])] = x
        if not d.get("more_items"):
            break
        start = d.get("last_assetid")
        time.sleep(2)
    return [(a, descs[(a["classid"], a["instanceid"])]) for a in assets if (a["classid"], a["instanceid"]) in descs]


def _is_card(desc):
    return tags(desc).get("item_class", {}).get("internal_name") == "item_class_2"


def _goo(desc):
    """(game appid, item type, border) for the gem lookup, which the inventory gives its owner for
    each card, background and emoticon; None for anything that can't be turned into gems."""
    for act in desc.get("owner_actions", []):
        m = re.search(r"GetGooValue\(\s*'[^']*',\s*'[^']*',\s*(\d+),\s*(\d+),\s*(\d+)", act.get("link", ""))
        if m:
            return int(m[1]), int(m[2]), int(m[3])
    return None


def cards_in_inventory(session, stock=None):
    """Every trading card: [{assetid, appid, name, game, hash, foil, marketable, icon, goo}]
    (stock: the Steam inventory as _inventory gave it a moment ago, to save reading it again)."""
    out = []
    for a, x in _inventory(session, *CARDS) if stock is None else stock:
        if not _is_card(x):
            continue
        t = tags(x)
        goo = _goo(x)
        out.append({"assetid": a["assetid"], "appid": int(x["market_fee_app"]), "name": x["name"],
                    "game": t.get("Game", {}).get("localized_tag_name", ""),
                    "hash": x["market_hash_name"], "marketable": bool(x.get("marketable")),
                    "foil": t.get("cardborder", {}).get("internal_name") == "cardborder_1",
                    "icon": x.get("icon_url", ""), "goo": goo})
    return out


def inventories(session):
    """Every inventory on the account that has something in it:
    [{"key": "730/2", "appid", "context", "name", "count"}], biggest first."""
    status, page = request(f"{COMMUNITY}/profiles/{session.steamid}/inventory/?l=english", cookies=session.cookies())
    if status == 429:
        raise HttpError(429)
    m = re.search(r"g_rgAppContextData\s*=\s*(\{.*?\});\s*$", page, re.M)
    if status != 200 or not m:
        raise RuntimeError("Steam didn't show the list of your inventories")
    out = []
    for app in json.loads(m[1]).values():
        contexts = app.get("rgContexts") or {}
        contexts = list(contexts.values()) if isinstance(contexts, dict) else contexts
        for ctx in contexts:
            if ctx.get("asset_count"):
                name = app["name"] if len(contexts) == 1 else f"{app['name']} · {ctx['name']}"
                out.append({"key": f"{app['appid']}/{ctx['id']}", "appid": int(app["appid"]),
                            "context": int(ctx["id"]), "name": name, "count": ctx["asset_count"]})
    return sorted(out, key=lambda i: -i["count"])


def items_in_inventory(session, appid, context, name=""):
    """Everything in one inventory that can go on the market now, cards aside (Card Farm handles
    those). Stacks (e.g. gems) come as one entry with their amount."""
    return sellable_items(_inventory(session, appid, context), appid, context, name)


def sellable_items(stock, appid, context, name=""):
    """Items that can be sold, or turned into gems (backgrounds and emoticons, sellable or not:
    "goo" says how to look up their gems)."""
    out = []
    for a, x in stock:
        steams_own = (appid, context) == CARDS
        goo = _goo(x) if steams_own else None
        if not (x.get("marketable") or goo) or (steams_own and _is_card(x)):
            continue
        out.append({"assetid": a["assetid"], "appid": appid, "context": context, "amount": int(a.get("amount") or 1),
                    "name": x.get("market_name") or x["name"], "hash": x["market_hash_name"],
                    "game": name, "icon": x.get("icon_url", ""), "marketable": bool(x.get("marketable")), "goo": goo,
                    "kind": (tags(x).get("Type") or tags(x).get("item_class") or {}).get("localized_tag_name", "")})
    return out


# --- asking the market -----------------------------------------------------------------------------
# Steam rebuilt the market in late 2026: the old /market/search/render, /mylistings/render and
# /myhistory/render answer 404. Its pages now ask /market/actions (and /market/orderbook) named
# questions, q, with a JSON list of arguments, qp, and this header; the reply is {"data": ...}.
QUERY = {"x-valve-request-type": "queryAction"}
MY_PAGE = 50  # your own lists come 50 at a time; Steam answers 400 to most other sizes


def _query_url(question, *args, page="actions"):
    return f"{COMMUNITY}/market/{page}?" + urllib.parse.urlencode(
        {"q": question, "qp": json.dumps(args, separators=(",", ":"))})


def _answer(d, what):
    """The data of a market answer, or an error: an answer without it must not read as "nothing"."""
    data = d.get("data") if isinstance(d, dict) else None
    if not isinstance(data, dict) or data.get("eResult") != 1:
        raise RuntimeError(f"Steam didn't show {what}")
    return data


def cents(text):
    """A price as Steam writes it ("$1,704.83", "2,--\u20ac", "\u00a5 1,200", "12,50 kr") in hundredths, or
    None when there is no number in it."""
    m = re.search(r"\d[\d.,'\s]*", str(text or "").replace("--", "00"))
    if not m:
        return None
    number = m[0].rstrip(" .,'\u00a0\u202f")
    whole, part = (number[:-3], number[-2:]) if re.search(r"[.,]\d\d$", number) else (number, "00")
    return int(re.sub(r"\D", "", whole) or 0) * 100 + int(part)


def _my_page(session, question, start, what, *args):
    """(entries, how many there are in all) of one page of your own listings, orders or history."""
    d = _answer(_patient(lambda: get_json(_query_url(question, start, MY_PAGE, *args), cookies=session.cookies(),
                                          headers={**QUERY, "Referer": f"{COMMUNITY}/market/"})), what)
    if not isinstance(d.get("rgItems"), list) or d.get("cTotal") is None:
        raise RuntimeError(f"Steam didn't show {what}")
    return d["rgItems"], int(d["cTotal"])


def _all_mine(session, question, what, *args):
    """Every entry of one of your lists. All of them or an error: something missing from the list
    would look sold or filled. A list that changes between two pages is read again."""
    for _ in range(3):
        out, total = _my_page(session, question, 0, what, *args)
        changed = False
        while len(out) < total and not changed:
            time.sleep(2)
            more, now = _my_page(session, question, len(out), what, *args)
            out += more
            changed = not more or now != total
        if not changed and len(out) == total:
            return out
        time.sleep(2)
    raise RuntimeError(f"Steam didn't show all of {what}")


def _my_listings(session, category):
    return _all_mine(session, "QueryMyListings", "your market listings", {"category": category, "bGetAllData": True})


def pending_listings(session):
    """Asset ids listed on the market but still waiting for confirmation in the Steam app. They stay
    in the inventory until confirmed, and Steam refuses to list them a second time."""
    return {str(e["listing"]["asset"]["id"]) for e in _my_listings(session, "pendingconfirmation")
            if e["listing"].get("asset")}


# --- prices -------------------------------------------------------------------------------------
class Prices:
    """Lowest asking prices (by market hash name) and gem values, cached for a few hours. One fetch
    at a time, whichever part of Card Farm asks, to stay gentle with the market."""
    TTL = 6 * 3600
    DOUBT_TTL = 30 * 60   # an answer that looks cut short (no cards at all, fewer than Steam counted) is asked again sooner
    KEEP = 14 * 86400     # prices older than this are dropped from the file (old ones still order "priciest first")
    SAVE_EVERY = 30       # seconds between writes of the file, however many lookups there are
    KINDS = ("cards", "stats", "gems", "sack", "wallet")
    GAP = 4  # seconds between market requests: Steam answers faster runs of them with 429 "too many requests"

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self._last = self._last_page = self._saved = 0.0
        self.session = None  # the farm's sign-in, set by the farm
        saved, now = files.read_json(path, {}, say=lambda text: None), time.time()
        # an entry stamped in the future (a clock that was ahead) isn't kept: it would look fresh until then
        self.cache = {k: v for k, v in (saved if isinstance(saved, dict) else {}).items()
                      if k.split(":")[0] in self.KINDS and isinstance(v, dict) and isinstance(v.get("at"), (int, float))
                      and 0 <= now - v["at"] < self.KEEP}

    def _save(self, now=False):
        if not now and time.time() - self._saved < self.SAVE_EVERY:
            return  # goes out with a later lookup; losing a few cached prices to a crash costs nothing
        self._saved = time.time()
        try:
            files.write_json(self.path, dict(self.cache))
        except OSError:
            pass  # the prices are still in memory

    def _ask(self, url, headers=None):
        """One market request, at least GAP seconds after the previous one (callers hold the lock).
        After "too many requests" the http layer turns requests away for a while (see http.PAUSING)."""
        if http_paused_until(url):
            raise HttpError(429, "", url)
        time.sleep(max(0.0, self._last + self.GAP - time.time()))
        signed = self.session and self.session.signed_in  # signed in, Steam lets the market be asked far more
        extra = {"headers": headers} if headers else {}
        try:
            return _patient(lambda: get_json(url, **extra, **({"cookies": self.session.cookies()} if signed else {})), tries=1)
        finally:
            self._last = time.time()

    SEARCH_PAGE = 100  # the most results Steam gives to one search

    def _search(self, calibrating=False, **ask):
        """One market search: ([{"appid", "hash", "name", "type", "app", "icon", "price", "currency"}], how
        many match in all). "price" is the cheapest listing in hundredths of the currency the search is
        priced in, 0 when nobody sells it, None when it can't be read."""
        with self.lock:
            searched = None if calibrating else self._searched_in()
            d = _answer(self._ask(_query_url("Search", {"start": 0, "count": self.SEARCH_PAGE, **ask}), QUERY),
                        "the market search")
            out = []
            for r in d.get("results") or []:
                a = r.get("asset_description") or {}
                out.append({"appid": int(a.get("appid") or 0), "hash": r["strHash"],
                            "name": a.get("market_name") or a.get("name") or r["strHash"], "type": a.get("type") or "",
                            "app": (r.get("app") or {}).get("strName") or "", "icon": a.get("icon_url") or "",
                            "price": cents(r.get("strMinSellSubtotal")) if r.get("cSellOrders") else 0,
                            "currency": int(r.get("eCurrency") or USD)})
            if searched and any(r["price"] and r["currency"] != searched for r in out):
                # not the currency the wallet's rate was worked out from: forget both, or euros pass for cents
                for key in [k for k in self.cache if k.split(":")[0] in ("wallet", "cards")]:
                    del self.cache[key]
                raise RuntimeError("Steam changed the currency it shows market prices in; looking again soon")
            return out, int(d.get("total_count") or 0)

    def _fresh(self, key, max_age=None):
        hit = self.cache.get(key)
        ttl = min(hit.get("ttl", self.TTL), max_age or self.TTL) if hit else 0
        return hit if hit and 0 <= time.time() - hit["at"] < ttl else None

    def _remember(self, key, value, ttl=None):
        self.cache[key] = {"at": time.time(), "v": value, **({"ttl": ttl} if ttl else {})}
        self._save()
        return value

    WALLET_RETRY = 15 * 60  # a failed refresh keeps the last answer this long before asking Steam again

    def _wallet_key(self):
        s = self.session
        return f"wallet:{s.steamid}" if s and s.signed_in and s.steamid else None

    def known_wallet(self):
        """(currency id, rate) as last found for the signed-in account - no request and no lock, so
        the window can ask any time; (USD, 1.0) signed out; None when it hasn't been found yet."""
        key = self._wallet_key()
        if not key:
            return USD, 1.0
        v = (self.cache.get(key) or {}).get("v")
        return (int(v["currency"]), float(v["rate"])) if v else None

    @property
    def currency(self):
        """The wallet's currency as last found (dollars until then), for showing money."""
        return (self.known_wallet() or (USD, 1.0))[0]

    def wallet(self):
        """(currency id, rate): the signed-in account's Steam wallet currency, and what one US cent
        is worth in it. The market search only knows US dollars, while buying and selling happen in
        the wallet's own currency, so every price from a search goes through local(). Signed out,
        the market shows dollars. Looked up again every few hours; when that fails, the last known
        answer for this account stands (better than taking a euro wallet for dollars) and is asked
        again after WALLET_RETRY. Never found at all, it raises: nothing is priced, bought or sold
        in a currency that's only a guess. May ask Steam: never call it from the window's state."""
        key = self._wallet_key()
        if not key:
            return USD, 1.0
        with self.lock:
            hit = self._fresh(key)
            if hit:
                v = hit["v"]
            else:
                try:
                    v = self._remember(key, wallet_rate(self.session, self))
                except Exception:
                    v = (self.cache.get(key) or {}).get("v")
                    if not v:
                        raise
                    self._remember(key, v, self.WALLET_RETRY)
            return int(v["currency"]), float(v["rate"])

    @staticmethod
    def _convert(usd_cents, currency, rate):
        """US cents in the wallet's hundredths. Nothing for sale (0) stays 0 and None stays None."""
        if usd_cents is None or currency == USD or not usd_cents:
            return usd_cents
        return max(1, round(usd_cents * rate))

    def local(self, usd_cents):
        """A price from the market search (US cents) in the wallet's cents (None and 0 stay as they are)."""
        if usd_cents is None:
            return None
        return self._convert(usd_cents, *self.wallet())

    def local_known(self, usd_cents):
        """local() with the wallet as last found - no request, for the window and other quick reads.
        None while the wallet isn't known yet."""
        w = self.known_wallet()
        return None if usd_cents is None or w is None else self._convert(usd_cents, *w)

    def _keyed(self, key):
        """A cache key for prices in the wallet's currency (dollar ones keep their old keys)."""
        currency = self.wallet()[0]
        return key if currency == USD else f"{key}:c{currency}"

    def _local_all(self, prices, wallet=None):
        currency, rate = wallet or self.wallet()
        if currency == USD:
            return prices
        return {k: self._convert(v, currency, rate) for k, v in prices.items()}

    def game_cards(self, appid):
        """{hash name: lowest price in cents} for every card of a game (normal and foil), in the
        wallet's currency (cached as the search gives them, in US cents)."""
        with self.lock:
            return self._local_all(self._game_cards_usd(appid))

    def _game_cards_usd(self, appid):
        key = f"cards:{appid}"
        with self.lock:
            if self._fresh(key):
                return self.cache[key]["v"]
            prices, start, total, counted = {}, 0, 1, 0
            while start < total:
                found, total = self._search(appid=753, start=start, filters={"Game": [f"app_{appid}"], "item_class": ["item_class_2"]})
                prices.update({r["hash"]: r["price"] for r in found if r["price"] is not None})
                counted, start = max(counted, total), start + len(found)
                if not found:
                    break
            # Steam now and then answers a search with nothing, or stops short: cards missing from
            # the list would look like cards nobody sells, so such an answer is only trusted briefly
            return self._remember(key, prices, self.DOUBT_TTL if len(prices) < max(counted, 1) else None)

    def complete(self, appid):
        """Whether the last game_cards answer for this game had every card Steam counted."""
        hit = self.cache.get(f"cards:{appid}")
        return not (hit and hit.get("ttl"))

    def known_cards(self, appid):
        """game_cards from the cache only (None when it hasn't been looked up lately, or the wallet
        isn't known yet): no request and no lock, so the window's state can use it."""
        hit, w = self._fresh(f"cards:{appid}"), self.known_wallet()
        return self._local_all(hit["v"], w) if hit and w else None

    def item(self, appid, hash_name):
        """Lowest asking price in cents for any market item, or None when nobody sells it."""
        return self.item_stats(appid, hash_name)["lowest"]

    def item_stats(self, appid, hash_name, lowest=True, max_age=None):
        """{"lowest": cheapest asking price, "median": median sale price over the last 24 h, "volume":
        sales in the last 24 h} in cents. The sales come from the signed-in price history, the asking
        price from the item's order book. lowest=False skips the order book (its "lowest" is then None). max_age: an answer
        older than this many seconds is looked up again (price alerts want fresher ones)."""
        with self.lock:
            key = self._keyed(f"stats:{appid}:{hash_name}:{int(lowest)}")
            if self._fresh(key, max_age):
                return self.cache[key]["v"]
            q = urllib.parse.urlencode({"appid": appid, "currency": self.wallet()[0], "market_hash_name": hash_name})
            stats = recent_sales(self._ask(f"{COMMUNITY}/market/pricehistory/?{q}").get("prices") or [])
            stats["lowest"] = None
            if lowest:
                stats["lowest"] = self._lowest(appid, hash_name)
            # sold today yet nobody listing one: more likely a search that came back empty
            doubt = lowest and stats["lowest"] is None and stats.get("volume")
            return self._remember(key, stats, self.DOUBT_TTL if doubt else None)

    def _lowest(self, appid, hash_name):
        """The cheapest asking price for exactly this item in the wallet's cents, from its order book,
        or None when nobody sells it. (The search won't do: it shows one wear of a skin for them all.)"""
        d = self._ask(_query_url("Load", appid, hash_name, page="orderbook"), QUERY).get("data") or {}
        book = d.get("data") if d.get("success") else None
        if not book or not book.get("amtMinSellOrder"):
            return None
        price, currency = int(book["amtMinSellOrder"]), int(book.get("eCurrency") or USD)
        if currency == self.wallet()[0]:
            return price
        if currency != USD or self._searched_in() != USD:
            raise RuntimeError(f"Steam gave a price in {currency_code(currency)}, which isn't your wallet's currency")
        return self.local(price)

    def _searched_in(self):
        """The currency the market search is priced in (see wallet_rate)."""
        self.wallet()
        s = self.session
        hit = self.cache.get(f"wallet:{s.steamid}") if s and s.signed_in and s.steamid else None
        return int(((hit or {}).get("v") or {}).get("search") or USD)

    def _sack_searched(self):
        """(price, currency) of the cheapest sack of gems as the market search gives it."""
        found, _ = self._search(calibrating=True, appid=753, count=10, strQuery=SACK.partition("-")[2],
                                filters={"Game": ["app_753"]})
        return next(((r["price"], r["currency"]) for r in found if r["hash"] == SACK), (None, None))

    def gems(self, appid, item_type=None, foil=False):
        """Gems for one card. Without the inventory's exact item type, the cheapest item of the
        game's set is its card (backgrounds and emoticons are worth more)."""
        key = f"gems:{appid}:{item_type}:{int(foil)}"
        with self.lock:
            if self._fresh(key):
                return self.cache[key]["v"]
            types = [item_type] if item_type is not None else range(1, 25)
            vals = []
            for t in types:
                d = self._ask(f"{COMMUNITY}/auction/ajaxgetgoovalueforitemtype/"
                              f"?appid={appid}&item_type={t}&border_color={int(foil)}")
                if int(d.get("goo_value") or 0):
                    vals.append(int(d["goo_value"]))
            return self._remember(key, min(vals) if vals else 0)

    def gem_sack(self):
        """Cents a 1,000-gem sack sells for."""
        with self.lock:
            key = self._keyed("sack")
            if self._fresh(key):
                return self.cache[key]["v"]
            stats = self.item_stats(753, SACK)
            price = stats["lowest"] or stats["median"]
            if not price:  # an empty answer isn't a price: the last one known, or say so
                price = (self.cache.get(key) or {}).get("v")
                if not price:
                    raise RuntimeError("Steam didn't give a price for a sack of gems")
                return price
            return self._remember(key, price)


def recent_sales(points, hours=24, now=None):
    """{"median", "volume"} of the last day from Steam's price history points
    [["Nov 04 2026 12: +0", 0.68, "277"], ...] (hourly lately; times in UTC)."""
    now = now or time.time()
    recent = []
    for when, price, count in points:
        stamp = calendar.timegm(time.strptime(when.split(":")[0], "%b %d %Y %H"))
        if now - stamp <= hours * 3600:
            recent.append((round(float(price) * 100), int(str(count).replace(",", ""))))
    volume = sum(n for _, n in recent)
    median, seen = None, 0
    for price, n in sorted(recent):  # the price at the middle sale
        seen += n
        if seen * 2 >= volume:
            median = price
            break
    return {"median": median if volume else None, "volume": volume}


def _patient(call, tries=6):
    """Wait out "too many requests" (a minute at a time, `tries` in all; the http layer says when the
    pause starts) and Steam's passing server errors (a few seconds, three tries)."""
    hiccups = waits = 0
    while True:
        try:
            return call()
        except HttpError as e:
            if e.status in (500, 502, 503) and hiccups < 2:
                hiccups += 1
                time.sleep(5)
                continue
            if e.status != 429 or waits >= tries - 1:
                raise
            waits += 1
            time.sleep(60)


# --- actions ---------------------------------------------------------------------------------------
ALREADY_LISTED = "pending confirmation"  # in Steam's refusal when a listing already waits for the app


def sell(session, assetid, receive_cents, appid=753, context=6, amount=1):
    """List an item (receive_cents each); Steam then wants a confirmation in the mobile app."""
    r = post_json(f"{COMMUNITY}/market/sellitem/",
                  {"sessionid": session.sessionid, "appid": appid, "contextid": context, "assetid": assetid,
                   "amount": amount, "price": receive_cents}, cookies=session.cookies(),
                  headers={"Referer": f"{COMMUNITY}/profiles/{session.steamid}/inventory/",
                           "Origin": COMMUNITY})
    if not r.get("success"):
        raise RuntimeError(r.get("message") or "Steam refused the listing")
    return r


def grind(session, appid, assetid, gems):
    r = post_json(f"{COMMUNITY}/profiles/{session.steamid}/ajaxgrindintogoo/",
                  {"sessionid": session.sessionid, "appid": appid, "contextid": 6, "assetid": assetid,
                   "goo_value_expected": gems}, cookies=session.cookies(),
                  headers={"Referer": f"{COMMUNITY}/profiles/{session.steamid}/inventory/",
                           "Origin": COMMUNITY})
    if r.get("success") != 1:
        raise RuntimeError(r.get("message") or f"Steam refused (code {r.get('success')})")
    return int(r.get("goo_value_received") or gems)


# --- your market: listings and sales ----------------------------------------------------------
def my_listings(session):
    """Every active listing: [{listingid, assetid, appid, context, hash, name, game, icon, receive,
    buyer, created, classid, instanceid}]. Ones still waiting for the phone are left out."""
    out = []
    for e in _my_listings(session, "active"):
        l, x = e["listing"], e.get("description") or {}
        a, price, fee = l.get("asset") or {}, int(l.get("price") or 0), int(l.get("fee") or 0)
        out.append({"listingid": str(l["listingid"]), "assetid": str(a.get("id")), "appid": int(a.get("appid") or 0),
                    "context": int(a.get("contextid") or 0), "hash": x.get("market_hash_name", ""),
                    "name": x.get("market_name") or x.get("name", ""), "game": x.get("type", ""),
                    "icon": x.get("icon_url", ""), "classid": str(a.get("classid", "")),
                    "instanceid": str(a.get("instanceid", "")), "receive": price, "buyer": price + fee,
                    "created": int(l.get("time_created") or 0)})
    return out


def remove_listing(session, listingid):
    """Cancel one listing; the item goes back to the inventory."""
    url = f"{COMMUNITY}/market/removelisting/{listingid}"
    status, body = request(url, data={"sessionid": session.sessionid}, cookies=session.cookies(),
                           headers={"Referer": f"{COMMUNITY}/market/", "Origin": COMMUNITY})
    if status != 200:
        raise HttpError(status, body[:300], url)


def parse_sales(entries):
    """Sold items in one page of market history: [{at, listingid, name, hash, appid, received}]."""
    out = []
    for e in entries:
        if e.get("event_type") != 3:  # 3: one of yours sold
            continue
        listing, x = e.get("listing") or {}, e.get("description") or {}
        out.append({"at": int(e["time_event"]), "listingid": str(listing.get("listingid")),
                    "name": x.get("market_name") or x.get("name", "?"), "hash": x.get("market_hash_name", ""),
                    "game": x.get("type", ""), "appid": int(x.get("market_fee_app") or (listing.get("asset") or {}).get("appid") or 0),
                    "received": int((e.get("purchase") or {}).get("received_amount") or 0)})
    return out


def sales_since(session, since, most=500):
    """Your sales newer than `since` (newest first), at most `most` events back."""
    out, start = [], 0
    while start < most:
        entries, total = _my_page(session, "QueryMyHistory", start, "your market history")
        out += [s for s in parse_sales(entries) if s["at"] > since]
        start += len(entries)
        if not entries or min(int(e["time_event"]) for e in entries) <= since or start >= total:
            break
        time.sleep(2)
    return out


# --- gems and boosters ----------------------------------------------------------------------
def gem_stock(session):
    """{'gems': loose gems, 'gems_id': their asset id, 'sacks': sacks, 'sack_ids': [asset ids],
    'sack_amounts': [sacks in each of those stacks]}"""
    out = {"gems": 0, "gems_id": None, "sacks": 0, "sack_ids": [], "sack_amounts": []}
    for a, x in _inventory(session, *CARDS):
        if x.get("market_hash_name") == "753-Sack of Gems":
            out["sacks"] += int(a.get("amount") or 1)
            out["sack_ids"].append(a["assetid"])
            out["sack_amounts"].append(int(a.get("amount") or 1))
        elif x.get("market_hash_name") == "753-Gems" or x.get("name") == "Gems":
            out["gems"] += int(a.get("amount") or 0)
            out["gems_id"] = out["gems_id"] or a["assetid"]
    return out


def pack_gems(session, gems_assetid, sacks, unpack=False):
    """Turn sacks x 1,000 loose gems into sacks of gems, or (unpack, with a sack's asset id) back."""
    size_in, size_out = (1000, 1) if unpack else (1, 1000)
    r = post_json(f"{COMMUNITY}/profiles/{session.steamid}/ajaxexchangegoo/",
                  {"sessionid": session.sessionid, "appid": 753, "assetid": gems_assetid, "goo_denomination_in": size_in,
                   "goo_amount_in": sacks * 1000 // size_in, "goo_denomination_out": size_out,
                   "goo_amount_out_expected": sacks * 1000 // size_out},
                  cookies=session.cookies(), headers={"Referer": f"{COMMUNITY}/profiles/{session.steamid}/inventory/",
                                                      "Origin": COMMUNITY})
    if r.get("success") != 1:
        raise RuntimeError(f"Steam didn't {'unpack' if unpack else 'pack'} the gems"
                           + (" (not enough of them)" if r.get("success") == 78 else ""))


def parse_booster_page(page):
    """(boosters you can make [{appid, name, series, gems, unavailable, available_at}], tradable gems)"""
    m = re.search(r"CBoosterCreatorPage\.Init\(\s*(\[.*?\])\s*,\s*parseFloat\(\s*\"([\d.]+)\"\s*\)\s*,\s*"
                  r"parseFloat\(\s*\"([\d.]+)\"\s*\)", page, re.S)
    if not m:
        raise RuntimeError("Steam didn't show the booster pack creator")
    boosters = [{"appid": int(b["appid"]), "name": b["name"], "series": int(b.get("series") or 1), "gems": int(b["price"]),
                 "unavailable": bool(b.get("unavailable")), "available_at": b.get("available_at_time") or ""}
                for b in json.loads(m[1])]
    return boosters, int(float(m[3]))


def booster_options(session):
    url = f"{COMMUNITY}/tradingcards/boostercreator/?l=english"
    status, page = request(url, cookies=session.cookies())
    if status != 200:
        raise HttpError(status, page[:300], url)
    return parse_booster_page(page)


def create_booster(session, appid, series=1):
    """Spend gems on a booster pack, from tradable gems only so the pack can be sold."""
    r = post_json(f"{COMMUNITY}/tradingcards/ajaxcreatebooster/",
                  {"sessionid": session.sessionid, "appid": appid, "series": series, "tradability_preference": 1},
                  cookies=session.cookies(), headers={"Referer": f"{COMMUNITY}/tradingcards/boostercreator/",
                                                      "Origin": COMMUNITY})
    if not r.get("purchase_result"):
        raise RuntimeError(r.get("message") or f"Steam didn't make the booster pack (its answer: {json.dumps(r)[:120]})")
    return r


# --- finishing badges -----------------------------------------------------------------------------
def parse_set_page(page):
    """{'level', 'cards': [{'name', 'owned'}]} from a game's card set page."""
    level = re.search(r"Level (\d+)[^<]*?- \d+ of \d+ cards collected", page)
    cards = []
    for chunk in page.split('class="badge_card_set_card ')[1:]:
        qty = re.search(r'badge_card_set_text_qty">\((\d+)\)', chunk)
        title = re.search(r'badge_card_set_title[^"]*">\s*(?:<span[^>]*>[^<]*</span>)?\s*([^<]+?)\s*<', chunk, re.S)
        owned = 0 if chunk.startswith("unowned") else int(qty[1]) if qty else 1
        cards.append({"name": html.unescape(title[1]) if title else "?", "owned": owned})
    return {"level": int(level[1]) if level else 0, "cards": cards}


def card_set(session, appid):
    url = f"{COMMUNITY}/profiles/{session.steamid}/gamecards/{appid}/?l=english"
    status, page = request(url, cookies=session.cookies())
    if status != 200:
        raise HttpError(status, page[:300], url)
    return parse_set_page(page)


def _ssr_queries(page):
    """The data queries a market item's page was rendered from (Steam's page carries them as JSON in
    a valve-ssr-data script): [(query key, data)]."""
    m = re.search(r'<script[^>]*id="valve-ssr-data"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise RuntimeError("Steam's market page didn't have its listings in it")
    queries = json.loads(json.loads(m[1])["renderContext"]["queryData"]).get("queries", [])
    return [(q.get("queryKey") or [""], (q.get("state") or {}).get("data")) for q in queries]


def _listings(queries):
    """Every listing on the page (Steam's own JSON for each), cheapest first not guaranteed."""
    out = []
    for key, data in queries:
        if key[0] == "market_item_search" and isinstance(data, dict):
            for p in data.get("pages", []):
                out += p.get("listings", [])
    return out


def parse_listing_page(page, currency=USD):
    """[(listingid, buyer price)] for sale on a market item's page, cheapest first, leaving out
    your own. Only listings priced in your wallet's currency: the others' prices are in theirs."""
    out = [(str(l["listingid"]), int(l["unPrice"]) + int(l["unFee"])) for l in _listings(_ssr_queries(page))
           if not l.get("bMine") and l.get("eCurrency") == currency]
    return sorted(out, key=lambda x: x[1])


def parse_order_book(page):
    """{"sell": [[buyer price, how many are listed at it], ...] cheapest first, without your own
    listings; "listed": how many in all; "wallet": your Steam wallet in cents; "currency": the
    wallet's currency (None when the page doesn't say)} from a market item's page. The page carries
    the whole order book, not just the listings it shows, priced in the viewer's currency: a book in
    any other currency counts as empty."""
    queries = _ssr_queries(page)
    book = next((d for k, d in queries if k[0] == "market" and len(k) > 1 and k[1] == "orderbook" and isinstance(d, dict)), None)
    if book is None:
        raise RuntimeError("Steam's market page didn't have its order book in it")
    wallet = next((d for k, d in queries if k[0] == "CurrentUserWalletDetails" and isinstance(d, dict)), None)
    currency = int(wallet["currency_code"]) if wallet and wallet.get("currency_code") else None
    sell = {}
    if book.get("eCurrency") == (currency or USD):
        flat = book.get("rgCompactSellOrders") or []
        for price, count in zip(flat[::2], flat[1::2]):
            sell[int(price)] = sell.get(int(price), 0) + int(count)
    for l in _listings(queries):  # your own listings are in the book too, and you can't buy them
        price = int(l["unPrice"]) + int(l["unFee"])
        if l.get("bMine") and sell.get(price):
            sell[price] -= 1
    return {"sell": [[p, n] for p, n in sorted(sell.items()) if n > 0], "listed": sum(sell.values()),
            "wallet": int(wallet["balance"]) if currency and wallet.get("has_wallet") else None, "currency": currency}


def wallet_rate(session, prices):
    """{"currency", "rate"}: the wallet's currency, from a market page (the one for a sack of gems,
    which always has sellers), and what a US cent is worth in it: the sack's cheapest listing in the
    wallet's currency over the same listing's price in the market search, which is in US cents. Should
    the search be priced in another currency ("search"), the rate is from that one; 1 when it's the wallet's."""
    book = parse_order_book(market_page(session, prices, SACK))
    currency = book["currency"]
    if not currency:
        raise RuntimeError("Steam's market page didn't say which currency your wallet is in")
    if currency == USD:
        return {"currency": USD, "rate": 1.0}
    usd, searched = prices._sack_searched()
    if searched == currency:
        return {"currency": currency, "rate": 1.0, "search": searched}
    here = book["sell"][0][0] if book["sell"] else None
    if not usd or not here:
        raise RuntimeError(f"couldn't work out what a dollar is in {currency_code(currency)} from the market")
    return {"currency": currency, "rate": here / usd, "search": searched}


PAGE_GAP = 6  # seconds between market item pages, a little gentler than other market lookups


def market_page(session, prices, hash_name, appid=753, tries=6):
    """A market item's page, paced with the other market lookups and further apart from each other."""
    url = f"{COMMUNITY}/market/listings/{appid}/{urllib.parse.quote(hash_name)}"

    def fetch():
        time.sleep(max(0.0, prices._last + prices.GAP - time.time(), prices._last_page + PAGE_GAP - time.time()))
        try:
            # these pages answer "too many requests" to anything calling itself Firefox without
            # sending everything else Firefox sends; curl as itself gets the page
            status, page = request(url, cookies=session.cookies(), ua=None)
        finally:
            prices._last = prices._last_page = time.time()
        if status == 400:  # the market page turns some requests away for a moment
            raise HttpError(502, page[:300], url)
        if status != 200:
            raise HttpError(status, page[:300], url)
        return page
    with prices.lock:
        return _patient(fetch, tries=tries)


def cheapest_listing(session, prices, hash_name, appid=753):
    """What the cheapest listing someone else has up costs a buyer (cents), or None."""
    currency = prices.wallet()[0]
    found = parse_listing_page(market_page(session, prices, hash_name, appid), currency)
    return found[0][1] if found else None


def order_book(session, prices, hash_name, appid=753, tries=6):
    return parse_order_book(market_page(session, prices, hash_name, appid, tries))


def create_buy_order(session, hash_name, price_each, quantity=1, appid=753, confirmation="0", currency=USD):
    """Steam's market buys through buy orders: one at (or above) the cheapest listing's price fills
    straight away. price_each is in the wallet's currency, which `currency` names. Returns
    {"orderid"} or, when Steam wants it confirmed in the app, {"confirm"}."""
    r = post_json(f"{COMMUNITY}/market/createbuyorder/",
                  {"sessionid": session.sessionid, "currency": currency, "appid": appid, "market_hash_name": hash_name,
                   "price_total": price_each * quantity, "tradefee_tax": 0, "quantity": quantity, "first_name": "",
                   "last_name": "", "billing_address": "", "billing_address_two": "", "billing_country": "",
                   "billing_city": "", "billing_state": "", "billing_postal_code": "", "confirmation": confirmation,
                   "save_my_address": 0},
                  cookies=session.cookies(), headers={"Referer": f"{COMMUNITY}/market/listings/{appid}/{urllib.parse.quote(hash_name)}",
                                                      "Origin": COMMUNITY})
    if r.get("success") == 1 and r.get("buy_orderid"):
        return {"orderid": str(r["buy_orderid"])}
    if r.get("need_confirmation"):
        return {"confirm": str(r["confirmation"]["confirmation_id"])}
    raise RuntimeError(r.get("message") or "Steam didn't take the buy order")


def buy_order_status(session, orderid, hash_name="", appid=753):
    """{"active", "purchased", "quantity", "quantity_remaining"} for one of your buy orders. Asked
    without the item's market page as the Referer, Steam answers 400 whatever the order's state."""
    page = f"{COMMUNITY}/market/listings/{appid}/{urllib.parse.quote(hash_name)}" if hash_name else f"{COMMUNITY}/market/"
    return get_json(f"{COMMUNITY}/market/getbuyorderstatus/?sessionid={session.sessionid}&buy_orderid={orderid}",
                    cookies=session.cookies(), headers={"Referer": page})


def buy_orders(session):
    """Your buy orders still waiting on the market: {orderid: quantity still wanted}. Every one of
    them or an error: an order missing from the answer would look filled."""
    return {str(e["order"]["buy_orderid"]): int(e["order"]["quantity_remaining"])
            for e in _all_mine(session, "QueryMyBuyOrders", "your buy orders", True)}


def open_buy_orders(session):
    """Ids of your buy orders still waiting on the market."""
    return set(buy_orders(session))


def cancel_buy_order(session, orderid):
    r = post_json(f"{COMMUNITY}/market/cancelbuyorder/", {"sessionid": session.sessionid, "buy_orderid": orderid},
                  cookies=session.cookies(), headers={"Referer": f"{COMMUNITY}/market/", "Origin": COMMUNITY})
    if not r.get("success"):
        raise RuntimeError(r.get("error") or "Steam didn't cancel the buy order")


def craft_badge(session, appid, series=1):
    r = post_json(f"{COMMUNITY}/profiles/{session.steamid}/ajaxcraftbadge/",
                  {"appid": appid, "series": series, "border_color": 0, "levels": 1, "sessionid": session.sessionid},
                  cookies=session.cookies(), headers={"Referer": f"{COMMUNITY}/profiles/{session.steamid}/gamecards/{appid}/",
                                                     "Origin": COMMUNITY})
    if not r.get("success"):
        raise RuntimeError(r.get("message") or "Steam didn't craft the badge")
    return r


# --- your Steam level ---------------------------------------------------------------------------
def player_badges(session):
    """{"level", "xp_to_next", "badges": {appid: level of its normal (not foil) game badge}}"""
    session.cookies()  # renews the access token when it's due
    q = urllib.parse.urlencode({"access_token": session.access_token, "steamid": session.steamid})
    r = get_json(f"https://api.steampowered.com/IPlayerService/GetBadges/v1/?{q}").get("response", {})
    badges = {int(b["appid"]): int(b.get("level", 0)) for b in r.get("badges", [])
              if b.get("appid") and not b.get("border_color")}
    return {"level": int(r.get("player_level", 0)), "xp": int(r.get("player_xp", 0)),
            "xp_to_next": int(r.get("player_xp_needed_to_level_up", 0)), "badges": badges}


CARDS_ONLY = {"item_class": ["item_class_2"], "cardborder": ["cardborder_0"]}  # trading cards, not foil
BY_PRICE, UPWARDS = 3, 1  # the search's sort and direction codes


def _card_game(r):
    """(appid, name) of the game a card in the market search belongs to, or None."""
    m = re.match(r"(\d+)-", r["hash"])
    return (int(m[1]), r["type"].removesuffix(" Trading Card")) if m else None


def cheapest_cards(prices, pages):
    """The market's cheapest trading cards (normal, not foil), cheapest first, 10 to a page: [(appid, hash, cents, game)]."""
    out, start = [], 0
    while start < pages * 10:
        found, _ = prices._search(appid=753, start=start, count=min(prices.SEARCH_PAGE, pages * 10 - start),
                                  sort=BY_PRICE, direction=UPWARDS, filters=CARDS_ONLY)
        for r in found:
            game = _card_game(r)
            if game and r["price"] and "(Foil" not in r["hash"]:
                out.append((game[0], r["hash"], prices.local(r["price"]), game[1]))
        if not found:
            break
        start += len(found)
    return out


def search_card_games(prices, text, pages=2):
    """Games with trading cards whose name matches `text`, by the market's search (it matches the
    game as well as the card names): [{"appid", "game", "cheapest"}] in the market's order."""
    games = {}
    for r in prices._search(appid=753, count=min(prices.SEARCH_PAGE, pages * 10), strQuery=text, filters=CARDS_ONLY)[0]:
        game = _card_game(r)
        if not game or not r["price"]:
            continue
        price = prices.local(r["price"])
        g = games.setdefault(game[0], {"appid": game[0], "game": game[1], "cheapest": price})
        g["cheapest"] = min(g["cheapest"], price)
    return list(games.values())


# --- booster packs you have -----------------------------------------------------------------------
def boosters_held(session):
    """Booster packs in the inventory: [{assetid, appid (the game), name, game, hash, icon, marketable}]"""
    out = []
    for a, x in _inventory(session, *CARDS):
        if tags(x).get("item_class", {}).get("internal_name") == "item_class_5":
            out.append({"assetid": a["assetid"], "appid": int(x.get("market_fee_app") or 0), "name": x.get("name", ""),
                        "game": tags(x).get("Game", {}).get("localized_tag_name", ""), "hash": x.get("market_hash_name", ""),
                        "icon": x.get("icon_url", ""), "marketable": bool(x.get("marketable"))})
    return out


def unpack_booster(session, appid, assetid):
    """Open a booster pack; returns the cards' names (3, sometimes one of them foil)."""
    r = post_json(f"{COMMUNITY}/profiles/{session.steamid}/ajaxunpackbooster/",
                  {"appid": appid, "communityitemid": assetid, "sessionid": session.sessionid}, cookies=session.cookies(),
                  headers={"Referer": f"{COMMUNITY}/profiles/{session.steamid}/inventory/", "Origin": COMMUNITY})
    items = r.get("rgItems") or []
    if not items:
        raise RuntimeError(r.get("message") or f"Steam didn't open the pack (its answer: {json.dumps(r)[:120]})")
    return [i.get("name", "?") + (" (foil)" if i.get("foil") else "") for i in items]


# --- Steam sales: the Discovery Queue and the free sticker ------------------------------------------
STORE = "https://store.steampowered.com"


def sale_status(session):
    """{"sale": whether a Steam sale with rewards is on, "can_claim": the free sticker can be claimed
    now, "next_claim": when it can be next (0: unknown), "queue_task": the sale's Discovery Queue
    count when Steam gives one}. Between sales Steam answers both questions with nothing."""
    q = urllib.parse.urlencode({"access_token": session.store_token(), "input_json": json.dumps({"language": "english"})})
    claim = get_json(f"https://api.steampowered.com/ISaleItemRewardsService/CanClaimItem/v1/?{q}").get("response") or {}
    settings = get_json(f"{STORE}/explore/discoveryqueuesettings/0", cookies=session.store_cookies())
    task = settings.get("nSaleTaskCompleted")
    return {"sale": bool(claim) or task is not None, "can_claim": bool(claim.get("can_claim")),
            "next_claim": int(claim.get("next_claim_time") or 0), "queue_task": task}


def explore_queue(session, pause=1.0):
    """Go through one new Discovery Queue the way the store does when you press "next" on each
    game; returns how many games it held."""
    cookies = session.store_cookies()
    d = post_json(f"{STORE}/explore/generatenewdiscoveryqueue", {"sessionid": session.sessionid, "queuetype": 0},
                  cookies=cookies, headers={"Referer": f"{STORE}/explore/", "Origin": STORE})
    queue = [int(a["appid"] if isinstance(a, dict) else a) for a in d.get("queue") or []]
    if not queue:
        raise RuntimeError("Steam didn't make a Discovery Queue")
    for appid in queue:
        url = f"{STORE}/app/{appid}"
        status, body = request(url, data={"sessionid": session.sessionid, "appid_to_clear_from_queue": appid},
                               cookies=cookies, headers={"Referer": f"{STORE}/explore/", "Origin": STORE})
        if status != 200:
            raise HttpError(status, body[:300], url)
        time.sleep(pause)
    return len(queue)


def claim_sticker(session):
    """Claim the sale's free item; returns its name (or None when Steam doesn't say)."""
    url = f"https://api.steampowered.com/ISaleItemRewardsService/ClaimItem/v1/?access_token={session.store_token()}"
    r = post_json(url, {"input_json": json.dumps({"language": "english"})}).get("response") or {}
    item = r.get("reward_item") or {}
    if not item and not r.get("next_claim_time"):
        raise RuntimeError("Steam didn't hand out the sticker")
    return (item.get("community_item_data") or {}).get("item_title") or item.get("item_title") or None


# --- any market item, for price alerts -----------------------------------------------------------
def search_market(prices, text):
    """Market items whose name matches `text`, in any game: [{"appid", "hash", "name", "game", "icon",
    "price"}] (the market's own order, 10 at most)."""
    return [{"appid": r["appid"], "hash": r["hash"], "name": r["name"], "game": r["app"], "icon": r["icon"],
             "price": prices.local(r["price"])} for r in prices._search(count=10, strQuery=text)[0] if r["appid"]]


# --- redeeming product keys -------------------------------------------------------------------------
def redeem_key(session, key):
    """Add a product key to the account. Returns {"code": Steam's result (0: added), "names": what the
    key holds (Steam names it when it's added, and when you own it already)}."""
    r = post_json(f"{STORE}/account/ajaxregisterkey/", {"product_key": key, "sessionid": session.sessionid},
                  cookies=session.store_cookies(), headers={"Referer": f"{STORE}/account/registerkey", "Origin": STORE})
    items = ((r.get("purchase_receipt_info") or {}).get("line_items")) or []
    names = [html.unescape(i["line_item_description"]) for i in items if i.get("line_item_description")]   # it comes as "Road &amp; Track"
    code = 0 if r.get("success") == 1 else int(r.get("purchase_result_details") or -1)
    return {"code": code, "names": names}
