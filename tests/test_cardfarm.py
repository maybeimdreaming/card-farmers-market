import base64
import hashlib
import json
import os
import pathlib
import sys
import threading
import time
import urllib.parse

import pytest

from cardfarm import api, extras, farm as farm_mod, idler, market as market_mod, power, qr, rules, steam

HERE = pathlib.Path(__file__).parent
WALLET_RATE = steam.wallet_rate


@pytest.fixture(autouse=True)
def dollar_wallet(monkeypatch):
    """Signed-in tests run with a US dollar wallet, without asking Steam which currency it's in."""
    monkeypatch.setattr(steam, "wallet_rate", lambda session, prices: {"currency": 1, "rate": 1.0})


# --- rules ---------------------------------------------------------------------------------
def card(**kw):
    return dict({"assetid": "1", "appid": 10, "name": "Hero", "game": "Game", "hash": "10-Hero",
                 "foil": False, "marketable": True, "icon": "", "goo": None}, **kw)


S = dict(rules.DEFAULTS)


def test_received_matches_steam_fees():
    # what a buyer pays -> what the seller gets
    assert [rules.received(c) for c in (3, 10, 18, 92, 115)] == [1, 8, 16, 80, 100]
    # 22c can't be hit exactly: the seller gets 19c and buyers see 21c
    assert rules.received(22) == 19 and rules.buyer_pays(19) == 21


def test_sells_when_the_market_beats_gems():
    action, d = rules.decide(card(), 18, 80, 70, S)
    assert action == "sell" and d["buyer"] == 18 and d["receive"] == 16


def test_gems_when_nobody_sells_or_too_cheap():
    assert rules.decide(card(), None, 20, 70, S)[0] == "gems"
    assert rules.decide(card(), 2, 20, 70, S)[0] == "gems"       # under min_sell_cents
    rich_gems = rules.decide(card(), 4, 2000, 70, S)              # 2000 gems are worth more than 2c
    assert rich_gems[0] == "gems" and rich_gems[1]["receive"] == 2  # the page can still show a sale


def test_keep_rules():
    assert rules.decide(card(appid=7), 50, 20, 70, dict(S, never_touch=[7]))[0] == "keep"
    assert rules.decide(card(foil=True), 90, 20, 70, dict(S, foils="keep"))[0] == "keep"
    assert rules.decide(card(), None, 0, 70, S)[0] == "keep"


def test_undercut_by_a_cent():
    assert rules.decide(card(), 18, 0, 70, dict(S, pricing="undercut"))[1]["buyer"] == 17


def test_settings_are_cleaned():
    assert rules.clean({"sell": "auto", "gems": "maybe", "games_at_once": 99, "bogus": 1,
                        "never_touch": ["5", 5, 6]}) == {"sell": "auto", "never_touch": [5, 6]}
    assert rules.clean({"items_inventories": ["730/2", "nope", "440/2"], "items_new": "auto"}) == \
        {"items_inventories": ["440/2", "730/2"], "items_new": "auto"}


def test_items_are_left_alone_by_default():
    assert rules.DEFAULTS["items_new"] == "off" and rules.DEFAULTS["items_inventories"] == []


def test_item_rules():
    item = {"hash": "Case", "name": "Case"}
    st = lambda lowest, median=None, volume=5: {"lowest": lowest, "median": median, "volume": volume}
    assert rules.decide_item(item, st(119), S) == ("sell", {"buyer": 119, "receive": 104, "volume": 5, "median": None})
    assert rules.decide_item(item, st(4), S)[0] == "keep"              # under items_min_cents
    assert rules.decide_item(item, st(None), S)[0] == "keep"           # nobody sells one
    assert rules.decide_item(item, st(119), dict(S, items_keep=["Case"]))[0] == "keep"
    assert rules.decide_item(item, st(119, volume=0), S)[0] == "keep"  # nobody bought one lately
    assert rules.decide_item(item, st(119, median=80), S)[1]["buyer"] == 80   # sales went for less than the ask


# --- badges page ---------------------------------------------------------------------------------
def test_badges_page():
    page = (HERE / "badges_page.html").read_text()
    assert steam.parse_badges(page) == [
        {"appid": 440, "name": "Team & Fortress", "drops": 3, "earned": 4},
        {"appid": 620, "name": "Portal Two", "drops": 1, "earned": 1},
        {"appid": 730, "name": "Strike", "drops": 0, "earned": 0},
    ]
    assert steam.page_count(page) == 2


# --- QR -----------------------------------------------------------------------------------------
def test_qr_shape():
    m = qr.matrix("https://s.team/q/1/2625894210510258091")
    assert len(m) == 29 and all(len(r) == 29 for r in m)  # version 3
    finder = [r[:7] for r in m[:7]]
    assert finder[0] == [True] * 7 and finder[1] == [True] + [False] * 5 + [True]
    assert qr.svg("hi").startswith("<svg")


def test_qr_unchanged():
    # these exact codes were read back correctly by zbar; any change to the encoder must be re-checked
    def digest(text):
        return hashlib.sha256("".join("1" if d else "0" for r in qr.matrix(text) for d in r).encode()).hexdigest()[:16]
    assert digest("hi") == HI and digest("y" * 100) == LONG


HI = "69f439bee9c38226"
LONG = "058cebbfc8fda720"


# --- the window's requests ------------------------------------------------------------------------
class PageFarm:
    def __init__(self):
        self.settings = {}
        self.decided = None

    def snapshot(self):
        return {"ok": True}

    def update_settings(self, patch):
        self.settings.update(patch)

    def decide_review(self, ids, action, items=False):
        self.decided = (ids, action, items)


def test_page_and_state():
    status, kind, body = api.answer(PageFarm(), "GET", "/", b"")
    assert status == 200 and kind.startswith("text/html") and b"Card Farm" in body
    assert api.answer(PageFarm(), "GET", "/api/state", b"")[2] == b'{"ok": true}'
    assert api.answer(PageFarm(), "GET", "/nope", b"")[0] == 404


def test_actions():
    f = PageFarm()
    assert api.answer(f, "POST", "/api/settings", b'{"sell": "off"}')[0] == 200 and f.settings == {"sell": "off"}
    assert api.answer(f, "POST", "/api/items/review", b'{"ids": ["9"], "action": "always"}')[0] == 200
    assert f.decided == ({"9"}, "always", True)
    assert api.answer(f, "POST", "/api/review", b'{"ids": "all", "action": "always"}')[0] == 400  # items only
    assert api.answer(f, "POST", "/api/bogus", b"{}")[0] == 400


# --- the farm ----------------------------------------------------------------------------------
class FakeIdler:
    def __init__(self, farm=None):
        self.procs, self.farm, self.lock_free, self.library = set(), farm, [], "lib"

    def running(self):
        return set(self.procs)

    def start(self, appids):
        if self.farm:  # starting games must not hold the lock the window reads through
            def probe():
                ok = self.farm.lock.acquire(timeout=0.2)
                if ok:
                    self.farm.lock.release()
                self.lock_free.append(ok)
            t = threading.Thread(target=probe)
            t.start(); t.join()
        self.procs |= set(appids)
        return set()

    def stop(self, appid):
        self.procs.discard(appid)

    def stop_all(self):
        self.procs.clear()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A signed-in farm whose Steam is a dict we control."""
    (tmp_path / "session.json").write_text(json.dumps({"steamid": "7656", "refresh_token": "x", "access_token": "y"}))
    w = {"cards": [], "pending": set(), "badges": [], "inventories": [], "items": {}, "sold": []}
    monkeypatch.setattr(steam, "cards_in_inventory", lambda s, stock=None: list(w["cards"]))
    monkeypatch.setattr(steam, "pending_listings", lambda s: set(w["pending"]))
    monkeypatch.setattr(steam, "badges", lambda s: [dict(g) for g in w["badges"]])
    monkeypatch.setattr(steam, "inventories", lambda s: list(w["inventories"]))
    monkeypatch.setattr(steam, "items_in_inventory", lambda s, a, c, n="": list(w["items"].get(f"{a}/{c}", [])))
    monkeypatch.setattr(steam, "sell", lambda s, asset, receive, *a: w["sold"].append((asset, receive)))
    monkeypatch.setattr(steam, "sale_status", lambda s: {"sale": False, "can_claim": False, "next_claim": 0, "queue_task": None})

    def make():
        f = farm_mod.Farm(str(tmp_path))
        f.idler = FakeIdler(f)
        f.prices.game_cards = lambda appid: {"10-Hero": 50}
        f.prices.gems = lambda *a: 20
        f.prices.gem_sack = lambda: 70
        f.prices.item = lambda appid, name: 119
        f.prices.item_stats = lambda appid, name: {"lowest": 119, "median": 119, "volume": 9}
        f.update_settings({"sell": "auto"})
        return f
    w["make"] = make
    return w


def test_only_real_drops_are_sold_automatically(world):
    f = world["make"]()
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f._refresh_badges()
    f._check_inventory()                       # first look: whatever is there is left alone
    world["cards"] = [card(assetid="1")]
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 2, "earned": 3}]
    f._refresh_badges(); f._check_inventory()  # a drop: sold by the rules
    assert [j["entry"]["id"] for j in f.state["queue"]] == ["1"] and f.state["stats"]["drops"] == 1
    world["cards"].append(card(assetid="2"))   # turned up without a drop (bought for a badge?)
    f._refresh_badges(); f._check_inventory()
    assert f.state["review"] == []             # first it waits for the badges page to catch up
    f.state["unexplained"]["2"] -= farm_mod.EXPLAIN_WAIT
    f._refresh_badges(); f._check_inventory()
    assert [j["entry"]["id"] for j in f.state["queue"]] == ["1"]
    assert [e["id"] for e in f.state["review"]] == ["2"] and f.state["stats"]["drops"] == 1


def test_queue_survives_a_restart(world):
    f = world["make"]()
    f._enqueue("sell", {"id": "1", "kind": "card", "card": card(), "detail": {}})
    f.save()
    g = world["make"]()
    assert [j["entry"]["id"] for j in g.state["queue"]] == ["1"]


def test_sorting_skips_listed_kept_and_gone_cards(world):
    f = world["make"]()
    f.state["baseline"] = True
    world["cards"] = [card(assetid=a) for a in "123"]
    world["pending"] = {"2"}                       # listed, waiting for the phone
    f.decide_review(set(), "keep")
    f.state["kept"] = ["3"]
    f._review_existing()
    assert [e["id"] for e in f.state["review"]] == ["1"]
    world["cards"] = []                            # sold elsewhere
    f._check_inventory()
    assert f.state["review"] == [] and f.state["kept"] == []


def test_another_account_starts_fresh(world):
    f = world["make"]()
    f.state.update(seen=["1"], baseline=True, review=[{"id": "1"}])
    f.session.steamid = "other"
    f._for_account()
    assert f.state["seen"] == [] and not f.state["baseline"] and f.state["steamid"] == "other"


def test_skipped_games_stay_on_the_page(world):
    f = world["make"]()
    f.state["games"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f.skip(10)
    games = f.snapshot()["games"]
    assert [(g["appid"], g["skipped"]) for g in games] == [(10, True)]


def test_games_start_without_holding_the_lock(world):
    f = world["make"]()
    f.state["games"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f._choose_games()
    assert f.idler.lock_free == [True] and list(f.state["idling"]) == ["10"]


def test_items_wait_for_you_unless_auto(world):
    f = world["make"]()
    world["inventories"] = [{"key": "730/2", "appid": 730, "context": 2, "name": "CS2", "count": 2}]
    case = {"assetid": "c1", "appid": 730, "context": 2, "amount": 1, "name": "Case", "hash": "Case",
            "game": "CS2", "icon": "", "kind": "Container"}
    world["items"]["730/2"] = [case]
    f._check_items(manual=True)                       # no inventory switched on: only lists them
    assert f.state["items"]["review"] == [] and f.state["items"]["inventories"][0]["key"] == "730/2"
    f.update_settings({"items_inventories": ["730/2"], "items_new": "auto"})
    f._check_items(manual=False)                      # first look at this inventory: nothing happens
    assert f.state["queue"] == [] and f.state["items"]["review"] == []
    world["items"]["730/2"] = [case, dict(case, assetid="c2")]
    f._check_items(manual=False)                      # a new one, with Auto on: listed
    assert [j["entry"]["id"] for j in f.state["queue"]] == ["c2"]
    f._check_items(manual=True)                       # the older one waits for review
    assert [e["id"] for e in f.state["items"]["review"]] == ["c1"]
    f.decide_review({"c1"}, "always", items=True)
    assert f.settings["items_keep"] == ["Case"] and f.state["items"]["review"] == []


def test_listing_uses_todays_price(world):
    f = world["make"]()
    f._do("sell", {"kind": "card", "card": card(), "detail": {"buyer": 500}})
    assert world["sold"] == [("1", rules.received(50))]


# --- finding Steam on each system -------------------------------------------------------------
def test_library_folders_are_read():
    vdf = '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"C:\\\\Program Files (x86)\\\\Steam"\n\t}\n' \
          '\t"1"\n\t{\n\t\t"path"\t\t"D:\\\\SteamLibrary"\n\t}\n}\n'
    assert idler.parse_library_folders(vdf) == ["C:\\Program Files (x86)\\Steam", "D:\\SteamLibrary"]


def test_packaged_app_is_its_own_idler(monkeypatch):
    monkeypatch.setattr(idler.sys, "frozen", True, raising=False)
    monkeypatch.setattr(idler.sys, "executable", "/Applications/Card Farm.app/Contents/MacOS/Card Farm")
    assert idler.child_command("lib") == ["/Applications/Card Farm.app/Contents/MacOS/Card Farm", "--idle-child", "lib"]


def test_idler_child_gives_up_on_a_bad_library():
    import subprocess
    assert subprocess.run(idler.child_command("/no/such/library"), stdin=subprocess.DEVNULL).returncode == 2


def test_idling_starts_before_the_inventory_is_read(world, monkeypatch):
    """A slow or rate-limited inventory mustn't keep games from starting."""
    f = world["make"]()
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    monkeypatch.setattr(farm_mod, "steam_pid", lambda: 1)
    monkeypatch.setattr(farm_mod, "game_you_are_playing", lambda ours: None)

    def limited(session):
        raise steam.HttpError(429)
    monkeypatch.setattr(steam, "cards_in_inventory", limited)
    with pytest.raises(steam.HttpError):
        f.tick()
    assert list(f.state["idling"]) == ["10"] and f.status == "Farming Game"


def test_market_requests_are_spaced_out(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(steam, "get_json", lambda url: asked.append(time.time()) or {"goo_value": "5"})
    p = steam.Prices(str(tmp_path / "prices.json"))
    p.GAP = 0.2
    for appid in (1, 2, 3):
        p.gems(appid, 3)
    assert all(b - a >= 0.19 for a, b in zip(asked, asked[1:])) and len(asked) == 3


def test_a_drop_the_badges_page_shows_late_is_still_a_drop(world):
    """Steam's badges page lags the inventory by a minute or two."""
    f = world["make"]()
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f._refresh_badges(); f._check_inventory()          # first look
    world["cards"] = [card(assetid="1")]
    f._refresh_badges(); f._check_inventory()          # the card is there, the badges don't know yet
    assert f.state["queue"] == [] and f.state["review"] == [] and f._soon
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 2, "earned": 3}]
    f._refresh_badges(); f._check_inventory()          # a few minutes later
    assert [j["entry"]["id"] for j in f.state["queue"]] == ["1"] and f.state["stats"]["drops"] == 1


def test_a_card_no_drop_explains_goes_to_review_after_a_while(world):
    f = world["make"]()
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f._refresh_badges(); f._check_inventory()
    world["cards"] = [card(assetid="1")]
    f._check_inventory()
    f.state["unexplained"]["1"] -= farm_mod.EXPLAIN_WAIT
    f._check_inventory()
    assert [e["id"] for e in f.state["review"]] == ["1"] and f.state["queue"] == []


# --- updates ---------------------------------------------------------------------------------
from cardfarm import update  # noqa: E402


def release(tag, prerelease=True, names=("Card-Farm-Windows.zip", "card-farm.pyz")):
    return {"tag_name": tag, "prerelease": prerelease, "draft": False, "html_url": f"https://x/{tag}",
            "assets": [{"name": n, "browser_download_url": f"https://x/{tag}/{n}", "digest": "sha256:ab"} for n in names]}


def test_versions_sort():
    assert update.version_key("v0.2.0-beta.7") < update.version_key("v0.2.0-beta.10") < update.version_key("v0.2.0")
    assert update.version_key("dev") is None


def test_the_newest_release_for_this_system_is_offered():
    rel = [release("v0.2.0-beta.6"), release("v0.2.0-beta.8"), release("v0.2.0-beta.7")]
    offer = update.newest(rel, "v0.2.0-beta.7", "windows")
    assert offer == {"version": "v0.2.0-beta.8", "page": "https://x/v0.2.0-beta.8",
                     "url": "https://x/v0.2.0-beta.8/Card-Farm-Windows.zip", "sha256": "ab"}
    assert update.newest(rel, "v0.2.0-beta.8", "windows") is None          # already the newest
    assert update.newest(rel, "v0.2.0", "windows") is None                 # finished versions skip betas
    one = [release("v0.5.0-beta.1"), dict(release("v1.0.0"), prerelease=False), release("v1.1.0-beta.1")]
    assert update.newest(one, "v0.5.0-beta.1", "windows")["version"] == "v1.1.0-beta.1"   # betas see betas
    assert update.newest(one[:2], "v0.5.0-beta.1", "windows")["version"] == "v1.0.0"     # a beta moves up to 1.0
    assert update.newest(one, "v1.0.0", "windows") is None                                # 1.0 stays off betas
    assert update.newest(rel, "v0.2.0-beta.7", None)["url"] is None        # from source: a link only


def test_pyz_update_swaps_the_file_after_card_farm_exits(tmp_path):
    import subprocess
    if sys.platform != "linux":
        pytest.skip("the .pyz is the Linux download")
    old, new = tmp_path / "card-farm.pyz", tmp_path / "new.pyz"
    old.write_text("old"), new.write_text("new")
    waiter = subprocess.Popen(["sleep", "1"])
    threading.Thread(target=waiter.wait).start()  # collect it when it ends, as a launcher would
    update.install(str(new), relaunch=False, wait_for=waiter.pid, target=str(old)).wait(10)
    assert old.read_text() == "new" and not new.exists() and waiter.poll() is not None


