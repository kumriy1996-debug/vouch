"""My Lists: the places people already keep in their notes, brought into Vouch by pasting them, or from a photo or a file.

Imported as they are: no Google lookup, and nothing is lost. Their own headings become the lists. Only places
without a heading are sorted by Claude, into plain kinds like Restaurants. If it isn't sure, a place is just in the city.
Saved is not vouched: nothing here counts as a rec until they vouch for it, which goes through the chat as always.

/app/u/<token>/lists            every city
/app/u/<token>/lists?city=Paris the places there, A to Z (city=- is the ones Vouch doesn't know the city of)
/app/u/<token>/lists?city=Paris&list=Dinner  one list, which works like a playlist: a place can be on several,
                                in the order they choose. A list belongs to a city.
"""

import csv
import functools
import gzip
import html
import io
import json
import os
import re
import secrets
import unicodedata
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import db, pages, posts, services, webapp

e = pages.e
MAX_LINES = 1000
MAX_FILES, MAX_BYTES = 20, 20_000_000  # what Claude takes in one go, with room to spare
CHUNK = 50  # lines Claude reads at a time, side by side, so a long list doesn't take minutes
ASKED = 400  # the most places Claude reads for one question
NOWHERE = "-"
LONG = 40  # from here on, a city gets the alphabet

HELLO = "Bring the lists you already have."
QUIET = "Your friends don’t see them unless you say so."
NO_PLACES = "I don’t see any places in that."
CANT_OPEN = "I can’t open that one. Try a photo, PDF, Word, Excel or text file."
TOO_BIG = "That’s a lot, even for me. Try fewer at a time."
TOO_LONG = "That’s a lot, even for me. Paste it in two halves."
NO_LIST = "I can’t open that list. In Google Maps, share it with a link, or send me screenshots."
TROUBLE = "That one got away from me. Try again?"
NO_POST = "{} won’t show me that one. Send me a screenshot in My Lists."
NO_NAMES = "That one doesn’t say the name of the place. If you know it, add it in My Lists."
OLD_LINK = "I don’t know that link. Open Vouch and set up sharing again."
WHICH_CITY = "Tell me the city in My Lists."
TAKEN = "You have a list by that name."
ONE = {"Restaurants": "Restaurant", "Cafes": "Cafe", "Bars": "Bar", "Bakeries": "Bakery", "Shops": "Shop", "Hotels": "Hotel", "Sights": "Sight"}  # one place of that kind


# ---------------------------------------------------------------- photos and files, as text

PHOTOS = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"GIF8": "image/gif", b"%PDF": "application/pdf"}


def _rows(rows, title):
    """A spreadsheet, a line for each row, under its name: "Want to go.csv" from Google Maps is their list Want to go."""
    cells = ([str(c).strip().replace("\n", " ") for c in row if c is not None] for row in rows)
    lines = [", ".join(c for c in row if c and not c.startswith("http")) for row in cells]
    if lines and lines[0].startswith("Title, Note"):  # Google's own column names
        lines = lines[1:]
    return "\n".join([title, *lines])


def as_text(name, data):
    """What a file says, as if they had pasted it. None if it's a kind Vouch can't open. Nothing is kept."""
    title, _, ending = name.rpartition(".")
    ending = ending.lower()
    kind = next((t for start, t in PHOTOS.items() if data.startswith(start)), "")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        kind = "image/webp"
    if kind:
        return services.copy_list(data, kind)
    if ending in ("docx", "xlsx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if sum(f.file_size for f in z.infolist()) > 5 * MAX_BYTES:
                    return None
                if ending == "docx":
                    page = re.sub(r"</w:p>|<w:br[ /][^>]*>", "\n", z.read("word/document.xml").decode("utf-8"))
                    return html.unescape(re.sub(r"<[^>]+>", "", page))
            import openpyxl
            book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            return "\n".join(_rows(s.iter_rows(values_only=True), "" if re.fullmatch(r"Sheet ?\d*", s.title) else s.title) for s in book.worksheets)
        except (zipfile.BadZipFile, KeyError, ValueError):  # not really a Word or Excel file, or locked with a password
            return None
    if ending in ("txt", "md", "csv", "text"):
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors="replace")
        return _rows(csv.reader(io.StringIO(text)), title) if ending == "csv" else text
    return None


MAPS_LINK = re.compile(r"https://(?:maps\.app\.goo\.gl/|goo\.gl/maps/|(?:www|maps)\.google\.[a-z.]+/maps)\S*")


def open_links(text):
    """Google Maps lists shared with a link, opened. A link to a single place stays as it is."""
    for url in dict.fromkeys(MAPS_LINK.findall(text)[:5]):
        there = services.maps_list(url)
        if there:
            title = there.partition("\n")[0]
            lines = [l for l in text.splitlines() if not (title and l.startswith(f"{title} · ") and url not in l)]  # "Paris Restos · Alexandra Zaoui", above the link
            text = "\n".join(there if url in l else l for l in lines)
    return text


# ---------------------------------------------------------------- reading a pasted list

def _bare(t):
    """Only the letters and digits, in any alphabet, without accents or capitals."""
    return "".join(c for c in unicodedata.normalize("NFKD", t.casefold()) if c.isalnum())


def _key(name):
    """For A to Z: "The Hawthorne" is under H."""
    return re.sub(r"^the ", "", services._plain(name)) or name.casefold()


def _tidy(line):
    """A line as they typed it, without the bullet or number in front."""
    return re.sub(r"^\s*(?:[-*•·–—▪◦☐✓]+|\d{1,3}[.)])\s+", "", line).strip(" *_#\t")


KIND_WORDS = {"coffee": "Cafes", "coffeeshops": "Cafes", "shopping": "Shops", "vintageshops": "Vintage", **{k.lower(): k for k in services.KINDS}}


def _together(places):
    """A list that's nearly all one city stays in that city. The odd day trip keeps its real town, but doesn't become a city."""
    counts = Counter(p["city"] for p in places if p["city"])
    main, n = counts.most_common(1)[0] if counts else ("", 0)
    if counts.total() >= 10 and n >= .9 * counts.total():
        for p in places:
            if p["city"] and p["city"] != main:
                p["town"], p["city"] = p["city"], main


def _by_list(places, key):
    groups = {}
    for p in places:
        groups.setdefault(key(p), []).append(p)
    return groups.values()


def read(text, cities=(), here="", called=""):
    """A pasted list as places: name, note, city, kind and lists. cities: ones they already have. here and called: the city
    they're looking at and the name they gave the list, for places whose own headings say nothing else."""
    lines = [l.strip(" \t")[:900 if services.EXACT in l else 300].replace("|", "/") for l in text.splitlines() if _bare(l)]
    starts = range(0, len(lines), CHUNK)
    plain = [" - ".join(x for x in l.split(services.EXACT)[:3] if x) for l in lines]
    numbered = lambda a: "\n".join(f"{n}. {plain[n]}" for n in range(a, min(a + CHUNK, len(lines))))
    def before(a):
        """The list's name, and the lines just above: what a part of a long list needs to make sense on its own."""
        title = next((lines[n] for n in range(a - 1, -1, -1) if services.EXACT not in lines[n]), "") if a and services.EXACT in lines[a] else ""
        return "\n".join([f"List: {t}" for t in (called, title) if t] + plain[max(0, a - 5):a])
    with ThreadPoolExecutor(max_workers=6) as pool:
        said = "\n".join(pool.map(lambda a: services.sort_lines(numbered(a), before(a)), starts))
    answers = {}
    for row in said.splitlines():
        n, _, rest = row.partition("|")
        if n.strip().isdecimal() and rest:
            answers.setdefault(int(n), []).append([p.strip() for p in rest.split("|")] + [""] * 5)
    known = {_bare(c): c for c in cities}
    out, city, heading, under, fresh = [], here, "", "", False  # under: a heading that's only a kind, like "Coffee"
    for n, line in enumerate(lines):
        said_of = answers.get(n) or [["place", "", "", "", "", ""]]  # Claude missed a line: keep it as it is
        exact = line.split(services.EXACT) if services.EXACT in line else None
        if exact:  # from Google Maps: the name and note are known, Claude only says the kind and the city
            said_of = [next((x for x in said_of if x[0] == "place"), ["place", "", "", "", "", ""])]
        for what, a, b, c, d, *_ in said_of:
            if what == "skip":
                continue
            if what == "heading":
                if a:
                    city = known.setdefault(_bare(a), a[:60])
                    heading, under = (heading, under) if fresh and not b else ("", "")  # "Coffee", then "Paris": both hold
                if b:
                    under = "" if services.EXACT in "".join(lines[n + 1:n + 2]) else KIND_WORDS.get(_bare(b), "")  # a Google Maps list called Coffee is a list
                    heading = "" if under else b[:40]
                fresh = True
                continue
            fresh = False
            sure = bool(_bare(a)) and _bare(a) in _bare(line)  # never a name that isn't in their list
            name = a if sure else _tidy(line)
            note = b if sure and _bare(b) in _bare(line) else ""
            kind = c if (sure or exact) and c in services.KINDS else ""
            if exact:
                name, note = exact[0], exact[1]
            there = known.get(_bare(d)) or (d if _bare(d) in _bare(line) else "") if d else ""
            out.append({"name": name[:120], "note": note[:300], "city": there or city, "lists": list(dict.fromkeys(x for x in ([called or heading] if exact else [heading, called]) if x)),
                        "kind": under or kind, "town": "",
                        "instead": heading if exact and called else "",  # their name for a Google Maps list, over Google's
                        "address": exact[2] if exact and len(exact) > 2 else None, "cid": exact[3] if exact and len(exact) > 3 else "", "street": ""})
    for places in _by_list([p for p in out if p["address"] is not None], lambda p: p["lists"][0] if p["lists"] else ""):
        _together(places)
        branches = Counter((p["city"], _bare(p["name"])) for p in places)
        for p in places:
            if branches[p["city"], _bare(p["name"])] > 1:
                p["street"] = p["address"].split(",")[0][:60]
    return out


