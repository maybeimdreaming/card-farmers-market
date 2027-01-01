"""Redeeming Steam keys in bulk: paste any text (an email, a web page, a list) and every Steam
key in it is added to the account, one after another, waiting out Steam's hourly limit. Mixed into
Farm. The keys are kept in keys.json in the data folder, readable only by you."""
import hashlib
import re
import secrets
import time

from . import files, steam, titles

KEY = re.compile(r"(?<![A-Z0-9-])[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}(?:-[A-Z0-9]{5}-[A-Z0-9]{5})?(?![A-Z0-9-])")
KEY_ANY_CASE = re.compile(KEY.pattern, re.I)
# what's left of "1. Portal 2 - Steam key:" around the title
LIST_MARK = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
KEY_WORDS = re.compile(r"(?:\b(?:your|steam|product|activation|cd|redeem|redemption|key|code)\b|[\s:#=|–—-])+$", re.I)
GAP = 4               # seconds between keys
LIMIT_WAIT = 3600     # Steam's "too many attempts" lasts about an hour
# Steam's answers (purchase_result_details), as the page shows them
RESULTS = {0: "added", 9: "owned", 13: "region", 14: "invalid", 15: "used", 24: "needs_base", 36: "invalid",
           50: "wallet", 53: "limit"}


def find_titled_keys(text):
    """(key, title or None) for every Steam key in a piece of text, in order, each once. The title is
    what names the key on its line: the text before each key ("Portal 2: XXXXX-XXXXX-XXXXX, Tidewater:
    YYYYY-...") when the line starts with a name, or the text after each key ("XXXXX-... - Portal 2")
    when the line starts with a key and ends with a name. A line that has both, or names only
    between its keys, is unclear: no titles there (an untitled key is simply tried, while a key
    given another game's name could be skipped as owned and never redeemed)."""
    seen, out = set(), []
    for line in (text or "").splitlines():
        found = list(KEY_ANY_CASE.finditer(line))
        if not found:
            continue
        gaps = [line[:found[0].start()]] + [line[a.end():b.start()] for a, b in zip(found, found[1:])] + [line[found[-1].end():]]
        before, after = _title(gaps[0]), _title(gaps[-1])
        for i, m in enumerate(found):
            if before and not after:
                title = _title(gaps[i])            # each key's name comes before it
            elif after and not before:
                title = _title(gaps[i + 1])        # each key's name comes after it
            else:
                title = None
            k = m.group(0).upper()
            if k not in seen:
                seen.add(k)
                out.append((k, title))
    return out


def _title(before):
    s = KEY_WORDS.sub("", LIST_MARK.sub("", before)).strip(" \t,;:.|–—-")
    return s if len(re.findall(r"[^\W\d_]", s)) >= 2 and len(s) <= 100 else None