@pytest.mark.skipif(sys.platform not in ("win32", "darwin"), reason="the Windows and macOS installers")
@pytest.mark.parametrize("new_name", ["Card Farm", "Card Farmer's Market"])
def test_app_update_swaps_the_app_after_card_farm_exits(tmp_path, new_name):
    """Runs on the release builders: the real helper replaces a stand-in Card Farm with the new one,
    under the old name or the new one."""
    import shutil
    import subprocess
    windows = sys.platform == "win32"
    inner = new_name if windows else f"{new_name}.app"
    new_app = tmp_path / "new" / inner
    (new_app if windows else new_app / "Contents" / "MacOS").mkdir(parents=True)
    marker = f"{new_name}.exe" if windows else f"Contents/MacOS/{new_name}"
    (new_app / marker).write_text("new")
    if windows:
        package = shutil.make_archive(str(tmp_path / "Card-Farm-Windows"), "zip", tmp_path / "new", inner)
    else:
        package = str(tmp_path / "Card-Farm-macOS.zip")
        subprocess.run(["ditto", "-c", "-k", "--keepParent", str(new_app), package], check=True)
    old_inner, old_marker = ("Card Farm", "Card Farm.exe") if windows else ("Card Farm.app", "Contents/MacOS/Card Farm")
    old_app = tmp_path / "installed" / old_inner
    (old_app / old_marker).parent.mkdir(parents=True)
    (old_app / old_marker).write_text("old")
    waiter = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"])
    threading.Thread(target=waiter.wait).start()
    update.install(package, relaunch=False, wait_for=waiter.pid, target=str(old_app)).wait(120)
    logs = "\n".join(f"{p.name}: {p.read_text(errors='replace')}" for p in pathlib.Path(package).parent.glob("update*.log"))
    if windows:  # the same folder, now with the new program in it (and no stale old one)
        assert (old_app / marker).exists(), logs or "no logs"
        assert (old_app / marker).read_text() == "new", logs or "no logs"
        assert new_name == "Card Farm" or not (old_app / old_marker).exists()
    else:        # the app sits where the old one was, under its new name
        placed = old_app.parent / inner
        assert (placed / marker).read_text() == "new", logs or "no logs"
        assert new_name == "Card Farm" or not old_app.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows installer")
def test_a_broken_update_leaves_the_installed_app_alone(tmp_path):
    """A download that won't unzip (or holds no program) changes nothing: the old Card Farm stays."""
    import subprocess
    package = tmp_path / "Card-Farm-Windows.zip"
    package.write_bytes(b"not a zip")
    old_app = tmp_path / "installed" / "Card Farm"
    old_app.mkdir(parents=True)
    (old_app / "Card Farm.exe").write_text("old")
    waiter = subprocess.Popen([sys.executable, "-c", "pass"])
    waiter.wait()
    update.install(str(package), relaunch=False, wait_for=waiter.pid, target=str(old_app)).wait(120)
    logs = "\n".join(f"{p.name}: {p.read_text(errors='replace')}" for p in tmp_path.glob("update*.log"))
    assert (old_app / "Card Farm.exe").exists(), logs or "no logs"
    assert (old_app / "Card Farm.exe").read_text() == "old"


# --- market, gems, boosters, sets -------------------------------------------------------------
def test_sales_are_read_from_market_history():
    page = [{"event_type": 3, "time_event": 1000, "purchase": {"received_amount": "9", "received_currencyid": "2001"},
             "listing": {"listingid": "L1", "asset": {"appid": 753, "contextid": "6", "id": "A1"}},
             "description": {"market_name": "Hero", "market_hash_name": "10-Hero", "type": "Game Trading Card", "market_fee_app": 10}},
            {"event_type": 4, "time_event": 900, "listing": {"listingid": "L2", "asset": {"appid": 753}}, "description": {}}]
    assert steam.parse_sales(page) == [{"at": 1000, "listingid": "L1", "name": "Hero", "hash": "10-Hero",
                                        "game": "Game Trading Card", "appid": 10, "received": 9}]


def found(*items, total=None):
    """A market search answer: items are (hash, price text, how many are for sale)."""
    return {"data": {"eResult": 1, "total_count": len(items) if total is None else total, "results": [
        {"strHash": h, "strMinSellSubtotal": price, "cSellOrders": n, "eCurrency": 1, "app": {"strName": "Steam"},
         "asset_description": {"appid": 753, "market_name": h.partition("-")[2], "type": "Game Trading Card"}}
        for h, price, n in items]}}