def add(phone, text, here="", called="", post=""):
    """Saves a pasted list, or the places in a post. Returns the batch, for undo, and the places in it."""
    batch, mine = secrets.token_urlsafe(6), all_places(phone)
    cities = list(dict.fromkeys(p["city"] for p in mine if p["city"]))
    here = next((c for c in cities if _bare(c) in _bare(called)), here)  # "Paris cafes"
    if post:
        found = posts.read(post, here)
        if found is None:
            return batch, None
        known = {_bare(c): c for c in cities}
        places = [{"note": "", "town": "", "street": "", "instead": "", "address": None, "lists": [called] if called else [], **p, "city": known.get(_bare(p["city"]), p["city"])} for p in found]
    else:
        places = read(text, cities, here, called)
    have = {}
    for p in mine:
        have.setdefault((p["city"], _bare(p["name"])), []).append(p)
    exact = {p["cid"]: p for p in mine if p["cid"]}

    def saved(p):
        """The one they already have. Another branch, by Google's number, is another place."""
        same = have.get((p["city"], _bare(p["name"])), [])
        return exact.get(p["cid"]) or next((o for o in same if not (p["cid"] and o["cid"])), None)
    names = {(l["city"], _bare(l["name"])): l["name"] for l in all_lists(phone, mine)}  # "coffee" joins their "Coffee"
    for p in places:
        p["lists"] = [names.setdefault((p["city"], _bare(l)), l) for l in p["lists"]]
        old = saved(p)
        if p["address"] is not None:  # until Dec 28, part of the name or address could end up as the note: put that right
            old = old or next((o for o in mine if o["city"] == p["city"] and o["note"] and _bare(o["name"] + o["note"]) == _bare(p["name"])), None)
            if old and old["note"] and _bare(old["note"]) in _bare(p["name"] + " " + p["address"]):
                old["note"] = ""
                db.x("UPDATE saved_places SET name=? WHERE id=?", (p["name"], old["id"]))
        if old:  # already there: only what's new about it
            old["lists"] = [l for l in old["lists"] if not p["instead"] or _bare(l) != _bare(p["instead"]) or l in p["lists"]]
            old["lists"] += [l for l in p["lists"] if l not in old["lists"]]
            old["note"] = old["note"] or p["note"]
            old["kind"] = old["kind"] or p["kind"]
            old["post"] = p.get("post") or old.get("post")
            p["id"] = old["id"]
            if p["cid"]:
                old["cid"], old["street"] = p["cid"], p["street"] or old["street"]
                exact[p["cid"]] = old
            db.x("UPDATE saved_places SET lists=?, note=?, kind=?, cid=?, street=?, post=? WHERE id=?",
                 (json.dumps(old["lists"]), old["note"], old["kind"], old["cid"], old["street"], old.get("post"), old["id"]))
            continue
        p["id"] = db.x("INSERT INTO saved_places (owner, city, name, note, lists, kind, town, cid, street, post, batch, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (phone, p["city"], p["name"], p["note"], json.dumps(p["lists"]), p["kind"], p["town"], p["cid"], p["street"], p.get("post"), batch, db.iso()))
        have.setdefault((p["city"], _bare(p["name"])), []).append(p)
        if p["cid"]:
            exact[p["cid"]] = p
    return batch, places


def paste(u, text, files=(), here="", called=""):
    """What the page needs after a paste: where to go, or what to say if it didn't work. files: (name, bytes) of each."""
    if len(files) > MAX_FILES or sum(len(data) for _, data in files) > MAX_BYTES:
        return {"say": TOO_BIG}
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            read_out = list(pool.map(lambda f: as_text(*f), files))
    except Exception:
        webapp.log.exception("lists: could not read a file")
        return {"say": TROUBLE}
    if None in read_out:
        return {"say": CANT_OPEN}
    try:
        text = open_links(text)
    except Exception:
        webapp.log.exception("lists: could not open a Google Maps list")
        return {"say": NO_LIST}
    post = "" if files else posts.link_in(text)
    text = "\n".join([text, *read_out])
    lines = [l for l in text.splitlines() if _bare(l)]
    if len(lines) > MAX_LINES:
        return {"say": TOO_LONG}
    if not lines:
        return {"say": NO_PLACES}
    try:
        batch, places = add(u["phone"], text, "" if here == NOWHERE else here[:60], called.strip()[:40], post)
    except Exception:
        webapp.log.exception("lists: could not read a pasted list")
        return {"say": TROUBLE}
    if places is None:
        return {"say": NO_POST.format(posts.app_of(post))}
    if not places:
        return {"say": NO_NAMES if post else NO_PLACES}
    cities, on = {p["city"] for p in places}, {l for p in places for l in p["lists"][:1] or [""]}
    new = db.q1("SELECT COUNT(*) n FROM saved_places WHERE batch=?", (batch,))["n"]
    one = ", ".join(x for x in (places[0]["name"], places[0]["city"]) if x) if post and len(places) == 1 else ""
    return {"city": (cities.pop() or NOWHERE) if len(cities) == 1 else "", "ask": "" in {p["city"] for p in places}, "batch": batch,
            "list": on.pop() if len(on) == 1 else "",  # one list: it opens under its own name
            "ids": [p["id"] for p in places if "id" in p] if post else [],
            "done": (f"Added {one}" if one else f"Added {new:,} place{'' if new == 1 else 's'}") if new else "Already in My Lists"}


def share_in(u, text):
    """Something shared to Vouch from another app: saved, and what to say about it in a line or two."""
    r = paste(u, text)
    if "say" in r:
        return r["say"]
    friends = friends_on(u["phone"])
    who = [n for i in r["ids"] for n in friends({**place(u["phone"], i), "town": ""})] if len(r["ids"]) == 1 else []
    return " ".join(x for x in (r["done"] + ".", f"{' and '.join(who[:2])} vouched for it." if who else "", WHICH_CITY if r["ask"] else "") if x)


# ---------------------------------------------------------------- the places

def all_places(phone):
    places = [dict(r) for r in db.q("SELECT * FROM saved_places WHERE owner=? AND removed_at IS NULL", (phone,))]
    for p in places:
        lists = json.loads(p["lists"] or "[]")
        p["sorted"], p["town"], p["lists"] = p["kind"] is not None, p["town"] or "", lists
        p["cid"], p["street"] = p["cid"] or "", p["street"] or ""
        if not p["sorted"]:  # until Dec 28, a kind was one of the lists
            p["kind"] = next((KIND_WORDS[l.lower()] for l in lists if l.lower() in KIND_WORDS), "")
            p["lists"] = [l for l in lists if l.lower() not in KIND_WORDS]
    return sorted(places, key=lambda p: _key(p["name"]))


def all_lists(phone, places=None):
    """Every list they have, in every city, also the empty ones: the ones they made first, then the longest."""
    made = {(r["city"], r["list"]): r["made_at"] for r in db.q("SELECT * FROM my_lists WHERE owner=?", (phone,))}
    on = {key: [] for key in made}
    for p in all_places(phone) if places is None else places:
        for l in p["lists"]:
            on.setdefault((p["city"], l), []).append(p)
    out = []
    for (city, name), here in on.items():
        whose = {p["source"] for p in here}
        out.append({"city": city, "name": name, "n": len(here), "from": (whose.pop() or "") if len(whose) == 1 else "", "made": made.get((city, name)) or ""})
    return sorted(sorted(out, key=lambda l: -l["n"]), key=lambda l: l["made"], reverse=True)


def in_order(phone, city, name, places):
    """The places on one list, in the order they were added or dragged to. Each says when it was added."""
    r = db.q1("SELECT places FROM my_lists WHERE owner=? AND city=? AND list=?", (phone, city, name))
    kept = {i: (n, at) for n, (i, at) in enumerate(json.loads(r["places"]) if r else [])}
    here = [{**p, "at": kept.get(p["id"], (0, p["created_at"]))[1]} for p in places if p["city"] == city and name in p["lists"]]
    return sorted(here, key=lambda p: (kept.get(p["id"], (len(kept),))[0], p["id"]))


def _keep(phone, city, name, places, made=None):
    """Remembers a list and its order. It stays when the last place leaves it, like a playlist."""
    db.x("INSERT INTO my_lists (owner, city, list, places, made_at) VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET places=excluded.places",
         (phone, city, name, json.dumps([[p["id"], p["at"]] for p in places]), made))


def _write(places):
    """Saves which lists these places are on."""
    db.many("UPDATE saved_places SET lists=? WHERE id=?", [(json.dumps(p["lists"]), p["id"]) for p in places])


def _take_off(places, name):
    """Takes places off a list. One that's on no other list goes altogether."""
    for p in places:
        p["lists"] = [l for l in p["lists"] if l != name]
    _write([p for p in places if p["lists"]])
    db.many("UPDATE saved_places SET removed_at=? WHERE id=?", [(db.iso(), p["id"]) for p in places if not p["lists"]])


def _city(city):
    return "" if city == NOWHERE else city


def _taken(phone, city, name, but=""):
    return any(l["city"] == city and l["name"] != but and (l["name"] == name or _bare(name) and _bare(l["name"]) == _bare(name)) for l in all_lists(phone))


def _before(phone, city):
    """How the lists in a city are now, so a change can be undone."""
    return {"places": [[p["id"], p["lists"]] for p in all_places(phone) if p["city"] == city],
            "lists": [[r["list"], r["places"], r["made_at"]] for r in db.q("SELECT * FROM my_lists WHERE owner=? AND city=?", (phone, city))],
            "shared": [r["list"] for r in db.q("SELECT list FROM shared_lists WHERE owner=? AND city=?", (phone, city))]}


def restore(phone, city, was, batch=""):
    """Puts a city's lists back to how they were before a change."""
    city = _city(city)
    if batch:
        undo_paste(phone, batch)
    db.many("UPDATE saved_places SET lists=?, removed_at=NULL WHERE id=? AND owner=?", [(json.dumps(lists), i, phone) for i, lists in was["places"]])
    for table in ("my_lists", "shared_lists"):
        db.x(f"DELETE FROM {table} WHERE owner=? AND city=?", (phone, city))
    for name, places, made in was["lists"]:
        db.x("INSERT INTO my_lists (owner, city, list, places, made_at) VALUES (?,?,?,?,?)", (phone, city, name, places, made))
    for name in was["shared"]:
        db.x("INSERT INTO shared_lists (owner, city, list) VALUES (?,?,?)", (phone, city, name))


def put(phone, city, refs=(), to=(), off=(), lists=(), new=False):
    """Adds places to lists in their city, and takes them off others. refs: theirs, or a friend's, which are saved first.
    lists: whole lists of their own to add, which is how lists merge. They stay as they are, and a place on two of them comes once.
    new: to is a list that isn't there yet. It starts private."""
    city, to = _city(city), [t for t in dict.fromkeys(" ".join(t.split())[:40] for t in to) if t]
    if new and any(_taken(phone, city, t) for t in to):
        return {"say": TAKEN}
    was, places = _before(phone, city), all_places(phone)
    batch, ids = _own(phone, refs, [], city)
    ids += [p["id"] for l in lists for p in in_order(phone, city, l, places)]
    mine = {p["id"]: p for p in all_places(phone) if p["city"] == city}
    chosen, added = [mine[i] for i in dict.fromkeys(ids) if i in mine], 0
    before = {t: in_order(phone, city, t, mine.values()) for t in to}
    for p in chosen:
        added += any(t not in p["lists"] for t in to)
        p["lists"] = [l for l in p["lists"] if l not in off] + [t for t in to if t not in p["lists"]]
    _write(chosen)
    for t in to:
        fresh = [{**p, "at": db.iso()} for p in chosen if p["id"] not in {b["id"] for b in before[t]}]
        _keep(phone, city, t, before[t] + fresh, db.iso() if new else None)
    for l in off:
        _keep(phone, city, l, in_order(phone, city, l, mine.values()))
    return {"was": was, "batch": batch, "n": added}


def edit(phone, city, name, to="", order=(), out=()):
    """Renames a list, puts it in another order, or takes places off it. A place that's on no other list goes altogether."""
    city, to = _city(city), " ".join(to.split())[:40] or name
    if to != name and _taken(phone, city, to, but=name):
        return {"say": TAKEN}
    was, places = _before(phone, city), in_order(phone, city, name, all_places(phone))
    stay = [p for p in places if str(p["id"]) not in out]
    _take_off([p for p in places if str(p["id"]) in out], name)
    for p in stay:
        p["lists"] = [to if l == name else l for l in p["lists"]]
    _write(stay)
    if to != name:
        for table in ("my_lists", "shared_lists"):
            db.x(f"UPDATE {table} SET list=? WHERE owner=? AND city=? AND list=?", (to, phone, city, name))
    at = {i: n for n, i in enumerate(order)}
    _keep(phone, city, to, sorted(stay, key=lambda p: at.get(str(p["id"]), len(at))))
    return {"was": was, "name": to}


def sort_old(phone):
    """Places saved before Vouch kept kinds: gives each one its kind, and puts day trips back on their list's city."""
    old = [p for p in all_places(phone) if not p["sorted"]][:MAX_LINES]
    ask = [p for p in old if not p["kind"]]
    for p, said in zip(ask, read("\n".join(services.EXACT.join((p["name"], p["note"] or "", ", ".join([p["city"], *(f"on the list {l}" for l in p["lists"])]))) for p in ask))):
        p["kind"] = said["kind"]
    for places in _by_list([p for p in old if p["lists"] and not p["source"]], lambda p: (p["batch"], p["lists"][0])):
        _together(places)
    for p in old:
        db.x("UPDATE saved_places SET kind=?, lists=?, city=?, town=? WHERE id=? AND kind IS NULL", (p["kind"], json.dumps(p["lists"]), p["city"], p["town"], p["id"]))
    return len(old)


def place(phone, place_id):
    return db.q1("SELECT * FROM saved_places WHERE id=? AND owner=?", (place_id, phone))


def friends_on(phone):
    """Which friends vouched for a saved place: they sent a rec for the same name, in the same city or its area."""
    recs = {}
    for r in db.q("SELECT r.business, r.city, r.area, r.address, u.name FROM recs r JOIN users u ON u.phone=r.sender WHERE r.recipient=? AND r.sender!=? "
                  "ORDER BY r.created_at DESC", (phone, phone)):
        recs.setdefault(_bare(r["business"]), []).append({**dict(r), "who": pages.first(r["name"]) or "A friend"})

    def friends(p):
        there = lambda r: services.right_area(p.get("town") or p["city"], {"name": "", "address": r["address"] or "", "area": r["area"] or "", "city": r["city"] or ""})
        return list(dict.fromkeys(r["who"] for r in recs.get(_bare(p["name"]), ()) if not (r["city"] or r["address"]) or there(r)))
    return friends


def _named(name, words):
    """Do they ask for this friend's list? "Sofia’s", "Sofias" or "from Sofia". Not a bare name: "where will we eat" isn't about Will."""
    name = services._plain(name)
    return any(w in (name + "s", name + "ss") or (w == name and before in ("from", "by", "of")) for before, w in zip([""] + words, words))


def _whose_list(phone, question):
    """Whose lists they ask about: a friend's phone, "me" for their own, or nothing in particular."""
    words = re.findall(r"\w+", services._plain(question))
    named = {f for f, who in friends_ids(phone).items() if _named(who, words)}
    return named or ({"me"} if re.search(r"\bmy (own )?(\w+ )?lists?\b", " ".join(words)) else set())


def ask(phone, question, city="", of=None, name=""):
    """A question in plain words: "all the cafes in Paris from Sofia’s list". The places that fit, best first,
    from their own lists and what friends let them see. city, of, name: the city, friend and list they're looking at,
    unless they name another."""
    friends, vouched, theirs = friends_on(phone), vouched_for(phone), friends_places(phone)
    whose = _whose_list(phone, question)
    places = all_places(phone)
    mine = {(p["city"], _bare(p["name"])) for p in places}
    if whose - {"me"} or (of and not whose):
        places = [p for p in theirs if p["phone"] in whose or (of and not whose and p["of"] == of)]
    elif not whose:
        places += [p for p in theirs if (p["city"], _bare(p["name"])) not in mine]
    words = lambda t: f" {' '.join(re.findall(chr(92) + 'w+', services._plain(t)))} "
    cities = {p["city"] for p in places if p["city"] and words(p["city"]) in words(question)}
    cities = cities or ({city} if city else set())
    places = [p for p in places if not cities or p["city"] in cities]
    if name and not whose and cities == {city}:
        places = [p for p in places if name in p["lists"]]
    places.sort(key=lambda p: ("who" in p, not friends(p), bool(p["been_at"]) or vouched(p)))  # if there are too many to read, these first
    places = places[:ASKED]
    told = lambda p: " | ".join(x for x in (p["name"], p.get("town") or p["city"], p["kind"], f"list of {p['who']}" if "who" in p else "", ", ".join(p["lists"]), p["note"],
                                            f"vouched for by {', '.join(friends(p))}" if friends(p) else "", "been" if p["been_at"] or vouched(p) else "") if x)
    return [places[i] for i in services.pick(question, [told(p) for p in places])] if places else []


def _city_in(phone, where):
    """The one of the cities on these lists they mean by "Back Bay, Boston"."""
    return next((c for c in {p["city"] for p in all_places(phone) + friends_places(phone)} if _bare(c) and _bare(c) in _bare(where)), "")


def ask_where(phone, where, question):
    """Asked for a place without saying where, with lists in several cities."""
    return not where and not _whose_list(phone, question) and len({p["city"] for p in all_places(phone) if p["city"]}) > 1


def is_about_lists(phone, question):
    """"Sofia’s list" or "my list": recs from anyone else don't belong in the answer."""
    return bool(_whose_list(phone, question))


def for_chat(phone, question, where, recs):
    """What these lists add to the recs that fit, for the chat. A city with nothing in them adds nothing."""
    city = _city_in(phone, where)
    if where and not city:
        return []
    have = {_bare(db.rec(r)["business"]) for r in recs}
    try:
        return [f"saved:{p['id']}" for p in ask(phone, question, city) if _bare(p["name"]) not in have]
    except Exception:
        webapp.log.exception("lists: could not pick a place")
        return []


# ---------------------------------------------------------------- friends

def friends_ids(phone):
    """Friends on Vouch: anyone they sent a rec to, or had one from. {phone: first name}"""
    rows = db.q(f"SELECT sender AS f, '' AS called, created_at FROM recs WHERE recipient=:me AND sender LIKE 'app:%' AND sender!=:me UNION ALL "
                f"SELECT recipient, recipient_name, created_at FROM recs WHERE sender=:me AND recipient LIKE 'app:%' AND recipient!=:me AND {db.SENT} "
                "ORDER BY created_at DESC", {"me": phone})
    out = {}
    for r in rows:
        u = db.user(r["f"])
        out[r["f"]] = out.get(r["f"]) or pages.first((u["name"] if u else "") or r["called"])
    return {f: name or "A friend" for f, name in out.items()}


def friends_places(phone, of=None):
    """What friends let them see: places on lists they opened to friends, without their notes, and places they vouched for to them."""
    out = []
    for f, who in friends_ids(phone).items():
        uid = db.q1("SELECT rowid AS n FROM users WHERE phone=?", (f,))["n"]
        if of and uid != of:
            continue
        seen, open_to = set(), {(r["city"], r["list"]) for r in db.q("SELECT * FROM shared_lists WHERE owner=?", (f,))}
        for r in db.q("SELECT * FROM recs WHERE sender=? AND recipient=? ORDER BY created_at DESC", (f, phone)):
            key = (_bare(r["business"]), _bare(r["city"] or ""))
            kind = pages.bucket(r["category"], r["business"])
            if key not in seen:
                seen.add(key)
                out.append({"id": f"r{r['id']}", "name": r["business"], "city": r["city"] or r["area"] or "", "note": r["note"] or "",
                            "lists": [], "kind": KIND_WORDS.get(kind.lower(), ""), "town": "", "cid": "", "street": "", "maps": r["maps_url"]})
        for p in all_places(f) if open_to else ():
            lists = p["lists"] if (p["city"], "") in open_to else [l for l in p["lists"] if (p["city"], l) in open_to]
            if p["city"] and (lists or (p["city"], "") in open_to) and (_bare(p["name"]), _bare(p["city"])) not in seen:
                out.append({"id": f"s{p['id']}", "name": p["name"], "city": p["city"], "note": "", "lists": lists, "kind": p["kind"], "town": p["town"], "cid": p["cid"], "street": p["street"]})
        for p in out:
            if "who" not in p:
                p.update(who=who, of=uid, phone=f, been_at=None, rec_id=None)
    return sorted(out, key=lambda p: _key(p["name"]))


def share(phone, city, name, yes):
    """Lets friends see a city, or one list in it. Off unless they turn it on."""
    if yes and any(p["city"] == city and (not name or name in p["lists"]) for p in all_places(phone)):
        db.x("INSERT OR IGNORE INTO shared_lists (owner, city, list) VALUES (?,?,?)", (phone, city, name))
    elif not yes:
        db.x("DELETE FROM shared_lists WHERE owner=? AND city=? AND list=?", (phone, city, name))


def _same(p):
    return p["city"], _bare(p["name"]), p["street"]


def _maps(p):
    """The exact place when Vouch knows it, or a search for its name."""
    return p.get("maps") or (services.maps_place(p["cid"]) if p["cid"] else services.maps_search(f"{p['name']} {p['town'] or p['city']}".strip()))


def _own(phone, refs, on=None, city=None):
    """Their own copy of these places. A friend's place is saved first, if they can see it. on: the lists it goes on, instead of its own.
    Returns the batch, for undo, and the ids."""
    batch, have = secrets.token_urlsafe(6), {_same(p): p["id"] for p in all_places(phone)}
    ids = {str(i): i for i in have.values()}
    for p in friends_places(phone) if any(r not in ids for r in refs) else ():
        if p["id"] in refs and city in (None, p["city"]):
            if _same(p) not in have:
                have[_same(p)] = db.x("INSERT INTO saved_places (owner, city, name, note, lists, kind, town, cid, street, batch, source, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                      (phone, p["city"], p["name"], "", json.dumps(p["lists"] if on is None else on), p["kind"], p["town"], p["cid"], p["street"], batch, p["who"], db.iso()))
            ids[p["id"]] = have[_same(p)]
    return batch, [ids[r] for r in refs if r in ids]


def save(phone, refs):
    """Puts friends' places on their own lists. Returns the batch, for undo, and how many are new."""
    batch, _ = _own(phone, refs)
    return batch, db.q1("SELECT COUNT(*) n FROM saved_places WHERE batch=?", (batch,))["n"]


def chat_card(phone, ref):
    """A place from their lists, in the chat."""
    ref = ref.removeprefix("saved:")
    p = dict(place(phone, ref) or {}) if ref.isdecimal() else next((p for p in friends_places(phone) if p["id"] == ref), None)
    if not p or (ref.isdecimal() and p["removed_at"]):
        return ""
    who = " and ".join(friends_on(phone)(p)[:2])
    whose = "From your lists" if ref.isdecimal() else f"From {p['who']}’s lists"
    r = {"id": "", "photo_name": "", "business": p["name"], "note": p["note"], "category": "", "area": "", "city": p["town"] or p["city"], "address": "",
         "maps_url": _maps(p)}
    return webapp.card(r, who, webapp.maps_button(r, "btn soft"), by='<div class="by"><span>' + e(whose) + '</span></div>')


def vouched_for(phone):
    """The saved places they've vouched for since: made from here, or the same name in the same city."""
    recs = db.q(f"SELECT id, business, city FROM recs WHERE sender=? AND {db.SENT}", (phone,))
    ids, names = {r["id"] for r in recs}, {(_bare(r["business"]), _bare(r["city"] or "")) for r in recs}
    return lambda p: p["rec_id"] in ids or (_bare(p["name"]), _bare(p["city"])) in names


def set_kind(phone, place_id, kind):
    if kind in services.KINDS:
        db.x("UPDATE saved_places SET kind=? WHERE id=? AND owner=?", (kind, place_id, phone))


def set_city(phone, city, place_id=None):
    """Says where a place is, or every place Vouch doesn't know the city of."""
    city = city.strip()[:60]
    city = next((p["city"] for p in all_places(phone) if _bare(p["city"]) == _bare(city)), city)
    if city and city != NOWHERE:
        db.x("UPDATE saved_places SET city=?, town='' WHERE owner=? AND " + ("id=?" if place_id else "city=? AND removed_at IS NULL"), (city, phone, place_id or ""))
        if not place_id:
            db.x("UPDATE OR IGNORE my_lists SET city=? WHERE owner=? AND city=''", (city, phone))
            db.x("DELETE FROM my_lists WHERE owner=? AND city=''", (phone,))
    return city


@functools.cache
def _cities():
    """Every town in the world with 1,000 people or more, the best known first, and a few places people call a city (Bali).
    A line for each: how it's searched, its name, its state or country. From geonames.org (CC BY 4.0)."""
    with gzip.open(os.path.join(os.path.dirname(__file__), "cities.txt.gz"), "rt", encoding="utf-8") as f:
        return "\n" + f.read()


def cities_like(typed):
    """Real cities that start with what they typed: the name to keep, the name, and the state or country."""
    typed, out = services._plain(typed).strip(), {}
    if len(typed) < 2:
        return []
    for m in re.finditer(rf"\n({re.escape(typed)}[^\t]*)\t([^\t]*)\t([^\n]*)", _cities()):
        key, name, where = m.groups()
        first = name not in {n for _, n, _ in out.values()}  # a smaller Portland is "Portland, Maine"
        out.setdefault((name, where), (name if first else f"{name}, {where}", name, where))
        if len(out) == 6:
            break
    return list(out.values())


def been(phone, place_id, yes):
    db.x("UPDATE saved_places SET been_at=? WHERE id=? AND owner=?", (db.iso() if yes else None, place_id, phone))


def remove(phone, place_id, undo=False):
    db.x("UPDATE saved_places SET removed_at=? WHERE id=? AND owner=?", (None if undo else db.iso(), place_id, phone))


def delete(phone, city, name=""):
    """Deletes a list, or everything in a city. A place that's on another list too stays on that one. Returns how it was, for undo."""
    city = _city(city)
    was = _before(phone, city)
    here = [p for p in all_places(phone) if p["city"] == city and (not name or name in p["lists"])]
    if name:
        _take_off(here, name)
    else:
        db.many("UPDATE saved_places SET removed_at=? WHERE id=?", [(db.iso(), p["id"]) for p in here])
    for table in ("my_lists", "shared_lists"):  # a new one by that name starts private
        db.x(f"DELETE FROM {table} WHERE owner=? AND city=?" + (" AND list=?" if name else ""), (phone, city, name)[:3 if name else 2])
    return {"was": was}


def undo_paste(phone, batch):
    db.x("DELETE FROM saved_places WHERE owner=? AND batch=?", (phone, batch))


def vouch(u, place_id, to, note):
    """Vouching from a list goes on in the chat: the card, or "Which Potenza?" if there's more than one."""
    p, to, note = place(u["phone"], place_id), to.strip()[:80], note.strip()[:500]
    if not p or not to:
        return
    said = f"{p['name']} for {to}"
    db.clear_pending(u["phone"])
    db.log_message(u["phone"], "in", said)
    try:
        webapp.choose_place(u["phone"], p["name"], p["town"] or p["city"], {"to": to, "note": note, "said": said, "saved": p["id"]})
    except Exception:
        webapp.log.exception("lists: could not look up a place")
        db.log_message(u["phone"], "out", webapp.TROUBLE)


# ---------------------------------------------------------------- html

CSS = ":root{color-scheme:dark;" + pages.BLACK + ";--serif:'Source Serif 4',ui-serif,Georgia,serif;--glass:rgba(60,60,64,.5);--edge:rgba(255,255,255,.14);--dim:#7C7C82;--delete:#E5372E;--delete-on:#8E1C16;--kb:0px}" + """
*{box-sizing:border-box;min-width:0}html,body{height:100%}
body{margin:0;position:fixed;inset:0;overflow:hidden;background:var(--bg);color:var(--ink);font:400 17px/1.4 -apple-system,Geist,sans-serif;letter-spacing:-.012em;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
a{color:inherit;text-decoration:none}button,input,textarea{font:inherit;color:inherit;letter-spacing:inherit}button{border:0;background:none;padding:0;text-align:left;cursor:pointer}a,button{-webkit-tap-highlight-color:transparent}button:active,a:active{opacity:.55}:focus-visible{outline:2px solid var(--grey);outline-offset:2px}input:focus-visible,textarea:focus-visible{outline:0}
h1,p{margin:0}svg{flex:none}[hidden]{display:none!important}input,textarea{border:0;background:none;outline:0;-webkit-appearance:none;appearance:none}::placeholder{color:var(--grey);opacity:1}
.app{position:relative;max-width:480px;height:100dvh;margin:0 auto;display:flex;flex-direction:column;overflow:hidden}
.top{position:relative;z-index:2;flex:none;display:flex;align-items:center;gap:20px;height:calc(env(safe-area-inset-top) + 60px);padding:calc(env(safe-area-inset-top) + 8px) 20px 0;font-weight:600;color:var(--grey)}
.top a{min-height:44px;display:flex;align-items:center}.top .on{color:var(--ink)}.top .back{width:32px;margin-right:-14px;color:var(--ink)}
.big,h1,.sm{font-family:var(--serif);font-weight:500;letter-spacing:-.018em;line-height:1.2}.big em,.sm em{font:400 .78em -apple-system,Geist,sans-serif;letter-spacing:-.01em;color:var(--grey);font-variant-numeric:tabular-nums}
.sm{position:absolute;left:60px;right:60px;text-align:center;color:var(--ink);opacity:0;transform:translateY(6px);transition:.2s;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.sm em{margin-left:.35em}.small .sm{opacity:1;transform:none}
.scroll{position:relative;flex:1;overflow-y:auto;overscroll-behavior:contain;scrollbar-width:none}.scroll::-webkit-scrollbar{display:none}
.cities{padding:4px 24px 120px}.cities section{padding:4px 0;border-bottom:.5px solid var(--edge)}.cities section:last-child{border:0}.cities a{display:flex;flex-wrap:wrap;align-items:baseline;padding:11px 0;font-size:22px}.cities a.list{flex:1;flex-wrap:nowrap;gap:14px;align-items:center;padding:7px 0;font:500 17px/1.3 -apple-system,Geist,sans-serif;letter-spacing:-.012em}.li{display:flex;align-items:center}.li .ic{margin-right:-12px}
.cv{flex:none;width:52px;height:52px;border-radius:8px;overflow:hidden;background:linear-gradient(145deg,#3C3C40,#222225);display:grid;place-items:center;font:500 24px var(--serif);color:#D9D9DC}.cv.four{grid-template:1fr 1fr/1fr 1fr;font-size:12px}.cv i{display:grid;place-items:center;width:100%;height:100%;font-style:normal}.cv i:nth-child(2),.cv i:nth-child(3){background:rgba(255,255,255,.07)}.cv.big{width:156px;height:156px;border-radius:14px;margin:0 auto 18px;font-size:70px}.cv.big.four{font-size:30px}.names .cv{width:48px;height:48px;font-size:21px}
.ic{width:44px;height:44px;flex:none;display:grid;place-items:center;color:var(--ink)}.row .ic{margin-right:-12px;color:var(--grey)}.top .ic{margin-left:auto;margin-right:-12px}.swipe{display:flex;align-items:center;overflow-x:auto;overscroll-behavior-x:contain;scroll-snap-type:x mandatory;scrollbar-width:none}.swipe::-webkit-scrollbar{display:none}.swipe>:first-child{flex:0 0 100%;scroll-snap-align:start}.swipe>button{flex:none;width:44px;height:44px;margin-left:16px;border-radius:50%;background:var(--delete);color:#fff;display:grid;place-items:center;scroll-snap-align:end;transition:transform .12s,background .12s}.swipe>button:active,.swipe>button:disabled{opacity:1;background:var(--delete-on);transform:scale(.88)}.leaving{height:0!important;padding-top:0!important;padding-bottom:0!important;opacity:0;transform:translateX(-100%);overflow:hidden;transition:transform .28s ease-in,opacity .28s,height .24s .16s,padding .24s .16s}.cities summary{list-style:none;min-height:44px;display:flex;align-items:center;font-size:15px;color:var(--grey);cursor:pointer}.cities summary::-webkit-details-marker,.cities [open] summary{display:none}.cities section:has(.list){padding-bottom:10px}.cities em{margin-left:auto;font-size:17px}.cities small{width:100%;margin-top:2px;font:400 15px/1.3 -apple-system,Geist,sans-serif;letter-spacing:-.01em;color:var(--grey);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cities.near{padding-bottom:8px}.cities span:not(.cv),.title h1 span{display:inline-block;overflow-wrap:anywhere}
.title{padding:2px 24px 8px}.title h1{font-size:29px;overflow-wrap:anywhere}.title .by{margin-top:8px}.title em{font-style:normal}.acts{display:flex;flex-wrap:wrap;gap:8px;padding-top:14px}.pill{flex:none;height:36px;padding:0 14px;border-radius:18px;background:var(--card);display:flex;align-items:center;gap:7px;font-size:15px;font-weight:500}.pill svg{width:17px;height:17px}
.chips{position:sticky;z-index:1;top:0;display:flex;gap:8px;overflow-x:auto;scrollbar-width:none;padding:8px 24px;background:var(--bg)}.chips:empty{display:none}.chips::-webkit-scrollbar{display:none}.chips .pill{background:none;box-shadow:inset 0 0 0 1px var(--mark);color:var(--grey);transition:background .2s,color .2s}.chips [aria-pressed=true]{background:var(--ink);color:var(--on-ink);box-shadow:none}
.row{width:100%;display:flex;align-items:center;gap:10px;min-height:62px;padding:3px 24px;font-weight:500;line-height:1.3}.row small,.opt small,.list small{display:block;width:auto;font-size:15px;font-weight:400;color:var(--grey);overflow-wrap:anywhere}.row small{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.grow{flex:1;overflow-wrap:anywhere}.row>.grow{display:flex;align-items:center;gap:14px;min-height:56px}.went{display:none}.been .went{display:inline}.went svg{width:13px;height:13px;margin-right:4px;vertical-align:-1px}
.row,.li,.opt{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
.names{padding-bottom:170px}.long .names{padding-right:20px}.long .row .ic{margin-right:-4px}.long .chips{margin-right:36px;padding-right:0}
.face{width:24px;height:24px;border-radius:50%;background:var(--mark);display:grid;place-items:center;font:600 11px -apple-system,Geist,sans-serif;flex:none}.face+.face{margin-left:-20px;box-shadow:0 0 0 2px var(--bg)}.seal{width:22px;height:22px;border-radius:50%;background:var(--mark);color:var(--on-mark);display:grid;place-items:center;flex:none}
.pal{display:flex;align-items:center;gap:14px;min-height:64px;padding:8px 24px;font-weight:500;line-height:1.3}.pal .face{width:40px;height:40px;font-size:16px}.pal small{display:block;font-size:15px;font-weight:400;color:var(--grey);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.none{padding:60px 24px;text-align:center;color:var(--grey)}
.minus,.grip{display:none}.editing .minus,.editing .grip{display:grid;place-items:center;flex:none}.minus{width:44px;height:44px;margin:0 -8px 0 -11px}.minus i{width:24px;height:24px;border-radius:50%;background:var(--delete);color:#fff;display:grid;place-items:center}.grip{width:44px;height:52px;margin-right:-12px;color:var(--grey);touch-action:none;cursor:grab}
.editing .dock,.editing .acts,.editing .chips,.editing .az,.editing .top:not(.edbar),.editing .row>.ic,.editing .row>.face,.editing .row>.seal,.editing .title .by{display:none}.top.edbar{display:none}.editing .edbar{display:flex;color:var(--ink);justify-content:space-between}.edbar>*{min-height:44px;line-height:44px;font-weight:600}.edbar button:first-child{font-weight:400}.editing .row>.grow{pointer-events:none}
.editing .names{padding-bottom:60px}.editing .long .names,.editing.long .names{padding-right:0}.lift{position:relative;z-index:3;background:var(--fill);box-shadow:0 8px 24px rgba(0,0,0,.6)}.called{display:block;width:100%;text-align:center;font:500 27px var(--serif);letter-spacing:-.018em;border-bottom:1px solid var(--mark);border-radius:0;padding:4px 0 10px;margin:12px 0}
.dock{position:absolute;z-index:2;left:0;right:0;bottom:0;padding-top:26px;background:linear-gradient(transparent,var(--bg) 34px)}
.bar{display:flex;gap:10px;padding:6px 14px calc(env(safe-area-inset-bottom) + 16px);color:var(--grey)}.bar label,.bar button{height:52px;border-radius:26px;display:flex;align-items:center}
.bar label,.bar button,#letter{background:var(--glass);-webkit-backdrop-filter:blur(22px) saturate(1.4);backdrop-filter:blur(22px) saturate(1.4);box-shadow:inset 0 0 0 .5px var(--edge)}
.bar label{flex:1;gap:12px;padding:0 18px}.bar input{flex:1;height:48px}.bar button{width:52px;justify-content:center;color:var(--ink)}
.kb .bar{padding-bottom:8px}
.az{position:absolute;z-index:3;right:0;top:calc(env(safe-area-inset-top) + 64px);bottom:calc(env(safe-area-inset-bottom) + 96px);width:34px;display:flex;flex-direction:column;justify-content:center;touch-action:none;user-select:none;-webkit-user-select:none;cursor:pointer;font-size:11px;font-weight:600;letter-spacing:0;color:var(--dim)}.az:empty,.kb .az{display:none}.az span{flex:0 1 21px;min-height:0;display:grid;place-items:center;transform-origin:right;transition:transform .16s ease-out,color .2s}.az .on{color:var(--ink)}
#letter{position:absolute;z-index:4;right:78px;width:84px;height:84px;border-radius:50%;display:grid;place-items:center;font:500 42px var(--serif);pointer-events:none}
.hello{flex:1;display:flex;flex-direction:column;justify-content:center;padding:0 24px}.hello h1{font-size:30px;text-wrap:balance}.hello p{color:var(--grey);margin-top:12px}.foot{padding:10px 20px calc(env(safe-area-inset-bottom) + 16px)}
.btn{display:grid;place-items:center;width:100%;height:54px;border-radius:27px;background:var(--ink);color:var(--on-ink);font-weight:600}.btn:disabled{opacity:.5}.btn.busy{display:flex;justify-content:center;gap:10px;opacity:1}.spin{width:18px;height:18px;border-radius:50%;border:2px solid;border-right-color:transparent;animation:spin .8s linear infinite}.none .spin{display:block;width:22px;height:22px;margin:0 auto 14px}@keyframes spin{to{transform:rotate(1turn)}}@keyframes dim{50%{opacity:.3}}
.quiet{min-height:48px;display:grid;place-items:center;font-size:16px;color:var(--grey)}
dialog{width:100%;max-width:480px;max-height:calc(92dvh - var(--kb));margin:auto auto var(--kb);border:0;border-radius:32px 32px 0 0;padding:32px 24px calc(env(safe-area-inset-bottom) + 14px);background:var(--card);color:var(--ink);overscroll-behavior:contain}dialog:focus-visible{outline:0}dialog[open]{animation:up .4s cubic-bezier(.2,.85,.25,1)}@keyframes up{from{transform:translateY(100%)}}dialog::backdrop{background:rgba(0,0,0,.5)}
dialog h1{font-size:25px;margin-bottom:16px;overflow-wrap:anywhere}dialog h1.p{font-size:29px;margin:0}dialog .btn{margin:16px 0 8px}
.det{color:var(--grey);margin-top:5px}.q{font:400 19px/1.35 var(--serif);margin-top:18px}.by{display:flex;align-items:center;gap:9px;margin-top:14px;color:var(--grey);font-size:15px}#addform .words2{margin-bottom:10px}.part{margin:0;padding:10px 24px 0;font-size:15px;font-weight:500;color:var(--grey)}#cities>.cities{padding-bottom:16px}#cities{padding-bottom:104px}.save svg:last-child,.save[aria-pressed=true] svg:first-child,.rd svg:first-child:not(:last-child),[aria-pressed=true]>.rd svg:first-child:not(:last-child){display:none}.save[aria-pressed=true] svg:last-child{display:block}.row .save{color:var(--ink)}.row .save[aria-pressed=true]{color:var(--grey)}
.two{display:flex;justify-content:center;gap:26px}
textarea{display:block;width:100%;height:min(34dvh,calc(100dvh - var(--kb) - 300px));padding:16px;border-radius:18px;background:var(--fill);resize:none;line-height:1.45}.say{color:var(--grey);font-size:15px;margin-top:12px}
.opt{width:100%;min-height:54px;display:flex;align-items:center;gap:14px;font-weight:500}.opt input{flex:1;height:48px;font-weight:500}.opt.new button{width:44px;height:44px;margin-right:-13px;display:grid;place-items:center}.opt.op{color:var(--ink)}.op svg{width:22px;height:22px;color:var(--grey)}.op .where svg{width:16px;height:16px;color:var(--ink)}.op .where{margin-left:auto}.op.red,.op.red svg{color:#FF5247}.opt .cv{width:48px;height:48px;font-size:21px}.opt:has(.cv){min-height:62px}.rd{width:26px;height:26px;border-radius:50%;box-shadow:inset 0 0 0 1.5px var(--dim);display:grid;place-items:center;flex:none}.rd svg:last-child{opacity:0}[aria-pressed=true]>.rd{background:var(--ink);color:var(--on-ink);box-shadow:none}[aria-pressed=true]>.rd svg:last-child{opacity:1}
.sh{position:relative;display:flex;align-items:center;justify-content:center;min-height:44px;margin:-16px 0 8px;font-weight:600;flex:none}.sh button{position:absolute;left:0;min-height:44px;font-weight:400;color:var(--grey)}.sh .ok{left:auto;right:0;color:var(--ink);font-weight:600}.what{display:flex;align-items:center;gap:14px;padding-bottom:14px;margin:-8px 0 6px;border-bottom:.5px solid var(--edge);font-weight:500}.what small{display:block;font-size:15px;font-weight:400;color:var(--grey)}.head{display:flex;align-items:flex-start;gap:8px}.head .grow{padding-top:4px}.head .ic{margin-right:-12px}.btn.soft{background:var(--fill);color:var(--ink);margin-top:0}
dialog.tall[open]{display:flex;flex-direction:column;height:88dvh}.tall .pick{flex:1;max-height:none}.tall .btn{flex:none}.tall .chips{flex:none;padding:8px 0;background:none;flex-wrap:wrap;position:static}.tall .words2{flex:none;margin-bottom:8px}
.pick{max-height:42dvh;overflow-y:auto}.where{font-weight:400;font-size:15px;color:var(--grey);text-align:right}#towns{height:min(330px,calc(88dvh - var(--kb) - 160px));max-height:none;margin-top:8px}
.pic{width:100%;cursor:pointer}.pic input{position:absolute;opacity:0;width:1px;height:1px}.pic:focus-within{color:var(--ink)}
.words2{width:100%;height:50px;padding:0 16px;border-radius:16px;background:var(--fill)}
#toast{position:absolute;z-index:5;left:50%;transform:translateX(-50%);white-space:nowrap;bottom:calc(env(safe-area-inset-bottom) + 96px);padding:0 18px;height:42px;display:flex;align-items:center;gap:16px;border-radius:21px;background:var(--mark);color:var(--on-mark);font-size:15px;font-weight:500}#toast button{height:42px;font-weight:600}
@view-transition{navigation:auto}::view-transition-group(title){animation-duration:.38s;animation-timing-function:cubic-bezier(.3,.9,.25,1)}
@media(prefers-reduced-motion:reduce){*,::view-transition-group(*),::view-transition-old(*),::view-transition-new(*){animation:none!important;transition:none!important}.spin{animation:dim 1.6s infinite!important}}
"""

ADD = '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M10 2v16M2 10h16"/></svg>'
TRASH = '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 5.5h13M8 5.5v-2h4v2M5 5.5l.7 11h8.6l.7-11M8.4 9v4.5M11.6 9v4.5"/></svg>'
DOTS = '<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="19" cy="12" r="1.7"/></svg>'
SORT = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 5v14M4.5 15.5 8 19l3.5-3.5M16 19V5M12.5 8.5 16 5l3.5 3.5"/></svg>'
PENCIL = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20l1-4L16.5 4.5l3 3L8 19z"/></svg>'
TICK = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8.5 6.5 12 13 4.5"/></svg>'


def shell(title, body, data):
    data = json.dumps(data).replace("<", "\\u003c")  # what the scripts know: it can't close the tag it's in
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>{e(title)}</title>
<meta name="theme-color" content="#000000"><link rel="apple-touch-icon" href="/app/icon-180.png"><link rel="icon" href="/app/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Geist:wght@400..600&family=Source+Serif+4:opsz,wght@8..60,400..600&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><div class="app">{body}<div id="letter" aria-hidden="true" hidden></div><div id="toast" role="status" hidden></div></div>
{SHEETS}<script type="application/json" id="data">{data}</script><script>{JS}</script></body></html>"""


def big(tag, name, n, sub="", attrs=""):
    return f'<{tag} class="big" {attrs}><span>{e(name)}</span><em>{n:,}</em>{f"<small>{e(sub)}</small>" if sub else ""}</{tag}>'


def cover(name, places=(), big=""):
    """A list's cover: its first letter, or for a list they made, the letters of its first four places."""
    four = "".join(f"<i>{e(_key(p['name'])[:1].upper())}</i>" for p in places[:4]) if len(places) > 3 else ""
    return f'<span class="cv {big} {"four" if four else ""}" aria-hidden="true">{four or e(name[:1].upper())}</span>'


def say_n(n):
    return f"{n:,} place{'' if n == 1 else 's'}"


def city_rows(base, places, lists, of=""):
    """Every city, the most places first, and under each the lists in it. The ones waiting for a city come first."""
    by_city, out = {l["city"]: [] for l in lists}, []
    for p in places:
        by_city.setdefault(p["city"], []).append(p)
    for city in sorted(by_city, key=lambda c: (c != "", -len(by_city[c]), c)):
        here = by_city[city]
        rows = [list_row(base, l, here, of) for l in lists if l["city"] == city]
        more = f"<details><summary>{len(rows) - 4} more</summary>{''.join(rows[4:])}</details>" if len(rows) > 5 else "".join(rows[4:])
        row = big("a", city or "Somewhere", len(here), "" if city or of else "Which city?", f'href="{e(pages.link(base, of=of, city=city or NOWHERE))}"')
        out.append("<section>" + (row if of else swipe(row, city, "", city or "these"))
                   + "".join(rows[:4]) + more + "</section>")
    return "".join(out)


def swipe(row, city, name, label):
    """A row to swipe left and delete: a list, or a city with all that's in it. It scrolls sideways, so there's nothing to script."""
    return f'<div class="swipe">{row}<button data-delete="{e(name)}" data-in-city="{e(city or NOWHERE)}" aria-label="Delete {e(label)}">{TRASH}</button></div>'


def list_row(base, l, places=(), of="", sub=""):
    city, name = l["city"], l["name"]
    sub = " · ".join(x for x in (sub, f"From {l['from']}" if l["from"] and not of else "", say_n(l["n"])) if x)
    first = [p for p in places if name in p["lists"]] if l["made"] else ()
    a = f'<a class="list" href="{e(pages.link(base, of=of, city=city or NOWHERE, list=name))}">{cover(name, first)}<span><span>{e(name)}</span><small>{e(sub)}</small></span></a>'
    return a if of else swipe(f'<div class="li">{a}<button class="ic" data-do="menu" data-city="{e(city)}" data-list="{e(name)}" aria-label="More about {e(name)}">{DOTS}</button></div>', city, name, name)


def friends_rows(base, places):
    """Each friend with something to show: who, and where their places are. People don't look like cities."""
    by = {}
    for p in places:
        by.setdefault((p["of"], p["who"]), Counter())[p["city"] or "Somewhere"] += 1
    return "".join(f'<a class="pal" href="{e(pages.link(base, of=of))}"><i class="face" aria-hidden="true">{e(who[:1].upper())}</i><span>{e(who)}'
                   f'<small>{e(", ".join(c for c, _ in cities.most_common()))}</small></span></a>'
                   for (of, who), cities in sorted(by.items(), key=lambda x: -x[1].total()))


def row(p, vouched, friends, sub=""):
    """One place. Everything its sheets show travels with it, so opening one never waits."""
    theirs = "who" in p  # a friend's: it can be saved, not changed
    data = {"id": p["id"], "who": p.get("who", ""), "from": "" if theirs else p["source"] or "", "saved": bool(p.get("saved")), "name": p["name"], "note": p["note"] or "", "city": p["city"], "town": p["town"],
            "kind": p["kind"], "one": ONE.get(p["kind"], p["kind"] or ""), "lists": p["lists"], "been": bool(p["been_at"]) or vouched(p), "vouched": vouched(p), "friends": friends(p), "street": p["street"], "maps": _maps(p), "post": "" if theirs else p["post"] or "",
            "at": p.get("at") or p.get("created_at") or ""}
    letter = _key(p["name"])[:1].upper()
    sub = sub or " · ".join(x for x in (p["street"], p["town"], p["note"] or ONE.get(p["kind"], p["kind"])) if x)
    small = f'<small><span class="went">{TICK}Been{" · " if sub else ""}</span>{e(sub)}</small>'
    faces = "".join(f'<i class="face" role="img" aria-label="{e(n)} vouched for it">{e(n[:1].upper())}</i>' for n in data["friends"][:2])
    seal = f'<i class="seal" role="img" aria-label="You vouched for it">{pages.CHECK}</i>' if data["vouched"] and not theirs else ""
    last = f'<button class="ic save" data-save aria-pressed="{str(data["saved"]).lower()}" aria-label="Save {e(p["name"])}">{ADD}{TICK}</button>' if theirs else \
        f'<button class="ic" data-do="more" aria-label="More about {e(p["name"])}">{DOTS}</button>'
    return f'<div class="row{" been" if data["been"] and not seal and not theirs else ""}" data-l="{e(letter) if letter.isalpha() else "#"}" data-p="{e(json.dumps(data))}"><button class="grow" data-open><span class="cv" aria-hidden="true">{e(letter)}</span><span><span>{e(p["name"])}</span>{small}</span></button>{faces}{seal}{last}</div>'


def pick_rows(phone, city, name):
    """Places to add to a list: their own in that city, then what friends let them see."""
    city, mine = _city(city), all_places(phone)
    have = {_same(p) for p in mine}
    places = [p for p in mine if p["city"] == city] + [p for p in friends_places(phone) if p["city"] == city and _same(p) not in have]
    def one(p):
        sub = " · ".join(x for x in (p["street"], ONE.get(p["kind"], p["kind"]), f"from {p['who']}" if "who" in p else ", ".join(l for l in p["lists"] if l != name)) if x)
        on = "who" not in p and name in p["lists"]
        return (f'<button class="opt" data-put="{e(p["id"])}" aria-pressed="{str(on).lower()}"><span class="cv" aria-hidden="true">{e(_key(p["name"])[:1].upper())}</span>'
                f'<span class="grow"><span>{e(p["name"])}</span><small>{e(sub)}</small></span><i class="rd">{ADD}{TICK}</i></button>')
    return "".join(one(p) for p in places)


def _top(back, title, menu=""):
    return f'<div class="top"><a class="back" href="{e(back)}" aria-label="Back">{pages.BACK}</a><div class="sm">{e(title)}</div>{menu}</div>'


def friend_page(u, of, city="", name=""):
    """A friend's cities and lists, or the places in one: what they opened to friends, and what they vouched for to you."""
    phone, chat = u["phone"], f"/app/u/{u['token']}"
    base, everything = chat + "/lists", friends_places(phone, of)
    if not everything:
        return None
    who = everything[0]["who"]
    theirs = [{"city": c, "name": l, "n": n, "from": who, "made": ""} for (c, l), n in Counter((p["city"], l) for p in everything for l in p["lists"]).most_common()]
    data = {"base": base, "chat": chat, "city": city, "list": name, "of": of, "cities": [], "friends": [], "none": NO_NAME, "shared": [], "lists": all_lists(phone)}
    one = len({(p["city"], l) for p in everything for l in p["lists"] or [""]}) == 1  # nothing to choose between
    if not city and not one:
        return shell(who, _top(base, who) + f'<div class="scroll"><div class="title"><h1><span>{e(who)}</span></h1></div><div class="cities">{city_rows(base, everything, theirs, of)}</div></div>', data)
    city = city or everything[0]["city"] or NOWHERE
    places = [p for p in everything if p["city"] == ("" if city == NOWHERE else city) and (not name or name in p["lists"])]
    if not places:
        return None
    mine = {_same(p) for p in all_places(phone)}
    for p in places:
        p["saved"] = _same(p) in mine
    title = name or f"{who}’s {city if city != NOWHERE else 'places'}"
    several = sum(not p["saved"] for p in places) > 1
    acts = f'<div class="acts">{_pill("saveall", "Save all", ADD) if several else ""}{_pill("addall", "Add to list", ADD)}</div>'
    by = _by(who, city if name else "", len(places))
    return shell(title, _places_body(title, by, places, base if one else pages.link(base, of=of), vouched_for(phone), lambda p: [], acts, cover(title, big="big") if name else ""), {**data, "city": city})


def _by(who, city, n):
    """Under a title: whose it is, where, and how many."""
    face = f'<i class="face" aria-hidden="true">{e(who[:1].upper())}</i>' if who else ""
    return f'<p class="by">{face}<span>{e(" · ".join(x for x in (f"From {who}" if who else "", city if city != NOWHERE else "") if x))}{" · " if who or city not in ("", NOWHERE) else ""}<em>{say_n(n)}</em></span></p>'


def _pill(do, label, icon):
    return f'<button class="pill" data-do="{do}">{icon}{label}</button>'


def _places_body(title, by, places, back, vouched, friends, acts="", top="", menu="", button="", hint="Search or ask", empty=""):
    """The places in a city, or on one list. The filters are been or not, and the kinds, when there's a choice."""
    kinds = Counter(p["kind"] for p in places)
    chips = '<button class="pill" data-been-is="false" aria-pressed="false">Want to try</button><button class="pill" data-been-is="true" aria-pressed="false">Been</button>' if places and "who" not in places[0] else ""
    chips += "".join(f'<button class="pill" data-kind="{e(k)}" aria-pressed="false">{e(k)}</button>' for k, _ in kinds.most_common() if k) if len(kinds) > 1 else ""
    return f"""{_top(back, title, menu)}
<div class="scroll" id="scroll"><div class="title" id="head">{top}<h1><span>{e(title)}</span></h1>{by}{acts}</div><div class="chips" id="words">{chips}</div><div class="names" id="found">{"".join(row(p, vouched, friends) for p in places)}</div><div class="none" id="none" {"" if empty else "hidden"}>{empty}</div><div class="names" id="picks" hidden></div></div>
<div class="az" id="az" aria-hidden="true"></div>
<div class="dock">{_bar(hint, button)}</div>"""


def lists_page(u, city="", name=""):
    phone, chat = u["phone"], f"/app/u/{u['token']}"
    base, everything = chat + "/lists", all_places(phone)
    lists, theirs = all_lists(phone, everything), friends_places(phone)
    count = lambda places: [c for c, _ in Counter(p["city"] for p in places if p["city"]).most_common()]
    cities = count(everything)
    data = {"base": base, "chat": chat, "city": city, "list": name, "cities": cities, "near": list(dict.fromkeys(cities + count(theirs))), "friends": webapp.friends_of(phone)[:6], "none": NO_NAME,
            "shared": [[r["city"], r["list"]] for r in db.q("SELECT * FROM shared_lists WHERE owner=?", (phone,))], "lists": lists,
            "kinds": services.KINDS, "shortcut": bool(posts.SHORTCUT), "sort": not all(p["sorted"] for p in everything)}
    add_button = f'<button data-do="create" aria-label="Add">{ADD}</button>'
    if city:
        here = [p for p in everything if p["city"] == _city(city)]
        names = [l["name"] for l in lists if l["city"] == _city(city)]
        if not name and len(names) == 1 and all(p["lists"] == names for p in here):  # the city is that one list
            name = data["list"] = names[0]
        if name not in names and (name or not here):
            return None
        menu = f'<button class="ic" data-do="menu" data-city="{e(_city(city))}" data-list="{e(name)}" aria-label="More">{DOTS}</button>'
        rest = vouched_for(phone), friends_on(phone)
        if not name:
            where = '<button class="quiet" id="where">Which city?</button>' if city == NOWHERE else ""
            title = "Somewhere" if city == NOWHERE else city
            return shell(title, _places_body(title, _by("", "", len(here)) + where, here, base, *rest, menu="" if city == NOWHERE else menu, button=add_button), data)
        one, places = next(l for l in lists if (l["city"], l["name"]) == (_city(city), name)), in_order(phone, _city(city), name, here)
        acts = f'<div class="acts">{_pill("addin", "Add", ADD)}{_pill("sort", "Sort", SORT) + _pill("edit", "Edit", PENCIL) if places else ""}</div>'
        return shell(name, _places_body(name, _by(one["from"], city, len(places)), places, base, *rest, acts, cover(name, places if one["made"] else (), "big"), menu, hint="Search this list, or ask",
                                        empty="" if places else NONE_YET), data)
    tabs = f'<div class="top"><a class="back" href="{chat}" aria-label="Back to your chat">{pages.BACK}</a><a href="{chat}/recs">Vouched</a><a href="{chat}/recs/received">Received</a><a class="on" href="{base}">My Lists</a></div>'
    friends = friends_rows(base, theirs)
    if not everything and not friends and not lists:
        return shell("My Lists", tabs + f'<div class="hello"><h1>{HELLO}</h1><p>{QUIET}</p></div><div class="foot"><button class="btn" data-add>Add a list</button></div>', data)
    part = f'<h2 class="part">Friends’ lists</h2>{friends}' if friends else ""
    return shell("My Lists", tabs + f'<div class="scroll" id="scroll"><div id="found"></div><div class="names" id="picks" hidden></div><div id="cities"><div class="cities">{city_rows(base, everything, lists)}</div>{part}</div></div><div class="dock">{_bar("Search or ask", add_button)}</div>', data)


def share_page(u):
    """Setting up the iPhone Shortcut. The button copies their link first, so there's only pasting left to do."""
    chat, link = f"/app/u/{u['token']}", f"{os.environ.get('PUBLIC_BASE_URL', '').rstrip('/')}/app/u/{u['token']}/share"
    get = f'<a class="btn" id="get" href="{e(posts.SHORTCUT)}" target="_blank" rel="noopener">Get the shortcut</a>' if posts.SHORTCUT else ""
    return shell("Save from TikTok and Instagram", _top(chat + "/lists", "") + f"""<div class="hello"><h1>See a place, share it to Vouch.</h1><p>Set up once. The button copies your Vouch link. Paste it when you’re asked.</p><p>Then tap Share on any TikTok or Reel, and pick Vouch.</p></div>
<div class="foot">{get}<button class="quiet" id="copy" style="width:100%">Copy my link</button></div>""",
                 {"base": chat + "/lists", "chat": chat, "city": "", "list": "", "cities": [], "near": [], "friends": [], "shared": [], "lists": [], "none": "", "link": link})


def _bar(hint, button):
    return f'<div class="bar"><label>{pages.LENS}<input id="q" type="text" placeholder="{hint}" aria-label="{hint}" autocomplete="off" autocorrect="off" enterkeyhint="search"></label>{button}</div>'


def found(u, q):
    """Search from the front: cities and lists by name, then places by name, in every city."""
    typed, friends = services._plain(q).split(), friends_on(u["phone"])
    fits = lambda name: all(f" {w}" in f" {services._plain(name)}" for w in typed)
    everything, vouched = all_places(u["phone"]), vouched_for(u["phone"])
    counts = Counter(p["city"] for p in everything if p["city"] and fits(p["city"]))
    base = f"/app/u/{u['token']}/lists"
    cities = "".join(big("a", c, n, attrs=f'href="{e(pages.link(base, city=c))}"') for c, n in counts.most_common())
    cities += "".join(list_row(base, l, sub=l["city"]) for l in all_lists(u["phone"], everything) if fits(l["name"]))
    theirs, mine = friends_places(u["phone"]), {(p["city"], _bare(p["name"])) for p in everything}
    people = friends_rows(base, [p for p in theirs if fits(p["who"])])
    hits = [p for p in everything if fits(p["name"])] + [p for p in theirs if fits(p["name"]) and (p["city"], _bare(p["name"])) not in mine]
    rows = "".join(row(p, vouched, friends, _whose(p)) for p in hits[:LONG])
    return (f'<div class="cities near">{cities}</div>' if cities else "") + people + (f'<div class="names">{rows}</div>' if rows else "") or f'<div class="none">{NO_NAME}</div>'


def _whose(p, city=""):
    """Under a place in a search: its city, and the friend whose list it's on."""
    return " · ".join(x for x in (p["street"], p["town"] or (p["city"] if p["city"] != city else ""), f"from {p['who']}" if "who" in p else "") if x) or ("" if p["city"] else "Which city?")


def asked(u, question, city, of=None, name=""):
    """What their lists say to a question, best first."""
    try:
        places = ask(u["phone"], question.strip()[:200], "" if city == NOWHERE else city, of, name)
    except Exception:
        webapp.log.exception("lists: could not pick a place")
        return f'<div class="none">{TROUBLE}</div>'
    vouched, friends = vouched_for(u["phone"]), friends_on(u["phone"])
    return "".join(row(p, vouched, friends, _whose(p, city)) for p in places) or '<div class="none">Nothing on the lists for that.</div>'


NO_NAME = 'Nothing by that name.'
NONE_YET = 'Nothing yet. Tap Add to pick places.'
SHEETS = f"""<dialog id="add" aria-label="Add a list"><form id="addform"><h1>Add a list</h1><input class="words2" name="called" placeholder="Name, if you like" aria-label="Name of the list" autocomplete="off" maxlength="40"><textarea name="text" aria-label="Your list" placeholder="Paste it here, or a link from Google Maps, TikTok or Instagram."></textarea><p class="say" id="say" role="status" hidden></p><button class="btn">Add</button><label class="quiet pic">Choose a photo or file<input type="file" id="files" multiple accept="image/*,.pdf,.docx,.xlsx,.csv,.txt,.md"></label></form></dialog>
<dialog id="place" tabindex="-1"></dialog>"""

JS = f"var TICK={json.dumps(TICK)},ADD={json.dumps(ADD)},DOTS={json.dumps(DOTS)},PENCIL={json.dumps(PENCIL)},TRASH={json.dumps(TRASH)},LONG={LONG};" + r"""
var D=JSON.parse(document.getElementById('data').textContent),SPIN='<i class="spin"></i>',$=function(id){return document.getElementById(id)},app=document.querySelector('.app'),scroll=$('scroll'),az=$('az'),sheet=$('place'),calm=matchMedia('(prefers-reduced-motion:reduce)').matches,kind='',open=null,held=false,be='',opened=null,editing=false;
function esc(s){var d=document.createElement('i');d.textContent=s;return d.innerHTML.replace(/"/g,'&quot;');}
function plain(s){return s.normalize('NFD').replace(/[\u0300-\u036f’']/g,'').toLowerCase();}
function post(path,fields){var f=new FormData();for(var k in fields)f.append(k,fields[k]);return fetch(D.base+path,{method:'POST',body:f}).then(function(r){if(!r.ok)throw 0;return r.json();});}
var tt;function toast(t,undo){var b=$('toast');b.textContent=t;b.hidden=false;clearTimeout(tt);tt=setTimeout(function(){b.hidden=true},undo?6000:2200);
 if(undo){var u=document.createElement('button');u.textContent='Undo';u.onclick=function(){b.hidden=true;undo();};b.appendChild(u);}}
function trouble(){toast('That one got away from me. Try again?');}
function later(o){sessionStorage.setItem('said',JSON.stringify(o));}

// Keeps the search bar and the sheets above the iPhone keyboard.
var vv=window.visualViewport,full=0;function fit(){app.style.height=vv.height+'px';full=Math.max(full,vv.height);app.classList.toggle('kb',vv.height<full-120);document.documentElement.style.setProperty('--kb',Math.max(0,innerHeight-vv.height)+'px');window.scrollTo(0,0);}
if(vv){vv.addEventListener('resize',fit);window.addEventListener('orientationchange',function(){full=0});}

// A city or a list: the kinds filter, search looks at names only, and what's left keeps its place in the alphabet.
function rows(){return [].slice.call(document.querySelectorAll('#found .row'));}
function data(r){return JSON.parse(r.dataset.p);}
function refit(){var q=plain($('q').value).split(/\s+/).filter(Boolean),n=0,all=0;
 rows().forEach(function(r){var p=r.p||(r.p=data(r)),name=' '+plain(p.name),on=(!kind||p.kind===kind)&&(!be||String(p.been)===be),hit=on&&q.every(function(w){return name.indexOf(' '+w)>=0});r.hidden=!hit;all+=on;n+=hit;});
 $('picks').hidden=true;$('found').hidden=false;$('none').hidden=n>0;$('none').innerHTML=q.length?D.none:be==='true'?'Nowhere you’ve been yet.':be?'You’ve been to all of them.':'Nothing yet. Tap Add to pick places.';count(all);rail();}
// The order of a list: their own, or another way to see it. A long one starts A to Z, so it has the alphabet.
var KEY='sort '+D.base+D.city+' '+D.list,SORTS={custom:'Custom order',added:'Recently added',name:'Name',kind:'Kind'};
function sorted(){var s;try{s=localStorage.getItem(KEY);}catch(x){}return !D.list||D.of?'name':SORTS[s]?s:rows().length>LONG?'name':'custom';}
function sortBy(s){try{localStorage.setItem(KEY,s);}catch(x){}}
function arrange(s){if(!D.list||D.of)return;var by=s||sorted(),rs=rows(),az=function(a,b){return key(a).localeCompare(key(b));};function key(r){return plain(data(r).name).replace(/^the /,'');}
 rs.forEach(function(r,i){if(r.i===undefined)r.i=i;});rs.sort(function(a,b){return by==='name'?az(a,b):by==='kind'?(data(a).kind||'~').localeCompare(data(b).kind||'~')||az(a,b):by==='added'?data(b).at.localeCompare(data(a).at)||b.i-a.i:a.i-b.i;});
 $('found').append.apply($('found'),rs);}
// A question, answered from the lists, best first: "date night with a patio".
function ask(){clearTimeout(soon);var q=$('q').value.trim(),mine=++turn;if(!q)return;var into=$('picks');if(az){az.innerHTML='';$('none').hidden=true;}else $('cities').hidden=true;$('found').hidden=true;into.hidden=false;into.innerHTML='<div class="none">'+SPIN+'Thinking</div>';scroll.scrollTop=0;
 fetch(D.base+'/ask?q='+encodeURIComponent(q)+'&city='+encodeURIComponent(D.city)+'&of='+(D.of||0)+'&list='+encodeURIComponent(D.list||'')).then(function(r){if(!r.ok)throw 0;return r.text();}).catch(function(){return '<div class="none">That one got away from me. Try again?</div>';}).then(function(h){if(mine===turn)into.innerHTML=h;});}
function count(n){var x=document.querySelector('.title em');if(x)x.textContent=n.toLocaleString('en')+(n===1?' place':' places');}
function rail(){if(!az)return;var seen=rows().filter(function(r){return !r.hidden}),ls=[];seen.forEach(function(r){if(ls.indexOf(r.dataset.l)<0)ls.push(r.dataset.l)});var long=seen.length>LONG&&sorted()==='name';
 az.innerHTML=long?ls.map(function(l){return '<span>'+esc(l)+'</span>'}).join(''):'';app.classList.toggle('long',long);here();}
function lit(l){[].forEach.call(az.children,function(x){x.classList.toggle('on',x.textContent===l)});}
function here(){if(!az||!az.children.length)return;var y=scroll.getBoundingClientRect().top+$('words').offsetHeight+8,r=rows().find(function(r){return !r.hidden&&r.getBoundingClientRect().bottom>y});if(r)lit(r.dataset.l);}
// The alphabet: tap a letter or slide along it. The letters lean out around your finger.
function slide(ev){var k=[].slice.call(az.children),y0=az.getBoundingClientRect().top+k[0].offsetTop,h=k[0].offsetHeight,i=Math.max(0,Math.min(k.length-1,Math.floor((ev.clientY-y0)/h))),l=k[i].textContent,big=$('letter');
 var t=rows().find(function(r){return !r.hidden&&r.dataset.l===l});scroll.scrollTop+=t.getBoundingClientRect().top-scroll.getBoundingClientRect().top-$('words').offsetHeight;lit(l);big.textContent=l;big.hidden=false;big.style.top=Math.max(70,ev.clientY-app.getBoundingClientRect().top-42)+'px';
 k.forEach(function(x,j){var d=(y0+h*(j+.5)-ev.clientY)/(h*2.4),g=calm?0:Math.exp(-d*d);x.style.transform='translateX('+(-22*g)+'px) scale('+(1+.7*g)+')';});}
if(az){az.addEventListener('pointerdown',function(ev){if(!az.children.length)return;held=true;ev.preventDefault();slide(ev);});document.addEventListener('pointermove',function(ev){if(held)slide(ev);});
 ['pointerup','pointercancel'].forEach(function(n){document.addEventListener(n,function(){if(!held)return;held=false;$('letter').hidden=true;[].forEach.call(az.children,function(x){x.style.transform=''});});});
 scroll.addEventListener('scroll',function(){document.querySelector('.top').classList.toggle('small',scroll.scrollTop>(document.querySelector('.cv.big')?210:46));if(!held)here();},{passive:true});arrange();rail();}

// Shows what changed without losing your place.
function again(){if(editing)return Promise.resolve();return fetch(location.href).then(function(r){if(r.redirected){location.replace(r.url);throw 0;}return r.text();}).then(function(h){var d=new DOMParser().parseFromString(h,'text/html'),y=scroll?scroll.scrollTop:0;
 if(!scroll||!d.getElementById('scroll')){if(scroll&&$('cities')&&$('toast').querySelector('button'))$('cities').hidden=true;else location.reload();return;}  // the last list is gone: Undo stays
 D=JSON.parse(d.getElementById('data').textContent);['words','cities','head'].concat(D.city?['found']:[]).forEach(function(id){if($(id)&&d.getElementById(id))$(id).innerHTML=d.getElementById(id).innerHTML;});
 if(D.city){if(![].some.call(document.querySelectorAll('#words [data-kind]'),function(b){return b.dataset.kind===kind}))kind='';mark();arrange();refit();}else if($('q').value.trim())look();scroll.scrollTop=y;});}
function mark(){document.querySelectorAll('#words button').forEach(function(b){b.setAttribute('aria-pressed','kind'in b.dataset?b.dataset.kind===kind:b.dataset.beenIs===be)});}
var turn=0,wait;function waitAsk(q){clearTimeout(soon);if(q.trim().length>3)soon=setTimeout(ask,900);}
var soon;function look(){var q=$('q').value.trim(),mine=++turn;$('picks').hidden=true;$('found').hidden=false;if(!q){$('found').innerHTML='';$('cities').hidden=false;return;}
 fetch(D.base+'/find?q='+encodeURIComponent(q)).then(function(r){if(!r.ok)throw 0;return r.text();}).then(function(h){if(mine!==turn)return;$('found').innerHTML=h;$('cities').hidden=true;if(!$('found').querySelector('.row,a'))waitAsk(q);}).catch(function(){});}
if($('q')){$('q').addEventListener('input',function(){clearTimeout(soon);if(D.city){turn++;scroll.scrollTop=0;refit();if(!rows().some(function(r){return !r.hidden}))waitAsk(this.value);}else{clearTimeout(wait);wait=setTimeout(look,120);}});$('q').addEventListener('keydown',function(ev){if(ev.key!=='Enter')return;if(this.value.trim().split(/\s+/).length<3&&(D.city?rows().some(function(r){return !r.hidden}):document.querySelector('#found .row,#found a')))this.blur();else ask();});}

// Been, or want to try. With a filter on, the place leaves after a moment.
function been(){var r=opened,p=open;function paint(){r.dataset.p=JSON.stringify(p);r.p=p;r.classList.toggle('been',p.been);}p.been=!p.been;paint();if(be)setTimeout(refit,450);
 post('/place/'+p.id+'/been',{been:p.been?1:''}).catch(function(){p.been=!p.been;paint();if(be)refit();trouble();});}

// Who sees a list, or a whole city.
var T={};function sees(l){return D.shared.some(function(x){return x[0]===T.city&&x[1]===l});}
function seenSheet(){var l=sees('')?'':T.list,on=sees(l);show('<h1>Who sees '+esc(l||T.city)+'?</h1><p class="det">Friends are people you’ve sent a rec to, or had one from. They never see your notes.</p><div class="pick" style="margin-top:12px">'+opt('data-see','Only you',!on)+opt('data-see','Friends',on)+'</div>');sheet.dataset.of=l;}
// Saving from a friend: one place, or all that's showing.
function save(rs){post('/save',{ids:rs.map(function(r){return data(r).id}).join(' ')}).then(function(x){rs.forEach(function(r){var p=data(r);p.saved=true;r.dataset.p=JSON.stringify(p);r.p=p;r.querySelector('.save').setAttribute('aria-pressed',true);});
 toast(x.n?'Saved to My Lists':'Already in My Lists',x.n?function(){post('/undo',{batch:x.batch}).then(function(){location.reload()}).catch(trouble)}:null);}).catch(trouble);}
function undo(city,r){return function(){post('/restore',{city:city,was:JSON.stringify(r.was),batch:r.batch||''}).then(function(){if($('cities'))$('cities').hidden=false;return again();}).catch(trouble);};}
function url(city,l){return D.base+'?city='+encodeURIComponent(city||'-')+(l?'&list='+encodeURIComponent(l):'');}

document.addEventListener('touchstart',function(){},{passive:true});  // without this, iPhones don't show a button being pressed
// Deleting a list, with a moment to take it back.
function removeList(b){var name=b.dataset['delete'],city=b.dataset.inCity,row=!name&&b.closest('section')||b.closest('.swipe');b.disabled=true;row.style.height=row.offsetHeight+'px';
 var left=new Promise(function(done){setTimeout(function(){row.classList.add('leaving');setTimeout(done,calm?0:420);},calm?0:90);});  // the button answers first, then the row slides away
 Promise.all([post('/delete',{city:city,list:name}),left]).then(function(a){var r=a[0];toast('List deleted',undo(city,r));return again();}).catch(function(){again().catch(function(){});trouble();});}

// The sheets.
function show(h,tall){sheet.className=tall?'tall':'';sheet.innerHTML=h;if(!sheet.open)sheet.showModal();if(!sheet.querySelector('input'))sheet.focus();sheet.scrollTop=0;}  // or the browser outlines the first button
function opt(attr,t,on,sub,shown){return '<button class="opt" '+attr+'="'+esc(t)+'"><span class="grow">'+esc(shown||t)+'</span>'+(sub?'<span class="where">'+esc(sub)+'</span>':'')+(on?TICK:'')+'</button>';}
function typed(what,label){return '<form class="opt new" data-form="'+what+'"><input name="v" class="grow" placeholder="'+label+'" aria-label="'+label+'" autocomplete="off" maxlength="60" required><button aria-label="'+label+'">'+ADD+'</button></form>';}
function theirSheet(){var p=open;show('<h1 class="p">'+esc(p.name)+'</h1><p class="det">'+esc((p.street?p.street+', ':'')+(p.town||p.city))+'</p>'+(p.note?'<p class="q">“'+esc(p.note)+'”</p>':'')+'<p class="by"><i class="face">'+esc(p.who[0].toUpperCase())+'</i>'+(p.id[0]==='r'?esc(p.who)+' vouched for it':'From '+esc(p.who)+'’s lists')+'</p><button class="btn" data-do="save"'+(p.saved?' disabled':'')+'>'+(p.saved?'In My Lists':'Save to My Lists')+'</button><div class="two"><button class="quiet" data-do="add">Add to list</button><a class="quiet" href="'+esc(p.maps)+'" target="_blank" rel="noopener">Google Maps</a></div>');}
function placeSheet(){var p=open;if(p.who)return theirSheet();show('<div class="head"><div class="grow"><h1 class="p">'+esc(p.name)+'</h1><p class="det">'+esc([p.one,p.street,p.town||(D.city?'':p.city)].concat(p.lists).filter(Boolean).join(' · '))+'</p></div><button class="ic" data-do="more2" aria-label="More">'+DOTS+'</button></div>'+(p.note?'<p class="q">“'+esc(p.note)+'”</p>':'')+(p.friends.length?'<p class="by"><i class="face">'+esc(p.friends[0][0].toUpperCase())+'</i>'+esc(p.friends.slice(0,3).join(', '))+' vouched for it</p>':p.from?'<p class="by">From '+esc(p.from)+'</p>':'')+(p.post?'<a class="by" href="'+esc(p.post)+'" target="_blank" rel="noopener">'+IC.post+(/tiktok/.test(p.post)?'See the TikTok':'See it on Instagram')+'</a>':'')+
 '<a class="btn" href="'+esc(p.maps)+'" target="_blank" rel="noopener">Google Maps</a><button class="btn soft" data-do="'+(p.been?'who':'went')+'">'+(p.been?'Vouch for it':'I’ve been')+'</button>');}
// The menus behind the three dots.
function svg(d){return '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+d+'</svg>';}
var RING='<circle cx="12" cy="12" r="8.5"/>',IC={post:svg('<rect x="6" y="3" width="12" height="18" rx="2.500"/><path d="M10.500 9.200v5.600l4.300-2.800z"/>'),add:svg(RING+'<path d="M12 8.2v7.6M8.200 12h7.600"/>'),off:svg(RING+'<path d="M8.200 12h7.600"/>'),been:svg(RING+'<path d="M8 12.300l2.800 2.800L16 9.500"/>'),say:svg('<path d="M5 5.500h14v10H11l-4 3.500v-3.500H5z"/>'),pin:svg('<path d="M12 21s7-6.200 7-11.500a7 7 0 0 0-14 0C5 14.800 12 21 12 21z"/><circle cx="12" cy="9.500" r="2.400"/>'),merge:svg('<path d="M5 4v3c0 4 7 3.500 7 8v5M19 4v3c0 4-7 3.500-7 8M9 17l3 3 3-3"/>'),eye:svg('<circle cx="9" cy="9" r="3.200"/><path d="M3.500 19c.4-3.400 2.500-5 5.500-5s5.100 1.600 5.500 5M16 6.200a3 3 0 0 1 0 5.600M17.500 14.300c1.800.6 2.800 2.100 3 4.700"/>'),kind:svg('<path d="M4 12V4h8l8 8-8 8z"/><circle cx="8.500" cy="8.500" r="1"/>')};
function op(icon,t,what,right,cls){return '<button class="opt op '+(cls||'')+'" data-do="'+what+'">'+icon+'<span>'+esc(t)+'</span>'+(right||'')+'</button>';}
function tile(t){return '<span class="cv">'+esc((plain(t).replace(/^the /,'')||t)[0].toUpperCase())+'</span>';}
function what(t,sub){return '<div class="what">'+tile(t)+'<span class="grow"><span>'+esc(t)+'</span><small>'+esc(sub)+'</small></span></div>';}
function places(n){return n.toLocaleString('en')+(n===1?' place':' places');}
function moreSheet(inside){var p=open;show(what(p.name,[p.one,p.town||p.city].filter(Boolean).join(' · '))+op(IC.add,'Add to list','add')+op(IC.off,D.list?'Remove from this list':'Remove from My Lists',D.list?'off':'remove')+
 (inside?op(IC.kind,'Change the kind','what',p.one?'<span class="where">'+esc(p.one)+'</span>':'')+op(IC.pin,'Change the city','where',p.city?'<span class="where">'+esc(p.city)+'</span>':''):(p.vouched?'':op(IC.been,p.been?'Been':'I’ve been','been',p.been?'<span class="where">'+TICK+'</span>':''))+op(IC.say,'Vouch for it','who')+'<a class="opt op" href="'+esc(p.maps)+'" target="_blank" rel="noopener">'+IC.pin+'<span>Open in Google Maps</span></a>'));}
function listIn(city,name){return D.lists.find(function(l){return l.city===city&&l.name===name})||{n:0};}
function menuSheet(){var l=listIn(T.city,T.list),who='<span class="where">'+(sees('')||sees(T.list)?'Friends':'Only you')+'</span>';
 show(T.list?what(T.list,[T.city,places(l.n)].filter(Boolean).join(' · '))+op(IC.add,'Add places','addin')+(l.n?op(IC.merge,'Add to another list','addto'):'')+op(PENCIL,'Edit list','edit')+(T.city?op(IC.eye,'Who sees it','seen',who):'')+op(TRASH,'Delete list','drop','','red')
  :what(T.city,places(rows().length))+op(IC.add,'New list','fresh')+op(IC.eye,'Who sees it','seen',who));}
// Adding to lists: one place, a whole list, or all that a friend shows. G: what's being added, and where it is already.
var G={};function top3(t,ok){return '<div class="sh">'+(ok?'':'<button data-do="close">Cancel</button>')+esc(t)+(ok?'<button class="ok" data-do="close">Done</button>':'')+'</div>';}
function pickList(l,what,on,sub){return '<button class="opt" data-'+what+'="'+esc(l.name)+'" data-city="'+esc(l.city)+'" aria-pressed="'+on+'">'+tile(l.name)+'<span class="grow"><span>'+esc(l.name)+'</span><small>'+esc(sub||places(l.n))+'</small></span><i class="rd">'+TICK+'</i></button>';}
function addSheet(){var ls=D.lists.filter(function(l){return l.city===G.city&&G.lists.indexOf(l.name)<0});if(!ls.length)return nameSheet();
 show(top3('Add to list')+'<div class="pick"><button class="opt" data-do="fresh"><span class="cv">'+ADD+'</span><span class="grow">New list</span></button>'+ls.map(function(l){return pickList(l,'tick',G.was.indexOf(l.name)>=0)}).join('')+'</div><button class="btn" data-do="added">Done</button>',true);}
function nameSheet(){var city=G.city===undefined?D.near[0]:G.city,n=1,base='My '+(city||'list');function free(c){var b='My '+(c||'list'),t=b,k=1;while(D.lists.some(function(l){return l.city===c&&l.name===t}))t=b+' '+(++k);return t;}
 show(top3('New list')+'<form data-form="name"><input class="called" name="v" value="'+esc(free(city))+'" aria-label="Name" autocomplete="off" maxlength="40" required>'+(G.city===undefined&&D.near.length>1?'<div class="chips">'+D.near.slice(0,8).map(function(c){return '<button type="button" class="pill" data-near="'+esc(c)+'" aria-pressed="'+(c===city)+'">'+esc(c)+'</button>'}).join('')+'</div>':'')+'<p class="say" role="status" hidden></p><button class="btn">Create</button></form>',true);
 G.at=city;G.free=free;var i=sheet.querySelector('.called');i.focus();i.select();}
function put(f,to,off,then){var all={city:G.city,ids:G.ids.join(' '),lists:JSON.stringify(G.lists),to:JSON.stringify(to),off:JSON.stringify(off)};for(var k in f)all[k]=f[k];return post('/put',all).then(then).catch(function(x){sheet.close();trouble();});}
function mergeSheet(){show(top3('Merge lists')+'<div class="pick">'+D.lists.filter(function(l){return l.n}).map(function(l){return pickList(l,'merge',false,[l.city,places(l.n)].filter(Boolean).join(' · '))}).join('')+'</div><button class="btn" data-do="merged" disabled>Merge into a new list</button>',true);}
function createSheet(){var many={};D.lists.forEach(function(l){if(l.n)many[l.city]=(many[l.city]||0)+1});if(!D.near.length){addList();return;}
 function big(icon,t,sub,what){return '<button class="opt" data-do="'+what+'"><span class="cv">'+icon+'</span><span class="grow"><span>'+t+'</span><small>'+sub+'</small></span></button>';}
 show(big(ADD,'New list','Pick places from the lists you have','newlist')+big(IC.pin,'Add a list','From Notes, an AI chat, a photo or a Google Maps link','bring')+(D.shortcut&&/iPhone|iPad/.test(navigator.userAgent)?big(IC.post,'Save from TikTok and Instagram','Set up once, then share to Vouch','shortcut'):'')+(Object.keys(many).some(function(c){return many[c]>1})?big(IC.merge,'Merge lists','Put two or more into a new one','merge'):''));}
function pressed(what){return [].filter.call(sheet.querySelectorAll('[data-'+what+']'),function(b){return b.getAttribute('aria-pressed')==='true'});}
function flip(b){b.setAttribute('aria-pressed',b.getAttribute('aria-pressed')!=='true');}
// Picking places for the list that's open. Each tap is saved, and the list is up to date when the sheet closes.
var dirty=false;function addinSheet(){G={city:D.city==='-'?'':D.city,lists:[],was:[]};show(top3('Add to this list',true)+'<input class="words2" id="pq" placeholder="Search your places" aria-label="Search your places" autocomplete="off" autocorrect="off"><div class="pick" id="pl"><div class="none">'+SPIN+'</div></div>',true);sheet.focus();
 fetch(D.base+'/pick?city='+encodeURIComponent(D.city)+'&list='+encodeURIComponent(D.list)).then(function(r){if(!r.ok)throw 0;return r.text();}).then(function(h){if($('pl'))$('pl').innerHTML='<button class="opt" data-do="bring"><span class="cv">'+IC.pin+'</span><span class="grow"><span>Paste a list</span><small>Or a photo, or a Google Maps link</small></span></button>'+h;}).catch(function(){sheet.close();trouble();});}
sheet.addEventListener('close',function(){if(dirty){dirty=false;again().catch(function(){});}});
sheet.addEventListener('input',function(ev){if(ev.target.id!=='pq')return;var q=plain(ev.target.value).split(/\s+/).filter(Boolean);sheet.querySelectorAll('[data-put]').forEach(function(b){var n=' '+plain(b.querySelector('.grow>span').textContent);b.hidden=!q.every(function(w){return n.indexOf(' '+w)>=0});});});
function addList(){if(sheet.open)sheet.close();$('say').hidden=true;if(D.list&&!D.of&&!$('addform').elements.called.value)$('addform').elements.called.value=D.list;$('add').showModal();$('add').querySelector('textarea').focus();}

// Editing a list: its name, what's on it, and the order. Nothing is saved until Done.
var gone=[],drag=null;function startEdit(){if(!rows().length&&!D.list)return;editing=true;gone=[];kind=be='';$('q').value='';mark();arrange('custom');refit();$('none').hidden=true;scroll.scrollTop=0;app.classList.add('editing');
 var bar=document.createElement('div');bar.className='top edbar';bar.innerHTML='<button data-do="canceledit">Cancel</button><b>Edit list</b><button data-do="doneedit">Done</button>';app.prepend(bar);
 document.querySelector('.title h1').outerHTML='<input class="called" id="ename" value="'+esc(D.list)+'" aria-label="Name" autocomplete="off" maxlength="40">';
 rows().forEach(function(r){r.insertAdjacentHTML('afterbegin','<button class="minus" data-do="minus" aria-label="Remove '+esc(data(r).name)+'"><i><svg width="14" height="14" viewBox="0 0 14 14" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M3 7h8"/></svg></i></button>');r.insertAdjacentHTML('beforeend','<button class="grip" aria-label="Move '+esc(data(r).name)+'. Up and down arrows work too.">'+svg('<path d="M5 9h14M5 15h14"/>')+'</button>');});}
// Drag by the handle. The others move out of the way, and the page scrolls near its edges.
function dragging(){if(!drag)return;var r=drag.row,box=scroll.getBoundingClientRect(),y=drag.y,edge=y<box.top+70?-1:y>box.bottom-90?1:0;scroll.scrollTop+=edge*9;var top=y-drag.off-box.top+scroll.scrollTop,n;
 while((n=r.nextElementSibling)&&top-r.offsetTop>n.offsetHeight/2)r.before(n);while((n=r.previousElementSibling)&&r.offsetTop-top>n.offsetHeight/2)r.after(n);r.style.transform='translateY('+(top-r.offsetTop)+'px)';drag.next=requestAnimationFrame(dragging);}
app.addEventListener('pointerdown',function(ev){var g=ev.target.closest('.grip');if(!g)return;ev.preventDefault();var r=g.closest('.row');g.setPointerCapture(ev.pointerId);drag={row:r,y:ev.clientY,off:ev.clientY-r.getBoundingClientRect().top};r.classList.add('lift');dragging();});
app.addEventListener('pointermove',function(ev){if(drag)drag.y=ev.clientY;});
['pointerup','pointercancel'].forEach(function(n){app.addEventListener(n,function(){if(!drag)return;cancelAnimationFrame(drag.next);drag.row.classList.remove('lift');drag.row.style.transform='';drag=null;});});
app.addEventListener('keydown',function(ev){var g=ev.target.closest('.grip'),r=g&&g.closest('.row'),n=r&&(ev.key==='ArrowUp'?r.previousElementSibling:ev.key==='ArrowDown'?r.nextElementSibling:null);if(!n)return;ev.preventDefault();if(ev.key==='ArrowUp')r.after(n);else r.before(n);r.scrollIntoView({block:'nearest'});});
// Press and hold a place or a list for its menu.
var hold,skip=false,from;app.addEventListener('pointerdown',function(ev){skip=false;clearTimeout(hold);var t=ev.target.closest('.row [data-open],.li a.list');if(!t||editing||ev.button)return;from=[ev.clientX,ev.clientY];hold=setTimeout(function(){var b=t.closest('.row,.li').querySelector('[data-do=more],[data-do=menu]');if(b){skip=true;act[b.dataset['do']](b);}},480);});
app.addEventListener('pointermove',function(ev){if(from&&Math.abs(ev.clientX-from[0])+Math.abs(ev.clientY-from[1])>10)clearTimeout(hold);});['pointerup','pointercancel','dragstart'].forEach(function(n){document.addEventListener(n,function(){clearTimeout(hold)});});
document.addEventListener('click',function(ev){if(skip){skip=false;ev.preventDefault();ev.stopImmediatePropagation();}},true);

function whoSheet(){show('<h1>Who’s '+esc(open.name)+' for?</h1><input class="words2" id="tip" value="'+esc(open.note)+'" placeholder="In your words" aria-label="In your words" autocomplete="off" maxlength="500"><div class="pick" style="margin-top:8px">'+D.friends.map(function(n){return opt('data-to',n)}).join('')+'</div>'+typed('to',D.friends.length?'Someone else':'Their name'));}
function whatSheet(){show('<h1>What is '+esc(open.name)+'?</h1><div class="pick">'+D.kinds.map(function(k){return opt('data-is',k,open.kind===k)}).join('')+'</div>');}
function whereSheet(){show('<h1>'+(open?'Where is '+esc(open.name)+'?':'Where are these?')+'</h1><form data-form="in"><input class="words2" name="v" id="town" placeholder="City" aria-label="City" autocomplete="off" autocorrect="off" maxlength="60"></form><div class="pick" id="towns"></div>');towns('');}
// Real cities as you type, the ones you already have first. What you typed is offered only when there's no such city.
var asked=0;function towns(v){var mine=++asked,q=plain(v).trim(),own=D.cities.filter(function(c){return !q||plain(c).indexOf(q)===0}).map(function(c){return [c,c,'']});
 return (q.length<2?Promise.resolve([]):fetch(D.base+'/cities?q='+encodeURIComponent(v)).then(function(r){return r.ok?r.json():[];})).catch(function(){return [];}).then(function(all){if(mine!==asked||!$('towns'))return null;
  all=own.concat(all.filter(function(c){return D.cities.indexOf(c[0])<0}));if(!all.length&&q.length>1)all=[[v.trim(),'','']];
  $('towns').innerHTML=all.map(function(c){return opt('data-in',c[0],false,c[2],c[1])}).join('');$('towns').scrollTop=0;return all;});}
sheet.addEventListener('input',function(ev){if(ev.target.id==='town')towns(ev.target.value);});
var act={
 to:function(n){var tip=$('tip').value;sheet.querySelectorAll('button').forEach(function(b){b.disabled=true});post('/place/'+open.id+'/vouch',{to:n,note:tip}).then(function(){location.href=D.chat;}).catch(function(){sheet.close();trouble();});},
 name:function(v){var say=sheet.querySelector('.say'),b=sheet.querySelector('.btn');b.disabled=true;put({city:G.at,'new':1},[v],[],function(r){if(r.say){b.disabled=false;say.textContent=r.say;say.hidden=false;return;}
  if(G.stay){sheet.close();return again().then(function(){toast('Added to '+v,undo(G.at,r))});}later({t:r.n?'Added '+places(r.n):'',was:r.was,made:r.batch,city:G.at});location.href=url(G.at,v);});},
 more:function(b){opened=b.closest('.row');open=data(opened);moreSheet();},more2:function(){moreSheet(true);},menu:function(b){T={city:b.dataset.city,list:b.dataset.list};menuSheet();},
 been:function(){been();sheet.close();},went:function(){been();placeSheet();},close:function(){sheet.close();},create:createSheet,bring:addList,shortcut:function(){location.href=D.chat+'/share';},
 add:function(){G={city:open.city,ids:[open.id],lists:[],was:open.who?[]:open.lists,stay:true};addSheet();},addto:function(){G={city:T.city,ids:[],lists:[T.list],was:[]};addSheet();},addall:function(){G={city:D.city==='-'?'':D.city,ids:rows().filter(function(r){return !r.hidden}).map(function(r){return data(r).id}),lists:[],was:[]};addSheet();},
 fresh:function(){if(!sheet.querySelector('[data-do=added]'))G={city:T.city,ids:[],lists:[],was:[]};nameSheet();},newlist:function(){G={ids:[],lists:[],was:[]};if(D.city)G.city=D.city==='-'?'':D.city;nameSheet();},merge:mergeSheet,
 merged:function(){var ls=pressed('merge');G={city:ls[0].dataset.city,ids:[],lists:ls.map(function(b){return b.dataset.merge}),was:[]};nameSheet();},
 added:function(){var on=pressed('tick').map(function(b){return b.dataset.tick}),to=on.filter(function(l){return G.was.indexOf(l)<0}),off=G.was.filter(function(l){return on.indexOf(l)<0});if(!to.length&&!off.length)return sheet.close();sheet.querySelector('.btn').disabled=true;
  put({},to,off,function(r){sheet.close();return again().then(function(){toast(off.length?(to.length||off.length>1?'Lists changed':'Removed from '+off[0]):!r.n?'Already there':to.length>1?'Added to '+to.length+' lists':'Added to '+to[0],r.n||off.length?undo(G.city,r):null)});});},
 off:function(){var c=D.city;post('/edit',{city:c,list:D.list,out:open.id}).then(function(r){sheet.close();return again().then(function(){toast('Removed from '+D.list,undo(c,r))});}).catch(trouble);},
 addin:function(){if(T.list&&(T.list!==D.list||!$('head')))location.href=url(T.city,T.list)+'#add';else addinSheet();},
 edit:function(){if(sheet.open&&(T.list!==D.list||!$('head')))location.href=url(T.city,T.list)+'#edit';else{if(sheet.open)sheet.close();startEdit();}},
 drop:function(){sheet.close();var b=[].find.call(document.querySelectorAll('[data-delete]'),function(b){return b.dataset['delete']===T.list&&b.dataset.inCity===(T.city||'-')});if(b)return removeList(b);post('/delete',{city:T.city,list:T.list}).then(function(r){later({t:'List deleted',was:r.was,city:T.city});location.replace(D.base);}).catch(trouble);},
 sort:function(){var s=sorted();show('<h1>Sort by</h1>'+Object.keys(SORTS).map(function(k){return '<button class="opt" data-sort="'+k+'"><span class="grow">'+SORTS[k]+'</span>'+(s===k?TICK:'')+'</button>'}).join(''));},
 minus:function(b){var r=b.closest('.row');gone.push(String(data(r).id));r.remove();},canceledit:function(){location.reload();},
 doneedit:function(b){var ids=rows().map(function(r){return String(data(r).id)}),name=$('ename').value.trim()||D.list,moved=rows().some(function(r,i){return i&&r.i<rows()[i-1].i});if(!moved&&!gone.length&&name===D.list)return location.reload();b.disabled=true;
  post('/edit',{city:D.city,list:D.list,to:name,order:ids.join(' '),out:gone.join(' ')}).then(function(r){if(r.say){b.disabled=false;toast(r.say);return;}KEY='sort '+D.base+D.city+' '+r.name;if(moved)sortBy('custom');later({t:'Saved',was:r.was,city:D.city,back:url(D.city,D.list)});location.replace(url(D.city,r.name));}).catch(function(){b.disabled=false;trouble();});},
 'in':function(c){post(open?'/place/'+open.id+'/city':'/city',{city:c}).then(function(r){sheet.close();if(open)return again().then(function(){toast('Added to '+r.city)});later({t:'Added to '+r.city});location.replace(D.base+'?city='+encodeURIComponent(r.city));}).catch(function(x){if(x!==0)trouble();});},
 remove:function(){var id=open.id;post('/place/'+id+'/remove',{}).then(function(){sheet.close();toast('Removed',function(){post('/place/'+id+'/remove',{undo:1}).then(function(){location.reload()}).catch(trouble)});return again();}).catch(function(){});},
 save:function(){sheet.close();save([opened]);},saveall:function(){save(rows().filter(function(r){return !r.hidden&&!data(r).saved}));},seen:seenSheet,
 who:whoSheet,what:whatSheet,
 is:function(k){post('/place/'+open.id+'/kind',{to:k}).then(function(){sheet.close();return again();}).catch(trouble);},where:whereSheet};
document.addEventListener('click',function(ev){var t=ev.target,b=t.closest('button,a');if(t.tagName==='DIALOG'&&ev.detail){if(ev.clientY<t.getBoundingClientRect().top)t.close();return;}if(!b)return;var d=b.dataset;
 if('add'in d)addList();
 else if(d.tick)flip(b);
 else if(d.merge){flip(b);var on=pressed('merge');sheet.querySelectorAll('[data-merge]').forEach(function(x){x.hidden=on.length>0&&x.dataset.city!==on[0].dataset.city});sheet.querySelector('.btn').disabled=on.length<2;}
 else if(d.put){flip(b);dirty=true;var yes=b.getAttribute('aria-pressed')==='true';G.ids=[d.put];b.disabled=true;put({},yes?[D.list]:[],yes?[]:[D.list],function(){b.disabled=false;});}
 else if('near'in d){var i=sheet.querySelector('.called');if(i.value===G.free(G.at))i.value=G.free(d.near);G.at=d.near;sheet.querySelectorAll('[data-near]').forEach(function(x){x.setAttribute('aria-pressed',x===b)});}
 else if(d.sort){sortBy(d.sort);sheet.close();arrange();scroll.scrollTop=0;refit();}
 else if('kind'in d){kind=kind===d.kind?'':d.kind;mark();scroll.scrollTop=0;refit();}
 else if('delete'in d)removeList(b);
 else if('open'in d){opened=b.closest('.row');open=data(opened);placeSheet();}
 else if('save'in d){if(b.getAttribute('aria-pressed')!=='true')save([b.closest('.row')]);}
 else if(d.see){var l=sheet.dataset.of,yes=d.see==='Friends';post('/share',{city:T.city,list:l,yes:yes?1:''}).then(function(){D.shared=D.shared.filter(function(x){return x[0]!==T.city||x[1]!==l});if(yes)D.shared.push([T.city,l]);sheet.close();toast((yes?'Friends see ':'Only you see ')+(l||T.city));}).catch(trouble);}
 else if(d.beenIs){be=be===d.beenIs?'':d.beenIs;mark();scroll.scrollTop=0;refit();}
 else if(b.id==='where'){open=null;whereSheet();}
 else if(d['do'])act[d['do']](b);else if(d.to)act.to(d.to);else if(d['in'])act['in'](d['in']);else if(d.is)act.is(d.is);
 else if(b.matches('.cities a')){sessionStorage.setItem('from',name(b).textContent);name(b).style.viewTransitionName='title';}});
function name(a){return a.querySelector('span:not(.cv)>span')||a.querySelector('span');}
document.addEventListener('submit',function(ev){ev.preventDefault();var f=ev.target;if(f.dataset.form){var v=f.elements.v.value.trim();if(v&&f.dataset.form==='in'){towns(v).then(function(all){if(all&&all.length)act['in'](all[0][0]);});return;}if(v)act[f.dataset.form](v);return;}
 if(f.elements.text.value.trim())bring([]);});

// Adding a list: what's in the box, and any photos or files.
function bring(files){var f=$('addform'),b=f.querySelector('.btn'),say=$('say');if(b.disabled)return;b.disabled=$('files').disabled=true;b.classList.add('busy');b.innerHTML=SPIN+'Reading it';say.hidden=true;if(document.activeElement)document.activeElement.blur();
 var slow=setTimeout(function(){say.textContent='A long list takes a few seconds.';say.hidden=false;},4000);
 function stop(t){clearTimeout(slow);b.classList.remove('busy');b.disabled=$('files').disabled=false;b.textContent='Add';$('files').value='';say.textContent=t;say.hidden=false;}
 Promise.all(files.map(shrink)).then(function(parts){var d=new FormData();d.append('text',f.elements.text.value);d.append('called',f.elements.called.value);d.append('city',D.city);[].concat.apply([],parts).forEach(function(x){d.append('files',x,x.name)});
  return fetch(D.base+'/paste',{method:'POST',body:d});}).then(function(r){if(!r.ok)throw 0;return r.json();}).then(function(r){if(r.say)return stop(r.say);later({t:r.done,batch:r.batch,ask:r.ask&&r.city==='-'});location.href=D.base+(r.city?'?city='+encodeURIComponent(r.city)+(r.list?'&list='+encodeURIComponent(r.list):''):'');}).catch(function(){stop('That one got away from me. Try again?');});}
// A photo, small enough to send quickly. A long screenshot goes in pieces that overlap a little, so its words stay readable.
function shrink(file){if(!/^image\//.test(file.type)&&!/\.hei[cf]$/i.test(file.name))return Promise.resolve([file]);
 return new Promise(function(done){var im=new Image(),url=URL.createObjectURL(file);im.onerror=function(){URL.revokeObjectURL(url);done([file]);};
  im.onload=function(){var long=im.height>im.width*2.5,k=Math.min(1,long?1000/im.width:1568/Math.max(im.width,im.height)),w=Math.round(im.width*k),h=Math.round(im.height*k),step=long?1400:h,out=[],y=0;
   (function next(){var c=document.createElement('canvas');c.width=w;c.height=Math.min(h-y,step);var g=c.getContext('2d');g.fillStyle='#fff';g.fillRect(0,0,w,c.height);g.drawImage(im,0,-y,w,h);
    c.toBlob(function(b){if(!b){done([file]);return;}out.push(new File([b],'photo.jpg',{type:'image/jpeg'}));if(y+step<h){y+=step-90;next();}else{URL.revokeObjectURL(url);done(out);}},'image/jpeg',.85);})();};im.src=url;});}
if($('files')){$('files').onchange=function(){if(this.files.length)bring([].slice.call(this.files));};
 $('addform').addEventListener('paste',function(ev){var fs=[].slice.call(ev.clipboardData.files);if(fs.length&&!ev.clipboardData.getData('text')){ev.preventDefault();bring(fs);}});
 $('addform').addEventListener('dragover',function(ev){ev.preventDefault();});$('addform').addEventListener('drop',function(ev){if(ev.dataTransfer.files.length){ev.preventDefault();bring([].slice.call(ev.dataTransfer.files));}});}

// What the last page left to say, and the name that travels between them.
(function(){var s=sessionStorage.getItem('said'),title=document.querySelector('.title h1 span');sessionStorage.removeItem('said');
 if(title)title.style.viewTransitionName='title';else{var from=sessionStorage.getItem('from');document.querySelectorAll('#cities span').forEach(function(x){if(x.textContent===from)x.style.viewTransitionName='title'});setTimeout(function(){document.querySelectorAll('#cities span').forEach(function(x){x.style.viewTransitionName=''})},700);}
 if(s){s=JSON.parse(s);if(s.was){if(s.t)toast(s.t,function(){post('/restore',{city:s.city,was:JSON.stringify(s.was),batch:s.made||''}).then(function(){location.replace(s.back||D.base)}).catch(trouble)});return;}toast(s.t,s.batch&&s.t.indexOf('Added')===0?function(){post('/undo',{batch:s.batch}).then(function(){location.replace(D.base)}).catch(trouble)}:null);if(s.ask){open=null;whereSheet();}}})();
if(D.list&&/^#(add|edit)$/.test(location.hash)){var h=location.hash;history.replaceState(null,'',location.pathname+location.search);if(h==='#add')addinSheet();else startEdit();}
// Places from before Vouch kept kinds, sorted once.
if(D.sort)post('/sort',{}).then(again).catch(function(){});
// Shared to Vouch from another app: it's in the box, ready to add.
(function(){var q=new URLSearchParams(location.search),t=['title','add','link'].map(function(k){return q.get(k)}).filter(Boolean).join('\n');if(!q.has('add')&&!q.has('link'))return;
 history.replaceState(null,'',D.base);$('add').showModal();$('addform').elements.text.value=t;if(/goo\.gl|google\.|tiktok\.com|instagram\.com/.test(t))bring([]);})();
// Setting up the Shortcut: their link goes along on the clipboard.
if(D.link)['get','copy'].forEach(function(id){if($(id))$(id).addEventListener('click',function(){navigator.clipboard.writeText(D.link).then(function(){toast('Link copied')}).catch(trouble);});});
window.addEventListener('pageshow',function(ev){if(ev.persisted){document.querySelectorAll('dialog[open]').forEach(function(x){x.close()});location.reload();}});
"""
