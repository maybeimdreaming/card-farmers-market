"""The Market, Gems and Finish-sets parts of the farm: your listings against today's prices
(reprice, cancel), your sales, gems into sacks, booster packs worth more than their gems, and card
sets you hold most of (what the rest costs; craft once complete). Anything that changes the account only happens when the person
asks for it on the page (or switched on a rule for it), through the farm's saved queue."""
import csv
import os
import subprocess
import sys
import time

from . import rules, steam

SALES_EVERY = 30 * 60
SALES_KEPT = 5000           # sales remembered, newest first
LISTINGS_EVERY = 6 * 3600   # only when "cancel unsold after" is on
BOOSTER_TTL = 24 * 3600


def market_state():
    return {"listings": {"items": [], "checked": 0},
            "sales": [], "sales_until": 0,
            "gems": {"gems": 0, "sacks": 0, "checked": 0},
            "boosters": {"options": [], "checked": 0, "done": 0, "of": 0},
            "sets": {"offers": [], "checked": 0},
            "idled": {}, "farmed": {},
            "finishing": {},  # appid -> {"game", "since"}: sets being finished; their cards are kept
            "levelup": {"options": [], "checked": 0}}


class MarketParts:
    """Mixed into Farm (uses its state, lock, session, prices, settings, log and queue)."""

    # --- time spent per drop ------------------------------------------------------------------
    def _count_idle_time(self):
        now = time.time()
        last, self._last_idle_count = getattr(self, "_last_idle_count", now), now
        step = min(now - last, 120)
        with self.lock:
            for appid, info in self.state["idling"].items():
                if info.get("bulk"):  # building playtime: counted toward it, not toward drops
                    b = self.state.setdefault("bulk", {}).setdefault(appid, {"base": self.state.get("playtime", {}).get(appid, 0), "secs": 0})
                    b["secs"] += step
                else:
                    self.state["idled"][appid] = self.state["idled"].get(appid, 0) + step

    def _farmed_one(self, appid):
        with self.lock:
            self.state["farmed"][str(appid)] = self.state["farmed"].get(str(appid), 0) + 1

    # --- sales ------------------------------------------------------------------------------------
    def _sync_sales(self):
        first = not self.state["sales_until"]
        new = steam.sales_since(self.session, self.state["sales_until"], most=500 if first else 1000)
        if new:
            with self.lock:
                self.state["sales"] = (new + self.state["sales"])[:SALES_KEPT]
                self.state["sales_until"] = max(s["at"] for s in new)
        if not self.state.get("sales_all"):
            self._older_sales()
        if not new:
            return
        if not first and self.settings["notify_sales"]:
            got = sum(s["received"] for s in new)
            names = ", ".join(s["name"] for s in new[:3]) + (" and more" if len(new) > 3 else "")
            self.notify(f"Sold {len(new)} for {self.money(got)}", names)

    def _older_sales(self):
        """Once: go back through your whole market history (up to SALES_KEPT sales), so the all-time
        figures and the export start from your first sale, not from when this app first looked."""
        every = steam.sales_since(self.session, 0, most=SALES_KEPT * 2)
        with self.lock:
            key = lambda s: (s["listingid"], s["at"], s["received"])
            have = {key(s) for s in self.state["sales"]}
            merged = self.state["sales"] + [s for s in every if key(s) not in have]
            self.state["sales"] = sorted(merged, key=lambda s: -s["at"])[:SALES_KEPT]
            self.state["sales_all"] = True
            if self.state["sales"]:
                self.state["sales_until"] = max(self.state["sales_until"], self.state["sales"][0]["at"])

    def _sale_game(self):
        """For the sales figures: a sale's game, by its appid (the games and the inventories you
        have), else from the item's type."""
        names = {i["appid"]: i["name"].split(" · ")[0] for i in self.state["items"]["inventories"]}
        names.update({g["appid"]: g["name"] for g in self.state["games"]})
        return lambda s: names.get(s["appid"]) or s["game"].removesuffix(" Trading Card").removesuffix(" Foil") or "?"

    def lifetime(self):
        """All-time figures: by month, the best games, and card sales per hour of idling."""
        game_of = self._sale_game()
        months, games, card_cents = {}, {}, 0
        for s in self.state["sales"]:
            m = months.setdefault(time.strftime("%Y-%m", time.localtime(s["at"])), [0, 0])
            m[0] += 1
            m[1] += s["received"]
            game = game_of(s)
            g = games.setdefault(game, [0, 0])
            g[0] += 1
            g[1] += s["received"]
            if s["game"].endswith("Trading Card"):
                card_cents += s["received"]
        idled = sum(self.state["idled"].values()) + sum(b.get("secs", 0) for b in self.state.get("bulk", {}).values())
        return {"months": sorted(months.items(), reverse=True)[:24], "games": sorted(games.items(), key=lambda kv: -kv[1][1])[:12],
                "best_month": max(months.items(), key=lambda kv: kv[1][1], default=None),
                "idled_hours": round(idled / 3600, 1), "card_cents": card_cents,
                "per_hour": round(card_cents / (idled / 3600)) if idled >= 3600 else None,
                "complete": bool(self.state.get("sales_all"))}

    def export_sales(self):
        """Every sale tracked, as a CSV file in your Downloads folder (or the data folder), which
        is then shown in the file manager. Returns {"path"}."""
        folder = os.path.expanduser("~/Downloads")
        folder = folder if os.path.isdir(folder) else self.data
        path = os.path.join(folder, f"card-farmers-market-sales-{time.strftime('%Y-%m-%d')}.csv")
        with self.lock:
            sales = list(self.state["sales"])
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Sold at", "Item", "Kind", "Game appid", f"You received ({steam.currency_code(self.prices.currency)})"])
            for s in sorted(sales, key=lambda s: s["at"]):
                w.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(s["at"])), s["name"], s["game"], s["appid"],
                            f"{s['received'] / 100:.2f}"])
        self.log(f"Saved {len(sales)} sales to {path}")
        _show_file(path)
        return {"path": path}

    def sales_summary(self):
        """Totals for the page: today, 7 and 30 days, by day (14 days) and by game (30 days)."""
        now = time.time()
        today = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        days, games = {}, {}
        game_of = self._sale_game()
        totals = {"today": [0, 0], "week": [0, 0], "month": [0, 0], "all": [0, 0]}
        for s in self.state["sales"]:
            for key, since in (("today", today), ("week", now - 7 * 86400), ("month", now - 30 * 86400), ("all", 0)):
                if s["at"] >= since:
                    totals[key][0] += 1
                    totals[key][1] += s["received"]
            if s["at"] >= today - 13 * 86400:
                day = time.strftime("%Y-%m-%d", time.localtime(s["at"]))
                d = days.setdefault(day, [0, 0])
                d[0] += 1
                d[1] += s["received"]
            if s["at"] >= now - 30 * 86400:
                game = game_of(s)
                g = games.setdefault(game, [0, 0])
                g[0] += 1
                g[1] += s["received"]
        daily = {}
        for s_ in self.state["sales"]:
            if s_["at"] >= today - 29 * 86400:
                d = daily.setdefault(time.strftime("%Y-%m-%d", time.localtime(s_["at"])), [0, 0])
                d[0] += 1
                d[1] += s_["received"]
        last30 = [time.strftime("%Y-%m-%d", time.localtime(today - k * 86400 + 43200)) for k in range(29, -1, -1)]
        return {"totals": totals, "days": sorted(days.items(), reverse=True),
                "daily": [[d, *daily.get(d, [0, 0])] for d in last30],
                "games": sorted(games.items(), key=lambda kv: -kv[1][1])[:12],
                "recent": self.state["sales"][:20], "tracked_since": min((s["at"] for s in self.state["sales"]), default=0)}

    # --- your listings ------------------------------------------------------------------------------
    def check_listings(self):
        self._in_background("listings", self._check_listings)

    def _stats(self, appid, hash_name):
        """{"lowest", "median", "volume"} for something listed (cached a few hours)."""
        return self.prices.item_stats(appid, hash_name)

    def _check_listings(self):
        try:
            mine = steam.my_listings(self.session)
            now, s = time.time(), self.settings
            # only listings that could be repriced get a price lookup: old enough, and above the lowest
            # price they could go to (Steam's 3c minimum, or your own minimum for that kind of item)
            out, check = [], []
            for l in sorted(mine, key=lambda l: l["created"]):
                if now - l["created"] < s["reprice_after_hours"] * 3600:
                    out.append(dict(l, lowest=None, verdict="young"))
                elif l["buyer"] <= self._floor(l) + s["reprice_gap_cents"]:
                    out.append(dict(l, lowest=None, verdict="floor"))
                else:
                    check.append(l)
            for i, l in enumerate(check):
                self.progress["listings"] = f"Pricing listings that could be repriced: {i + 1} of {len(check)}"
                try:
                    stats = self._stats(l["appid"], l["hash"])
                except Exception:
                    stats = {"lowest": None, "median": None, "volume": 0}
                out.append(dict(l, **stats, verdict=self._verdict(l, rules.realistic(stats), now)))
            with self.lock:
                self.state["listings"] = {"items": out, "checked": now}
            beaten = sum(1 for l in out if l["verdict"] == "undercut")
            self.log(f"Listings checked: {len(out)} on the market, {len(check)} priced, {beaten} undercut")
            if s["cancel_after_days"]:
                old = [l for l in out if now - l["created"] > s["cancel_after_days"] * 86400]
                for l in old:
                    self._enqueue("cancel", {"id": l["listingid"], "kind": "listing", "listing": l})
                if old:
                    self.log(f"Cancelling {len(old)} listings unsold for {s['cancel_after_days']} days")
        except Exception as e:
            self.log(f"Couldn't check your listings: {e}", "warn")
        finally:
            self.progress.pop("listings", None)

    def _floor(self, l):
        """The lowest a listing could be repriced to."""
        is_card = l["appid"] == 753 and l["game"].endswith("Trading Card")
        return max(3, self.settings["min_sell_cents" if is_card else "items_min_cents"])

    def _verdict(self, l, going, now):
        """going: what it really sells for (lower of the cheapest listing and the day's median sale).
        undercut: that's more than the allowed gap below yours, and yours has waited long enough;
        young: the same but recent; ok: yours is in line with what sells."""
        if not going or going >= l["buyer"] - self.settings["reprice_gap_cents"]:
            return "ok"
        return "undercut" if now - l["created"] >= self.settings["reprice_after_hours"] * 3600 else "young"

    def decide_listings(self, ids, action):
        """reprice / cancel these listing ids ("undercut" for every undercut one)."""
        with self.lock:
            items = self.state["listings"]["items"]
            if ids == "undercut":
                picked = [l for l in items if l.get("verdict") == "undercut"]
            else:
                picked = [l for l in items if l["listingid"] in ids]
            self.state["listings"]["items"] = [l for l in items if l not in picked]
            for l in picked:
                self._enqueue(action, {"id": l["listingid"], "kind": "listing", "listing": l})
        self.save()

    STOCK_FOR = 30  # seconds an inventory read while cancelling one listing still serves the next

    def _stock_before(self, l):
        """Asset ids in the listing's inventory before it's cancelled. Cancelling a run of listings,
        the read that found the last one back serves here, not a whole new read each time."""
        key = (l["appid"], l["context"])
        at, ids = getattr(self, "_stock_ids", {}).get(key, (0, None))
        if time.time() - at < self.STOCK_FOR:
            return ids
        return {a["assetid"] for a, _ in steam._inventory(self.session, *key)}

    def _returned(self, listing, before):
        """The item a cancelled listing put back in the inventory: (its asset id, the inventory)."""
        for _ in range(5):
            time.sleep(3)
            stock = steam._inventory(self.session, listing["appid"], listing["context"])
            back = [a for a, x in stock if a["assetid"] not in before and str(a["classid"]) == listing["classid"]
                    and str(a["instanceid"]) == listing["instanceid"]]
            if back:
                self._stock_ids = {(listing["appid"], listing["context"]): (time.time(), {a["assetid"] for a, _ in stock})}
                return back[0]["assetid"], stock
        raise RuntimeError("the cancelled item didn't come back to the inventory yet")

    def _do_listing(self, action, e):
        l = e["listing"]
        buyer = None
        if action != "cancel":  # priced before anything is touched
            going = rules.realistic(self._stats(l["appid"], l["hash"]))
            shown = rules.realistic(l)  # what the listings check showed when you asked for this
            if going and shown and going < shown * (1 - FALL):
                self.log(f"Left the listing for {l['name']} alone: it now goes for {self.money(going)}, well under the "
                         f"{self.money(shown)} the check showed; check your listings again to reprice it", "warn")
                return 0
            buyer = max(rules.asking_price(going, self.settings) or l["buyer"], self._floor(l))
        before = self._stock_before(l)
        steam.remove_listing(self.session, l["listingid"])
        assetid, stock = self._returned(l, before)
        is_card = (l["appid"], l["context"]) == steam.CARDS and l["game"].endswith("Trading Card")
        key = f"{l['appid']}/{l['context']}"
        with self.lock:  # Card Farm put it back itself: not a new card, not a new item
            if is_card:
                self.state["seen"] = sorted(set(self.state["seen"]) | {assetid})
            elif key in self.state["items"]["seen"]:
                self.state["items"]["seen"][key] = sorted(set(self.state["items"]["seen"][key]) | {assetid})
        if action == "cancel":
            self.log(f"Cancelled the listing for {l['name']}; it's back in your inventory")
            if is_card:
                card = next((c for c in steam.cards_in_inventory(self.session, stock) if c["assetid"] == assetid), None)
                if card:
                    self.handle(card, "existing")  # back under your rules, in the review list
            else:
                self._review_returned(l, assetid, stock)
            return 0
        receive = rules.received(buyer)
        steam.sell(self.session, assetid, receive, l["appid"], l["context"])
        self.log(f"Relisted {l['name']} for {self.money(rules.buyer_pays(receive))} (was {self.money(l['buyer'])})", "sell")
        return 1

    def _review_returned(self, l, assetid, stock):
        """An item (not a card) whose listing was cancelled waits for your review, whatever "new
        items" is set to: listing it again by itself would only repeat the listing that didn't sell."""
        name = next((i["name"] for i in self.state["items"]["inventories"] if i["key"] == f"{l['appid']}/{l['context']}"), "")
        item = next((i for i in steam.sellable_items(stock, l["appid"], l["context"], name) if i["assetid"] == assetid), None)
        if not item:
            return
        try:
            action, detail = rules.decide_item(item, self._stats(l["appid"], l["hash"]), self.settings)
        except Exception:
            return  # the next "Check items" offers it
        if action == "sell":
            with self.lock:
                box = self.state["items"]["review"]
                if not any(x["id"] == assetid for x in box):
                    box.append({"id": assetid, "kind": "item", "item": item, "action": "sell", "detail": detail, "at": time.time()})

    # --- gems ---------------------------------------------------------------------------------------
    def check_gems(self):
        self._in_background("gems", self._check_gems)

    def _check_gems(self):
        try:
            stock = steam.gem_stock(self.session)
            sack = self.prices.gem_sack()  # a market lookup: not while holding the lock the window reads through
            with self.lock:
                self.state["gems"] = dict(stock, checked=time.time(), sack_price=sack)
        except Exception as e:
            self.log(f"Couldn't read your gems: {e}", "warn")

    def pack_gems(self):
        g = self.state["gems"]
        if g["gems"] < 1000:
            raise ValueError("you need at least 1,000 loose gems for a sack")
        self._enqueue("pack", {"id": "gems", "kind": "gems", "sacks": g["gems"] // 1000, "assetid": g["gems_id"]})

    def sell_sacks(self):
        g = self.state["gems"]
        if not g.get("sack_ids"):
            raise ValueError("no sacks of gems to sell")
        # sacks stack: one asset id can hold several (sack_amounts says how many each; older state lacks it)
        amounts = g.get("sack_amounts") or ([g["sacks"]] if len(g["sack_ids"]) == 1 else [1] * len(g["sack_ids"]))
        for assetid, amount in zip(g["sack_ids"], amounts):
            item = {"assetid": assetid, "appid": 753, "context": 6, "amount": amount,
                    "name": "Sack of Gems", "hash": "753-Sack of Gems", "game": "Steam", "icon": "", "kind": "Gems"}
            self._enqueue("sell", {"id": assetid, "kind": "item", "item": item, "detail": {}})

    def _do_pack(self, e):
        steam.pack_gems(self.session, e["assetid"], e["sacks"])
        self.log(f"Packed {e['sacks'] * 1000:,} gems into {e['sacks']} sack{'s' * (e['sacks'] > 1)}", "gems")
        self._check_gems()
        return 0

    # --- boosters -----------------------------------------------------------------------------------
    def check_boosters(self):
        self._in_background("boosters", self._check_boosters)

    def _gem_value(self, gems, sack=None):
        """What gems fetch once sold as sacks (after Steam's fees)."""
        return gems * (sack or self.prices.gem_sack()) / 1000 / 1.15

    def _check_boosters(self):
        """Price every booster you can make (one a few seconds, so the first full pass takes a
        while); profitable ones show up on the page as they're found."""
        try:
            options, tradable = steam.booster_options(self.session)
            stock = steam.gem_stock(self.session)
            sack = self.prices.gem_sack()  # looked up once, outside the lock
            gems = tradable + stock["sacks"] * 1000  # sacks can be unpacked when a pack needs them
            now = time.time()
            with self.lock:
                b = self.state["boosters"]
                known = {o["appid"]: o for o in b["options"]
                         if now - o.get("priced", 0) < BOOSTER_TTL and o["gems"] <= gems}
                every = len(options)
                options = [o for o in options if o["gems"] <= gems]  # only packs you have the gems for
                b.update(tradable=tradable, gems=gems, of=len(options), every=every, done=0, checked=now)
                self.state["gems"].update(gems=stock["gems"], sacks=stock["sacks"], gems_id=stock["gems_id"],
                                          sack_ids=stock["sack_ids"], sack_amounts=stock.get("sack_amounts", []), checked=now)
            for i, o in enumerate(options):
                self.progress["boosters"] = f"Booster prices: {i + 1} of {len(options)}"
                if o["appid"] not in known or "volume" not in known[o["appid"]]:
                    try:
                        stats = self.prices.item_stats(753, f"{o['appid']}-{o['name']} Booster Pack", lowest=False)
                    except steam.HttpError as e:
                        if e.status == 429:  # keep what's priced; the rest next time
                            self.log(f"Booster prices paused at {i} of {len(options)}: Steam asked to slow down; "
                                     "check again later to go on", "warn")
                            break
                        continue
                    except Exception:
                        continue
                    known[o["appid"]] = dict(o, **stats, priced=time.time())
                else:
                    known[o["appid"]].update(unavailable=o["unavailable"], available_at=o["available_at"], gems=o["gems"])
                offers = sorted((self._booster_offer(x, sack) for x in known.values()),
                                key=lambda x: (not x["worth"], -(x["profit"] if x["profit"] is not None else -999)))
                with self.lock:
                    b["options"], b["done"] = offers, i + 1
        except Exception as e:
            self.log(f"Couldn't check booster prices: {e}", "warn")
        finally:
            self.progress.pop("boosters", None)

    def _booster_offer(self, o, sack=None):
        """Valued on what the pack really sells for: the lower of its cheapest listing and its median
        sale over the last day (a stale, inflated ask doesn't count), and only if it sells at all."""
        lowest, median, volume = o.get("lowest"), o.get("median"), o.get("volume", 0)
        price = min(p for p in (lowest, median) if p) if (lowest or median) else None
        buyer = rules.asking_price(price, self.settings)
        receive = rules.received(buyer) if buyer else 0
        cost = round(self._gem_value(o["gems"], sack), 1)
        sells = volume >= self.settings["booster_min_sales"]
        profit = round(receive - cost, 1) if buyer else None
        return dict(o, buyer=buyer, receive=receive, cost=cost, sells=sells, profit=profit,
                    worth=bool(buyer and sells and profit > 0))

    def make_boosters(self, appids):
        """Queue these packs ("profitable": the best ones your gems cover, most gain first)."""
        with self.lock:
            options = self.state["boosters"]["options"]
            gems = self.state["boosters"].get("gems", self.state["boosters"].get("tradable", 0))
            if appids == "profitable":
                picked, left = [], gems
                for o in sorted((o for o in options if o.get("worth") and not o["unavailable"]), key=lambda o: -o["profit"]):
                    if o["gems"] <= left:
                        picked.append(o)
                        left -= o["gems"]
            else:
                picked = [o for o in options if o["appid"] in appids]
                if sum(o["gems"] for o in picked) > gems:
                    raise ValueError(f"that needs {sum(o['gems'] for o in picked):,} gems; you have {gems:,}")
            if not picked:
                raise ValueError("no pack worth making fits the gems you have")
            self.state["boosters"]["gems"] = gems - sum(o["gems"] for o in picked)
        for o in picked:
            o["unavailable"] = True
            self._enqueue("booster", {"id": f"booster-{o['appid']}", "kind": "booster", "booster": o})
        self.save()

    def _do_booster(self, e):
        """Make the pack from gems and list it. Once it's made that's saved on the job, so a run
        again (after Steam's "too many requests", or a restart) lists the pack it made instead of
        spending gems on another."""
        o = e["booster"]
        hash_name = f"{o['appid']}-{o['name']} Booster Pack"
        if e.get("made"):
            new = [a for a, x in steam._inventory(self.session, *steam.CARDS) if x.get("market_hash_name") == hash_name]
            if not new:
                raise RuntimeError("the booster pack it made isn't in the inventory; sell it from the Items tab")
            return self._list_booster(e, hash_name, new)
        _, tradable = steam.booster_options(self.session)
        if tradable < o["gems"]:  # unpack sacks for the difference, when there are some
            stock = steam.gem_stock(self.session)
            sacks = -(-(o["gems"] - tradable) // 1000)
            if stock["sacks"] < sacks:
                raise RuntimeError(f"it needs {o['gems']:,} gems and you have {tradable + stock['sacks'] * 1000:,}")
            # sacks stack: one asset id can hold several of them
            for assetid, held in zip(stock["sack_ids"], stock.get("sack_amounts") or [1] * len(stock["sack_ids"])):
                if sacks <= 0:
                    break
                steam.pack_gems(self.session, assetid, min(sacks, held), unpack=True)
                sacks -= min(sacks, held)
            self.log(f"Unpacked {-(-(o['gems'] - tradable) // 1000)} sack(s) of gems for it", "gems")
        before = {a["assetid"] for a, _ in steam._inventory(self.session, *steam.CARDS)}
        steam.create_booster(self.session, o["appid"], o["series"])
        with self.lock:
            e["made"] = True
        self._save_quietly()  # the pack exists now: a failed save mustn't end the job before it's listed
        self.log(f"Made a booster pack for {o['name']} from {o['gems']} gems", "gems")
        for _ in range(5):
            time.sleep(3)
            new = [a for a, x in steam._inventory(self.session, *steam.CARDS)
                   if a["assetid"] not in before and x.get("market_hash_name") == hash_name]
            if new:
                break
        else:
            raise RuntimeError("the new booster pack didn't show up in the inventory yet; sell it from the Items tab")
        return self._list_booster(e, hash_name, new)

    def _list_booster(self, e, hash_name, new):
        o = e["booster"]
        stats = self.prices.item_stats(753, hash_name)
        price = min(p for p in (stats["lowest"], stats["median"]) if p) if (stats["lowest"] or stats["median"]) else None
        if not price:  # no price isn't the lowest price: the pack waits in the inventory instead
            raise RuntimeError("nobody is selling or buying one now, so there's no price to go by; "
                               "the pack is in your inventory: sell it from the Items tab")
        buyer = rules.asking_price(price, self.settings)
        if buyer < self.settings["items_min_cents"]:  # like any other item under your minimum: kept, not listed at it
            raise RuntimeError(f"it goes for {self.money(buyer)}, under your minimum for items; the pack is in your "
                               "inventory: sell it from the Items tab")
        receive = rules.received(buyer)
        steam.sell(self.session, new[0]["assetid"], receive, 753, 6)
        self.log(f"Listed the booster pack for {o['name']} at {self.money(rules.buyer_pays(receive))} (you get {self.money(receive)})", "sell")
        return 1

    # --- finishing card sets ---------------------------------------------------------------------------
    def check_sets(self):
        self._in_background("sets", self._check_sets)

    def _check_sets(self, say=True):
        """Sets you hold part of: what the missing cards cost now, and what your cards of the set
        would sell for instead. Level up checks them quietly (it says what it found itself)."""
        try:
            pending = steam.pending_listings(self.session)  # listed cards can't go into a badge
            cards = [c for c in steam.cards_in_inventory(self.session) if not c["foil"] and c["assetid"] not in pending]
            games = {}
            for c in cards:
                games.setdefault(c["appid"], {"game": c["game"], "owned": set()})["owned"].add(c["hash"])
            offers = []
            for i, (appid, g) in enumerate(games.items()):
                self.progress["sets"] = f"Card sets: {i + 1} of {len(games)}"
                prices = self.prices.game_cards(appid)
                full = {h: p for h, p in prices.items() if "(Foil" not in h}
                missing = {h: p for h, p in full.items() if h not in g["owned"]}
                if not full or len(missing) == len(full):  # nothing of it, or Steam lists no cards for it
                    continue
                if not self.prices.complete(appid):  # Steam's answer stopped short: the set would look smaller than it is
                    continue
                cost = sum(p for p in missing.values())
                worth = sum(rules.received(p) for h, p in full.items() if h in g["owned"])
                offers.append({"appid": appid, "game": g["game"], "have": len(full) - len(missing), "of": len(full),
                               "missing": sorted(h.split("-", 1)[1] for h in missing), "missing_hashes": sorted(missing),
                               "cost": cost, "worth": worth, "unpriced": any(p is None for p in missing.values())})
            offers.sort(key=lambda o: (o["cost"], -o["have"]))
            with self.lock:
                self.state["sets"] = {"offers": offers, "checked": time.time()}
            ready = sum(1 for o in offers if not o["missing"])
            cheap = sum(1 for o in offers if o["missing"] and o["cost"] <= self.settings["set_budget_cents"])
            if say:
                self.log(f"Card sets checked: {ready} ready to craft, {cheap} you could finish within your "
                         f"Finish sets limit ({cents_text(self.settings['set_budget_cents'], self.prices.currency)})")
        except Exception as e:
            self.log(f"Couldn't check your card sets: {e}", "warn")
        finally:
            self.progress.pop("sets", None)

    def finish_set(self, appid):
        """Buy what a set is missing (within the limit) and craft its badge."""
        with self.lock:
            offer = next((o for o in self.state["sets"]["offers"] if o["appid"] == appid), None)
            if not offer:
                raise ValueError("that set isn't on the list any more; check sets again")
            if offer["missing"] and offer["cost"] > self.settings["set_budget_cents"]:
                raise ValueError(f"the missing cards cost about {self.money(offer['cost'])}, over your limit")
            self.state["sets"]["offers"].remove(offer)
            # from now until the badge is crafted, this game's cards aren't sold or ground
            self.state["finishing"][str(appid)] = {"game": offer["game"], "since": time.time()}
        self._enqueue("set", {"id": f"set-{appid}", "kind": "set", "offer": offer})
        self.save()

    def finishing(self, appid):
        return str(appid) in self.state["finishing"]

    def stop_finishing(self, appid):
        """Release a set's cards to your selling rules again."""
        with self.lock:
            done = self.state["finishing"].pop(str(appid), None)
        if done:
            self.log(f"Stopped finishing the {done['game']} set; its cards follow your rules again")
        self.save()

    def _place_order(self, hash_name, price, quantity=1, job="sets"):
        """Place a buy order, waiting (up to 10 min) for its OK in the Steam app when Steam asks for
        one: once given, the same order sent again with the confirmation's id goes through."""
        name = hash_name.split("-", 1)[1]
        currency = self.prices.wallet()[0]  # the price is in the wallet's currency, and so is the order
        order = steam.create_buy_order(self.session, hash_name, price, quantity, currency=currency)
        if "confirm" not in order:
            return order
        self.notify("Confirm the purchase", f"Approve buying {name} in the Steam mobile app (Confirmations).")
        self.log(f"Waiting for you to confirm buying {name} in the Steam mobile app (up to 10 min)", "warn")
        self.progress[job] = f"Confirm buying {name} in the Steam app…"
        try:
            for _ in range(120):
                time.sleep(5)
                again = steam.create_buy_order(self.session, hash_name, price, quantity, confirmation=order["confirm"],
                                               currency=currency)
                if "orderid" in again:
                    return again
            raise RuntimeError(f"buying {name} wasn't confirmed in the Steam app within 10 minutes")
        finally:
            self.progress.pop(job, None)

    def _order_for(self, hash_name, price, quantity=1, job="sets"):
        """Place a buy order. Steam allows one open order per item and keeps a just-filled or
        just-cancelled one open for a few seconds, so "you already have an active buy order" is
        waited out (half a minute at most)."""
        for attempt in range(7):
            try:
                return self._place_order(hash_name, price, quantity, job=job)
            except RuntimeError as e:
                if "active buy order" not in str(e) or attempt == 6:
                    raise
                time.sleep(5)

    def _until_closed(self, orderid):
        """Wait (20 s at most) until Steam no longer lists the order as open."""
        for _ in range(10):
            if orderid not in steam.buy_orders(self.session):
                return
            time.sleep(2)

    def _cancel_rest(self, orderid):
        """Cancel what's left of an order; False when there was nothing left to cancel (it filled
        in the moment before: Steam refuses to cancel an order it has closed)."""
        try:
            steam.cancel_buy_order(self.session, orderid)
            return True
        except RuntimeError:
            if orderid in steam.buy_orders(self.session):
                raise
            return False

    def _buy(self, hash_name, price):
        """Buy one at `price` through a buy order; True once Steam says it was bought. An order
        that doesn't fill within a few seconds (the listing sold) is cancelled again. Returns once
        Steam has closed the order, so another for the same card can go in."""
        order = self._order_for(hash_name, price)
        bought = False
        for _ in range(8):
            time.sleep(2)
            try:
                bought = bool(steam.buy_order_status(self.session, order["orderid"], hash_name).get("purchased"))
            except steam.HttpError:
                # Steam's status check turns away orders that filled at once; an order that's no
                # longer open has filled (nothing here cancels one before this point)
                bought = order["orderid"] not in steam.open_buy_orders(self.session)
            if bought:
                break
        else:
            bought = not self._cancel_rest(order["orderid"])
        self._until_closed(order["orderid"])
        return bought

    def _bought(self, e, hash_name, n, cents):
        """A buying job's progress, saved on its queue entry as each purchase lands, so a job run
        again (after Steam's "too many requests", or a restart) never buys the same cards twice."""
        if not n:
            return
        with self.lock:
            done = e.setdefault("bought", {})
            done[hash_name] = done.get(hash_name, 0) + n
            e["spent"] = e.get("spent", 0) + cents
        self._save_quietly()  # what was bought is on the job in memory either way; the next save keeps it

    def _held(self, appid):
        """How many of each of a game's normal cards are in the inventory now (cards listed and
        waiting for the Steam app don't count)."""
        pending, held = steam.pending_listings(self.session), {}
        for c in steam.cards_in_inventory(self.session):
            if c["appid"] == appid and not c["foil"] and c["assetid"] not in pending:
                held[c["hash"]] = held.get(c["hash"], 0) + 1
        return held

    def _do_set(self, e):
        """Price every missing card (cheapest listing that isn't yours) and stop before buying
        anything if one can't be had or the total is over the limit; then buy them and craft.
        Run again, it buys only what's still missing: a card counts as bought once it's in the
        inventory or this job saved buying it."""
        o, spent = e["offer"], e.get("spent", 0)
        if steam.card_set(self.session, o["appid"])["level"] >= 5:
            raise RuntimeError(f"the {o['game']} badge is already at its top level")
        held, done = self._held(o["appid"]), e.get("bought", {})
        plan = []
        for hash_name in o["missing_hashes"]:
            if held.get(hash_name) or done.get(hash_name):
                continue
            price = steam.cheapest_listing(self.session, self.prices, hash_name)
            if not price:
                raise RuntimeError(f"nobody else is selling {hash_name.split('-', 1)[1]} right now; nothing bought")
            plan.append((hash_name, price))
        total, budget = sum(p for _, p in plan), o.get("limit") or self.settings["set_budget_cents"]
        if spent + total > budget:
            raise RuntimeError(f"the {o['game']} cards cost {self.money(total)} now, over your limit; nothing bought")
        for n, (hash_name, price) in enumerate(plan):
            name = hash_name.split("-", 1)[1]
            if not self._buy(hash_name, price):  # that listing sold: once more at the next price
                price = steam.cheapest_listing(self.session, self.prices, hash_name)
                rest = sum(p for _, p in plan[n + 1:])
                if not price or spent + price + rest > budget or not self._buy(hash_name, price):
                    raise RuntimeError(f"couldn't buy {name} within your limit; stopped after {self.money(spent)}")
            spent += price
            self._bought(e, hash_name, 1, price)
            self.log(f"Bought {name} for {self.money(price)}")
        for attempt in range(6):
            try:
                steam.craft_badge(self.session, o["appid"])
                break
            except (RuntimeError, steam.HttpError):
                if attempt == 5:
                    raise
                time.sleep(5)  # bought cards take a moment to reach the inventory
        with self.lock:
            more = any(j["entry"].get("kind") == "set" and j["entry"]["offer"]["appid"] == o["appid"] and j["entry"] is not e
                       for j in self.state["queue"]) or any(w["appid"] == o["appid"] for w in self.state.get("patient", []))
            if not more:
                self.state["finishing"].pop(str(o["appid"]), None)
        self.log(f"Crafted the {o['game']} badge" + (f" (bought cards for {self.money(spent)})" if spent else ""), "gems")
        return 0

    # --- level up ----------------------------------------------------------------------------------
    def check_levelup(self):
        self._in_background("levelup", self._check_levelup)

    def _check_levelup(self):
        """Every way to earn badge XP Card Farmer's Market can price: sets you hold part of, and the
        market's cheapest full sets (from its cheapest cards), each up to its badge's top level."""
        try:
            self.progress["levelup"] = "Reading your level and badges…"
            me = steam.player_badges(self.session)
            self._check_sets(say=False)  # sets you hold part of (logs it if Steam turned it away)
            options, skipped = [], []
            for o in self.state["sets"]["offers"]:
                if me["badges"].get(o["appid"], 0) < 5 and not o.get("unpriced"):
                    options.append({"appid": o["appid"], "game": o["game"], "levels": 1, "cost": o["cost"],
                                    "forgone": o["worth"], "source": "yours", "missing_hashes": o["missing_hashes"],
                                    "missing": o["missing"]})
            yours = {o["appid"] for o in options}
            self.progress["levelup"] = "Looking for the market's cheapest sets…"
            games, self._names = [], {}
            try:
                cheap = steam.cheapest_cards(self.prices, LEVELUP_PAGES)
            except steam.HttpError as e:
                if e.status != 429:
                    raise
                cheap = []
                skipped.append("the market's cheapest sets")
            for appid, _, _, game in cheap:
                self._names.setdefault(appid, game)
                if appid not in games and appid not in yours and me["badges"].get(appid, 0) < 5:
                    games.append(appid)
            for i, appid in enumerate(games[:LEVELUP_GAMES]):
                self.progress["levelup"] = f"Pricing cheap sets: {i + 1} of {min(len(games), LEVELUP_GAMES)}"
                try:
                    prices = self.prices.game_cards(appid)
                except steam.HttpError as e:
                    if e.status != 429:
                        raise
                    skipped.append(f"{min(len(games), LEVELUP_GAMES) - i} of the cheap sets")
                    break
                full = {h: p for h, p in prices.items() if "(Foil" not in h}
                if len(full) < 5 or any(not p for p in full.values()):  # every set has 5 to 15 cards
                    continue
                if not self.prices.complete(appid):
                    continue
                options.append({"appid": appid, "game": self._game_name(appid), "levels": 5 - me["badges"].get(appid, 0),
                                "cost": sum(full.values()), "forgone": 0, "source": "market",
                                "missing_hashes": sorted(full), "missing": sorted(h.split("-", 1)[1] for h in full)})
            options.sort(key=lambda o: o["cost"] + o["forgone"])
            with self.lock:
                self.state["levelup"] = {"level": me["level"], "xp": me["xp"], "xp_to_next": me["xp_to_next"],
                                         "maxed": sum(1 for v in me["badges"].values() if v >= 5),
                                         "options": options, "checked": time.time()}
            self.log(f"Level up: {len(options)} ways to earn badge XP found"
                     + (f"; Steam asked to slow down, so {' and '.join(skipped)} weren't priced: check again later" if skipped else ""))
        except Exception as e:
            self.log(f"Couldn't work out how to level up: {e}", "warn")
        finally:
            self.progress.pop("levelup", None)

    def _game_name(self, appid):
        return next((g["name"] for g in self.state["games"] if g["appid"] == appid), None) or self._names.get(appid) or f"App {appid}"

    def levelup_plan(self):
        """The cheapest crafts that reach the target level within the budget (each craft is a badge
        level: 100 XP)."""
        lu, s = self.state["levelup"], self.settings
        if not lu.get("checked"):
            return {"crafts": [], "xp": 0, "cost": 0, "reaches": None, "short": 0}
        target = s["levelup_target"] or lu["level"] + 1
        need = xp_between(lu["level"], lu["xp_to_next"], target)
        crafts = [dict(o, n=n) for o in lu["options"] for n in range(o["levels"])]
        crafts.sort(key=lambda c: c["cost"] + c["forgone"])
        plan, xp, cost = [], 0, 0
        for c in crafts:
            if xp >= need or cost + c["cost"] > s["levelup_budget_cents"]:
                break
            plan.append(c)
            xp += 100
            cost += c["cost"]
        return {"crafts": plan, "xp": xp, "cost": cost, "need": need, "target": target,
                "reaches": level_after(lu["level"], lu["xp_to_next"], xp), "short": max(0, need - xp)}

    def level_up(self):
        """Queue the plan: each craft buys its set's cards (now, or through buy orders that fill
        over time) and crafts the badge."""
        plan = self.levelup_plan()
        if not plan["crafts"]:
            raise ValueError("nothing to do: find the options first, or raise the budget")
        if self.settings["levelup_buying"] == "orders":
            with self.lock:
                for c in plan["crafts"]:
                    self.state["finishing"][str(c["appid"])] = {"game": c["game"], "since": time.time()}
                self._enqueue("orders", {"id": f"orders-{int(time.time())}", "kind": "orders", "crafts": plan["crafts"]})
                self.state["levelup"]["options"] = []
            self.log(f"Levelling up through buy orders: {len(plan['crafts'])} badge levels; orders go up now and fill over time")
            self.save()
            return
        with self.lock:
            for c in plan["crafts"]:
                self.state["finishing"][str(c["appid"])] = {"game": c["game"], "since": time.time()}
                offer = {"appid": c["appid"], "game": c["game"], "missing_hashes": c["missing_hashes"],
                         "missing": c["missing"], "limit": round(c["cost"] * 1.25) + 2}
                self._enqueue("set", {"id": f"set-{c['appid']}-{c['n']}", "kind": "set", "offer": offer})
            self.state["levelup"]["options"] = []  # spent; check again afterwards
        self.log(f"Levelling up: {len(plan['crafts'])} badge levels queued, about {self.money(plan['cost'])}")
        self.save()


LEVELUP_PAGES = 15   # the market's 150 cheapest cards
LEVELUP_GAMES = 25   # sets priced from them, at most


def _show_file(path):
    """Show a file in the system's file manager (best effort)."""
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", path], creationflags=0x08000000)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def cents_text(c, currency=steam.USD):
    """An amount as the window's money boxes show it: 50¢ under a dollar, $5.00 from there on (in
    another wallet currency, as the log shows money)."""
    if currency != steam.USD:
        return steam.money(c, currency)
    return f"{c}¢" if c < 100 else f"${c / 100:.2f}"


def xp_for_level(level):
    """XP from `level` to the next: 100 for levels 0-9, 200 for 10-19, and so on."""
    return 100 * (1 + level // 10)


def xp_between(level, xp_to_next, target):
    """XP still needed to reach `target` from `level` with `xp_to_next` to go."""
    if target <= level:
        return 0
    return xp_to_next + sum(xp_for_level(l) for l in range(level + 1, target))


def level_after(level, xp_to_next, gained):
    while gained >= xp_to_next:
        gained -= xp_to_next
        level += 1
        xp_to_next = xp_for_level(level)
    return level


class HeldBoosters:
    """Booster packs you have: sell each or open it for its 3 cards. Mixed into Farm."""

    def check_held(self):
        self._in_background("held", self._check_held)

    def _check_held(self):
        try:
            packs = steam.boosters_held(self.session)
            useful = ({str(o["appid"]) for o in self.state["sets"]["offers"]} | set(self.state["finishing"])
                      | {str(o["appid"]) for o in self.state["levelup"].get("options", [])})
            out = []
            for i, p in enumerate(packs):
                self.progress["held"] = f"Pricing your booster packs: {i + 1} of {len(packs)}"
                try:
                    stats = self.prices.item_stats(753, p["hash"]) if p["marketable"] else {"lowest": None, "median": None, "volume": 0}
                    cards = [c for h, c in self.prices.game_cards(p["appid"]).items() if "(Foil" not in h and c]
                except steam.HttpError as e:
                    if e.status == 429:
                        self.log("Pricing your booster packs paused: Steam asked to slow down; check again later", "warn")
                        break
                    raise
                pack = rules.asking_price(rules.realistic(stats), self.settings)
                sell = rules.received(pack) if pack and stats.get("volume", 0) else 0
                opened = round(3 * sum(rules.received(rules.asking_price(c, self.settings)) for c in cards) / len(cards)) if cards else 0
                helps = str(p["appid"]) in useful
                out.append(dict(p, sell=sell, opened=opened, volume=stats.get("volume", 0), helps=helps,
                                verdict="open" if helps or opened > sell else "sell"))
            with self.lock:
                self.state["held"] = {"packs": out, "checked": time.time()}
            if out:
                self.log(f"Booster packs checked: {len(out)} ({sum(1 for p in out if p['verdict'] == 'open')} worth opening)")
        except Exception as e:
            self.log(f"Couldn't check your booster packs: {e}", "warn")
        finally:
            self.progress.pop("held", None)

    def decide_held(self, ids, action):
        """sell / open these packs ("suggested": each by its suggestion)."""
        with self.lock:
            packs = self.state.setdefault("held", {"packs": [], "checked": 0})["packs"]
            picked = [p for p in packs if ids == "suggested" or p["assetid"] in ids]
            self.state["held"]["packs"] = [p for p in packs if p not in picked]
            for p in picked:
                act = p["verdict"] if action == "suggested" else action
                if act == "open":
                    self._enqueue("open", {"id": p["assetid"], "kind": "pack", "pack": p})
                elif p["marketable"]:
                    item = {"assetid": p["assetid"], "appid": 753, "context": 6, "amount": 1, "name": p["name"],
                            "hash": p["hash"], "game": p["game"], "icon": p["icon"], "kind": "Booster Pack"}
                    self._enqueue("sell", {"id": p["assetid"], "kind": "item", "item": item, "detail": {}})
        self.save()

    def _do_open(self, e):
        p = e["pack"]
        cards = steam.unpack_booster(self.session, p["appid"], p["assetid"])
        with self.lock:  # its cards turn up as new ones: straight to review, not taken for drops
            self.state.setdefault("opened", {})[str(p["appid"])] = self.state.get("opened", {}).get(str(p["appid"]), 0) + len(cards)
        self.log(f"Opened the {p['game']} booster pack: {', '.join(cards)}", "gems")
        self._next_inventory = 0
        return 0


FALL = 0.15  # a price this far under the one you were shown isn't listed at without asking again
ORDER_DISCOUNT = 0.15  # buy orders go this far under the cheapest ask (never under Steam's 3c minimum)


def order_price(lowest):
    """What to offer in a buy order when the cheapest ask is `lowest`."""
    return max(3, min(lowest - 1, round(lowest * (1 - ORDER_DISCOUNT)))) if lowest and lowest > 3 else 3


class PatientBuying:
    """Level up through buy orders: cheaper than buying at the lowest ask, but they take a while to
    fill. Orders are watched every half hour; a set crafts once its cards are all in. Mixed into Farm."""

    def _do_orders(self, e):
        """One buy order per card (several of the same card for several levels of a set)."""
        crafts, wanted, job = e["crafts"], {}, e["id"]
        for c in crafts:
            for h in c["missing_hashes"]:
                wanted[h] = wanted.get(h, 0) + 1
        # Each order goes on record (and to disk) the moment Steam takes it: an order this app
        # lost track of would still fill from your wallet with nothing here to cancel it. A job
        # that stopped partway (Steam asked to slow down) goes on with the orders still to place.
        with self.lock:
            orders, patient = self.state.setdefault("orders", []), self.state.setdefault("patient", [])
            if not any(w.get("job") == job for w in patient):
                patient.extend({"appid": c["appid"], "game": c["game"], "hashes": c["missing_hashes"], "job": job} for c in crafts)
            # what this job placed is also kept on the job itself: an order that filled meanwhile
            # leaves the orders list, and mustn't be placed a second time
            have = {o["hash"] for o in orders if o.get("job") == job} | set(e.get("placed", []))
        # the plan was priced when Level up looked; orders go up at today's prices, within the same
        # leeway buying at once has (each set's cost + 25% + 2c), or not at all
        limit = sum(round(c["cost"] * 1.25) + 2 for c in crafts)
        try:
            todo = []
            for h, quantity in wanted.items():
                if h not in have:
                    todo.append((h, quantity, order_price(self.prices.game_cards(int(h.split("-", 1)[0])).get(h))))
            cost = e.get("committed", 0) + sum(p * q for _, q, p in todo)
            if todo and cost > limit:
                raise RuntimeError(f"the cards cost more now: the orders would come to {self.money(cost)}, over the "
                                   f"{self.money(limit)} the plan allows; run Find the cheapest way again")
            for h, quantity, price in todo:
                order = self._order_for(h, price, quantity)
                with self.lock:
                    self.state["orders"].append({"orderid": order["orderid"], "hash": h, "price": price, "quantity": quantity,
                                                 "placed": time.time(), "job": job})
                    e.setdefault("placed", []).append(h)
                    e["committed"] = e.get("committed", 0) + price * quantity
                self.save()
        except Exception as err:
            if not (isinstance(err, steam.HttpError) and err.status == 429):  # (a slow-down: the job stays queued)
                self._orders_stopped(job, len(wanted), len(e.get("placed", [])))
            raise
        with self.lock:
            placed = [o for o in self.state["orders"] if o.get("job") == job]
        cost = sum(o["price"] * o["quantity"] for o in placed)
        self.log(f"Placed {len(placed)} buy orders for {len(crafts)} badge level(s), {self.money(cost)} if they all fill")
        self._next_orders = 0
        return 0

    def _orders_stopped(self, job, wanted, ever_placed=0):
        """Steam refused an order partway. The ones it took stay up and on the Badges tab (they can
        still fill and complete sets); with none taken, the sets are let go again. An order that
        already filled has left the orders list but counts: its card was bought for these sets, so
        they stay waiting (and their cards protected from the sell rules)."""
        with self.lock:
            placed = max(sum(1 for o in self.state["orders"] if o.get("job") == job), ever_placed)
            if placed:
                self.log(f"Only {placed} of {wanted} buy orders went up; those stay on the market. Cancel them on the "
                         "Badges tab if you don't want them, or run Level up again for the rest", "warn")
                return
            mine = [w for w in self.state["patient"] if w.get("job") == job]
            self.state["patient"] = [w for w in self.state["patient"] if w.get("job") != job]
            for appid in {w["appid"] for w in mine}:
                busy = any(w["appid"] == appid for w in self.state["patient"]) or any(
                    j["entry"].get("kind") == "set" and j["entry"]["offer"]["appid"] == appid for j in self.state["queue"])
                if not busy:
                    self.state["finishing"].pop(str(appid), None)

    def _check_orders(self):
        """Which orders filled, which sets are complete (craft them), which orders waited too long."""
        if not self.state.get("patient") and not self.state.get("orders"):
            return
        asked = time.time()
        still = steam.buy_orders(self.session)
        now, too_old = time.time(), self.settings["order_days"] * 86400
        with self.lock:
            for o in list(self.state["orders"]):
                if o["orderid"] not in still and o["placed"] < asked:  # (one placed meanwhile can't be in the list)
                    self.state["orders"].remove(o)  # filled (or cancelled on Steam)
                elif too_old and now - o["placed"] > too_old:
                    o["cancel"] = True
        for o in [o for o in self.state["orders"] if o.get("cancel")]:
            try:
                self._cancel_rest(o["orderid"])  # one that filled meanwhile has nothing left to cancel
            except Exception as e:
                self.log(f"Couldn't cancel the old buy order for {o['hash'].split('-', 1)[1]} ({e}); trying again next check", "warn")
                continue
            with self.lock:
                if o in self.state["orders"]:  # Cancel all may have taken it meanwhile
                    self.state["orders"].remove(o)
            self.log(f"Cancelled the buy order for {o['hash'].split('-', 1)[1]}: unfilled after {self.settings['order_days']} days", "warn")
        held = {}
        for c in steam.cards_in_inventory(self.session):
            if not c["foil"]:
                held[c["hash"]] = held.get(c["hash"], 0) + 1
        ready = []
        with self.lock:
            for w in list(self.state["patient"]):
                if all(held.get(h, 0) > 0 for h in w["hashes"]):
                    for h in w["hashes"]:
                        held[h] -= 1
                    self.state["patient"].remove(w)
                    ready.append(w)
        for w in ready:
            self._enqueue("set", {"id": f"set-{w['appid']}-{int(now)}", "kind": "set",
                                  "offer": {"appid": w["appid"], "game": w["game"], "missing_hashes": [], "missing": []}})
            self.log(f"The {w['game']} set is complete; crafting its badge")

    def cancel_orders(self, ids):
        """Cancel these buy orders ("all": every one Card Farmer's Market placed)."""
        with self.lock:
            picked = [o for o in self.state.get("orders", []) if ids == "all" or o["orderid"] in ids]
        done, failed = 0, []
        try:
            for o in picked:
                try:
                    self._cancel_rest(o["orderid"])  # one that filled meanwhile has nothing left to cancel
                except Exception as e:  # this one stays on the list (it may still be open); the rest still go
                    failed.append((o, e))
                    continue
                done += 1
                with self.lock:
                    if o in self.state["orders"]:
                        self.state["orders"].remove(o)
        finally:
            if done:
                self.log(f"Cancelled {done} buy order(s); the sets waiting on them stay listed until you stop them")
            self._save_quietly()
        if failed:
            names = ", ".join(o["hash"].split("-", 1)[1] for o, _ in failed[:3]) + (" and more" if len(failed) > 3 else "")
            self.log(f"Couldn't cancel {len(failed)} buy order(s) ({names}): {failed[0][1]}; press Cancel again", "warn")
            raise RuntimeError(f"couldn't cancel {len(failed)} of the {len(picked)} buy orders ({failed[0][1]}); "
                               f"the others were cancelled - press Cancel again for the rest")

    def stop_waiting(self, appid):
        """Give up on a set waiting for orders: cancel its orders and release its cards."""
        with self.lock:
            waiting = [w for w in self.state.get("patient", []) if w["appid"] == appid]
            hashes = {h for w in waiting for h in w["hashes"]}
            self.state["patient"] = [w for w in self.state.get("patient", []) if w["appid"] != appid]
        self.cancel_orders({o["orderid"] for o in self.state.get("orders", []) if o["hash"] in hashes})
        self.stop_finishing(appid)