def question(url):
    """(q, arguments) of a market question's address."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return q["q"][0], json.loads(q["qp"][0])


def test_prices_are_read_however_steam_writes_them():
    for text, want in {"$0.05": 5, "$1,704.83": 170483, "0,15\u20ac": 15, "2,--\u20ac": 200, "1.234,50\u20ac": 123450, "\u00a5 1,200": 120000,
                       "12,50 kr": 1250, "S/.5.00": 500, "1 234,56 z\u0142": 123456, "Rp 1 234": 123400,
                       "5 p\u0443\u0431.": 500, "": None, None: None}.items():
        assert steam.cents(text) == want, text


def mine(monkeypatch, pages):
    """Your lists on the market, answered from {start: (entries, total)}; returns the questions asked."""
    asked = []

    def get(url, **kw):
        q, args = question(url)
        asked.append((q, *args))
        assert kw["headers"]["x-valve-request-type"] == "queryAction"
        entries, total = pages[args[0]] if not isinstance(pages, list) else pages.pop(0)
        return {"data": {"eResult": 1, "rgItems": entries, "cTotal": total}}
    monkeypatch.setattr(steam, "get_json", get)
    monkeypatch.setattr(steam.time, "sleep", lambda s: None)
    return asked


class Me:
    sessionid, steamid = "sid", "7656"
    cookies = staticmethod(lambda: {})


def test_listings_are_read_and_waiting_ones_asked_for_apart(monkeypatch):
    entry = {"listing": {"listingid": "L1", "price": "17", "fee": "3", "time_created": 5, "asset": {
                "id": "A1", "appid": 753, "contextid": "6", "classid": "C", "instanceid": "0"}},
             "description": {"market_hash_name": "10-Hero", "market_name": "Hero", "type": "Game Trading Card", "icon_url": "i"}}
    asked = mine(monkeypatch, {0: ([entry], 1)})
    assert steam.my_listings(Me) == [{"listingid": "L1", "assetid": "A1", "appid": 753, "context": 6, "hash": "10-Hero",
                                      "name": "Hero", "game": "Game Trading Card", "icon": "i", "classid": "C", "instanceid": "0",
                                      "receive": 17, "buyer": 20, "created": 5}]
    assert steam.pending_listings(Me) == {"A1"}
    assert [a[3]["category"] for a in asked] == ["active", "pendingconfirmation"]


def test_sales_are_read_back_to_the_last_one_known(monkeypatch):
    sale = lambda at: {"event_type": 3, "time_event": at, "listing": {"listingid": str(at)}, "description": {}, "purchase": {"received_amount": "1"}}
    asked = mine(monkeypatch, {0: ([sale(k) for k in range(200, 150, -1)], 200), 50: ([sale(k) for k in range(150, 100, -1)], 200)})
    assert len(steam.sales_since(Me, 120)) == 80 and [a[1:3] for a in asked] == [(0, 50), (50, 50)]


def test_set_and_booster_pages_are_read():
    set_page = ('<div class="badge_info_title">x</div> Level 2 Game Badge - 3 of 5 cards collected '
                '<div class="badge_card_set_card owned"><div class="badge_card_set_text_qty">(2)</div>'
                '<div class="badge_card_set_text badge_card_set_title ellipsis"> <span class="badge_card_set_text_qty">(2)</span> Hero &amp; Co <div></div></div></div>'
                '<div class="badge_card_set_card unowned"><div class="badge_card_set_text badge_card_set_title ellipsis"> Villain <div></div></div></div>')
    assert steam.parse_set_page(set_page) == {"level": 2, "cards": [{"name": "Hero & Co", "owned": 2}, {"name": "Villain", "owned": 0}]}
    booster_page = ('CBoosterCreatorPage.Init(\n [{"appid":10,"name":"Game","series":1,"price":"600"},'
                    '{"appid":11,"name":"Other","series":1,"price":"400","unavailable":true,"available_at_time":"Nov 4"}],\n'
                    ' parseFloat( "1238" ),\n parseFloat( "1000" ),\n parseFloat( "238" ), "<div>")')
    boosters, tradable = steam.parse_booster_page(booster_page)
    assert tradable == 1000 and boosters[0] == {"appid": 10, "name": "Game", "series": 1, "gems": 600,
                                                "unavailable": False, "available_at": ""}
    assert boosters[1]["unavailable"] and boosters[1]["available_at"] == "Nov 4"


def listing(**kw):
    return dict({"listingid": "L1", "assetid": "A1", "appid": 753, "context": 6, "hash": "10-Hero", "name": "Hero",
                 "game": "Game Trading Card", "icon": "", "classid": "C", "instanceid": "0", "receive": 17, "buyer": 20,
                 "created": time.time() - 3 * 86400}, **kw)


def test_only_old_undercut_listings_are_repriced(world):
    f = world["make"]()
    now = time.time()
    assert f._verdict(listing(), 19, now) == "ok"                                   # within the 2c gap
    assert f._verdict(listing(), 15, now) == "undercut"
    assert f._verdict(listing(created=now - 3600), 15, now) == "young"              # listed an hour ago
    assert f._verdict(listing(), None, now) == "ok"


def test_repricing_cancels_and_relists_at_todays_price(world, monkeypatch):
    f = world["make"]()
    removed, stock = [], [[({"assetid": "X", "classid": "Z", "instanceid": "0"}, {})]]
    monkeypatch.setattr(steam, "remove_listing", lambda s, lid: (removed.append(lid), stock.append(
        stock[0] + [({"assetid": "A9", "classid": "C", "instanceid": "0"}, {})])))
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: stock[-1])
    monkeypatch.setattr(market_mod.time, "sleep", lambda x: None)
    f.prices.item_stats = lambda appid, h: {"lowest": 15, "median": 16, "volume": 4}
    f.state["listings"]["items"] = [listing(verdict="undercut"), listing(listingid="c", verdict="ok")]
    f.decide_listings("undercut", "reprice")
    assert [j["entry"]["id"] for j in f.state["queue"]] == ["L1"]   # only the undercut one
    f._do_listing("reprice", {"listing": listing()})
    assert removed == ["L1"] and world["sold"] == [("A9", rules.received(15))] and "A9" in f.state["seen"]


def test_boosters_worth_making(world):
    f = world["make"]()
    f.prices.gem_sack = lambda: 69
    o = f._booster_offer({"appid": 10, "name": "Game", "series": 1, "gems": 600, "unavailable": False, "lowest": 60,
                          "median": 62, "volume": 9})
    assert o["receive"] == rules.received(60) and o["cost"] == round(600 * 69 / 1000 / 1.15, 1) and o["worth"]
    cheap = f._booster_offer({"appid": 11, "name": "Cheap", "series": 1, "gems": 1200, "unavailable": False,
                              "lowest": 20, "median": 20, "volume": 9})
    assert cheap["profit"] < 0 and not cheap["worth"]


def test_a_stale_high_ask_doesnt_make_a_booster_worth_it(world):
    f = world["make"]()
    f.prices.gem_sack = lambda: 69
    base = {"appid": 10, "name": "Game", "series": 1, "gems": 600, "unavailable": False}
    nobody_buys = f._booster_offer(dict(base, lowest=120, median=None, volume=0))     # only an old listing up
    assert not nobody_buys["sells"] and not nobody_buys["worth"]
    sold_cheaper = f._booster_offer(dict(base, lowest=120, median=30, volume=5))      # sales went for 30c
    assert sold_cheaper["receive"] == rules.received(30) and not sold_cheaper["worth"]


def test_sets_you_hold_part_of_are_offered(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(steam, "cards_in_inventory", lambda s: [card(assetid="1", hash="10-A"), card(assetid="2", hash="10-B")])
    f.prices.game_cards = lambda appid: {"10-A": 5, "10-B": 6, "10-C": 7, "10-A (Foil)": 90}
    f._check_sets()
    (offer,) = f.state["sets"]["offers"]
    assert (offer["have"], offer["of"], offer["missing"], offer["cost"]) == (2, 3, ["C"], 7)
    f.update_settings({"set_budget_cents": 5})
    with pytest.raises(ValueError):
        f.finish_set(10)                          # over the limit: nothing is bought


def test_idle_time_and_drops_add_up_per_game(world):
    f = world["make"]()
    f.state["idling"] = {"10": {}}
    f._last_idle_count = time.time() - 60
    f._count_idle_time()
    f._farmed_one(10)
    assert 59 <= f.state["idled"]["10"] <= 61 and f.state["farmed"]["10"] == 1


def test_steam_hiccups_are_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(steam.time, "sleep", lambda x: None)

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise steam.HttpError(500)
        return "ok"
    assert steam._patient(flaky) == "ok" and len(calls) == 3


def test_market_page_listings_leave_out_your_own():
    listings = [{"listingid": "1", "unPrice": 9, "unFee": 2, "eCurrency": 1, "bMine": False},
                {"listingid": "2", "unPrice": 4, "unFee": 2, "eCurrency": 1, "bMine": True},
                {"listingid": "3", "unPrice": 6, "unFee": 2, "eCurrency": 1, "bMine": False}]
    query_data = json.dumps({"queries": [{"queryKey": ["market_item_search", {}], "state": {"data": {"pages": [{"listings": listings}]}}},
                                         {"queryKey": ["market"], "state": {"data": {"pages": [{"listings": [{"listingid": "x"}]}]}}}]})
    page = f'<html><script id="valve-ssr-data" type="application/json">{json.dumps({"renderContext": {"queryData": query_data}})}</script>'
    assert steam.parse_listing_page(page) == [("3", 8), ("1", 11)]


def buying_world(monkeypatch, fills=True):
    log = []
    monkeypatch.setattr(market_mod.time, "sleep", lambda x: None)
    monkeypatch.setattr(steam, "create_buy_order", lambda s, h, p, q=1, **kw: log.append(("order", h, p) if q == 1 else ("order", h, p, q)) or {"orderid": h})
    monkeypatch.setattr(steam, "buy_order_status", lambda s, o, *a: {"purchased": 1 if fills else 0})
    monkeypatch.setattr(steam, "cancel_buy_order", lambda s, o: log.append(("cancel", o)))
    monkeypatch.setattr(steam, "card_set", lambda s, a: {"level": 0, "cards": []})
    monkeypatch.setattr(steam, "craft_badge", lambda s, a: log.append(("craft", a)))
    monkeypatch.setattr(steam, "buy_orders", lambda s: {})  # Steam closes an order once it filled or was cancelled
    return log


def test_a_set_is_bought_and_crafted(world, monkeypatch):
    log = buying_world(monkeypatch)
    monkeypatch.setattr(steam, "cheapest_listing", lambda s, p, h: {"10-B": 6, "10-C": 7}[h])
    f = world["make"]()
    f._do_set({"offer": {"appid": 10, "game": "Game", "missing_hashes": ["10-B", "10-C"]}})
    assert log == [("order", "10-B", 6), ("order", "10-C", 7), ("craft", 10)]


def test_nothing_is_bought_when_the_set_got_dearer(world, monkeypatch):
    log = buying_world(monkeypatch)
    monkeypatch.setattr(steam, "cheapest_listing", lambda s, p, h: 30)
    f = world["make"]()
    with pytest.raises(RuntimeError, match="nothing bought"):
        f._do_set({"offer": {"appid": 10, "game": "Game", "missing_hashes": ["10-B", "10-C"]}})  # 60c > 50c
    assert log == []


def test_an_unfilled_buy_order_is_cancelled(world, monkeypatch):
    log = buying_world(monkeypatch, fills=False)
    f = world["make"]()
    assert f._buy("10-B", 6) is False and log == [("order", "10-B", 6), ("cancel", "10-B")]


def test_a_set_being_finished_keeps_its_cards(world, monkeypatch):
    f = world["make"]()
    f.state["sets"]["offers"] = [{"appid": 10, "game": "Game", "have": 2, "of": 3, "missing": ["C"],
                                  "missing_hashes": ["10-C"], "cost": 7, "worth": 9, "unpriced": False}]
    f.state["review"] = [{"id": "r1", "kind": "card", "card": card(assetid="r1"), "action": "sell", "detail": {}}]
    f._enqueue("gems", {"id": "q1", "kind": "card", "card": card(assetid="q1"), "detail": {"gems": 20}})
    f.finish_set(10)
    assert f.evaluate(card())[0] == "keep"                     # a new drop of it is kept
    f.decide_review("all", "suggested")
    assert [e["id"] for e in f.state["review"]] == ["r1"]      # the review list keeps it too
    assert f._do("gems", f.state["queue"][0]["entry"]) == 0 and world["sold"] == []   # queued earlier: skipped
    f.stop_finishing(10)
    assert f.evaluate(card())[0] == "sell"


def test_a_filled_order_counts_even_when_the_status_check_fails(world, monkeypatch):
    log = buying_world(monkeypatch)
    def refuse(s, o, *a):
        raise steam.HttpError(400)
    monkeypatch.setattr(steam, "buy_order_status", refuse)
    monkeypatch.setattr(steam, "open_buy_orders", lambda s: set())
    f = world["make"]()
    assert f._buy("10-B", 6) is True and ("cancel", "10-B") not in log


def test_only_listings_that_could_be_repriced_are_priced(world, monkeypatch):
    now, asked = time.time(), []
    monkeypatch.setattr(steam, "my_listings", lambda s: [
        listing(listingid="new", created=now - 3600, buyer=20),          # too young
        listing(listingid="min", buyer=4),                               # at the 3c minimum (+2c gap)
        listing(listingid="old", buyer=20, hash="10-Hero")])             # could be repriced
    f = world["make"]()
    f._stats = lambda appid, h: asked.append(h) or {"lowest": 12, "median": 13, "volume": 3}
    f._check_listings()
    got = {l["listingid"]: l["verdict"] for l in f.state["listings"]["items"]}
    assert got == {"new": "young", "min": "floor", "old": "undercut"} and asked == ["10-Hero"]


def test_repricing_follows_what_sells_not_one_cheap_seller(world):
    f = world["make"]()
    now = time.time()
    assert f._verdict(listing(buyer=20), rules.realistic({"lowest": 19, "median": 25, "volume": 4}), now) == "ok"
    assert f._verdict(listing(buyer=20), rules.realistic({"lowest": 30, "median": 12, "volume": 4}), now) == "undercut"


# --- level up -----------------------------------------------------------------------------------
def test_steam_level_xp():
    assert market_mod.xp_for_level(9) == 100 and market_mod.xp_for_level(10) == 200 and market_mod.xp_for_level(55) == 600
    assert market_mod.xp_between(55, 130, 56) == 130 and market_mod.xp_between(55, 130, 57) == 730
    assert market_mod.level_after(55, 130, 200) == 56 and market_mod.level_after(55, 130, 800) == 57


def test_the_cheapest_crafts_reach_the_target_within_budget(world):
    f = world["make"]()
    opt = lambda appid, cost, levels=1, forgone=0: {"appid": appid, "game": f"G{appid}", "levels": levels, "cost": cost,
                                                     "forgone": forgone, "source": "market", "missing_hashes": [], "missing": []}
    f.state["levelup"] = {"level": 55, "xp": 0, "xp_to_next": 130, "maxed": 0, "checked": 1,
                          "options": [opt(1, 30, levels=3), opt(2, 20), opt(3, 10, forgone=30)]}
    f.update_settings({"levelup_target": 56, "levelup_budget_cents": 100})
    plan = f.levelup_plan()                      # 130 XP: two crafts, cheapest first (G2 20c, then G1 30c)
    assert [c["appid"] for c in plan["crafts"]] == [2, 1] and plan["cost"] == 50 and plan["reaches"] == 56
    f.update_settings({"levelup_target": 57, "levelup_budget_cents": 60})
    plan = f.levelup_plan()                      # 730 XP wanted, the budget stops it short
    assert plan["cost"] <= 60 and plan["short"] > 0


def test_level_up_queues_the_plan_and_keeps_the_cards(world, monkeypatch):
    log = buying_world(monkeypatch)
    monkeypatch.setattr(steam, "cheapest_listing", lambda s, p, h: 5)
    f = world["make"]()
    f.state["levelup"] = {"level": 9, "xp": 0, "xp_to_next": 200, "maxed": 0, "checked": 1,
                          "options": [{"appid": 7, "game": "G", "levels": 2, "cost": 10, "forgone": 0, "source": "market",
                                       "missing_hashes": ["7-A", "7-B"], "missing": ["A", "B"]}]}
    f.level_up()
    assert [j["entry"]["id"] for j in f.state["queue"]] == ["set-7-0", "set-7-1"] and f.finishing(7)
    first = f.state["queue"][0]["entry"]
    f._do_set(first)                             # limit comes with the plan: 10c * 1.25 + 2
    f.state["queue"].pop(0)
    assert f.finishing(7)                        # another craft of it is still queued
    f._do_set(f.state["queue"][0]["entry"])
    assert not f.finishing(7) and log.count(("craft", 7)) == 2


def test_after_a_429_requests_to_that_steam_site_pause_together(tmp_path, monkeypatch):
    from cardfarm import http
    sent, said = [], []

    class Done:
        stdout = b"\n429"

    def curl(cmd, input, **kw):
        sent.append(input.decode().splitlines()[0])
        return Done()
    monkeypatch.setattr(http.subprocess, "run", curl)
    monkeypatch.setattr(http, "_pause", {})
    monkeypatch.setattr(http, "on_pause", lambda host, minutes: said.append((host, minutes)))
    monkeypatch.setattr(steam.time, "sleep", lambda x: None)
    p = steam.Prices(str(tmp_path / "prices.json"))
    for appid in (1, 2, 3):
        with pytest.raises(steam.HttpError):
            p.item_stats(753, f"{appid}-Pack")
    assert len(sent) == 1 and said == [("steamcommunity.com", 5)]  # only the first reached Steam
    assert http.request("https://steamcommunity.com/profiles/1/badges/")[0] == 429 and len(sent) == 1  # the badges wait too
    http.request("https://store.steampowered.com/api/appdetails?appids=1")  # another site has its own limit
    assert len(sent) == 2 and said[-1] == ("store.steampowered.com", 5)
    http._pause["steamcommunity.com"]["until"] = 0  # the pause is over; Steam still says no: a longer one
    http.request("https://steamcommunity.com/market/")
    assert said[-1] == ("steamcommunity.com", 10)


def test_recent_sales_from_price_history():
    import calendar
    now = calendar.timegm((2026, 11, 4, 12, 30, 0))
    points = [["Nov 02 2026 12: +0", 0.90, "50"],       # too old
              ["Nov 04 2026 01: +0", 0.20, "3"], ["Nov 04 2026 11: +0", 0.30, "10"], ["Nov 04 2026 12: +0", 0.40, "4"]]
    assert steam.recent_sales(points, now=now) == {"median": 30, "volume": 17}
    assert steam.recent_sales([], now=now) == {"median": None, "volume": 0}


def test_boosters_are_made_within_your_gems(world, monkeypatch):
    f = world["make"]()
    f.prices.gem_sack = lambda: 69
    offer = lambda appid, gems: f._booster_offer({"appid": appid, "name": f"G{appid}", "series": 1, "gems": gems,
                                                  "unavailable": False, "lowest": 120, "median": 110, "volume": 5})
    f.state["boosters"] = {"options": [offer(1, 600), offer(2, 750), offer(3, 400)], "gems": 1100, "checked": 1}
    f.make_boosters("profitable")                 # 750 + 400 = 1150 > 1100: the two that fit
    assert sorted(j["entry"]["booster"]["appid"] for j in f.state["queue"]) in ([1, 3], [2])
    assert sum(j["entry"]["booster"]["gems"] for j in f.state["queue"]) <= 1100
    with pytest.raises(ValueError):
        f.make_boosters([2])                      # what's left doesn't cover it


def test_a_booster_unpacks_a_sack_when_loose_gems_fall_short(world, monkeypatch):
    unpacked = []
    monkeypatch.setattr(steam, "booster_options", lambda s: ([], 522))
    monkeypatch.setattr(steam, "gem_stock", lambda s: {"gems": 522, "sacks": 1, "gems_id": "g", "sack_ids": ["S1"]})
    monkeypatch.setattr(steam, "pack_gems", lambda s, a, n, unpack=False: unpacked.append((a, unpack)))
    monkeypatch.setattr(steam, "create_booster", lambda s, a, se: (_ for _ in ()).throw(RuntimeError("stop here")))
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: [])
    f = world["make"]()
    with pytest.raises(RuntimeError, match="stop here"):
        f._do_booster({"booster": {"appid": 1, "name": "G", "series": 1, "gems": 600}})
    assert unpacked == [("S1", True)]


def test_a_game_that_never_drops_when_idled_is_set_aside_for_a_week(world):
    f = world["make"]()
    f.update_settings({"stall_minutes": 90})
    f.state["games"] = [{"appid": 730, "name": "CS2", "drops": 14, "earned": 65}]
    f.state["idled"] = {"730": 7 * 3600}
    f.state["idling"] = {"730": {"since": 0, "clock": 0, "last_drop": None, "restarts": 1}}
    f._check_stalls()
    assert f.state["no_idle"]["730"] > time.time() + 6 * 86400 and "730" not in f.state["skipped"]
    assert f.snapshot()["games"][0]["no_idle"] and f._candidates() == []
    world["badges"] = [{"appid": 730, "name": "CS2", "drops": 13, "earned": 65}]   # you played it: a drop
    f._refresh_badges()
    assert "730" not in f.state["no_idle"]


def test_held_packs_suggest_open_or_sell(world, monkeypatch):
    monkeypatch.setattr(steam, "boosters_held", lambda s: [
        {"assetid": "p1", "appid": 10, "name": "G Booster Pack", "game": "G", "hash": "10-G Booster Pack", "icon": "", "marketable": True},
        {"assetid": "p2", "appid": 11, "name": "H Booster Pack", "game": "H", "hash": "11-H Booster Pack", "icon": "", "marketable": True}])
    f = world["make"]()
    f.prices.item_stats = lambda a, h: {"lowest": 60, "median": 58, "volume": 8} if h.startswith("10") else {"lowest": 5, "median": 5, "volume": 8}
    f.prices.game_cards = lambda appid: {f"{appid}-A": 6, f"{appid}-B": 7}
    f._check_held()
    got = {p["assetid"]: p["verdict"] for p in f.state["held"]["packs"]}
    assert got == {"p1": "sell", "p2": "open"}           # the pack sells for more / the cards are worth more
    f.decide_held("suggested", "suggested")
    assert sorted((j["action"], j["entry"]["id"]) for j in f.state["queue"]) == [("open", "p2"), ("sell", "p1")]


def test_cards_from_an_opened_pack_go_straight_to_review(world, monkeypatch):
    monkeypatch.setattr(steam, "unpack_booster", lambda s, a, i: ["A", "B", "C"])
    f = world["make"]()
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f._refresh_badges(); f._check_inventory()                           # first look
    f._do_open({"pack": {"appid": 10, "assetid": "p", "game": "Game"}})
    world["cards"] = [card(assetid="n1")]
    f._check_inventory()
    assert [e["id"] for e in f.state["review"]] == ["n1"] and f.state["queue"] == []


def test_buy_orders_go_a_little_under_the_ask_never_under_3c():
    assert market_mod.order_price(20) == 17 and market_mod.order_price(4) == 3 and market_mod.order_price(3) == 3
    assert market_mod.order_price(None) == 3


def test_level_up_by_buy_orders(world, monkeypatch):
    log = buying_world(monkeypatch)
    f = world["make"]()
    f.update_settings({"levelup_buying": "orders"})
    f.prices.game_cards = lambda appid: {"7-A": 10, "7-B": 3}
    f.state["levelup"] = {"level": 9, "xp": 0, "xp_to_next": 200, "maxed": 0, "checked": 1,
                          "options": [{"appid": 7, "game": "G", "levels": 2, "cost": 13, "forgone": 0, "source": "market",
                                       "missing_hashes": ["7-A", "7-B"], "missing": ["A", "B"]}]}
    f.level_up()
    f._do("place", f.state["queue"].pop(0)["entry"])
    assert ("order", "7-A", 8, 2) in log and ("order", "7-B", 3, 2) in log      # two of each, under the ask
    assert len(f.state["patient"]) == 2 and f.finishing(7)
    # one full set has come in, one A and one B
    monkeypatch.setattr(steam, "buy_orders", lambda s: {"7-A": 1, "7-B": 1})
    monkeypatch.setattr(steam, "cards_in_inventory", lambda s: [card(assetid="1", hash="7-A", appid=7), card(assetid="2", hash="7-B", appid=7)])
    f._check_orders()
    assert [j["entry"]["kind"] for j in f.state["queue"]] == ["set"] and len(f.state["patient"]) == 1
    # a week later, still unfilled: cancelled
    for o in f.state["orders"]:
        o["placed"] -= 8 * 86400
    f._check_orders()
    assert f.state["orders"] == [] and ("cancel", "7-A") in log


def test_intel_macs_take_their_own_download_or_the_universal_one(monkeypatch):
    assert update.asset_names("macos", "arm64")[-1] == "Card-Farm-macOS.zip"
    assert "Card-Farm-macOS-Intel.zip" not in update.asset_names("macos", "arm64")
    both = release("v0.4.0", names=("Card-Farm-macOS.zip", "Card-Farm-macOS-Intel.zip"))
    universal = release("v0.4.0", names=("Card-Farm-macOS.zip",))
    monkeypatch.setattr(update.platform, "machine", lambda: "arm64")
    assert update.newest([both], "v0.3.0-beta.9", "macos")["url"].endswith("/Card-Farm-macOS.zip")
    monkeypatch.setattr(update.platform, "machine", lambda: "x86_64")
    assert update.newest([both], "v0.3.0-beta.9", "macos")["url"].endswith("/Card-Farm-macOS-Intel.zip")
    assert update.newest([universal], "v0.3.0-beta.9", "macos")["url"].endswith("/Card-Farm-macOS.zip")


def test_new_download_names_are_preferred_and_old_ones_still_found():
    new = release("v0.4.0", names=("Card-Farmers-Market-Windows.zip", "Card-Farm-Windows.zip", "card-farmers-market.pyz"))
    assert update.newest([new], "v0.3.0-beta.9", "windows")["url"].endswith("/Card-Farmers-Market-Windows.zip")
    assert update.newest([new], "v0.3.0-beta.9", "pyz")["url"].endswith("/card-farmers-market.pyz")
    old = release("v0.4.0", names=("Card-Farm-Windows.zip",))
    assert update.newest([old], "v0.3.0-beta.9", "windows")["url"].endswith("/Card-Farm-Windows.zip")


def test_a_web_sign_in_is_renewed_the_way_a_browser_does_it(tmp_path, monkeypatch):
    from cardfarm import auth
    s = auth.Session(str(tmp_path / "session.json"))
    s.steamid, s.refresh_token, s.access_token = "7656", "refresh", "old"
    sent = []

    def post_json(url, data, **kw):
        sent.append(url)
        if "GenerateAccessTokenForApp" in url:
            return {"response": {}}  # what Steam answers for a web sign-in
        assert data["nonce"] == "refresh"
        return {"steamID": "7656", "transfer_info": [
            {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "a", "auth": "b"}},
            {"url": "https://steamcommunity.com/login/settoken", "params": {"nonce": "c", "auth": "d"}}]}

    def post_for_cookies(url, data):
        assert url == "https://steamcommunity.com/login/settoken" and data == {"nonce": "c", "auth": "d", "steamID": "7656"}
        return 200, '{"result":1}', {"steamLoginSecure": "7656%7C%7Cnew-token", "sessionid": "x"}

    monkeypatch.setattr(auth, "post_json", post_json)
    monkeypatch.setattr(auth, "post_for_cookies", post_for_cookies)
    s.renew()
    assert s.access_token == "new-token" and s.refresh_token == "refresh"
    assert json.load(open(tmp_path / "session.json"))["access_token"] == "new-token"
    assert sent[-1] == "https://login.steampowered.com/jwt/finalizelogin"


def test_renewing_fails_clearly_when_steam_refuses_both_ways(tmp_path, monkeypatch):
    from cardfarm import auth
    s = auth.Session(str(tmp_path / "session.json"))
    s.steamid, s.refresh_token = "7656", "refresh"
    monkeypatch.setattr(auth, "post_json", lambda url, data, **kw: {"response": {}} if "Generate" in url else {"error": 8})
    with pytest.raises(RuntimeError, match="sign in again"):
        s.renew()


def test_a_game_you_skip_stays_skipped_until_you_unskip_it(world, monkeypatch):
    f = world["make"]()
    f.state["games"] = [{"appid": 10, "name": "A", "drops": 3, "earned": 3}, {"appid": 11, "name": "B", "drops": 2, "earned": 2}]
    f.skip(10)
    later = time.time() + 30 * 86400
    monkeypatch.setattr(farm_mod.time, "time", lambda: later)
    assert [g["appid"] for g in f._candidates()] == [11]
    f.unskip(10)
    assert {g["appid"] for g in f._candidates()} == {10, 11}


def test_free_to_play_games_are_skipped_unless_you_try_them(world, monkeypatch):
    f = world["make"]()
    f.state["games"] = [{"appid": 730, "name": "CS2", "drops": 14, "earned": 65}, {"appid": 11, "name": "B", "drops": 2, "earned": 2}]
    monkeypatch.setattr(steam, "free_to_play", lambda appid: appid == 730)
    monkeypatch.setattr(farm_mod.time, "sleep", lambda s: None)
    f._learn_free_games()
    assert f.state["free_to_play"] == {"730": True, "11": False}
    assert [g["appid"] for g in f._candidates()] == [11]
    shown = {g["appid"]: g for g in f.snapshot()["games"]}
    assert shown[730]["free_skipped"] and not shown[11]["free_skipped"]
    f.unskip(730)  # "Try"
    assert {g["appid"] for g in f._candidates()} == {730, 11}
    f.skip(730)
    assert [g["appid"] for g in f._candidates()] == [11]
    f.unskip_all()
    assert {g["appid"] for g in f._candidates()} == {730, 11}
    f.update_settings({"skip_free_to_play": False})
    f.state["idle_anyway"] = []
    assert {g["appid"] for g in f._candidates()} == {730, 11}


def test_amounts_read_in_cents_under_a_dollar_and_dollars_above():
    assert market_mod.cents_text(50) == "50¢" and market_mod.cents_text(150) == "$1.50" and market_mod.cents_text(500) == "$5.00"


def test_settings_that_are_gone_are_dropped(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"games_at_once": 32, "bogus": 1, "sell": "off"}))
    s = rules.load_settings(str(tmp_path / "settings.json"))
    assert "games_at_once" not in s and "bogus" not in s and s["sell"] == "off"


def test_games_short_of_playtime_idle_together_first_then_one_at_a_time(world, monkeypatch):
    f = world["make"]()
    f.state["games"] = [{"appid": a, "name": str(a), "drops": 2, "earned": 2} for a in (10, 11, 12, 13)]
    f.state["playtime"] = {"10": 300, "11": 30, "12": 0, "13": 119}
    want, bulk = f._pick()
    assert bulk and set(want) == {11, 12, 13}
    f._choose_games()
    assert all(i["bulk"] for i in f.state["idling"].values()) and "Building playtime" in f.status
    # bulk time counts toward playtime, not toward drops or stalls
    f._last_idle_count = time.time() - 120
    f._count_idle_time()
    assert f.state["bulk"]["13"]["secs"] >= 119 and "13" not in f.state["idled"]
    f.state["bulk"]["11"]["secs"] = f.state["bulk"]["12"]["secs"] = 2 * 3600
    for i in f.state["idling"].values():
        i["clock"] -= 5 * 3600
    f._check_stalls()
    assert len(f.state["idling"]) == 3  # nobody restarted or set aside while building playtime
    # all past 2 h now: one at a time for drops, with a fresh drop clock
    want, bulk = f._pick()
    assert not bulk and len(want) == 1
    f._choose_games()
    (appid, info), = f.state["idling"].items()
    assert not info["bulk"] and time.time() - info["clock"] < 60


def test_unknown_playtime_counts_as_enough_and_drops_follow_the_farm_first_order(world):
    f = world["make"]()
    f.state["games"] = [{"appid": 10, "name": "A", "drops": 2, "earned": 2}, {"appid": 11, "name": "B", "drops": 5, "earned": 5}]
    f.state["playtime"] = {"10": 0}
    assert f._pick() == ([10], True)
    f.state["playtime"] = {}
    f.update_settings({"order": "most"})
    assert f._pick() == ([11], False)
    f.update_settings({"order": "fewest"})
    assert f._pick() == ([10], False)


def test_at_most_32_games_build_playtime_at_once(world):
    f = world["make"]()
    f.state["games"] = [{"appid": a, "name": str(a), "drops": 1, "earned": 1} for a in range(100, 140)]
    f.state["playtime"] = {str(a): 0 for a in range(100, 140)}
    want, bulk = f._pick()
    assert bulk and len(want) == 32


def test_threads_needing_cookies_at_once_renew_the_sign_in_once(tmp_path, monkeypatch):
    from cardfarm import auth
    s = auth.Session(str(tmp_path / "session.json"))
    s.steamid, s.refresh_token, s.access_token = "7656", "refresh", None
    calls = []

    def renew():
        calls.append(1)
        time.sleep(0.2)
        body = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 86400}).encode()).decode().rstrip("=")
        s.access_token = f"x.{body}.y"
    monkeypatch.setattr(s, "renew", renew)
    threads = [threading.Thread(target=s.cookies) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert calls == [1]


def test_foil_drops_are_remembered_for_the_garden(world):
    f = world["make"]()
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 3, "earned": 3}]
    f._refresh_badges(); f._check_inventory()
    world["cards"] = [card(assetid="1")]
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 2, "earned": 3}]
    f._refresh_badges(); f._check_inventory()
    world["cards"].append(card(assetid="2", foil=True, name="Hero (Foil)", hash="10-Hero (Foil)"))
    world["badges"] = [{"appid": 10, "name": "Game", "drops": 1, "earned": 3}]
    f._refresh_badges(); f._check_inventory()
    assert f.state["stats"]["drops"] == 2 and f.state["stats"]["foil_drops"] == [1]
    assert f.snapshot()["stats"]["foil_drops"] == [1]
    history = json.load(open(f._path("farm-history.json")))
    assert [(e["n"], e["card"], e["foil"]) for e in history] == [(0, "Hero", False), (1, "Hero (Foil)", True)]
    assert all(e["version"] and e["game"] == "Game" for e in history)


def test_the_theme_is_a_setting():
    assert rules.DEFAULTS["theme"] == "auto"
    assert rules.clean({"theme": "pink"}) == {"theme": "pink"} and rules.clean({"theme": "neon"}) == {}


def test_an_idler_that_stops_at_once_says_why(tmp_path, monkeypatch):
    class Proc:
        def __init__(self, code):
            self.returncode = code
        def poll(self):
            return self.returncode
    codes = iter([3, None, 7])
    monkeypatch.setattr(idler.subprocess, "Popen", lambda *a, **kw: Proc(next(codes)))
    monkeypatch.setattr(idler.time, "sleep", lambda s: None)
    i = idler.Idler(str(tmp_path))
    i.library = "lib"
    failed = i.start([10, 11, 12])
    assert set(failed) == {10, 12} and "signed in" in failed[10] and "exit code 7" in failed[12]
    assert set(i.procs) == {11}


def test_steam_errors_read_plainly():
    assert "couldn't reach Steam" in str(steam.HttpError(0))
    assert "servers are having trouble" in str(steam.HttpError(502))
    assert "sign in again" in str(steam.HttpError(403))


# --- quick badge ----------------------------------------------------------------------------
from cardfarm import quick as quick_mod


def ssr_page(queries):
    query_data = json.dumps({"queries": [{"queryKey": k, "state": {"data": d}} for k, d in queries]})
    return f'<html><script id="valve-ssr-data" type="application/json">{json.dumps({"renderContext": {"queryData": query_data}})}</script>'


def test_the_order_book_counts_listings_at_each_price_without_yours():
    page = ssr_page([
        (["CurrentUserWalletDetails", 1], {"has_wallet": True, "balance": "3111", "currency_code": 1}),
        (["market_item_search", {}], {"pages": [{"listings": [{"listingid": "9", "unPrice": 6, "unFee": 2, "eCurrency": 1, "bMine": True}]}]}),
        (["market", "orderbook", 753, "10-Hero"], {"eCurrency": 1, "rgCompactSellOrders": [7, 49, 8, 2, 12, 1]})])
    assert steam.parse_order_book(page) == {"sell": [[7, 49], [8, 1], [12, 1]], "listed": 51, "wallet": 3111, "currency": 1}


# --- wallets in other currencies ------------------------------------------------------------------
def euro_page(book_currency=3, sell=(9, 4, 11, 2)):
    return ssr_page([
        (["CurrentUserWalletDetails", 1], {"has_wallet": True, "balance": "2500", "currency_code": 3}),
        (["market_item_search", {}], {"pages": [{"listings": [
            {"listingid": "1", "unPrice": 7, "unFee": 2, "eCurrency": 3},
            {"listingid": "2", "unPrice": 5, "unFee": 1, "eCurrency": 1}]}]}),
        (["market", "orderbook", 753, "10-Hero"], {"eCurrency": book_currency, "rgCompactSellOrders": list(sell)})])


def test_a_euro_wallets_order_book_is_read_in_euros():
    assert steam.parse_order_book(euro_page()) == {"sell": [[9, 4], [11, 2]], "listed": 6, "wallet": 2500, "currency": 3}
    # a book in dollars for a euro wallet: its prices aren't what the wallet pays, so nothing is for sale
    assert steam.parse_order_book(euro_page(book_currency=1))["sell"] == []
    # only listings priced in the wallet's currency
    assert steam.parse_listing_page(euro_page(), 3) == [("1", 9)]
    assert steam.parse_listing_page(euro_page()) == [("2", 6)]


class SignedIn:
    signed_in, steamid, sessionid = True, "7656", "sid"

    def cookies(self):
        return {}


def euro_prices(tmp_path, monkeypatch, rate=0.9):
    p = steam.Prices(str(tmp_path / "prices.json"))
    p.session = SignedIn()
    monkeypatch.setattr(steam, "wallet_rate", lambda session, prices: {"currency": 3, "rate": rate})
    return p


def test_the_wallets_rate_comes_from_a_sack_of_gems(tmp_path, monkeypatch):
    p = steam.Prices(str(tmp_path / "prices.json"))
    monkeypatch.setattr(steam, "market_page", lambda session, prices, name, appid=753, tries=6: euro_page(sell=(45, 9)))
    p._sack_searched = lambda: (50, 1)
    assert WALLET_RATE(SignedIn(), p) == {"currency": 3, "rate": 0.9, "search": 1}
    p._sack_searched = lambda: (45, 3)              # the search already in the wallet's currency
    assert WALLET_RATE(SignedIn(), p) == {"currency": 3, "rate": 1.0, "search": 3}
    monkeypatch.setattr(steam, "market_page", lambda session, prices, name, appid=753, tries=6: ssr_page([
        (["CurrentUserWalletDetails", 1], {"has_wallet": True, "balance": "10", "currency_code": 1}),
        (["market", "orderbook", 753, steam.SACK], {"eCurrency": 1, "rgCompactSellOrders": [40, 3]})]))
    assert WALLET_RATE(SignedIn(), p) == {"currency": 1, "rate": 1.0}
    # a page that doesn't say which currency the wallet is in isn't taken for dollars
    monkeypatch.setattr(steam, "market_page", lambda session, prices, name, appid=753, tries=6: ssr_page([
        (["market", "orderbook", 753, steam.SACK], {"eCurrency": 1, "rgCompactSellOrders": [40, 3]})]))
    with pytest.raises(RuntimeError, match="currency"):
        WALLET_RATE(SignedIn(), p)


def test_market_search_prices_are_turned_into_the_wallets_currency(tmp_path, monkeypatch):
    p, asked = euro_prices(tmp_path, monkeypatch), []

    def ask(url, headers=None):
        asked.append(url)
        if "pricehistory" in url:
            return {"prices": []}
        if "orderbook" in url:
            return {"data": {"success": True, "data": {"amtMinSellOrder": 9, "eCurrency": 3}}}
        return found(("7-A", "$0.10", 4), ("7-B", "$0.01", 2))
    p._ask = ask
    assert p.game_cards(7) == {"7-A": 9, "7-B": 1}
    assert p.cache["cards:7"]["v"] == {"7-A": 10, "7-B": 1}       # cached as the search gave them, in US cents
    assert p.known_cards(7) == {"7-A": 9, "7-B": 1}
    assert p.item_stats(753, "7-A")["lowest"] == 9                # the order book is in the wallet's currency already
    assert "currency=3" in next(u for u in asked if "pricehistory" in u)
    assert "stats:753:7-A:1:c3" in p.cache and "stats:753:7-A:1" not in p.cache
    assert p.currency == 3 and steam.cheapest_cards(p, 1)[0][2] == 9


def test_a_search_in_another_currency_than_the_rate_is_for_isnt_used(tmp_path, monkeypatch):
    p = euro_prices(tmp_path, monkeypatch)
    euros = found(("7-A", "0,10\u20ac", 4))
    euros["data"]["results"][0]["eCurrency"] = 3
    p._ask = lambda url, headers=None: euros
    with pytest.raises(RuntimeError, match="currency"):
        p.game_cards(7)
    assert not p.cache                                             # the rate is worked out again
    monkeypatch.setattr(steam, "wallet_rate", lambda session, prices: {"currency": 3, "rate": 1.0, "search": 3})
    assert p.game_cards(7) == {"7-A": 10}


def test_a_failed_wallet_lookup_keeps_the_last_currency_known(tmp_path, monkeypatch):
    p = euro_prices(tmp_path, monkeypatch)
    assert p.wallet() == (3, 0.9)
    p.cache["wallet:7656"]["at"] = 0                              # due to be looked up again
    monkeypatch.setattr(steam, "wallet_rate", lambda session, prices: (_ for _ in ()).throw(steam.HttpError(429, "", "u")))
    assert p.wallet() == (3, 0.9)
    p.cache.clear()                                               # never known: the price lookup fails, not guesses dollars
    with pytest.raises(steam.HttpError):
        p.wallet()
    p.session = None                                              # signed out the market shows dollars
    assert p.wallet() == (1, 1.0)


def test_buy_orders_are_placed_in_the_wallets_currency(monkeypatch):
    sent = []
    monkeypatch.setattr(steam, "post_json", lambda url, data, **kw: sent.append(data) or {"success": 1, "buy_orderid": "5"})
    assert steam.create_buy_order(SignedIn(), "10-Hero", 9, 2, currency=3) == {"orderid": "5"}
    assert sent[0]["currency"] == 3 and sent[0]["price_total"] == 18
    steam.create_buy_order(SignedIn(), "10-Hero", 9)
    assert sent[1]["currency"] == 1


def test_money_is_shown_in_the_wallets_currency():
    assert steam.money(150) == "$1.50" and steam.money(150, 3) == "1.50 EUR" and steam.money(5, 99) == "0.05 #99"
    assert market_mod.cents_text(50, 3) == "0.50 EUR" and market_mod.cents_text(50) == "50¢"


def test_buying_walks_up_the_order_book():
    assert quick_mod.buy_lots([[7, 2], [8, 1], [12, 5]], 4) == [[7, 2], [8, 1], [12, 1]]
    assert quick_mod.buy_lots([[7, 2]], 3) is None and quick_mod.buy_lots([[7, 2]], 0) == []


def test_a_badge_plan_counts_the_cards_you_have():
    pick = {"level": 2, "cards": [{"hash": "10-A", "name": "A", "have": 1, "sell": [[5, 1], [6, 9]]},
                                  {"hash": "10-B", "name": "B", "have": 0, "sell": [[9, 2]]}]}
    plan = quick_mod.badge_plan(pick, 5)         # 3 levels: A needs 2 more (5 + 6), B needs 3, only 2 listed
    assert plan["levels"] == 3 and plan["cards"][0]["lots"] == [[5, 1], [6, 1]] and plan["short"] == ["B"]
    plan = quick_mod.badge_plan(pick, 4)         # 2 levels: A 1 more, B 2
    assert plan["cost"] == 5 + 18 and plan["buying"] == 3 and not plan["short"]


def quick_world(world, monkeypatch, wallet=1000):
    log = buying_world(monkeypatch)
    monkeypatch.setattr(quick_mod.time, "sleep", lambda x: None)
    monkeypatch.setattr(steam, "buy_order_status", lambda s, o, *a: {"quantity": "9", "quantity_remaining": "0"})
    monkeypatch.setattr(steam, "buy_orders", lambda s: {})  # every order closed once filled
    books = {"7-A": [[3, 5], [4, 5]], "7-B": [[5, 1], [9, 9]]}
    monkeypatch.setattr(steam, "order_book", lambda s, p, h, tries=6: {"sell": books[h], "listed": 10, "wallet": wallet})
    monkeypatch.setattr(steam, "card_set", lambda s, a: {"level": 1, "cards": [{"name": "A", "owned": 0}, {"name": "B", "owned": 0}]})
    f = world["make"]()
    f.prices.game_cards = lambda appid: {"7-A": 3, "7-B": 5, "7-A (Foil)": 40}
    world["cards"] = [card(assetid="x", appid=7, hash="7-B", name="B")]
    return f, log


def test_quick_badge_prices_buys_and_crafts_to_the_top(world, monkeypatch):
    f, log = quick_world(world, monkeypatch)
    f._price_badge(7)
    pick = f.quick_plans()
    assert [c["have"] for c in pick["cards"]] == [0, 1] and [p["target"] for p in pick["plans"]] == [2, 3, 4, 5]
    top = pick["plans"][-1]                      # 4 levels: A ×4 at 3c; B ×3 more: 5c + 9c + 9c
    assert top["cost"] == 12 + 23 and top["buying"] == 7
    f.quick_badge(7, 5)
    assert f.finishing(7) and f.state["quick"]["pick"] is None
    f._do_quick(f.state["queue"][0]["entry"])
    assert ("order", "7-A", 3, 4) in log and ("order", "7-B", 5) in log and ("order", "7-B", 9, 2) in log
    assert log.count(("craft", 7)) == 4 and not f.finishing(7)


def test_quick_badge_run_again_never_buys_the_same_cards_twice(world, monkeypatch):
    # Steam says "too many requests" after the first card was bought: the worker keeps the job
    # and runs it again later. The second run buys only the second card.
    f, log = quick_world(world, monkeypatch)
    f._price_badge(7)
    f.quick_badge(7, 5)
    e = f.state["queue"][0]["entry"]
    real = f._buy_many
    calls = []

    def buy_many(h, price, q):
        calls.append(h)
        if h == "7-B" and len(calls) == 2:
            raise steam.HttpError(429, "", "https://steamcommunity.com/market/")
        return real(h, price, q)
    monkeypatch.setattr(f, "_buy_many", buy_many)
    with pytest.raises(steam.HttpError):
        f._do_quick(e)
    assert e["bought"] == {"7-A": 4} and e["spent"] == 12
    assert f.state["queue"][0]["entry"]["bought"] == {"7-A": 4}       # saved with the queue
    log.clear()
    f._do_quick(e)                               # the run again: 7-A isn't in the inventory yet
    assert not any(x[:2] == ("order", "7-A") for x in log)
    assert ("order", "7-B", 5) in log and ("order", "7-B", 9, 2) in log and log.count(("craft", 7)) == 4


def test_quick_badge_counts_bought_cards_that_reached_the_inventory(world, monkeypatch):
    # the app closed between a purchase and saving it: the inventory shows the cards, so the run
    # after the restart doesn't buy them again
    f, log = quick_world(world, monkeypatch)
    f._price_badge(7)
    f.quick_badge(7, 5)
    e = f.state["queue"][0]["entry"]
    world["cards"] += [card(assetid=f"a{i}", appid=7, hash="7-A", name="A") for i in range(4)]
    f._do_quick(e)
    assert not any(x[:2] == ("order", "7-A") for x in log) and log.count(("craft", 7)) == 4


def test_a_set_run_again_buys_only_what_is_still_missing(world, monkeypatch):
    log = buying_world(monkeypatch)
    monkeypatch.setattr(steam, "cheapest_listing", lambda s, p, h: {"10-B": 6, "10-C": 7}[h])
    f = world["make"]()
    e = {"offer": {"appid": 10, "game": "Game", "missing_hashes": ["10-B", "10-C"]}}
    real = f._buy

    def buy(h, price):
        if h == "10-C" and not e.get("again"):
            raise steam.HttpError(429, "", "https://steamcommunity.com/market/")
        return real(h, price)
    monkeypatch.setattr(f, "_buy", buy)
    with pytest.raises(steam.HttpError):
        f._do_set(e)
    assert e["bought"] == {"10-B": 1} and e["spent"] == 6
    e["again"] = True
    log.clear()
    f._do_set(e)
    assert log == [("order", "10-C", 7), ("craft", 10)]


def test_quick_badge_wont_spend_past_the_wallet(world, monkeypatch):
    f, log = quick_world(world, monkeypatch, wallet=20)
    f._price_badge(7)
    with pytest.raises(ValueError, match="wallet"):
        f.quick_badge(7, 5)
    assert not f.state["queue"] and not f.finishing(7)


def test_pricing_waits_out_a_slow_down_and_goes_on(world, monkeypatch):
    f, log = quick_world(world, monkeypatch)
    asked, slept = [], []
    books = {"7-A": [[3, 5], [4, 5]], "7-B": [[5, 1], [9, 9]]}

    def book(s, p, h, tries=6):
        asked.append(h)
        if len(asked) == 2:                      # the second card is turned away once
            raise steam.HttpError(429, "", "https://steamcommunity.com/market/listings/753/7-B")
        return {"sell": books[h], "listed": 10, "wallet": 1000}
    monkeypatch.setattr(steam, "order_book", book)
    monkeypatch.setattr(quick_mod.time, "sleep", slept.append)
    monkeypatch.setattr(quick_mod.http, "paused_until", lambda url: time.time() + 300)
    f._price_badge(7)
    assert asked == ["7-A", "7-B", "7-B"] and 300 <= slept[0] <= 306 and f.quick_plans()["plans"]
    f._price_badge(7)                            # priced again within 15 min: no new lookups
    assert len(asked) == 3


def test_quick_badge_waits_while_steam_still_holds_the_last_order(world, monkeypatch):
    f, log = quick_world(world, monkeypatch)
    placed = []

    def order(s, h, p, q=1, **kw):              # Steam still counts the last order for a moment
        placed.append((h, p, q))
        if len(placed) == 3:
            raise RuntimeError("You already have an active buy order for this item. You will need to either cancel that order, or wait for it to be fulfilled before you can place a new order.")
        return {"orderid": f"o{len(placed)}"}
    monkeypatch.setattr(steam, "create_buy_order", order)
    f._price_badge(7)
    f.quick_badge(7, 5)
    f._do_quick(f.state["queue"][0]["entry"])
    assert placed[2] == placed[3] and log.count(("craft", 7)) == 4 and not f.finishing(7)


# --- things that went wrong quietly ------------------------------------------------------------
def orders_job(world, monkeypatch):
    log = buying_world(monkeypatch)
    f = world["make"]()
    f.update_settings({"levelup_buying": "orders"})
    f.prices.game_cards = lambda appid: {"7-A": 10, "7-B": 3}
    f.state["levelup"] = {"level": 9, "xp": 0, "xp_to_next": 200, "maxed": 0, "checked": 1,
                          "options": [{"appid": 7, "game": "G", "levels": 1, "cost": 13, "forgone": 0, "source": "market",
                                       "missing_hashes": ["7-A", "7-B"], "missing": ["A", "B"]}]}
    f.level_up()
    return f, log, f.state["queue"][0]["entry"]


def test_a_buy_order_is_on_record_the_moment_its_placed(world, monkeypatch):
    f, log, job = orders_job(world, monkeypatch)
    slow = [True]

    def order(s, h, p, q=1, **kw):
        if h == "7-B" and slow[0]:
            raise steam.HttpError(429)
        log.append(("order", h))
        return {"orderid": h}
    monkeypatch.setattr(steam, "create_buy_order", order)
    with pytest.raises(steam.HttpError):
        f._do("place", job)
    assert [o["hash"] for o in f.state["orders"]] == ["7-A"]            # known, and on disk
    assert [o["hash"] for o in world["make"]().state["orders"]] == ["7-A"]
    slow[0] = False
    f._do("place", job)                                                  # the job stayed queued: only the rest goes up
    assert log == [("order", "7-A"), ("order", "7-B")] and len(f.state["patient"]) == 1
    assert [o["hash"] for o in f.state["orders"]] == ["7-A", "7-B"]


def test_an_order_that_filled_while_the_job_waited_isnt_placed_again(world, monkeypatch):
    f, log, job = orders_job(world, monkeypatch)
    slow = [True]

    def order(s, h, p, q=1, **kw):
        if h == "7-B" and slow[0]:
            raise steam.HttpError(429)
        log.append(("order", h))
        return {"orderid": h}
    monkeypatch.setattr(steam, "create_buy_order", order)
    with pytest.raises(steam.HttpError):
        f._do("place", job)
    f.state["orders"] = []                       # 7-A filled meanwhile: the check took it off the list
    slow[0] = False
    f._do("place", job)
    assert log == [("order", "7-A"), ("order", "7-B")]


def test_a_booster_made_before_a_stop_is_listed_not_made_again(world, monkeypatch):
    made, sold = [], []
    monkeypatch.setattr(steam, "booster_options", lambda s: ([], 900))
    monkeypatch.setattr(steam, "create_booster", lambda s, a, se: made.append(a))
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: [({"assetid": "p1"}, {"market_hash_name": "1-G Booster Pack"})])
    monkeypatch.setattr(steam, "sell", lambda s, asset, receive, *a: sold.append(asset))
    f = world["make"]()
    e = {"booster": {"appid": 1, "name": "G", "series": 1, "gems": 600}, "made": True}
    assert f._do_booster(e) == 1 and made == [] and sold == ["p1"]


def test_orders_steam_refuses_dont_leave_a_set_waiting_for_nothing(world, monkeypatch):
    f, log, job = orders_job(world, monkeypatch)

    def refuse(s, h, p, q=1, **kw):
        raise RuntimeError("You don't have enough funds")
    monkeypatch.setattr(steam, "create_buy_order", refuse)
    with pytest.raises(RuntimeError):
        f._do("place", job)
    f.state["queue"].clear()
    assert f.state["orders"] == [] and f.state["patient"] == [] and not f.finishing(7)


def test_a_card_with_no_price_is_never_turned_into_gems_unasked(world):
    f = world["make"]()
    f.update_settings({"gems": "auto"})
    f.prices.game_cards = lambda appid: {}       # Steam's search came back empty
    f.handle(card(), "drop")
    assert f.state["queue"] == [] and [e["action"] for e in f.state["review"]] == ["gems"]
    f.prices.game_cards = lambda appid: {"10-Hero": 3}   # a real, low price: gems by the rules
    f.handle(card(assetid="2"), "drop")
    assert [j["action"] for j in f.state["queue"]] == ["gems"]


def test_a_card_list_cut_short_is_asked_again_soon(tmp_path):
    p = steam.Prices(str(tmp_path / "prices.json"))
    pages = [found(("7-A", "$0.05", 3), total=12), found()]
    p._ask = lambda url, headers=None: pages.pop(0)
    assert p.game_cards(7) == {"7-A": 5} and not p.complete(7)
    assert p.cache["cards:7"]["ttl"] == p.DOUBT_TTL
    p._ask = lambda url, headers=None: found(("8-A", "$0.05", 3), ("8-B", None, 0))
    assert p.game_cards(8) == {"8-A": 5, "8-B": 0} and p.complete(8) and "ttl" not in p.cache["cards:8"]


def test_a_market_answer_without_its_data_isnt_an_empty_one(tmp_path):
    p = steam.Prices(str(tmp_path / "prices.json"))
    for bad in ({"data": None}, {"data": {"eResult": 21, "results": [], "total_count": 0}}, {}):
        p._ask = lambda url, headers=None: bad
        with pytest.raises(RuntimeError, match="market search"):
            p.game_cards(7)
    assert not p.cache


def test_the_lowest_price_is_read_from_the_items_own_order_book(tmp_path):
    """A search for a field-tested skin answers with the battle-scarred one's price."""
    p, asked = steam.Prices(str(tmp_path / "prices.json")), []
    answers = [{"data": {"success": True, "data": {"amtMinSellOrder": 3066, "eCurrency": 1}}},
               {"data": {"success": True, "data": {"amtMinSellOrder": None, "eCurrency": 1}}}, {"data": {"success": False}}]
    p._ask = lambda url, headers=None: asked.append(url) or answers.pop(0)
    assert p._lowest(730, "AK-47 | Redline (Field-Tested)") == 3066
    assert p._lowest(753, "10-Nobody Sells") is None and p._lowest(753, "10-No Such") is None
    assert "/market/orderbook?" in asked[0] and question(asked[0]) == ("Load", [730, "AK-47 | Redline (Field-Tested)"])