class KeyRedeemer:
    def _keys_path(self):
        return self._path("keys.json")

    def _keys(self):
        """{"list": [{"key", "id", "status": waiting|owned|invalid|..., "names", "at"}] (a key
        leaves it the moment Steam adds it), "redeemed": how many were added, "last_added": when,
        "paused_until", "tried": {salted hash: Steam's last answer} (kept when a key leaves the
        list), "salt": for those hashes and the page's ids}"""
        if getattr(self, "_key_box", None) is None:
            saved = files.read_json(self._keys_path(), {}, say=self.note)
            box = {"list": [], "redeemed": 0, "last_added": 0, "paused_until": 0, "tried": {}, "salt": "",
                   **(saved if isinstance(saved, dict) else {})}
            # whatever a hand-edited or older keys.json holds, the rest of the code can rely on this shape
            box["list"] = [k for k in box["list"] if isinstance(box["list"], list) and isinstance(k, dict)
                           and isinstance(k.get("key"), str) and KEY.fullmatch(k["key"].strip().upper())]
            box["tried"] = box["tried"] if isinstance(box["tried"], dict) else {}
            if not isinstance(box["salt"], str) or len(box["salt"]) < 16:
                box["salt"] = secrets.token_hex(16)
            try:  # a clock that was ahead when Steam's limit hit mustn't hold the keys back for longer than it lasts
                box["paused_until"] = min(float(box["paused_until"] or 0), time.time() + LIMIT_WAIT)
            except (TypeError, ValueError):
                box["paused_until"] = 0
            for k in box["list"]:
                k["key"] = k["key"].strip().upper()
                k["id"] = _id(k["key"], box["salt"])
                k.setdefault("status", "waiting")
                if not isinstance(k.get("names"), list):
                    k["names"] = []
                if not isinstance(k.get("at"), (int, float)):
                    k["at"] = 0
            for n in ("redeemed", "last_added"):
                if not isinstance(box[n], (int, float)):
                    box[n] = 0
            self._key_box = box
            for k in [k for k in box["list"] if k["status"] == "added"]:  # listed by a version that kept them
                self._answered(k)
                self._take_off(k)
        return self._key_box

    def _tried(self, key):
        """Steam's last answer for a key, from the list or from before it was cleared off it (None: never tried)."""
        box = self._keys()
        return box["tried"].get(_id(key, box["salt"]))

    def _answered(self, k):
        box = self._keys()
        if k["status"] != "waiting":
            box["tried"][_id(k["key"], box["salt"])] = k["status"]

    def _take_off(self, k):
        """Steam added this key: it's done with, off the list."""
        box = self._keys()
        box["list"] = [other for other in box["list"] if other is not k]
        box["redeemed"] += 1
        box["last_added"] = max(box["last_added"], k["at"])

    def _save_keys(self):
        with self.lock:
            files.write_json(self._keys_path(), self._keys(), private=True)

    def add_keys(self, text, only=None):
        """Queue every key found in `text` that isn't on the list yet; returns how many were new. The
        page sends what was pasted, for the names beside the keys, with `only` the keys left in its box."""
        pairs = find_titled_keys(text)
        if only is not None:
            only = {str(k).strip().upper() for k in only}
            pairs = [p for p in pairs if p[0] in only]
        n = self.queue_keys(pairs)
        if not n:
            raise ValueError("no new Steam keys in that text (they look like XXXXX-XXXXX-XXXXX)")
        return {"added": n}

    def queue_keys(self, pairs):
        """Queue (key, name or None) pairs not on the list yet, nor added to Steam before - the name shows
        until Steam names the key itself. Saved before the first is tried. Returns how many were new."""
        box = self._keys()
        with self.lock:
            have = {k["key"] for k in box["list"]}
            new, seen = [], set()
            for key, name in pairs:
                key = (key or "").strip().upper()
                if KEY.fullmatch(key) and key not in have and key not in seen and self._tried(key) != "added":
                    seen.add(key)
                    new.append({"key": key, "id": _id(key, box["salt"]), "status": "waiting", "names": [name] if name else [],
                                "at": 0})
            box["list"] += new
        if new:
            self._save_keys()
            self.log(f"{len(new)} Steam key{'s' * (len(new) > 1)} to redeem")
            self._redeem_soon()
        return len(new)

    def _redeem_soon(self):
        self._in_background("keys", self._redeem_keys)

    def _owned_titles(self):
        """The account's games by name, so keys titled as one of them aren't spent on Steam's hourly
        limit. None when Steam won't say: then every key is tried."""
        try:
            return titles.OwnedNames(steam.owned_names(self.session).values())
        except Exception as e:
            self.log(f"Couldn't get your games from Steam ({e}); trying every key", "warn")
            return None

    def _redeem_keys(self):
        box = self._keys()
        added, owned, got = 0, False, set()       # owned: read once, when a titled key comes up
        retried = False
        while True:
            if box["paused_until"] > time.time():
                break
            with self.lock:
                k = next((k for k in box["list"] if k["status"] == "waiting"), None)
            if not k:
                # every waiting key tried: now (once) the ones that needed a base game, if a key was added
                # since - it may have been that game. Not after each added key: each retry is one of
                # Steam's few tries an hour, better spent on keys that haven't been tried at all.
                if added and not retried and self._retry_needs_base():
                    retried = True
                    self.log("Trying again the keys that needed a base game")
                    continue
                break
            title = (k.get("names") or [None])[0]
            if title:
                if owned is False:
                    owned = self._owned_titles()
                if titles.title_key(title) in got or (owned and owned.owns(title)):
                    # an attempt counts toward the limit even when Steam says "owned"; untried, it stays giftable
                    with self.lock:
                        k.update(status="owned", skipped=True, at=time.time())
                        self._answered(k)
                    self._save_keys()
                    self.log(f"Skipped the key for {title}: you have it already, so it wasn't tried and stays giftable")
                    continue
            self.progress["keys"] = f"Redeeming {_masked(k['key'])}…"
            try:
                r = steam.redeem_key(self.session, k["key"])
            except Exception as e:
                self.log(f"Couldn't redeem a key: {e}; trying again in 5 min", "warn")
                with self.lock:
                    box["paused_until"] = time.time() + 300
                break
            status = RESULTS.get(r["code"], "error")
            with self.lock:
                if status == "limit":
                    box["paused_until"] = time.time() + LIMIT_WAIT
                else:
                    # Steam names what it added or you own; otherwise keep the name the key came with
                    k.update(status=status, names=r["names"] or k.get("names") or [], at=time.time(), code=r["code"])
                    self._answered(k)
                    if status == "added":
                        self._take_off(k)
            self._save_keys()
            if status == "limit":
                self.log("Steam says too many keys were tried for now; the rest are saved and go on in an hour", "warn")
                break
            what = ", ".join(r["names"]) or k["key"]
            if status in ("added", "owned"):
                got.update(titles.title_key(n) for n in (r["names"] or []) + ([title] if title else []))
            if status == "added":
                added += 1
                self.log(f"Redeemed {what}", "sell")
            else:
                self.log(f"Key {_masked(k['key'])}: {MESSAGES.get(status, 'Steam refused it (code %d)' % r['code'])}"
                         + (f" ({what})" if r["names"] else ""), "warn" if status in ("invalid", "used", "error") else "info")
            time.sleep(GAP)
        self.progress.pop("keys", None)
        if added and self.settings["notify"]:
            self.notify(f"Redeemed {added} key{'s' * (added > 1)}", "They're in your Steam library.")

    def _retry_needs_base(self):
        """Queue again the keys Steam turned down for want of a base game, if a key was added since
        they were tried - it may have been that game (a bundle's DLC often comes up before it).
        Each try stamps the key again, so it waits for the next added key before another."""
        box = self._keys()
        with self.lock:
            last = box["last_added"]
            again = [k for k in box["list"] if k["status"] == "needs_base" and k.get("at", 0) < last]
            for k in again:
                k["status"] = "waiting"
        if again:
            self._save_keys()
        return len(again)

    def _keys_chore(self):
        """Go on after a restart or after Steam's hourly limit."""
        box = self._keys()
        if box["paused_until"] > time.time():
            return
        # a run that stopped before trying the needs-a-base-game keys again (each is stamped when
        # tried, so this only picks up ones from before the last key that was added)
        self._retry_needs_base()
        if any(k["status"] == "waiting" for k in box["list"]):
            self._redeem_soon()

    def clear_keys(self, which):
        """which: "done" (every key no longer waiting) or one key's id."""
        box = self._keys()
        with self.lock:
            box["list"] = [k for k in box["list"] if not (k["status"] != "waiting" if which == "done" else k["id"] == which)]
        self._save_keys()

    def keys_snapshot(self):
        box = self._keys()
        return {"list": [dict(k, key=_masked(k["key"])) for k in box["list"]][-300:],
                "paused_until": box["paused_until"] if box["paused_until"] > time.time() else 0,
                "counts": {"waiting": sum(1 for k in box["list"] if k["status"] == "waiting"), "added": box["redeemed"],
                           "owned": sum(1 for k in box["list"] if k["status"] == "owned")},
                "problems": sum(1 for k in box["list"] if k["status"] not in ("waiting", "owned"))}


MESSAGES = {"owned": "you own it already", "region": "not for your region", "invalid": "Steam says it isn't a valid key",
            "used": "already redeemed by another account", "needs_base": "needs the base game first",
            "wallet": "it's a Steam Wallet code: add it at store.steampowered.com/account/redeemwalletcode"}


def _id(key, salt):
    """A key's name for the page, which never sees the key itself: salted, so the page's id and the
    key's last group together don't give the key away."""
    return hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()[:16]


def _masked(key):
    """A key as the page shows it: only its last group (the full keys stay in keys.json)."""
    return "•••••-" * (key.count("-")) + key.rsplit("-", 1)[-1]
