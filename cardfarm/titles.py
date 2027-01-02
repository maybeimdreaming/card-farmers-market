"""Telling whether the name beside a Steam key and a game you own are the same game."""
import re

# (no "x": Mega Man X isn't Mega Man 10)
ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
TAGS = re.compile(r"\([^)]*\)|\[[^\]]*\]|\b(row|steam|key|retail|digital|pc)\b")   # (ROW), [Digital], (NEW 2025)
# edition names a key's title may carry that the Steam name doesn't, or the other way round - only
# the ones that are the same Steam app as the game (Disco Elysium's Final Cut, a Deluxe Edition):
# Definitive, Special, Enhanced, Remastered, BFG, Director's Cut and Anniversary editions are
# often apps of their own (Skyrim Special Edition, DOOM 3: BFG Edition, Mafia: Definitive Edition),
# so those stay part of the name. Never a bare "collection" or "bundle": those hold more games.
EDITION = re.compile(r"\b(game of the year|goty|final cut|complete (edition|collection))\b( edition)?"
                     r"|\b(digital deluxe|super deluxe|deluxe|gold|ultimate|standard|awesome|premium|launch|day one) edition\b")


def _plain(name):
    s = re.sub(r"[™®©]|\(tm\)", "", (name or "").lower())
    s = TAGS.sub(" ", s)
    s = re.sub(r"\b(\d+)\s*[&-]\s*(\d+)\b", r"\1 \2", s)              # Soul Reaver 1&2 / 1-2
    s = re.sub(r"[&+]|\band\b", " ", s)
    return re.sub(r"\b(" + "|".join(ROMAN) + r")\b", lambda m: ROMAN[m.group(1)], s)


def title_key(name):
    """A game name as compared between a list of keys and Steam: no ™/®, region tags, edition words, leading
    "The"/"A", roman numerals, punctuation or case."""
    s = re.sub(r"^\s*(the|a|an)\s+", "", _plain(name))
    s = EDITION.sub(" ", s)
    s = re.sub(r"\bthe\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


class OwnedNames:
    """The account's games by name. A title counts as owned only when it names one of them (case,
    ™, tags and same-app edition names aside). A short name doesn't: "Half-Life" isn't owned for
    owning "Half-Life: Alyx" - a key wrongly taken for owned is never redeemed, while one
    wrongly tried only costs one of Steam's hourly tries."""
    def __init__(self, names):
        self.full = {title_key(n) for n in names} - {""}

    def owns(self, title):
        k = title_key(title)
        return bool(k) and k in self.full