def test_no_price_for_a_sack_of_gems_isnt_remembered_as_one(tmp_path):
    p = steam.Prices(str(tmp_path / "prices.json"))
    p.item_stats = lambda appid, name: {"lowest": None, "median": None, "volume": 0}
    with pytest.raises(RuntimeError, match="sack of gems"):
        p.gem_sack()
    assert "sack" not in p.cache
    p.item_stats = lambda appid, name: {"lowest": 70, "median": 71, "volume": 9}
    assert p.gem_sack() == 70


def test_old_prices_are_dropped_from_the_file(tmp_path):
    now = time.time()
    (tmp_path / "prices.json").write_text(json.dumps({
        "cards:7": {"at": now, "v": {"7-A": 5}}, "cards:8": {"at": now - 30 * 86400, "v": {}},
        "item:730:Case": {"at": now, "v": 5}}))
    assert list(steam.Prices(str(tmp_path / "prices.json")).cache) == ["cards:7"]
    (tmp_path / "prices.json").write_text("{not json")
    assert steam.Prices(str(tmp_path / "prices.json")).cache == {}


def test_an_item_that_got_much_cheaper_goes_back_to_review(world):
    f = world["make"]()
    case = {"assetid": "c1", "appid": 730, "context": 2, "amount": 1, "name": "Case", "hash": "Case",
            "game": "CS2", "icon": "", "kind": "Container"}
    entry = {"id": "c1", "kind": "item", "item": case, "action": "sell", "detail": {"buyer": 400, "receive": 348}}
    assert f._do("sell", entry) == 0 and world["sold"] == []           # you were shown $4.00; it's $1.19 now
    assert [(e["id"], e["detail"]["buyer"]) for e in f.state["items"]["review"]] == [("c1", 119)]
    f.update_settings({"items_min_cents": 200})
    with pytest.raises(RuntimeError, match="under your minimum"):
        f._do("sell", dict(entry, detail={"buyer": 119}))
    f.update_settings({"items_min_cents": 5})
    assert f._do("sell", dict(entry, detail={"buyer": 125})) == 1 and world["sold"] == [("c1", rules.received(119))]


def test_a_new_item_with_one_odd_cheap_listing_waits_for_you(world):
    f = world["make"]()
    world["inventories"] = [{"key": "730/2", "appid": 730, "context": 2, "name": "CS2", "count": 2}]
    case = {"assetid": "c1", "appid": 730, "context": 2, "amount": 1, "name": "Case", "hash": "Case",
            "game": "CS2", "icon": "", "kind": "Container"}
    world["items"]["730/2"] = [case]
    f.update_settings({"items_inventories": ["730/2"], "items_new": "auto"})
    f._check_items(manual=False)
    f.prices.item_stats = lambda appid, name: {"lowest": 40, "median": 119, "volume": 9}
    world["items"]["730/2"] = [case, dict(case, assetid="c2")]
    f._check_items(manual=False)
    assert f.state["queue"] == [] and [e["id"] for e in f.state["items"]["review"]] == ["c2"]


def cancelling(world, monkeypatch):
    """Listings whose items come back as A1, A2, ... when cancelled; counts the inventory reads."""
    f = world["make"]()
    stock, reads, removed = [({"assetid": "X", "classid": "Z", "instanceid": "0"}, {})], [], []

    def remove(s, lid):
        removed.append(lid)
        stock.append(({"assetid": f"A{len(removed)}", "classid": "C", "instanceid": "0"}, {}))
    monkeypatch.setattr(steam, "remove_listing", remove)
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: reads.append(1) or list(stock))
    monkeypatch.setattr(market_mod.time, "sleep", lambda x: None)
    return f, reads, removed


def test_a_listing_isnt_repriced_far_under_what_the_check_showed(world, monkeypatch):
    f, reads, removed = cancelling(world, monkeypatch)
    f.prices.item_stats = lambda appid, h: {"lowest": 15, "median": 16, "volume": 4}
    assert f._do_listing("reprice", {"listing": listing(lowest=40, median=41)}) == 0
    assert removed == [] and world["sold"] == [] and reads == []       # still listed, nothing touched
    assert f._do_listing("reprice", {"listing": listing(lowest=16, median=17)}) == 1 and removed == ["L1"]


def test_cancelling_listings_reads_the_inventory_once_each(world, monkeypatch):
    f, reads, removed = cancelling(world, monkeypatch)
    f.state["baseline"] = True
    world["cards"] = [card(assetid="A1"), card(assetid="A2")]
    for lid in ("L1", "L2", "L3"):
        f._do_listing("cancel", {"listing": listing(listingid=lid)})
    assert removed == ["L1", "L2", "L3"] and len(reads) == 4           # one before the first, one after each
    assert {"A1", "A2", "A3"} <= set(f.state["seen"]) and [e["id"] for e in f.state["review"]] == ["A1", "A2"]


def test_a_cancelled_item_waits_for_review_instead_of_being_listed_again(world, monkeypatch):
    f, reads, removed = cancelling(world, monkeypatch)
    f.update_settings({"items_inventories": ["730/2"], "items_new": "auto"})
    f.state["items"]["seen"]["730/2"] = ["X"]
    f.state["items"]["inventories"] = [{"key": "730/2", "appid": 730, "context": 2, "name": "CS2", "count": 1}]
    case = {"assetid": "A1", "appid": 730, "context": 2, "amount": 1, "name": "Case", "hash": "Case",
            "game": "CS2", "icon": "", "kind": "Container"}
    monkeypatch.setattr(steam, "sellable_items", lambda stock, a, c, n="": [case])
    f._do_listing("cancel", {"listing": listing(appid=730, context=2, hash="Case", name="Case", game="CS2")})
    assert f.state["items"]["seen"]["730/2"] == ["A1", "X"] and f.state["queue"] == []
    assert [e["id"] for e in f.state["items"]["review"]] == ["A1"]


def test_buying_waits_while_steam_still_holds_the_last_order(world, monkeypatch):
    buying_world(monkeypatch)
    f, tries = world["make"](), []

    def order(s, h, p, q=1, **kw):
        tries.append(h)
        if len(tries) == 1:
            raise RuntimeError("You already have an active buy order for this item.")
        return {"orderid": h}
    monkeypatch.setattr(steam, "create_buy_order", order)
    assert f._buy("10-B", 6) is True and tries == ["10-B", "10-B"]


def test_an_order_that_filled_as_it_was_cancelled_counts_as_bought(world, monkeypatch):
    buying_world(monkeypatch, fills=False)
    f = world["make"]()

    def gone(s, o):
        raise RuntimeError("There was a problem cancelling your buy order")
    monkeypatch.setattr(steam, "cancel_buy_order", gone)
    assert f._buy("10-B", 6) is True                                   # no longer open: Steam filled it
    monkeypatch.setattr(steam, "buy_orders", lambda s: {"10-B": 1})    # still open: the cancel really failed
    monkeypatch.setattr(market_mod.MarketParts, "_until_closed", lambda self, o: None)
    with pytest.raises(RuntimeError, match="cancelling"):
        f._buy("10-B", 6)


def test_stopping_stops_the_games_at_once(world, monkeypatch):
    f = world["make"]()
    f.idler.procs = {10}
    f.state["idling"] = {"10": {"since": time.time()}}
    f.update_settings({"farming": False})          # no waiting for the main loop
    assert f.idler.running() == set() and f.state["idling"] == {} and f.status == "Stopped"


def test_starting_a_game_yourself_pauses_without_the_main_loop(world, monkeypatch):
    f = world["make"]()
    f.state["games"] = [{"appid": 20, "name": "Other", "drops": 0, "earned": 0}]
    f.idler.procs = {10}
    monkeypatch.setattr(farm_mod, "game_you_are_playing", lambda ours: 20)
    f._pause_if_playing()
    assert f.idler.running() == set() and f.status == "Paused while you play (Other)"


def test_the_market_chores_dont_run_on_the_main_loop(world, monkeypatch):
    f, ran = world["make"](), []
    monkeypatch.setattr(farm_mod.Farm, "_sync_sales", lambda self: ran.append(threading.current_thread()))
    monkeypatch.setattr(farm_mod.Farm, "_check_orders", lambda self: None)
    f.update_settings({"farming": False})
    f.tick()
    for _ in range(100):
        if ran:
            break
        time.sleep(0.02)
    assert ran and ran[0] is not threading.current_thread()


def test_damaged_files_dont_keep_the_app_from_opening(tmp_path, world):
    f = world["make"]()
    f.state["stats"]["drops"] = 7
    f.save()
    world["make"]()                                 # a good start keeps a copy of what it read
    (tmp_path / "state.json").write_text('{"seen": ["1"], "stats": {"dro')
    (tmp_path / "settings.json").write_text("")
    g = world["make"]()
    assert g.state["stats"]["drops"] == 7 and g.settings["farming"] is True
    assert (tmp_path / "state.json.broken").exists() and any("couldn't be read" in h["text"] for h in g.state["history"])
    (tmp_path / "session.json").write_text("garbage")
    assert not world["make"]().session.signed_in    # signed out, not stuck
    assert "couldn't be read" in (tmp_path / "card-farm.log").read_text()


def test_a_badges_page_that_fails_isnt_taken_for_games_gone(monkeypatch):
    page = (HERE / "badges_page.html").read_text()
    answers = [(200, page), (502, "Bad Gateway")]
    monkeypatch.setattr(steam, "request", lambda url, **kw: answers.pop(0))
    monkeypatch.setattr(steam.time, "sleep", lambda x: None)

    class Signed:
        steamid = "7656"
        cookies = staticmethod(lambda: {})
    with pytest.raises(steam.HttpError):
        steam.badges(Signed)


def test_a_sign_in_steam_wont_renew_ends_at_the_sign_in_screen(world):
    f = world["make"]()
    f.notify = lambda *a: None
    f._renewal_refused(); f._renewal_refused(); f._renewal_refused()
    assert f.session.signed_in                      # three in a minute: could be a hiccup
    f._refused = [time.time() - 3600, time.time() - 1800]
    f._renewal_refused()
    assert not f.session.signed_in and "sign in again" in f.signin_error.lower()


def test_the_order_status_check_names_the_items_market_page(monkeypatch):
    asked = {}
    monkeypatch.setattr(steam, "get_json", lambda url, **kw: asked.update(kw, url=url) or {"success": 1})

    class Signed:
        sessionid = "sid"
        cookies = staticmethod(lambda: {})
    steam.buy_order_status(Signed, "42", "10-Hero & Co")     # without it Steam answers 400
    assert asked["headers"]["Referer"].endswith("/market/listings/753/10-Hero%20%26%20Co") and "buy_orderid=42" in asked["url"]



# --- when to farm ------------------------------------------------------------------------------------
def test_farming_hours_wrap_past_midnight(monkeypatch):
    at = lambda hour: time.mktime((2026, 11, 13, hour, 30, 0, 0, 0, -1))
    assert power.in_hours(0, 0, at(3)) and power.in_hours(5, 5, at(17))      # the same two: all day
    assert power.in_hours(9, 17, at(9)) and not power.in_hours(9, 17, at(17))
    assert power.in_hours(22, 7, at(23)) and power.in_hours(22, 7, at(6)) and not power.in_hours(22, 7, at(12))


def test_a_laptop_on_battery_is_told_apart_from_a_desktop_with_a_wireless_mouse(tmp_path):
    def supply(name, **files):
        (tmp_path / name).mkdir()
        for k, v in files.items():
            (tmp_path / name / k).write_text(v + "\n")
    supply("hidpp_battery_0", type="Battery", scope="Device", status="Discharging")  # the mouse
    assert power._linux(str(tmp_path)) is False
    supply("BAT0", type="Battery", status="Discharging")
    supply("AC", type="Mains", online="0")
    assert power._linux(str(tmp_path)) is True
    (tmp_path / "AC" / "online").write_text("1\n")
    assert power._linux(str(tmp_path)) is False


def test_farming_waits_for_its_hours_and_for_the_charger(world, monkeypatch):
    f = world["make"]()
    f.idler.procs = {10}
    f.state["idling"] = {"10": {"since": time.time()}}
    monkeypatch.setattr(farm_mod, "steam_pid", lambda: 1)
    monkeypatch.setattr(farm_mod.Farm, "_chores", lambda self: None)
    monkeypatch.setattr(power, "in_hours", lambda a, b, now=None: False)
    f.update_settings({"hours_from": 22, "hours_to": 7})
    f.tick()
    assert f.idler.running() == set() and "farming hours (22:00 to 7:00)" in f.status
    monkeypatch.setattr(power, "in_hours", lambda a, b, now=None: True)
    monkeypatch.setattr(power, "on_battery", lambda: True)
    f.idler.procs = {10}
    f.tick()
    assert f.idler.running() == set() and f.status.startswith("Paused on battery")
    assert rules.clean({"hours_from": 30, "hours_to": -2}) == {"hours_from": 23, "hours_to": 0}


# --- backgrounds and emoticons into gems --------------------------------------------------------------
BG = {"hash": "1001-Harbor", "name": "Harbor", "marketable": True, "goo": (1001, 3, 0)}


def test_an_item_whose_gems_are_worth_more_is_suggested_for_gems():
    st = lambda lowest, median=None, volume=5: {"lowest": lowest, "median": median, "volume": volume}
    # 80 gems at 70c a sack are worth about 4.9c; a 4c sale gets you 2c
    action, d = rules.decide_item(BG, st(4), S, gems=80, sack_cents=70)
    assert action == "gems" and d["gems"] == 80 and d["receive"] == 2
    assert rules.decide_item(BG, st(40), S, gems=80, sack_cents=70)[0] == "sell"
    assert rules.decide_item(BG, st(40, volume=0), S, gems=80, sack_cents=70)[0] == "gems"  # doesn't sell
    assert rules.decide_item(dict(BG, marketable=False), st(None), S, gems=80, sack_cents=70)[0] == "gems"
    assert rules.decide_item(BG, st(4), dict(S, items_gems="off"), gems=80, sack_cents=70)[0] == "keep"
    assert rules.decide_item(dict(BG, marketable=False), st(None), S)[0] == "keep"  # no gem value known


def test_inventory_items_carry_their_gem_lookup():
    desc = lambda marketable, goo, cls="item_class_3": {
        "marketable": marketable, "name": "Harbor", "market_hash_name": "1001-Harbor", "icon_url": "",
        "tags": [{"category": "item_class", "internal_name": cls}],
        "owner_actions": [{"link": "javascript:GetGooValue( '%contextid%', '%assetid%', 1001, 3, 0 )"}] if goo else []}
    stock = [({"assetid": "1"}, desc(True, True)), ({"assetid": "2"}, desc(False, True)), ({"assetid": "3"}, desc(False, False)),
             ({"assetid": "4"}, desc(True, True, "item_class_2"))]  # a card: the Cards tab's
    got = steam.sellable_items(stock, 753, 6, "Steam")
    assert [(i["assetid"], i["marketable"], i["goo"]) for i in got] == [("1", True, (1001, 3, 0)), ("2", False, (1001, 3, 0))]


def test_items_worth_more_as_gems_wait_for_review_and_grind_when_you_say(world, monkeypatch):
    f = world["make"]()
    bg = {"assetid": "b1", "appid": 753, "context": 6, "amount": 1, "name": "Harbor", "hash": "1001-Harbor",
          "game": "Steam", "icon": "", "kind": "Profile Background", "marketable": True, "goo": (1001, 3, 0)}
    world["inventories"] = [{"key": "753/6", "appid": 753, "context": 6, "name": "Steam", "count": 1}]
    world["items"] = {"753/6": [bg]}
    f.update_settings({"items_inventories": ["753/6"]})
    f.prices.item_stats = lambda appid, name: {"lowest": 4, "median": 4, "volume": 3}
    f.prices.gems = lambda *a: 80
    f._check_items(manual=True)
    entry = f.state["items"]["review"][0]
    assert entry["action"] == "gems" and entry["detail"]["gems"] == 80
    assert f.state["items"]["worth"] == dict(f.state["items"]["worth"], cents=2, priced=1, of=1)
    ground = []
    monkeypatch.setattr(steam, "grind", lambda s, appid, asset, gems: ground.append((appid, asset, gems)) or gems)
    f.decide_review({"b1"}, "suggested", items=True)
    f._do("gems", f.state["queue"][0]["entry"])
    assert ground == [(1001, "b1", 80)] and f.state["stats"]["gems"] == 80


def test_a_new_background_is_ground_by_itself_only_on_auto(world):
    f = world["make"]()
    bg = lambda a: {"assetid": a, "appid": 753, "context": 6, "amount": 1, "name": "Harbor", "hash": "1001-Harbor",
                    "game": "Steam", "icon": "", "kind": "Profile Background", "marketable": True, "goo": (1001, 3, 0)}
    world["inventories"] = [{"key": "753/6", "appid": 753, "context": 6, "name": "Steam", "count": 1}]
    world["items"] = {"753/6": [bg("b1")]}
    f.update_settings({"items_inventories": ["753/6"], "items_new": "review"})
    f.prices.item_stats = lambda appid, name: {"lowest": 4, "median": 4, "volume": 3}
    f.prices.gems = lambda *a: 80
    f._check_items(manual=False)                      # the first look only learns what's there
    world["items"]["753/6"].append(bg("b2"))
    f._check_items(manual=False)
    assert [e["id"] for e in f.state["items"]["review"]] == ["b2"] and not f.state["queue"]
    f.update_settings({"items_gems": "auto"})
    world["items"]["753/6"].append(bg("b3"))
    f._check_items(manual=False)
    assert [(j["action"], j["entry"]["id"]) for j in f.state["queue"]] == [("gems", "b3")]


# --- Steam sales ----------------------------------------------------------------------------------------
def test_during_a_sale_the_queue_is_explored_and_the_sticker_claimed_once_a_day(world, monkeypatch):
    f = world["make"]()
    done = []
    monkeypatch.setattr(steam, "sale_status", lambda s: {"sale": True, "can_claim": not done.count("sticker"), "next_claim": 0, "queue_task": 0})
    monkeypatch.setattr(steam, "explore_queue", lambda s: done.append("queue") or 12)
    monkeypatch.setattr(steam, "claim_sticker", lambda s: done.append("sticker") or "Cozy Cat")
    f._sale_chore()
    assert done == ["queue"] * extras.QUEUES_A_DAY + ["sticker"] and f.state["sale"]["on"]
    f._next_sale = 0
    f._sale_chore()                                    # the same day: nothing more
    assert len(done) == extras.QUEUES_A_DAY + 1
    f.state["sale"]["day"] = "2000-01-01"              # the next day
    f._next_sale = 0
    done.remove("sticker")
    f._sale_chore()
    assert done.count("queue") == 2 * extras.QUEUES_A_DAY and done.count("sticker") == 1
    assert any("Claimed the sale's free sticker (Cozy Cat)" in h["text"] for h in f.state["history"])


def test_between_sales_nothing_is_explored_and_the_rule_can_be_off(world, monkeypatch):
    f, asked = world["make"](), []
    monkeypatch.setattr(steam, "sale_status", lambda s: asked.append(1) or {"sale": False, "can_claim": False, "next_claim": 0, "queue_task": None})
    monkeypatch.setattr(steam, "explore_queue", lambda s: pytest.fail("no sale, no queue"))
    f._sale_chore()
    f._sale_chore()                                    # asked again only hours later
    assert asked == [1] and not f.state["sale"]["on"]
    f.update_settings({"sale_rewards": False})
    f._next_sale = 0
    f._sale_chore()
    assert asked == [1]


def test_steam_days_turn_over_at_10_in_seattle():
    winter = lambda h: calendar_utc(2026, 12, 20, h)
    assert extras.steam_day(winter(17)) == "2026-12-19" and extras.steam_day(winter(18)) == "2026-12-20"


def calendar_utc(*parts):
    import calendar
    return calendar.timegm((*parts, 0, 0, 0, 0, 0))


def test_the_store_gets_a_token_of_its_own(tmp_path, monkeypatch):
    from cardfarm import auth
    s = auth.Session(str(tmp_path / "session.json"))
    s.steamid, s.refresh_token = "7656", "refresh"
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 86400}).encode()).decode().rstrip("=")
    store_jwt = f"h.{payload}.s"
    monkeypatch.setattr(auth, "post_json", lambda url, data, **kw: {"steamID": "7656", "transfer_info": [
        {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "a"}},
        {"url": "https://steamcommunity.com/login/settoken", "params": {"nonce": "c"}}]})
    hops = []
    monkeypatch.setattr(auth, "post_for_cookies", lambda url, data: hops.append(url) or (200, "", {"steamLoginSecure": f"7656%7C%7C{store_jwt}"}))
    assert s.store_cookies()["steamLoginSecure"] == f"7656%7C%7C{store_jwt}"
    s.store_token()                                    # still fresh: no second sign-in hop
    assert hops == ["https://store.steampowered.com/login/settoken"]
    assert json.load(open(tmp_path / "session.json"))["store_access"] == store_jwt


# --- worth, all-time earnings, alerts ------------------------------------------------------------------
def test_your_cards_are_worth_what_their_known_prices_fetch(world):
    f = world["make"]()
    f._hold([card(assetid="1", hash="10-A"), card(assetid="2", hash="10-A"), card(assetid="3", hash="11-B", appid=11)])
    f.prices.cache["cards:10"] = {"at": time.time() - 10 * 86400, "v": {"10-A": 18}}   # old prices still count
    assert f.worth()["cards"] == {"cents": 2 * rules.received(18), "priced": 2, "of": 3}
    priced = []
    f.prices.game_cards = lambda appid: priced.append(appid)
    f._worth_chore()                                   # the stale or unknown game with the most cards first
    f._worth_chore()                                   # ...one every few minutes
    assert priced == [10]
    f.prices.cache["cards:10"]["at"] = time.time()
    f._next_worth = 0
    f._worth_chore()
    assert priced == [10, 11]


def test_all_time_earnings_and_the_export(world, monkeypatch, tmp_path):
    f = world["make"]()
    day = 86400
    f.state["sales"] = [{"at": time.time() - k * 40 * day, "listingid": str(k), "name": f"Card {k}", "hash": "",
                         "game": "Ember Trading Card" if k % 2 == 0 else "Counter-Strike 2", "appid": 10, "received": 10 + k}
                        for k in range(4)]
    f.state["idled"] = {"10": 7200}
    life = f.lifetime()
    assert len(life["months"]) == 4 and life["card_cents"] == 10 + 12 and life["per_hour"] == 11
    monkeypatch.setattr(market_mod, "_show_file", lambda path: None)
    monkeypatch.setattr(market_mod.os.path, "expanduser", lambda p: str(tmp_path / "Downloads"))
    out = f.export_sales()["path"]
    assert out.startswith(f.data)                      # no Downloads folder: the data folder
    lines = open(out).read().splitlines()
    assert lines[0].startswith("Sold at,") and len(lines) == 5 and lines[1].endswith(",0.13") and lines[-1].endswith(",0.10")  # oldest first


def test_older_sales_are_read_once_and_merged(world, monkeypatch):
    f = world["make"]()
    sale = lambda k, at: {"at": at, "listingid": str(k), "name": "x", "hash": "", "game": "g", "appid": 1, "received": k}
    calls = []

    def since(session, since, most=500):
        calls.append(since)
        return [sale(3, 300), sale(2, 200)] if since else [sale(3, 300), sale(2, 200), sale(1, 100)]
    monkeypatch.setattr(steam, "sales_since", since)
    f._sync_sales()
    assert [s["at"] for s in f.state["sales"]] == [300, 200, 100] and f.state["sales_all"]
    f._sync_sales()
    assert calls == [0, 0, 300]


def test_a_price_alert_fires_once_until_the_price_goes_back(world):
    f = world["make"]()
    f.notify = lambda title, body: told.append(body)
    told, price = [], {"v": 15}
    f.prices.item_stats = lambda appid, name, max_age=None: {"lowest": price["v"], "median": price["v"], "volume": 4}
    f.add_alert({"appid": 753, "hash": "1001-Harbor", "name": "Harbor"}, "above", 20)
    f._alerts_chore()
    assert told == []
    price["v"] = 25
    for _ in range(2):
        f._next_alerts = 0
        f._alerts_chore()
    assert len(told) == 1 and "Harbor sells for $0.25" in told[0]
    price["v"] = 10; f._next_alerts = 0; f._alerts_chore()
    price["v"] = 30; f._next_alerts = 0; f._alerts_chore()
    assert len(told) == 2
    f.add_alert({"appid": 753, "hash": "1001-Harbor", "name": "Harbor"}, "below", 12)
    assert len(f.state["alerts"]) == 2
    f.remove_alert("753/1001-Harbor/above")
    assert [a["when"] for a in f.state["alerts"]] == ["below"]
    with pytest.raises(ValueError):
        f.add_alert({"appid": 753, "hash": "x"}, "sideways", 5)


def test_the_page_gets_everything_new(world):
    f = world["make"]()
    snap = json.loads(api.answer(f, "GET", "/api/state", b"")[2])
    assert {"sale", "worth", "alerts", "alert_search"} <= set(snap) and "lifetime" in snap["sales"]


def test_every_buy_order_is_read_or_none(monkeypatch):
    order = lambda k: {"order": {"buy_orderid": str(k), "quantity": "2", "quantity_remaining": "1"}}
    asked = mine(monkeypatch, {0: ([order(k) for k in range(50)], 64), 50: ([order(k) for k in range(50, 64)], 64)})
    assert len(steam.buy_orders(Me)) == 64 and [a[1:] for a in asked] == [(0, 50, True), (50, 50, True)]
    # one filled between the pages, so the next moved up a place: read again, not taken for filled
    mine(monkeypatch, [([order(k) for k in range(50)], 52), ([order(51)], 51),
                       ([order(k) for k in range(1, 51)], 51), ([order(51)], 51)])
    assert set(steam.buy_orders(Me)) == {str(k) for k in range(1, 52)}
    mine(monkeypatch, {0: ([order(0)], 3), 1: ([], 3)})
    with pytest.raises(RuntimeError, match="all of your buy orders"):
        steam.buy_orders(Me)


# --- redeeming keys ------------------------------------------------------------------------------------
from cardfarm import humble as humble_mod, keys as keys_mod


def test_keys_are_found_in_any_text():
    text = "Thanks!\nYour key: abcde-12345-fghij\nSame again ABCDE-12345-FGHIJ, a 5x5 one AAAAA-BBBBB-CCCCC-DDDDD-EEEEE.\n" \
           "Not keys: XXXXX-XXXXX, 123456-12345-12345, order AB12C-DE34F-GH56I-JK78"
    assert [k for k, _ in keys_mod.find_titled_keys(text)] == ["ABCDE-12345-FGHIJ", "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE"]


def test_keys_are_redeemed_in_order_and_wait_out_steams_limit(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    answers = {"AAAAA-AAAAA-AAAA1": {"code": 0, "names": ["Paper Lanterns"]}, "AAAAA-AAAAA-AAAA2": {"code": 9, "names": ["Tidewater"]},
               "AAAAA-AAAAA-AAAA3": {"code": 14, "names": []}, "AAAAA-AAAAA-AAAA4": {"code": 53, "names": []}}
    tried = []
    monkeypatch.setattr(steam, "redeem_key", lambda s, k: tried.append(k) or answers[k])
    f.add_keys("AAAAA-AAAAA-AAAA1 AAAAA-AAAAA-AAAA2\nAAAAA-AAAAA-AAAA3 AAAAA-AAAAA-AAAA4 AAAAA-AAAAA-AAAA5")
    for _ in range(100):
        if "keys" not in f.busy:
            break
        time.sleep(0.02)
    snap = f.keys_snapshot()
    assert [k["status"] for k in snap["list"]] == ["added", "owned", "invalid", "waiting", "waiting"]
    assert snap["paused_until"] > time.time() + 3000 and tried[-1] == "AAAAA-AAAAA-AAAA4"
    assert all(k["key"].startswith("•••••-") for k in snap["list"])          # the page never sees whole keys
    assert sys.platform == "win32" or oct(os.stat(f._keys_path()).st_mode & 0o777) == "0o600"
    f._keys_chore()                                                           # the hour isn't up: nothing
    assert len(tried) == 4
    with pytest.raises(ValueError):
        f.add_keys("AAAAA-AAAAA-AAAA1")                                       # nothing new in it
    f.clear_keys("done")
    assert [k["status"] for k in f.keys_snapshot()["list"]] == ["waiting", "waiting"]
    f._key_box = None                                                         # read back from keys.json
    assert len(f._keys()["list"]) == 2


def test_keys_that_needed_their_base_game_are_tried_again_once_a_key_is_added(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    have = set()
    def redeem(s, k):
        tried.append(k)
        if k == "AAAAA-AAAAA-AAAA2":
            have.add("base")
            return {"code": 0, "names": ["Base Game"]}
        return {"code": 0 if "base" in have else 24, "names": []}
    tried = []
    monkeypatch.setattr(steam, "redeem_key", redeem)
    f.add_keys("AAAAA-AAAAA-AAAA1 AAAAA-AAAAA-AAAA2")                         # the DLC comes up first
    for _ in range(100):
        if "keys" not in f.busy:
            break
        time.sleep(0.02)
    assert tried == ["AAAAA-AAAAA-AAAA1", "AAAAA-AAAAA-AAAA2", "AAAAA-AAAAA-AAAA1"]
    assert [k["status"] for k in f.keys_snapshot()["list"]] == ["added", "added"]
    # still no base game: tried once more after the next added key, not over and over
    f._key_box["list"].append({"key": "AAAAA-AAAAA-AAAA3", "id": "x3", "status": "needs_base", "names": [], "at": time.time()})
    assert f._retry_needs_base() == 0


def test_pasted_keys_keep_the_title_on_their_line():
    text = "Your key: abcde-12345-fghij\n1. Portal 2 - Steam key: AAAAA-AAAAA-AAAA1\n" \
           "Untitled Goose Game AAAAA-AAAAA-AAAA2, Tidewater: AAAAA-AAAAA-AAAA3\n• AAAAA-AAAAA-AAAA4"
    assert keys_mod.find_titled_keys(text) == [("ABCDE-12345-FGHIJ", None), ("AAAAA-AAAAA-AAAA1", "Portal 2"),
                                              ("AAAAA-AAAAA-AAAA2", "Untitled Goose Game"),
                                              ("AAAAA-AAAAA-AAAA3", "Tidewater"), ("AAAAA-AAAAA-AAAA4", None)]


def test_keys_for_games_you_have_are_not_spent_on_steams_limit(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    monkeypatch.setattr(steam, "owned_names", lambda s: {10: "Portal 2"})
    answers = {"AAAAA-AAAAA-AAAA2": {"code": 0, "names": ["Tidewater"]}, "AAAAA-AAAAA-AAAA4": {"code": 0, "names": ["Paper Lanterns"]}}
    tried = []
    monkeypatch.setattr(steam, "redeem_key", lambda s, k: tried.append(k) or answers[k])
    f.add_keys("Portal 2: AAAAA-AAAAA-AAAA1\nTidewater: AAAAA-AAAAA-AAAA2\nTidewater again: AAAAA-AAAAA-AAAA4\n"
               "tidewater AAAAA-AAAAA-AAAA3")
    for _ in range(100):
        if "keys" not in f.busy:
            break
        time.sleep(0.02)
    snap = f.keys_snapshot()
    # Portal 2 is owned; the second plain "Tidewater" was just added; "Tidewater again" isn't a known title
    assert tried == ["AAAAA-AAAAA-AAAA2", "AAAAA-AAAAA-AAAA4"]
    assert [(k["status"], k.get("skipped", False)) for k in snap["list"]] == [
        ("owned", True), ("added", False), ("added", False), ("owned", True)]


def test_humble_sign_in_is_kept_once_humble_says_so(world, monkeypatch, tmp_path):
    f = world["make"]()
    with pytest.raises(ValueError):
        f.humble_sign_in()                                                    # no window to open it in
    opened = []
    f.open_humble = lambda url, check: opened.append((url, check))
    f.humble_sign_in()
    url, check = opened[0]
    assert url.startswith("https://www.humblebundle.com/")
    monkeypatch.setattr(humble_mod.http, "request", lambda u, cookies=None, **kw: (200, '{"status": "anonymous"}'))
    assert check({"x": "1"}) is False and not f.humble_snapshot()["signed_in"]
    monkeypatch.setattr(humble_mod.http, "request", lambda u, cookies=None, **kw: (200, '{"status": "active", "email": "me@example.com"}'))
    assert check({"x": "1"}) is True
    assert f.humble_snapshot() == dict(f.humble_snapshot(), signed_in=True, who="me@example.com")
    assert sys.platform == "win32" or oct(os.stat(tmp_path / "humble.json").st_mode & 0o777) == "0o600"
    f.humble_sign_out()
    assert not f.humble_snapshot()["signed_in"]


def humble_item(title, key=None, kind="steam", expired=False):
    """A library item the way Humble's filterUserLibrary returns it (2026-11-14, trimmed)."""
    return {"id": f"{title}/{key}", "productEntitlementId": f"pe-{title}-{key}", "title": title, "itemType": "content-entitlement",
            "entitlements": {"downloads": [], "keys": [
        {"title": title, "keyIntegrationId": kind, "expired": expired, "redeemedAt": "2026-01-01T00:00:00Z" if key else None,
         "redemptionData": {"keyFormatted": key, "externalOrderStatus": None, "externalAccountName": None}}]}}


def test_humble_titles_match_steam_names_only_when_sure():
    names = humble_mod.OwnedNames(["OCTOPATH TRAVELER II", "A Plague Tale: Requiem", "Disco Elysium", "Nioh 2 – The Complete Edition",
                                   "LEGO® 2K Drive", "Legacy of Kain™ Soul Reaver 1&2 Remastered", "Stray Gods: The Roleplaying Musical",
                                   "Shadow Gambit: The Cursed Crew", "The Legend of Tianding", "Wizard of Legend", "Just Cause",
                                   "Kane & Lynch: Dead Men", "DARK SOULS™ III", "Tomb Raider: Legend", "Tomb Raider: Anniversary"])
    for title in ("Octopath Traveler 2", "Plague Tale: Requiem", "Disco Elysium - The Final Cut", "Nioh 2: The Complete Collection",
                  "LEGO 2K Drive Awesome Edition", "Legacy of Kain™ Soul Reaver 1-2 Remastered ROW (ROW)",
                  "(NEW 2025) Shadow Gambit: The Cursed Crew (ROW)", "Legend of Tianding", "Sir Whoopass(tm)" * 0 + "Wizard of Legend"):
        assert names.owns(title), title
    for title in ("Wizard of Legend 2", "Just Cause Collection", "Kane & Lynch Collection", "DARK SOULS™ III - Ashes of Ariandel™",
                  "Tomb Raider", "Midnight Suns - Doctor Strange Defenders Skin", "",
                  "Stray Gods"):                                               # a short name: by app id, not by name
        assert not names.owns(title), title                                    # a sequel, more games, DLC, unsure: by app id or queued
    hits = [(1, "Dead Cells"), (1204130, "Dead Cells: The Bad Seed")]
    assert humble_mod.store_match("Dead Cells: The Bad Seed (ROW)", hits) == 1204130
    assert humble_mod.store_match("Dead Cells: Return to Castlevania", hits) is None
    assert humble_mod.store_match("Witcher Tales Thronebreaker", [(973760, "Thronebreaker: The Witcher Tales")]) == 973760
    assert humble_mod.store_match("Wizard of Legend 2", [(1, "Wizard of Legend")]) is None


def test_humble_revealed_steam_keys_are_read():
    items = [humble_item("Paper Lanterns", "AAAAA-AAAAA-AAAA1"), humble_item("One Month of IGN Plus", kind="generic"),
             humble_item("Unrevealed"), humble_item("Old", "AAAAA-AAAAA-AAAA9", expired=True)]
    assert humble_mod.steam_keys(items) == [("AAAAA-AAAAA-AAAA1", "Paper Lanterns")]        # revealed, unexpired Steam keys only


def test_humble_library_pages_are_read_through_the_page_itself(monkeypatch):
    monkeypatch.setattr(humble_mod.time, "sleep", lambda s: None)
    library = {n: [{"id": f"{n}-{i}"} for i in range(5)] for n in (1, 2, 3)}
    page, kept, ran, shown = ["1"], {}, [], []

    def js(code):                                                              # a fake of Humble's page
        ran.append(code)
        if "pushState" in code:
            kept.clear()
            page[0] = code.split("?page=")[1].split("'")[0]                    # its router fetches that page
            kept[page[0]] = {"results": library[int(page[0])], "pagination": {"page": 1, "totalPages": 3}}
            return ""
        if code.startswith("window.__cfLib.pages["):
            n = code.split("[")[1].split("]")[0]
            return json.dumps(kept[n]) if n in kept else ""
        return ""
    items = humble_mod.read_library_pages(js, lambda p, n: shown.append((p, n)))
    assert [it["id"] for it in items] == [f"{n}-{i}" for n in (1, 2, 3) for i in range(5)]
    assert ran[0] == humble_mod.LIBRARY_HOOK and "?page=1" in [c for c in ran if "pushState" in c][-1]
    assert shown[-1] == (3, 3)


def test_humble_scan_reads_the_library_and_queues_keys_for_games_you_dont_have(world, monkeypatch):
    f = world["make"]()
    f._humble_box = {"cookies": {"session": "x"}}
    monkeypatch.setattr(keys_mod, "GAP", 0)
    monkeypatch.setattr(humble_mod, "STORE_GAP", 0)
    monkeypatch.setattr(humble_mod.http, "request", lambda u, cookies=None, **kw: (200, '{"status": "active"}'))
    f._humble_scan()                                                           # no window to read it in
    assert "window" in f.humble_snapshot()["last_scan"]["error"]
    library = [humble_item("Paper Lanterns", "AAAAA-AAAAA-AAAA1"),            # owned, by name
               humble_item("Brand New", "AAAAA-AAAAA-AAAA2"), humble_item("Brand New", "AAAAA-AAAAA-AAAA4"),  # two copies
               humble_item("One Month of IGN Plus", kind="generic"), humble_item("Also New", "AAAAA-AAAAA-AAAA3"),
               humble_item("Paper Lanterns - Moth Pack", "AAAAA-AAAAA-AAAA5"),    # owned DLC: by app id
               humble_item("Paper Lanterns - Lamp Pack", "AAAAA-AAAAA-AAAA6"),    # DLC not owned
               humble_item("Not Yet")]
    reads, searched = [], []
    f.humble_page = lambda url, work: reads.append(url) or library
    monkeypatch.setattr(steam, "owned_names", lambda s: {1: "Paper Lanterns", 2: "Elsewhere"})
    monkeypatch.setattr(steam, "owned_apps", lambda s: {1, 2, 501})
    store = {"Paper Lanterns - Moth Pack": [(501, "Paper Lanterns - Moth Pack")], "Paper Lanterns - Lamp Pack": [(502, "Paper Lanterns: Lamp Pack")]}
    monkeypatch.setattr(steam, "store_search", lambda term: searched.append(term) or store.get(term, []))
    f.queue_keys([("AAAAA-AAAAA-AAAA9", "Pasted by hand")], "pasted")
    f._keys()["paused_until"] = time.time() + 3600                            # Steam's hourly limit: nothing redeems yet
    f._humble_scan()
    scan = f.humble_snapshot()["last_scan"]
    assert scan == dict(scan, items=8, steam_keys=6, titles=5, owned=2, queued=3, spare=1, dropped=0, unrevealed=1) and "error" not in scan
    assert reads == [humble_mod.LIBRARY] and "Brand New" in searched and "Paper Lanterns" not in searched
    waiting = {k["key"]: k["names"][0] for k in f._keys()["list"] if k["status"] == "waiting" and k["source"] == "humble"}
    assert waiting == {"AAAAA-AAAAA-AAAA2": "Brand New", "AAAAA-AAAAA-AAAA3": "Also New", "AAAAA-AAAAA-AAAA6": "Paper Lanterns - Lamp Pack"}
    searched.clear()
    f._humble_scan()                                                           # again: nothing new, nothing searched twice
    assert f.humble_snapshot()["last_scan"]["queued"] == 0 and searched == []
    # Steam turns the first Brand New copy down as used: the second gets its turn; Also New was bought meanwhile
    box = f._keys()
    next(k for k in box["list"] if k["key"] == "AAAAA-AAAAA-AAAA2")["status"] = "used"
    monkeypatch.setattr(steam, "owned_names", lambda s: {1: "Paper Lanterns", 3: "Also New"})
    f._humble_scan()
    scan = f.humble_snapshot()["last_scan"]
    assert scan["queued"] == 1 and scan["dropped"] == 1
    waiting = {k["key"] for k in f._keys()["list"] if k["status"] == "waiting"}
    assert waiting == {"AAAAA-AAAAA-AAAA4", "AAAAA-AAAAA-AAAA6", "AAAAA-AAAAA-AAAA9"}  # the pasted key stays put
    f.humble_page = lambda url, work: library[:1] * 5             # the same item on every page
    f._humble_scan()
    assert "same items" in f.humble_snapshot()["last_scan"]["error"]


def test_humble_reveal_picks_only_keys_worth_revealing(world, monkeypatch):
    f = world["make"]()
    f._humble_box = {"cookies": {"session": "x"}}
    monkeypatch.setattr(humble_mod, "STORE_GAP", 0)
    monkeypatch.setattr(steam, "owned_names", lambda s: {1: "Paper Lanterns"})
    monkeypatch.setattr(steam, "owned_apps", lambda s: {1})
    monkeypatch.setattr(steam, "store_search", lambda term: [])
    items = [humble_item("Paper Lanterns"),                                    # owned: stays giftable
             humble_item("Brand New", "AAAAA-AAAAA-AAAA2"), humble_item("Brand New"),   # a revealed copy already
             humble_item("Fresh Game"), humble_item("Fresh Game"),             # two unrevealed copies: one
             humble_item("Gone Game", expired=True)]
    result = f._sort_humble_keys(humble_mod.steam_keys(items), humble_mod.steam_unrevealed(items))
    assert [r["title"] for r in result["to_reveal"]] == ["Fresh Game"]
    assert result["to_reveal"][0]["id"] == "pe-Fresh Game-None"


def test_humble_reveal_presses_reveal_and_queues_the_key(world, monkeypatch):
    monkeypatch.setattr(humble_mod.time, "sleep", lambda s: None)
    page = {"drawn": 0, "pressed": False, "confirmed": False}

    def js(code):                                                              # an item page that asks "are you sure"
        if code == humble_mod.REVEAL_KIT:
            return ""
        assert '("Fresh Game"' in code                                        # everything goes by the game's own card
        if code.startswith("__cfReveal.press("):
            page["drawn"] += 1
            if page["drawn"] < 3:
                return "none"                                                  # still drawing
            page["pressed"] = True
            return "pressed"
        if code.startswith("__cfReveal.look("):
            if page["pressed"] and not page["confirmed"]:
                page["confirmed"] = True
                return json.dumps({"keys": [], "pressed": "Reveal Key", "card": True, "reveal": False})
            return json.dumps({"keys": ["BBBBB-BBBBB-BBBB1"] if page["confirmed"] else [], "pressed": "", "card": True,
                               "reveal": not page["pressed"]})
    assert humble_mod.reveal_in_page(js, "Fresh Game") == "BBBBB-BBBBB-BBBB1" and page["confirmed"]
    with pytest.raises(ValueError, match="no Reveal button"):
        humble_mod.reveal_in_page(lambda code: "none" if "press(" in code else '{"keys": []}', "Fresh Game", wait=0)
    with pytest.raises(ValueError, match="more than one"):                     # two Reveal buttons under one title
        humble_mod.reveal_in_page(lambda code: '{"keys": [], "card": "many"}', "Fresh Game", wait=5)
    with pytest.raises(humble_mod.OutOfStock):                                 # Humble has no keys left for it
        humble_mod.reveal_in_page(lambda code: '{"keys": [], "card": true, "reveal": true, "oos": true}', "Fresh Game", wait=5)
    # a press before Humble's page is ready does nothing: pressed again while the button is still there
    early = {"presses": 0}

    def slow_page(code):
        if "press(" in code:
            early["presses"] += 1
            return "pressed"
        if "look(" in code:
            done = early["presses"] >= 2                                       # the second press is the one that takes
            return json.dumps({"keys": ["CCCCC-CCCCC-CCCC1"] if done else [], "card": True, "reveal": not done})
        return ""
    assert humble_mod.reveal_in_page(slow_page, "Fresh Game", again=0) == "CCCCC-CCCCC-CCCC1" and early["presses"] == 2
    # until Humble's page has wired the button up a press is held back; past force_after it goes anyway
    held = {"codes": []}

    def unwired(code):
        if "press(" in code:
            held["codes"].append(code)
            return "pressed" if code.endswith("true)") else "not ready"
        if "look(" in code:
            done = any(c.endswith("true)") for c in held["codes"])
            return json.dumps({"keys": ["DDDDD-DDDDD-DDDD1"] if done else [], "card": True, "reveal": not done})
        return ""
    clock, real_time = iter(range(0, 1000, 5)), humble_mod.time.time
    monkeypatch.setattr(humble_mod.time, "time", lambda: next(clock))
    assert humble_mod.reveal_in_page(unwired, "Fresh Game", force_after=20) == "DDDDD-DDDDD-DDDD1"
    assert held["codes"][0].endswith("false)") and held["codes"][-1].endswith("true)")
    monkeypatch.setattr(humble_mod.time, "time", real_time)
    with pytest.raises(ValueError, match="didn't respond"):                    # but not forever
        humble_mod.reveal_in_page(lambda code: "pressed" if "press(" in code else '{"keys": [], "card": true, "reveal": true}',
                                  "Fresh Game", again=0)

    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    f._humble_box = {"cookies": {"session": "x"}, "last_scan": {"to_reveal": [{"id": "pe-2", "title": "Broken Page"},
                                                                            {"id": "pe-1", "title": "Fresh Game"}]}}
    with pytest.raises(ValueError):
        type(f).humble_reveal(type("Empty", (), {"_humble": lambda s: {}})())   # nothing picked yet
    opened = []
    f._keys()["paused_until"] = time.time() + 3600
    f.humble_page = lambda url, work, show=False: opened.append((url, show)) or (work(js) if url.endswith("pe-1") else (_ for _ in ()).throw(ValueError("no Reveal button")))
    page.update(drawn=5, pressed=False, confirmed=True)
    f._humble_reveal()
    # a page that fails no longer stops the rest
    assert opened == [("https://www.humblebundle.com/home/library/pe-2", True), ("https://www.humblebundle.com/home/library/pe-1", True)]
    assert [(k["names"], k["source"]) for k in f._keys()["list"]] == [(["Fresh Game"], "humble")]
    assert [r["title"] for r in f._humble()["last_scan"]["to_reveal"]] == ["Broken Page"]   # the failed one waits for next time
def test_a_save_that_fails_doesnt_end_the_farm_or_its_queue(world, monkeypatch):
    f = world["make"]()
    f._worker = f._watch = lambda: None
    ticks = []

    def tick():
        ticks.append(1)
        if len(ticks) == 2:
            raise KeyboardInterrupt  # the test's way out of the endless loop

    def save():
        raise PermissionError("Access is denied: state.json")  # held open by a virus scanner
    f.tick, f.save = tick, save
    monkeypatch.setattr(f._wake, "wait", lambda t: None)
    with pytest.raises(KeyboardInterrupt):  # the loop went on to its next round
        f.run()
    g = world["make"]()
    g.save = save
    g._enqueue("sell", {"id": "1", "kind": "card", "card": card(), "detail": {}})
    monkeypatch.setattr(farm_mod.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):  # the worker went on after the job too
        g._worker()
    assert world["sold"] == [("1", rules.received(50))] and g.state["queue"] == []


def test_a_booster_pack_with_no_price_isnt_listed_at_the_minimum(world, monkeypatch):
    sold = []
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: [({"assetid": "p1"}, {"market_hash_name": "1-G Booster Pack"})])
    monkeypatch.setattr(steam, "sell", lambda s, asset, receive, *a: sold.append((asset, receive)))
    f = world["make"]()
    f.prices.item_stats = lambda appid, name: {"lowest": None, "median": None, "volume": 0}
    e = {"booster": {"appid": 1, "name": "G", "series": 1, "gems": 600}, "made": True}
    with pytest.raises(RuntimeError, match="no price"):
        f._do_booster(e)                          # not listed for 5c: 600 gems are worth more than that
    assert sold == []


def test_a_card_that_fell_under_your_minimum_isnt_listed(world):
    f = world["make"]()
    f.update_settings({"min_sell_cents": 10})
    f.prices.game_cards = lambda appid: {"10-Hero": 4}    # 30c when it was queued, 4c now
    with pytest.raises(RuntimeError, match="under your minimum"):
        f._do("sell", {"kind": "card", "card": card(), "detail": {"buyer": 30}})
    assert world["sold"] == []
    f._do("sell", {"kind": "card", "card": card(), "detail": {"buyer": 4}, "chosen": True})  # you saw 4c and chose to sell
    assert world["sold"] == [("1", rules.received(4))]


def test_cancelling_buy_orders_goes_on_past_one_that_just_filled(world, monkeypatch):
    log = buying_world(monkeypatch)
    f = world["make"]()
    f.state["orders"] = [{"orderid": o, "hash": f"7-{o}", "price": 5, "quantity": 1, "placed": 1, "job": "j"} for o in "AB"]

    def cancel(s, o):
        if o == "A":
            raise RuntimeError("Steam didn't cancel the buy order")  # it filled a moment ago
        log.append(("cancel", o))
    monkeypatch.setattr(steam, "cancel_buy_order", cancel)
    monkeypatch.setattr(steam, "buy_orders", lambda s: {"B": 1})
    f.cancel_orders("all")
    assert log == [("cancel", "B")] and f.state["orders"] == []


def test_level_up_orders_stay_within_the_plan_when_prices_rose(world, monkeypatch):
    f, log, job = orders_job(world, monkeypatch)                 # planned at 13c for the set
    f.prices.game_cards = lambda appid: {"7-A": 100, "7-B": 100}  # dearer since Level up looked
    with pytest.raises(RuntimeError, match="cost more now"):
        f._do("place", job)
    f.state["queue"].clear()
    assert log == [] and f.state["orders"] == [] and not f.finishing(7)


def test_a_booster_unpacks_as_many_sacks_as_it_needs_from_one_stack(world, monkeypatch):
    unpacked = []
    monkeypatch.setattr(steam, "booster_options", lambda s: ([], 100))
    monkeypatch.setattr(steam, "gem_stock", lambda s: {"gems": 100, "sacks": 5, "gems_id": "g", "sack_ids": ["S1"],
                                                       "sack_amounts": [5]})
    monkeypatch.setattr(steam, "pack_gems", lambda s, a, n, unpack=False: unpacked.append((a, n, unpack)))
    monkeypatch.setattr(steam, "create_booster", lambda s, a, se: (_ for _ in ()).throw(RuntimeError("stop here")))
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: [])
    f = world["make"]()
    with pytest.raises(RuntimeError, match="stop here"):
        f._do_booster({"booster": {"appid": 1, "name": "G", "series": 1, "gems": 1200}})  # 100 loose + 2 sacks
    assert unpacked == [("S1", 2, True)]


def test_gem_stock_counts_each_stack_of_sacks(monkeypatch):
    monkeypatch.setattr(steam, "_inventory", lambda s, a, c: [
        ({"assetid": "S1", "amount": "3"}, {"market_hash_name": "753-Sack of Gems"}),
        ({"assetid": "G1", "amount": "450"}, {"market_hash_name": "753-Gems"})])
    assert steam.gem_stock(None) == {"gems": 450, "gems_id": "G1", "sacks": 3, "sack_ids": ["S1"], "sack_amounts": [3]}


def test_an_order_placed_while_the_orders_are_read_isnt_taken_for_filled(world, monkeypatch):
    f = world["make"]()
    f.state["patient"] = [{"appid": 7, "game": "G", "hashes": ["7-A"], "job": "j"}]

    def read(s):  # the queue places an order while Steam's list is on its way
        f.state.setdefault("orders", []).append({"orderid": "N", "hash": "7-A", "price": 5, "quantity": 1,
                                                 "placed": time.time(), "job": "j"})
        return {}
    monkeypatch.setattr(steam, "buy_orders", read)
    f._check_orders()
    assert [o["orderid"] for o in f.state["orders"]] == ["N"]


def test_a_game_stopped_on_another_thread_meanwhile_doesnt_break_the_running_list():
    idl = idler.Idler("unused")

    class Stopped:
        def poll(self):
            idl.procs.pop(1, None)  # the window's Stop got to it first
            return 0
    idl.procs = {1: Stopped()}
    assert idl.running() == set()


def test_a_euro_wallets_farm_orders_and_logs_in_euros(world, monkeypatch):
    monkeypatch.setattr(steam, "wallet_rate", lambda session, prices: {"currency": 3, "rate": 0.9})
    placed = []
    monkeypatch.setattr(steam, "create_buy_order", lambda s, h, p, q=1, **kw: placed.append(kw) or {"orderid": "o1"})
    f = world["make"]()
    assert f._place_order("10-Hero", 9) == {"orderid": "o1"} and placed[0]["currency"] == 3
    assert f.money(150) == "1.50 EUR" and f.snapshot()["currency"] == "EUR"


# --- 1.1 test findings (Dec 2026): the window and the wallet ------------------------------------------
def wait_keys(f):
    for _ in range(200):
        if "keys" not in f.busy:
            return
        time.sleep(0.02)


def test_the_window_never_asks_steam_for_the_wallet(world, monkeypatch):
    """The window's state reads the wallet as last found: no request, no price lock - Steam
    asking to slow down while the window reads used to freeze the app (two locks, taken in
    opposite orders) or, with no wallet known yet, fail the whole window."""
    f = world["make"]()
    monkeypatch.setattr(steam, "wallet_rate", lambda s, p: (_ for _ in ()).throw(steam.HttpError(429, "", "x")))
    f._quick()["badges"]["10"] = 2
    f.prices.cache["cards:10"] = {"at": time.time(), "v": {"10-Hero": 5}}
    assert f.snapshot()["currency"] == "USD"                 # nothing known yet: dollars, and no error
    took = threading.Event()

    def pricing():                                           # a market lookup holding the price lock
        with f.prices.lock:
            took.set()
            time.sleep(1.5)
    threading.Thread(target=pricing, daemon=True).start()
    took.wait(1)
    t = time.time()
    f.snapshot()
    assert time.time() - t < 0.5                             # didn't wait for the price lock


def test_the_wallet_is_known_after_a_restart_and_a_failed_refresh_waits(tmp_path, monkeypatch):
    p = steam.Prices(str(tmp_path / "prices.json"))
    p.session = SignedIn()
    asked = []
    monkeypatch.setattr(steam, "wallet_rate", lambda s, prices: asked.append(1) or {"currency": 3, "rate": 0.9})
    assert p.wallet() == (3, 0.9) and p.currency == 3
    p._save(now=True)
    again = steam.Prices(str(tmp_path / "prices.json"))     # a restart: euros before any lookup
    again.session = SignedIn()
    assert again.currency == 3 and again.known_wallet() == (3, 0.9)
    again.session = None
    assert again.currency == steam.USD                       # signed out: the market shows dollars
    again.session = SignedIn()
    again.cache["wallet:7656"]["at"] -= 7 * 3600             # stale
    monkeypatch.setattr(steam, "wallet_rate", lambda s, prices: asked.append(2) or (_ for _ in ()).throw(RuntimeError("429")))
    for _ in range(5):
        assert again.wallet() == (3, 0.9)                     # the last answer stands...
    assert asked.count(2) == 1                               # ...and Steam is asked once, not on every price
    fresh = steam.Prices(str(tmp_path / "other.json"))
    fresh.session = SignedIn()
    with pytest.raises(RuntimeError):
        fresh.wallet()                                       # never found: nothing is priced in a guessed currency


def test_unlisted_cards_stay_unpriced_and_cache_values_are_converted(world, monkeypatch):
    f = world["make"]()
    f.prices = steam.Prices(f._path("prices.json"))
    f.prices.session = SignedIn()
    f.prices.cache["wallet:7656"] = {"at": time.time(), "v": {"currency": 8, "rate": 150.0}}  # yen
    assert f.prices.local(0) == 0 and f.prices.local(None) is None and f.prices.local(1) == 150
    f.prices.cache["cards:10"] = {"at": time.time(), "v": {"10-Hero": 100, "10-Villain": 0}}
    assert f.prices.known_cards(10) == {"10-Hero": 15000, "10-Villain": 0}
    assert f._card_price(10, "10-Hero") == 15000             # Worth: yen, not US cents shown as yen
    assert f._game_value(10) == 7500


def test_money_settings_follow_the_wallet_once(world):
    f = world["make"]()
    f.update_settings({"min_sell_cents": 3, "set_budget_cents": 50, "levelup_budget_cents": 0})
    f.state["alerts"] = [{"id": "a", "cents": 20}]
    f.prices.cache["wallet:7656"] = {"at": time.time(), "v": {"currency": 8, "rate": 150.0}}
    f._currency_chore()
    s = f.settings
    assert (s["min_sell_cents"], s["set_budget_cents"], s["levelup_budget_cents"]) == (450, 7500, 0)  # 0: no limit
    assert f.state["alerts"][0]["cents"] == 3000 and s["money_currency"] == "JPY"
    f._currency_chore()
    assert f.settings["min_sell_cents"] == 450               # once
    f.prices.cache["wallet:7656"]["v"] = {"currency": 1, "rate": 1.0}
    f._currency_chore()
    assert f.settings["min_sell_cents"] == 3 and f.settings["money_currency"] == "USD"  # and back


def test_what_the_seller_gets_is_worked_out_fast_and_the_same():
    def slow(b):
        r = b
        while r > 0 and r + rules.fees(r) > b:
            r -= 1
        return r
    assert all(rules.received(b) == slow(b) for b in range(0, 3000))
    t = time.time()
    rules.received(125_000_000)                              # 50 dollars in dong
    assert time.time() - t < 0.05


def test_a_bad_setting_falls_back_instead_of_stopping_the_app(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps(
        {"stall_minutes": "abc", "hours_from": None, "never_touch": None, "items_keep": 5, "min_sell_cents": 1e400,
         "set_budget_cents": "NaN", "theme": "pink", "sell": "review"}))
    s = rules.load_settings(str(tmp_path / "settings.json"))
    assert s["stall_minutes"] == rules.DEFAULTS["stall_minutes"] and s["never_touch"] == []
    assert s["min_sell_cents"] == rules.DEFAULTS["min_sell_cents"] and (s["theme"], s["sell"]) == ("pink", "review")


# --- the files -------------------------------------------------------------------------------------
def test_a_file_that_cant_be_opened_is_left_alone(tmp_path):
    p = tmp_path / "session.json"
    p.write_text('{"steamid": "7656"}')
    p.chmod(0)
    try:
        if os.access(p, os.R_OK):
            pytest.skip("running as root: every file can be read")
        assert steam.files.read_json(str(p), {}) == {}
        assert p.exists() and not (tmp_path / "session.json.broken").exists()   # not taken for damaged
    finally:
        p.chmod(0o600)


def test_wrong_shaped_files_go_aside_and_the_backup_is_used(tmp_path):
    files = steam.files
    p = tmp_path / "state.json"
    p.write_text('{"good": 1}')
    assert files.read_json(str(p), backup=True, kind=dict) == {"good": 1}       # (makes the .bak)
    p.write_text("[1, 2]")                                                      # JSON, but not the shape
    assert files.read_json(str(p), backup=True, kind=dict, say=lambda t: None) == {"good": 1}
    assert json.loads((tmp_path / "state.json.bak").read_text()) == {"good": 1}  # the junk didn't replace it
    p.write_text("{broken")
    files.read_json(str(p), backup=True, kind=dict, say=lambda t: None)
    assert len(list(tmp_path.glob("state.json.broken*"))) == 2                   # the first one wasn't overwritten
    assert files.read_json(str(p), backup=True, kind=dict, say=lambda t: None) == {"good": 1}  # missing: the .bak


def test_a_left_over_temp_file_doesnt_make_a_private_file_readable(tmp_path):
    p = tmp_path / "keys.json"
    (tmp_path / "keys.json.tmp").write_text("old")
    (tmp_path / "keys.json.tmp").chmod(0o644)
    steam.files.write_json(str(p), {"list": []}, private=True)
    assert p.stat().st_mode & 0o777 == 0o600


def test_a_wrong_shaped_state_still_starts_and_shows(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps(
        {"stats": None, "items": [], "queue": None, "games": [{"appid": 1}], "history": 5, "skipped": {"10": "x", "20": 9e12},
         "no_idle": None, "kept": ["1"], "quick": 3, "bulk": []}))
    (tmp_path / "keys.json").write_text(json.dumps({"list": "nope", "paused_until": "soon"}))
    (tmp_path / "prices.json").write_text(json.dumps({"cards:1": {"at": None, "v": {}}, "cards:2": {"at": time.time() + 1e9, "v": {}}}))
    f = farm_mod.Farm(str(tmp_path))
    assert f.state["kept"] == ["1"] and f.state["stats"]["drops"] == 0 and f.state["games"] == []
    assert f.state["skipped"]["20"] <= time.time() + farm_mod.UNTIL_MAX + 1 and "10" not in f.state["skipped"]
    assert f.prices.cache == {}                                                  # none, and none stamped in the future
    assert f.snapshot()["keys"]["list"] == []


def test_a_failed_history_write_doesnt_stop_handling_the_card(world, monkeypatch):
    f = world["make"]()
    real = steam.files.write_json

    def full_disk(path, data, **kw):
        if path.endswith("farm-history.json"):
            raise OSError(28, "No space left on device")
        return real(path, data, **kw)
    monkeypatch.setattr(steam.files, "write_json", full_disk)
    f._remember_farmed(card(), 0)                                                # no exception
    assert any("farm-history.json" in e["text"] for e in f.state["history"])     # and the Activity list says so


# --- keys and Humble -------------------------------------------------------------------------------
def test_keys_written_before_their_names_get_the_name_after_them():
    find = keys_mod.find_titled_keys
    assert find("AAAAA-AAAAA-AAAA1 Portal 2   AAAAA-AAAAA-AAAA2 Tidewater") == [
        ("AAAAA-AAAAA-AAAA1", "Portal 2"), ("AAAAA-AAAAA-AAAA2", "Tidewater")]
    assert find("AAAAA-AAAAA-AAAA1 - Portal 2") == [("AAAAA-AAAAA-AAAA1", "Portal 2")]
    # names both before and after, or only between: unclear, so none (an untitled key is just tried)
    assert find("Bundle: AAAAA-AAAAA-AAAA1 Portal 2 AAAAA-AAAAA-AAAA2 Tidewater") == [
        ("AAAAA-AAAAA-AAAA1", None), ("AAAAA-AAAAA-AAAA2", None)]
    assert find("AAAAA-AAAAA-AAAA1 Portal 2 AAAAA-AAAAA-AAAA2") == [("AAAAA-AAAAA-AAAA1", None), ("AAAAA-AAAAA-AAAA2", None)]


@pytest.mark.parametrize("owned, key_for", [("Half-Life: Alyx", "Half-Life"), ("Tomb Raider: Anniversary", "Tomb Raider"),
                                            ("Hitman: Absolution", "Hitman"), ("Mega Man 10", "Mega Man X"),
                                            ("The Elder Scrolls V: Skyrim", "The Elder Scrolls V: Skyrim Special Edition"),
                                            ("DOOM 3", "DOOM 3: BFG Edition"), ("Mafia", "Mafia: Definitive Edition"),
                                            ("Deus Ex: Human Revolution", "Deus Ex: Human Revolution - Director's Cut")])
def test_another_game_with_a_similar_name_isnt_taken_for_owned(owned, key_for):
    assert not humble_mod.OwnedNames([owned]).owns(key_for)


def test_a_cleared_dead_key_isnt_queued_again_by_a_scan(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    monkeypatch.setattr(steam, "owned_names", lambda s: {})
    monkeypatch.setattr(steam, "owned_apps", lambda s: set())
    monkeypatch.setattr(steam, "store_search", lambda term: [])
    monkeypatch.setattr(steam, "redeem_key", lambda s, k: {"code": 15, "names": []})   # used already
    f.queue_keys([("AAAAA-AAAAA-AAAA1", "Paper Lanterns")], "humble")
    wait_keys(f)
    f.clear_keys("done")
    assert f._sort_humble_keys([("AAAAA-AAAAA-AAAA1", "Paper Lanterns")])["queued"] == 0


def test_keys_needing_a_base_game_are_tried_again_once_after_the_rest(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    monkeypatch.setattr(steam, "owned_names", lambda s: {})
    tried = []

    def redeem(s, k):
        tried.append(k[-1])
        return {"code": 24 if k[-1] in "123" else 0, "names": []}    # D1-D3 are DLC, G4-G7 games
    monkeypatch.setattr(steam, "redeem_key", redeem)
    f.add_keys("\n".join(f"AAAAA-AAAAA-AAAA{i}" for i in range(1, 8)))
    wait_keys(f)
    assert tried == list("1234567") + list("123")                   # 10 tries, not 19


def test_an_old_key_entry_and_a_far_future_pause_dont_hold_keys_back(world, monkeypatch, tmp_path):
    f = world["make"]()
    with open(f._keys_path(), "w") as fh:
        json.dump({"list": [{"key": "AAAAA-AAAAA-AAAA1", "status": "needs_base"}, {"key": "AAAAA-AAAAA-AAAA2", "status": "added"}],
                   "paused_until": time.time() + 10 * 86400}, fh)
    box = f._keys()
    assert box["paused_until"] <= time.time() + keys_mod.LIMIT_WAIT + 1
    assert f._retry_needs_base() == 0                                # no KeyError on the missing "at"


def test_the_page_cant_rebuild_a_key(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(keys_mod, "GAP", 0)
    monkeypatch.setattr(steam, "owned_names", lambda s: {})
    monkeypatch.setattr(steam, "redeem_key", lambda s, k: {"code": 14, "names": []})
    f.add_keys("ABCDE-FGHIJ-KLMN1")
    wait_keys(f)
    k = f.keys_snapshot()["list"][0]
    assert k["id"] != hashlib.sha256(b"ABCDE-FGHIJ-KLMN1").hexdigest()[:12]   # salted
    assert not any("ABCDE" in e["text"] for e in f.state["history"])         # the first group never in the log


def test_a_failed_store_search_isnt_remembered_for_a_month(world, monkeypatch):
    f = world["make"]()
    monkeypatch.setattr(humble_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(steam, "store_search", lambda term: (_ for _ in ()).throw(OSError("offline")))
    assert f.resolve_title("Paper Lanterns", set()) is None
    assert "paperlanterns" not in f._humble().get("titles", {})


# --- the fixes, followed through ---------------------------------------------------------------------
def test_stop_while_games_are_starting_stops_them(tmp_path, monkeypatch):
    i = idler.Idler(str(tmp_path))
    i.library = "lib"

    class Proc:
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, t):
            self.returncode = 0

        stdin = type("In", (), {"close": lambda self: None})()
    monkeypatch.setattr(idler.subprocess, "Popen", lambda *a, **kw: Proc())
    monkeypatch.setattr(idler, "child_command", lambda lib: ["x"])
    monkeypatch.setattr(idler.time, "sleep", lambda s: i.stop_all())    # Stop pressed during the 3 s wait
    assert i.start([10, 20]) == {} and i.running() == set()


def test_cancel_all_goes_on_past_any_failure_and_says_so(world, monkeypatch):
    log = buying_world(monkeypatch)
    f = world["make"]()
    f.state["orders"] = [{"orderid": o, "hash": f"7-{o}", "price": 5, "quantity": 1, "placed": 1, "job": "j"} for o in "ABC"]

    def cancel(s, o):
        if o == "B":
            raise RuntimeError("Steam didn't answer")
        log.append(("cancel", o))
    monkeypatch.setattr(steam, "cancel_buy_order", cancel)
    monkeypatch.setattr(steam, "buy_orders", lambda s: {"B": 1})   # still open
    with pytest.raises(RuntimeError, match="couldn't cancel 1 of the 3"):
        f.cancel_orders("all")
    assert log == [("cancel", "A"), ("cancel", "C")] and [o["orderid"] for o in f.state["orders"]] == ["B"]


def test_a_set_whose_order_filled_stays_waiting_when_the_rest_stop(world):
    f = world["make"]()
    f.state["patient"] = [{"appid": 7, "game": "G", "hashes": ["7-A", "7-B"], "job": "j"}]
    f.state["finishing"] = {"7": {"game": "G", "since": 1}}
    f.state["orders"] = []                                         # A filled and left the list
    f._orders_stopped("j", 2, ever_placed=1)
    assert f.state["patient"] and "7" in f.state["finishing"]


def test_stacked_sacks_are_sold_whole(world, monkeypatch):
    f = world["make"]()
    queued = []
    monkeypatch.setattr(f, "_enqueue", lambda a, e: queued.append(e["item"]["amount"]))
    f.state["gems"] = {"gems": 0, "sacks": 6, "sack_ids": ["s1", "s2"], "sack_amounts": [5, 1], "checked": 1}
    f.sell_sacks()
    assert queued == [5, 1]


def test_a_card_queued_before_the_minimum_went_up_isnt_sold_under_it(world):
    f = world["make"]()
    f.update_settings({"min_sell_cents": 10})
    f.prices.game_cards = lambda appid: {"10-Hero": 5}
    with pytest.raises(RuntimeError, match="under your minimum"):
        f._do("sell", {"kind": "card", "card": card(), "detail": {"buyer": 5}})       # queued automatically at 5c
    f.update_settings({"min_sell_cents": 0})
    f.prices.game_cards = lambda appid: {"10-Hero": 1}
    with pytest.raises(RuntimeError, match="fees would take everything"):
        f._do("sell", {"kind": "card", "card": card(), "detail": {"buyer": 1}, "chosen": True})
    assert world["sold"] == []


def test_every_request_names_a_language(monkeypatch):
    """Steam's market answers 429 to compressed requests that don't."""
    from cardfarm import http
    sent = []
    monkeypatch.setattr(http.subprocess, "run", lambda cmd, input, **kw: sent.append((cmd, input.decode())) or type("R", (), {"stdout": b"{}\n200"}))
    http.request("https://example.invalid/", headers={"X-A": "1"})
    http.request("https://example.invalid/", ua=None)
    assert all("--compressed" in cmd and 'header = "Accept-Language: en-US' in config for cmd, config in sent) and len(sent) == 2
