"""My Lists: the places people already keep in their notes, brought into Vouch by pasting them, or from a photo or a file.

Imported as they are: no Google lookup, and nothing is lost. Their own headings become the lists. Only places
without a heading are sorted by Claude, into plain kinds like Restaurants. If it isn't sure, a place is just in the city.
Saved is not vouched: nothing here counts as a rec until they vouch for it, which goes through the chat as always.

/app/u/<token>/lists            every city
/app/u/<token>/lists?city=Paris the places there, A to Z (city=- is the ones Vouch doesn't know the city of)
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

from . import db, pages, services, webapp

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


def read(text, cities=(), here="", called=""):
    """A pasted list as places: name, note, city and lists. cities: ones they already have. here and called: the city
    they're looking at and the name they gave the list, for places whose own headings say nothing else."""
    lines = [l.strip(" \t")[:300].replace("|", "/") for l in text.splitlines() if _bare(l)]
    starts = range(0, len(lines), CHUNK)
    plain = [" - ".join(x for x in l.split(services.EXACT) if x) for l in lines]
    numbered = lambda a: "\n".join(f"{n}. {plain[n]}" for n in range(a, min(a + CHUNK, len(lines))))
    with ThreadPoolExecutor(max_workers=6) as pool:
        said = "\n".join(pool.map(lambda a: services.sort_lines(numbered(a), "\n".join(plain[max(0, a - 5):a])), starts))
    answers = {}
    for row in said.splitlines():
        n, _, rest = row.partition("|")
        if n.strip().isdecimal() and rest:
            answers.setdefault(int(n), []).append([p.strip() for p in rest.split("|")] + [""] * 5)
    known = {_bare(c): c for c in cities}
    out, city, heading, fresh = [], here, "", False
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
                    heading = heading if fresh and not b else ""  # "Coffee", then "Paris": both hold
                heading = b[:40] or heading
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
            out.append({"name": name[:120], "note": note[:300], "city": there or city, "lists": list(dict.fromkeys(x for x in ([called or heading or kind] if exact else [heading or called or kind, called]) if x)),
                        "instead": heading if exact and called else "",  # their name for a Google Maps list, over Google's
                        "address": exact[2] if exact and len(exact) > 2 else None})
    return out


def add(phone, text, here="", called=""):
    """Saves a pasted list. Returns the batch, for undo, and the places in it."""
    batch, mine = secrets.token_urlsafe(6), all_places(phone)
    cities = list(dict.fromkeys(p["city"] for p in mine if p["city"]))
    here = next((c for c in cities if _bare(c) in _bare(called)), here)  # "Paris cafes"
    places = read(text, cities, here, called)
    have = {(p["city"], _bare(p["name"])): p for p in mine}
    names = {(p["city"], _bare(l)): l for p in mine for l in p["lists"]}  # "coffee" joins their "Coffee"
    for p in places:
        p["lists"] = [names.setdefault((p["city"], _bare(l)), l) for l in p["lists"]]
        old = have.get((p["city"], _bare(p["name"])))
        if p["address"] is not None:  # until Dec 28, part of the name or address could end up as the note: put that right
            old = old or next((o for o in mine if o["city"] == p["city"] and o["note"] and _bare(o["name"] + o["note"]) == _bare(p["name"])), None)
            if old and old["note"] and _bare(old["note"]) in _bare(p["name"] + " " + p["address"]):
                old["note"] = ""
                db.x("UPDATE saved_places SET name=? WHERE id=?", (p["name"], old["id"]))
        if old:  # already there: only what's new about it
            old["lists"] = [l for l in old["lists"] if not p["instead"] or _bare(l) != _bare(p["instead"]) or l in p["lists"]]
            old["lists"] += [l for l in p["lists"] if l not in old["lists"]]
            old["note"] = old["note"] or p["note"]
            db.x("UPDATE saved_places SET lists=?, note=? WHERE id=?", (json.dumps(old["lists"]), old["note"], old["id"]))
            continue
        p["id"] = db.x("INSERT INTO saved_places (owner, city, name, note, lists, batch, created_at) VALUES (?,?,?,?,?,?,?)",
                       (phone, p["city"], p["name"], p["note"], json.dumps(p["lists"]), batch, db.iso()))
        have[(p["city"], _bare(p["name"]))] = p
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
    text = "\n".join([text, *read_out])
    lines = [l for l in text.splitlines() if _bare(l)]
    if len(lines) > MAX_LINES:
        return {"say": TOO_LONG}
    if not lines:
        return {"say": NO_PLACES}
    try:
        batch, places = add(u["phone"], text, "" if here == NOWHERE else here[:60], called.strip()[:40])
    except Exception:
        webapp.log.exception("lists: could not read a pasted list")
        return {"say": TROUBLE}
    if not places:
        return {"say": NO_PLACES}
    cities = {p["city"] for p in places}
    new = db.q1("SELECT COUNT(*) n FROM saved_places WHERE batch=?", (batch,))["n"]
    return {"city": (cities.pop() or NOWHERE) if len(cities) == 1 else "", "ask": "" in {p["city"] for p in places}, "batch": batch,
            "done": f"Added {new:,} place{'' if new == 1 else 's'}" if new else "Already in My Lists"}


# ---------------------------------------------------------------- the places

def all_places(phone):
    rows = db.q("SELECT * FROM saved_places WHERE owner=? AND removed_at IS NULL", (phone,))
    return sorted(({**dict(r), "lists": json.loads(r["lists"] or "[]")} for r in rows), key=lambda p: _key(p["name"]))


def place(phone, place_id):
    return db.q1("SELECT * FROM saved_places WHERE id=? AND owner=?", (place_id, phone))


def friends_on(phone):
    """Which friends vouched for a saved place: they sent a rec for the same name, in the same city or its area."""
    recs = {}
    for r in db.q("SELECT r.business, r.city, r.area, r.address, u.name FROM recs r JOIN users u ON u.phone=r.sender WHERE r.recipient=? AND r.sender!=? "
                  "ORDER BY r.created_at DESC", (phone, phone)):
        recs.setdefault(_bare(r["business"]), []).append({**dict(r), "who": pages.first(r["name"]) or "A friend"})

    def friends(p):
        there = lambda r: services.right_area(p["city"], {"name": "", "address": r["address"] or "", "area": r["area"] or "", "city": r["city"] or ""})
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


def ask(phone, question, city="", of=None):
    """A question in plain words: "all the cafes in Paris from Sofia’s list". The places that fit, best first,
    from their own lists and what friends let them see. city, of: the city and friend they're looking at, unless they
    name another."""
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
    places.sort(key=lambda p: ("who" in p, not friends(p), bool(p["been_at"]) or vouched(p)))  # if there are too many to read, these first
    places = places[:ASKED]
    told = lambda p: " | ".join(x for x in (p["name"], p["city"], f"list of {p['who']}" if "who" in p else "", ", ".join(p["lists"]), p["note"],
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
                            "lists": [] if kind == "Other" else [kind], "maps": r["maps_url"]})
        for p in all_places(f) if open_to else ():
            lists = p["lists"] if (p["city"], "") in open_to else [l for l in p["lists"] if (p["city"], l) in open_to]
            if p["city"] and (lists or (p["city"], "") in open_to) and (_bare(p["name"]), _bare(p["city"])) not in seen:
                out.append({"id": f"s{p['id']}", "name": p["name"], "city": p["city"], "note": "", "lists": lists})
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


def save(phone, refs):
    """Puts friends' places on their own lists. Only ones they can see. Returns the batch, for undo, and how many are new."""
    batch, have, n = secrets.token_urlsafe(6), {(p["city"], _bare(p["name"])) for p in all_places(phone)}, 0
    for p in friends_places(phone):
        if p["id"] in refs and (p["city"], _bare(p["name"])) not in have:
            have.add((p["city"], _bare(p["name"])))
            db.x("INSERT INTO saved_places (owner, city, name, note, lists, batch, source, created_at) VALUES (?,?,?,?,?,?,?,?)",
                 (phone, p["city"], p["name"], "", json.dumps(p["lists"]), batch, p["who"], db.iso()))
            n += 1
    return batch, n


def chat_card(phone, ref):
    """A place from their lists, in the chat."""
    ref = ref.removeprefix("saved:")
    p = place(phone, ref) if ref.isdecimal() else next((p for p in friends_places(phone) if p["id"] == ref), None)
    if not p or (ref.isdecimal() and p["removed_at"]):
        return ""
    who = " and ".join(friends_on(phone)(p)[:2])
    whose = "From your lists" if ref.isdecimal() else f"From {p['who']}’s lists"
    r = {"id": "", "photo_name": "", "business": p["name"], "note": p["note"], "category": "", "area": "", "city": p["city"], "address": "",
         "maps_url": services.maps_search(f"{p['name']} {p['city']}".strip())}
    return webapp.card(r, who, webapp.maps_button(r, "btn soft"), by='<div class="by"><span>' + e(whose) + '</span></div>')


def vouched_for(phone):
    """The saved places they've vouched for since: made from here, or the same name in the same city."""
    recs = db.q(f"SELECT id, business, city FROM recs WHERE sender=? AND {db.SENT}", (phone,))
    ids, names = {r["id"] for r in recs}, {(_bare(r["business"]), _bare(r["city"] or "")) for r in recs}
    return lambda p: p["rec_id"] in ids or (_bare(p["name"]), _bare(p["city"])) in names


def move(phone, place_id, to):
    if to.strip():
        db.x("UPDATE saved_places SET lists=? WHERE id=? AND owner=?", (json.dumps([to.strip()[:40]]), place_id, phone))


def set_city(phone, city, place_id=None):
    """Says where a place is, or every place Vouch doesn't know the city of."""
    city = city.strip()[:60]
    city = next((p["city"] for p in all_places(phone) if _bare(p["city"]) == _bare(city)), city)
    if city and city != NOWHERE:
        db.x("UPDATE saved_places SET city=? WHERE owner=? AND " + ("id=?" if place_id else "city=? AND removed_at IS NULL"), (city, phone, place_id or ""))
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
        webapp.choose_place(u["phone"], p["name"], p["city"], {"to": to, "note": note, "said": said, "saved": p["id"]})
    except Exception:
        webapp.log.exception("lists: could not look up a place")
        db.log_message(u["phone"], "out", webapp.TROUBLE)


# ---------------------------------------------------------------- html

CSS = ":root{color-scheme:dark;" + pages.BLACK + ";--serif:'Source Serif 4',ui-serif,Georgia,serif;--glass:rgba(60,60,64,.5);--edge:rgba(255,255,255,.14);--dim:#7C7C82;--kb:0px}" + """
*{box-sizing:border-box;min-width:0}html,body{height:100%}
body{margin:0;position:fixed;inset:0;overflow:hidden;background:var(--bg);color:var(--ink);font:400 17px/1.4 -apple-system,Geist,sans-serif;letter-spacing:-.012em;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
a{color:inherit;text-decoration:none}button,input,textarea{font:inherit;color:inherit;letter-spacing:inherit}button{border:0;background:none;padding:0;text-align:left;cursor:pointer}a,button{-webkit-tap-highlight-color:transparent}button:active,a:active{opacity:.55}:focus-visible{outline:2px solid var(--grey);outline-offset:2px}input:focus-visible,textarea:focus-visible{outline:0}
h1,p{margin:0}svg{flex:none}[hidden]{display:none!important}input,textarea{border:0;background:none;outline:0;-webkit-appearance:none;appearance:none}::placeholder{color:var(--grey);opacity:1}
.app{position:relative;max-width:480px;height:100dvh;margin:0 auto;display:flex;flex-direction:column;overflow:hidden}
.top{position:relative;z-index:2;flex:none;display:flex;align-items:center;gap:20px;height:calc(env(safe-area-inset-top) + 60px);padding:calc(env(safe-area-inset-top) + 8px) 20px 0;font-weight:600;color:var(--grey)}
.top a{min-height:44px;display:flex;align-items:center}.top .on{color:var(--ink)}.top .back{width:32px;margin-right:-14px;color:var(--ink)}
.big,h1,.sm{font-family:var(--serif);font-weight:500;letter-spacing:-.018em;line-height:1.2}.big em,.sm em{font:400 .78em -apple-system,Geist,sans-serif;letter-spacing:-.01em;color:var(--grey);font-variant-numeric:tabular-nums}
.sm{position:absolute;left:60px;right:60px;text-align:center;color:var(--ink);opacity:0;transform:translateY(6px);transition:.2s;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.sm em{margin-left:.35em}.small .sm{opacity:1;transform:none}
.scroll{flex:1;overflow-y:auto;overscroll-behavior:contain;scrollbar-width:none}.scroll::-webkit-scrollbar{display:none}
.cities{padding:4px 24px 120px}.cities a{display:flex;flex-wrap:wrap;align-items:baseline;padding:15px 0;font-size:22px;border-bottom:.5px solid var(--edge)}.cities a:last-child{border:0}.cities em{margin-left:auto;font-size:17px}.cities small{width:100%;margin-top:2px;font:400 15px/1.3 -apple-system,Geist,sans-serif;letter-spacing:-.01em;color:var(--grey);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cities.near{padding-bottom:8px}.cities span,.title span{display:inline-block;overflow-wrap:anywhere}
.title{padding:2px 24px 12px;font-size:29px}.title em{margin-left:.35em}
.row{width:100%;display:flex;align-items:center;gap:14px;min-height:52px;padding:7px 24px;font-weight:500;line-height:1.3}.row small{display:block;font-size:15px;font-weight:400;color:var(--grey)}.grow{flex:1;overflow-wrap:anywhere}
.names{padding-bottom:170px}.long .names{padding-right:20px}.long .title{padding-right:44px}
.row>.grow{min-height:44px;display:flex;flex-direction:column;justify-content:center}.mark{width:44px;height:44px;margin:0 -11px 0 -8px;display:grid;place-items:center;flex:none}button.mark i{width:22px;height:22px;border-radius:50%;box-shadow:inset 0 0 0 1.5px var(--mark);display:grid;place-items:center;color:var(--grey)}button.mark svg{opacity:0;transform:scale(.4);transition:.2s}.mark[aria-pressed=true] i{box-shadow:none}.mark[aria-pressed=true] svg{opacity:1;transform:none}.face{width:24px;height:24px;border-radius:50%;background:var(--mark);display:grid;place-items:center;font:600 11px -apple-system,Geist,sans-serif;flex:none}.face+.face{margin-left:-20px;box-shadow:0 0 0 2px var(--bg)}.seal{width:22px;height:22px;border-radius:50%;background:var(--mark);color:var(--on-mark);display:grid;place-items:center;flex:none}
.pal{display:flex;align-items:center;gap:14px;min-height:64px;padding:8px 24px;font-weight:500;line-height:1.3}.pal .face{width:40px;height:40px;font-size:16px}.pal small{display:block;font-size:15px;font-weight:400;color:var(--grey);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.none{padding:60px 24px;text-align:center;color:var(--grey)}
.dock{position:absolute;z-index:2;left:0;right:0;bottom:0;padding-top:26px;background:linear-gradient(transparent,var(--bg) 34px)}
.words{display:flex;gap:22px;overflow-x:auto;scrollbar-width:none;padding:0 24px;scroll-behavior:smooth}.words::-webkit-scrollbar{display:none}.words button{flex:none;min-height:46px;font-weight:500;color:var(--grey);transition:color .2s}.words .on{color:var(--ink);font-weight:600}
.bar{display:flex;gap:10px;padding:6px 14px calc(env(safe-area-inset-bottom) + 16px);color:var(--grey)}.bar label,.bar button{height:52px;border-radius:26px;display:flex;align-items:center}
.bar label,.bar button,#letter{background:var(--glass);-webkit-backdrop-filter:blur(22px) saturate(1.4);backdrop-filter:blur(22px) saturate(1.4);box-shadow:inset 0 0 0 .5px var(--edge)}
.bar label{flex:1;gap:12px;padding:0 18px}.bar input{flex:1;height:48px}.bar button{width:52px;justify-content:center;color:var(--ink)}
.kb .bar{padding-bottom:8px}.kb .words{display:none}
.az{position:absolute;z-index:3;right:0;top:calc(env(safe-area-inset-top) + 64px);bottom:calc(env(safe-area-inset-bottom) + 142px);width:34px;display:flex;flex-direction:column;justify-content:center;touch-action:none;user-select:none;-webkit-user-select:none;cursor:pointer;font-size:11px;font-weight:600;letter-spacing:0;color:var(--dim)}.az:empty,.kb .az{display:none}.az span{flex:0 1 21px;min-height:0;display:grid;place-items:center;transform-origin:right;transition:transform .16s ease-out,color .2s}.az .on{color:var(--ink)}
#letter{position:absolute;z-index:4;right:78px;width:84px;height:84px;border-radius:50%;display:grid;place-items:center;font:500 42px var(--serif);pointer-events:none}
.hello{flex:1;display:flex;flex-direction:column;justify-content:center;padding:0 24px}.hello h1{font-size:30px;text-wrap:balance}.hello p{color:var(--grey);margin-top:12px}.foot{padding:10px 20px calc(env(safe-area-inset-bottom) + 16px)}
.btn{display:grid;place-items:center;width:100%;height:54px;border-radius:27px;background:var(--ink);color:var(--on-ink);font-weight:600}.btn:disabled{opacity:.5}.btn.busy{display:flex;justify-content:center;gap:10px;opacity:1}.spin{width:18px;height:18px;border-radius:50%;border:2px solid;border-right-color:transparent;animation:spin .8s linear infinite}.none .spin{display:block;width:22px;height:22px;margin:0 auto 14px}@keyframes spin{to{transform:rotate(1turn)}}@keyframes dim{50%{opacity:.3}}
.quiet{min-height:48px;display:grid;place-items:center;font-size:16px;color:var(--grey)}
dialog{width:100%;max-width:480px;max-height:calc(92dvh - var(--kb));margin:auto auto var(--kb);border:0;border-radius:32px 32px 0 0;padding:32px 24px calc(env(safe-area-inset-bottom) + 14px);background:var(--card);color:var(--ink);overscroll-behavior:contain}dialog[open]{animation:up .4s cubic-bezier(.2,.85,.25,1)}@keyframes up{from{transform:translateY(100%)}}dialog::backdrop{background:rgba(0,0,0,.5)}
dialog h1{font-size:25px;margin-bottom:16px;overflow-wrap:anywhere}dialog h1.p{font-size:29px;margin:0}dialog .btn{margin:16px 0 8px}
.det{color:var(--grey);margin-top:5px}.q{font:400 19px/1.35 var(--serif);margin-top:18px}button.det{display:block;min-height:44px;margin:-4px 0 -8px}.by{display:flex;align-items:center;gap:9px;margin-top:14px}.been{display:flex;gap:8px;margin:10px 0 2px}.been button{height:36px;padding:0 15px;border-radius:18px;background:var(--card);font:500 15px -apple-system,Geist,sans-serif;color:var(--grey);transition:.2s}.been [aria-pressed=true]{background:var(--ink);color:var(--on-ink)}.been .who{margin-left:auto;background:none;padding:0;color:var(--grey)}#addform .words2{margin-bottom:10px}.part{margin:0;padding:10px 24px 0;font-size:15px;font-weight:500;color:var(--grey)}#cities>.cities{padding-bottom:16px}#cities{padding-bottom:104px}.save svg:last-child,.save[aria-pressed=true] svg:first-child{display:none}.save[aria-pressed=true] svg:last-child{display:block;opacity:1;transform:none}button.save svg{opacity:1;transform:none}.save{color:var(--ink)}.save[aria-pressed=true]{color:var(--grey)}
.in{display:flex;flex-wrap:wrap;gap:0 18px;margin-top:10px}.in button{min-height:44px;font-size:16px;color:var(--grey)}.two{display:flex;justify-content:center;gap:26px}
textarea{display:block;width:100%;height:min(34dvh,calc(100dvh - var(--kb) - 300px));padding:16px;border-radius:18px;background:var(--fill);resize:none;line-height:1.45}.say{color:var(--grey);font-size:15px;margin-top:12px}
.opt{width:100%;min-height:54px;display:flex;align-items:center;gap:14px;font-weight:500}.opt input{flex:1;height:48px;font-weight:500}.opt.new button{width:44px;height:44px;margin-right:-13px;display:grid;place-items:center}.pick{max-height:42dvh;overflow-y:auto}.where{font-weight:400;font-size:15px;color:var(--grey);text-align:right}#towns{height:min(330px,calc(88dvh - var(--kb) - 160px));max-height:none;margin-top:8px}
.pic{width:100%;cursor:pointer}.pic input{position:absolute;opacity:0;width:1px;height:1px}.pic:focus-within{color:var(--ink)}
.words2{width:100%;height:50px;padding:0 16px;border-radius:16px;background:var(--fill)}
#toast{position:absolute;z-index:5;left:50%;transform:translateX(-50%);white-space:nowrap;bottom:calc(env(safe-area-inset-bottom) + 146px);padding:0 18px;height:42px;display:flex;align-items:center;gap:16px;border-radius:21px;background:var(--mark);color:var(--on-mark);font-size:15px;font-weight:500}#toast button{height:42px;font-weight:600}
@view-transition{navigation:auto}::view-transition-group(title){animation-duration:.38s;animation-timing-function:cubic-bezier(.3,.9,.25,1)}
@media(prefers-reduced-motion:reduce){*,::view-transition-group(*),::view-transition-old(*),::view-transition-new(*){animation:none!important;transition:none!important}.spin{animation:dim 1.6s infinite!important}}
"""

ADD = '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" aria-hidden="true"><path d="M10 2v16M2 10h16"/></svg>'
TICK = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8.5 6.5 12 13 4.5"/></svg>'


def shell(title, body, data):
    data = json.dumps(data).replace("<", "\\u003c")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>{e(title)}</title>
<meta name="theme-color" content="#000000"><link rel="apple-touch-icon" href="/app/icon-180.png"><link rel="icon" href="/app/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Geist:wght@400..600&family=Source+Serif+4:opsz,wght@8..60,400..600&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><div class="app">{body}<div id="letter" aria-hidden="true" hidden></div><div id="toast" role="status" hidden></div></div>
{SHEETS}<script>var D={data};{JS}</script></body></html>"""


def big(tag, name, n, sub="", attrs=""):
    return f'<{tag} class="big" {attrs}><span>{e(name)}</span><em>{n:,}</em>{f"<small>{e(sub)}</small>" if sub else ""}</{tag}>'


def city_link(base, city, places):
    if city:
        named = Counter(l for p in places for l in p["lists"] if l not in services.KINDS)  # the names they gave, not Claude's kinds
        return big("a", city, len(places), ", ".join(l for l, _ in named.most_common()), f'href="{e(pages.link(base, city=city))}"')
    lists = {l for p in places for l in p["lists"]}
    return big("a", lists.pop() if len(lists) == 1 else "Somewhere", len(places), "Which city?", f'href="{e(pages.link(base, city=NOWHERE))}"')


def friends_rows(base, places):
    """Each friend with something to show: who, and where their places are. People don't look like cities."""
    by = {}
    for p in places:
        by.setdefault((p["of"], p["who"]), Counter())[p["city"] or "Somewhere"] += 1
    return "".join(f'<a class="pal" href="{e(pages.link(base, of=of))}"><i class="face" aria-hidden="true">{e(who[:1].upper())}</i><span>{e(who)}'
                   f'<small>{e(", ".join(c for c, _ in cities.most_common()))}</small></span></a>'
                   for (of, who), cities in sorted(by.items(), key=lambda x: -x[1].total()))


def row(p, vouched, friends, sub=""):
    """One place. Everything its sheet shows travels with it, so opening one never waits."""
    theirs = "who" in p  # a friend's: it can be saved, not changed
    data = {"id": p["id"], "who": p.get("who", ""), "from": "" if theirs else p["source"] or "", "saved": bool(p.get("saved")), "name": p["name"], "note": p["note"] or "", "city": p["city"], "lists": p["lists"], "been": bool(p["been_at"]) or vouched(p), "vouched": vouched(p), "friends": friends(p), "maps": p.get("maps") or services.maps_search(f"{p['name']} {p['city']}".strip())}
    letter = _key(p["name"])[:1].upper()
    small = f"<small>{e(sub or p['note'])}</small>" if sub or p["note"] else ""
    faces = "".join(f'<i class="face" role="img" aria-label="{e(n)} vouched for it">{e(n[:1].upper())}</i>' for n in data["friends"][:2])
    seal = f'<span class="mark"><i class="seal" role="img" aria-label="You vouched for it">{pages.CHECK}</i></span>' if data["vouched"] and not theirs else \
        f'<button class="mark save" data-save aria-pressed="{str(data["saved"]).lower()}" aria-label="Save {e(p["name"])}">{ADD}{TICK}</button>' if theirs else \
        f'<button class="mark" data-been aria-pressed="{str(data["been"]).lower()}" aria-label="I’ve been to {e(p["name"])}"><i>{TICK}</i></button>'
    return f'<div class="row" data-l="{e(letter) if letter.isalpha() else "#"}" data-p="{e(json.dumps(data))}"><button class="grow" data-open>{e(p["name"])}{small}</button>{faces}{seal}</div>'


def _top(back, title, n):
    return f'<div class="top"><a class="back" href="{e(back)}" aria-label="Back">{pages.BACK}</a><div class="sm">{e(title)}<em>{n:,}</em></div></div>'


def friend_page(u, of, city=""):
    """A friend's cities, or the places in one: the lists they opened to friends, and what they vouched for to you."""
    phone, chat = u["phone"], f"/app/u/{u['token']}"
    base, places = chat + "/lists", friends_places(phone, of)
    if not places:
        return None
    who, counts = places[0]["who"], Counter(p["city"] for p in places)
    data = {"base": base, "chat": chat, "city": city, "of": of, "cities": [], "friends": [], "none": NO_NAME, "shared": []}
    if not city and len(counts) > 1:
        cities = "".join(big("a", c or "Somewhere", n, attrs=f'href="{e(pages.link(base, of=of, city=c or NOWHERE))}"') for c, n in counts.most_common())
        return shell(who, _top(base, who, len(places)) + f'<div class="scroll"><div class="title">{big("div", who, len(places))}</div><div class="cities">{cities}</div></div>', data)
    city = city or next(iter(counts)) or NOWHERE
    places = [p for p in places if p["city"] == ("" if city == NOWHERE else city)]
    if not places:
        return None
    mine = {(p["city"], _bare(p["name"])) for p in all_places(phone)}
    for p in places:
        p["saved"] = (p["city"], _bare(p["name"])) in mine
    names = [l for l, _ in Counter(l for p in places for l in p["lists"]).most_common()]
    title = f"{who}’s {city if city != NOWHERE else 'places'}"
    save_all = '<div class="been"><button data-do="saveall">Save all</button></div>' if sum(not p["saved"] for p in places) > 1 else ""
    back = pages.link(base, of=of) if len(counts) > 1 else base
    return shell(title, _city_body(title, places, names, save_all, back, vouched_for(phone), lambda p: []), {**data, "city": city, "lists": names})


def _city_body(title, places, names, extra, back, vouched, friends, button=""):
    words = "".join(f'<button data-list="{e(l)}">{e(l)}</button>' for l in names)
    return f"""{_top(back, title, len(places))}
<div class="scroll" id="scroll"><div class="title">{big("div", title, len(places))}{extra}</div><div class="names" id="found">{"".join(row(p, vouched, friends) for p in places)}</div><div class="none" id="none" hidden></div><div class="names" id="picks" hidden></div></div>
<div class="az" id="az" aria-hidden="true"></div>
<div class="dock"><div class="words" id="words">{f'<button class="on" data-list="">All</button>{words}' if words else ""}</div>{_bar("Search or ask", button)}</div>"""


def lists_page(u, city=""):
    phone, chat = u["phone"], f"/app/u/{u['token']}"
    base, everything = chat + "/lists", all_places(phone)
    by_city = {}
    for p in everything:
        by_city.setdefault(p["city"], []).append(p)
    order = sorted(by_city, key=lambda c: (c != "", -len(by_city[c]), c))  # the ones waiting for a city come first
    data = {"base": base, "chat": chat, "city": city, "cities": [c for c in order if c], "friends": webapp.friends_of(phone)[:6], "none": NO_NAME, "shared": []}
    add_button = f'<button data-add aria-label="Add a list">{ADD}</button>'
    if city:
        places = by_city.get("" if city == NOWHERE else city)
        if not places:
            return None
        friends = friends_on(phone)
        vouched, counts = vouched_for(phone), Counter(l for p in places for l in p["lists"])
        name = "Somewhere" if city == NOWHERE else city
        names = [l for l, _ in counts.most_common()]
        shared = [r["list"] for r in db.q("SELECT list FROM shared_lists WHERE owner=? AND city=?", (phone, city))]
        seen = "" if city == NOWHERE else f'<button class="who" id="who" data-do="seen">{"Friends see it" if "" in shared else "Only you"}</button>'
        ask = '<button class="quiet" id="where">Which city?</button>' if city == NOWHERE else ""
        extra = f'{ask}<div class="been"><button data-been-is="false" aria-pressed="false">Want to try</button><button data-been-is="true" aria-pressed="false">Been</button>{seen}</div>'
        return shell(name, _city_body(name, places, names, extra, base, vouched, friends, add_button), {**data, "lists": names, "shared": shared})
    tabs = f'<div class="top"><a class="back" href="{chat}" aria-label="Back to your chat">{pages.BACK}</a><a href="{chat}/recs">Vouched</a><a href="{chat}/recs/received">Received</a><a class="on" href="{base}">My Lists</a></div>'
    friends = friends_rows(base, friends_places(phone))
    theirs = f'<h2 class="part">Friends’ lists</h2>{friends}' if friends else ""
    if not everything and not friends:
        return shell("My Lists", tabs + f'<div class="hello"><h1>{HELLO}</h1><p>{QUIET}</p></div><div class="foot"><button class="btn" data-add>Add a list</button></div>', data)
    cities = "".join(city_link(base, c, by_city[c]) for c in order)
    return shell("My Lists", tabs + f'<div class="scroll" id="scroll"><div id="found"></div><div class="names" id="picks" hidden></div><div id="cities"><div class="cities">{cities}</div>{theirs}</div></div><div class="dock">{_bar("Search or ask", add_button)}</div>', data)


def _bar(hint, button):
    return f'<div class="bar"><label>{pages.LENS}<input id="q" type="text" placeholder="{hint}" aria-label="{hint}" autocomplete="off" autocorrect="off" enterkeyhint="search"></label>{button}</div>'


def found(u, q):
    """Search from the front: cities by name, then places by name, in every city."""
    typed, friends = services._plain(q).split(), friends_on(u["phone"])
    fits = lambda name: all(f" {w}" in f" {services._plain(name)}" for w in typed)
    everything, vouched = all_places(u["phone"]), vouched_for(u["phone"])
    counts = Counter(p["city"] for p in everything if p["city"] and fits(p["city"]))
    base = f"/app/u/{u['token']}/lists"
    cities = "".join(big("a", c, n, attrs=f'href="{e(pages.link(base, city=c))}"') for c, n in counts.most_common())
    theirs, mine = friends_places(u["phone"]), {(p["city"], _bare(p["name"])) for p in everything}
    people = friends_rows(base, [p for p in theirs if fits(p["who"])])
    hits = [p for p in everything if fits(p["name"])] + [p for p in theirs if fits(p["name"]) and (p["city"], _bare(p["name"])) not in mine]
    rows = "".join(row(p, vouched, friends, _whose(p)) for p in hits[:LONG])
    return (f'<div class="cities near">{cities}</div>' if cities else "") + people + (f'<div class="names">{rows}</div>' if rows else "") or f'<div class="none">{NO_NAME}</div>'


def _whose(p, city=""):
    """Under a place in a search: its city, and the friend whose list it's on."""
    return " · ".join(x for x in (p["city"] if p["city"] != city else "", f"from {p['who']}" if "who" in p else "") if x) or ("" if p["city"] else "Which city?")


def asked(u, question, city, of=None):
    """What their lists say to a question, best first."""
    try:
        places = ask(u["phone"], question.strip()[:200], "" if city == NOWHERE else city, of)
    except Exception:
        webapp.log.exception("lists: could not pick a place")
        return f'<div class="none">{TROUBLE}</div>'
    vouched, friends = vouched_for(u["phone"]), friends_on(u["phone"])
    return "".join(row(p, vouched, friends, _whose(p, city)) for p in places) or '<div class="none">Nothing on the lists for that.</div>'


NO_NAME = 'Nothing by that name.'
SHEETS = f"""<dialog id="add" aria-label="Add a list"><form id="addform"><h1>Add a list</h1><input class="words2" name="called" placeholder="Name, if you like" aria-label="Name of the list" autocomplete="off" maxlength="40"><textarea name="text" aria-label="Your list" placeholder="Paste it here, or a Google Maps list’s link."></textarea><p class="say" id="say" role="status" hidden></p><button class="btn">Add</button><label class="quiet pic">Choose a photo or file<input type="file" id="files" multiple accept="image/*,.pdf,.docx,.xlsx,.csv,.txt,.md"></label></form></dialog>
<dialog id="place"></dialog>"""

JS = f"var TICK={json.dumps(TICK)},ADD={json.dumps(ADD)},LONG={LONG};" + r"""
var SPIN='<i class="spin"></i>',$=function(id){return document.getElementById(id)},app=document.querySelector('.app'),scroll=$('scroll'),az=$('az'),sheet=$('place'),calm=matchMedia('(prefers-reduced-motion:reduce)').matches,list='',open=null,held=false,be='',opened=null;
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

// One city: the lists filter, search looks at names only, and what's left keeps its place in the alphabet.
function rows(){return [].slice.call(document.querySelectorAll('#found .row'));}
function data(r){return JSON.parse(r.dataset.p);}
function refit(){var q=plain($('q').value).split(/\s+/).filter(Boolean),n=0,all=0;
 rows().forEach(function(r){var p=r.p||(r.p=data(r)),name=' '+plain(p.name),on=(!list||p.lists.indexOf(list)>=0)&&(!be||String(p.been)===be),hit=on&&q.every(function(w){return name.indexOf(' '+w)>=0});r.hidden=!hit;all+=on;n+=hit;});
 $('picks').hidden=true;$('found').hidden=false;who();$('none').hidden=n>0;$('none').innerHTML=q.length?D.none:be==='true'?'Nothing yet. Tap the circle once you’ve been.':'You’ve been to all of them.';count(all);rail();}
// A question, answered from the lists, best first: "date night with a patio".
function ask(){clearTimeout(soon);var q=$('q').value.trim(),mine=++turn;if(!q)return;var into=$('picks');if(az){az.innerHTML='';$('none').hidden=true;}else $('cities').hidden=true;$('found').hidden=true;into.hidden=false;into.innerHTML='<div class="none">'+SPIN+'Thinking</div>';scroll.scrollTop=0;
 fetch(D.base+'/ask?q='+encodeURIComponent(q)+'&city='+encodeURIComponent(D.city)+'&of='+(D.of||0)).then(function(r){if(!r.ok)throw 0;return r.text();}).catch(function(){return '<div class="none">That one got away from me. Try again?</div>';}).then(function(h){if(mine===turn)into.innerHTML=h;});}
function count(to){var els=document.querySelectorAll('.title em,.sm em'),from=+els[0].textContent.replace(/\D/g,''),t0=performance.now(),ms=calm?0:360;
 (function f(t){var k=ms?Math.min(1,Math.max(0,(t-t0)/ms)):1,v=Math.round(from+(to-from)*(1-Math.pow(1-k,3)));els.forEach(function(x){x.textContent=v.toLocaleString('en')});if(k<1)requestAnimationFrame(f);})(t0);}
function rail(){if(!az)return;var seen=rows().filter(function(r){return !r.hidden}),ls=[];seen.forEach(function(r){if(ls.indexOf(r.dataset.l)<0)ls.push(r.dataset.l)});var long=seen.length>LONG;
 az.innerHTML=long?ls.map(function(l){return '<span>'+esc(l)+'</span>'}).join(''):'';app.classList.toggle('long',long);here();}
function lit(l){[].forEach.call(az.children,function(x){x.classList.toggle('on',x.textContent===l)});}
function here(){if(!az||!az.children.length)return;var y=scroll.getBoundingClientRect().top+8,r=rows().find(function(r){return !r.hidden&&r.getBoundingClientRect().bottom>y});if(r)lit(r.dataset.l);}
// The alphabet: tap a letter or slide along it. The letters lean out around your finger.
function slide(ev){var k=[].slice.call(az.children),y0=az.getBoundingClientRect().top+k[0].offsetTop,h=k[0].offsetHeight,i=Math.max(0,Math.min(k.length-1,Math.floor((ev.clientY-y0)/h))),l=k[i].textContent,big=$('letter');
 var t=rows().find(function(r){return !r.hidden&&r.dataset.l===l});scroll.scrollTop+=t.getBoundingClientRect().top-scroll.getBoundingClientRect().top;lit(l);big.textContent=l;big.hidden=false;big.style.top=Math.max(70,ev.clientY-app.getBoundingClientRect().top-42)+'px';
 k.forEach(function(x,j){var d=(y0+h*(j+.5)-ev.clientY)/(h*2.4),g=calm?0:Math.exp(-d*d);x.style.transform='translateX('+(-22*g)+'px) scale('+(1+.7*g)+')';});}
if(az){az.addEventListener('pointerdown',function(ev){if(!az.children.length)return;held=true;ev.preventDefault();slide(ev);});document.addEventListener('pointermove',function(ev){if(held)slide(ev);});
 ['pointerup','pointercancel'].forEach(function(n){document.addEventListener(n,function(){if(!held)return;held=false;$('letter').hidden=true;[].forEach.call(az.children,function(x){x.style.transform=''});});});
 scroll.addEventListener('scroll',function(){document.querySelector('.top').classList.toggle('small',scroll.scrollTop>46);if(!held)here();},{passive:true});rail();}

// Shows what changed without losing your place.
function again(){return fetch(location.href).then(function(r){if(r.redirected){location.replace(r.url);throw 0;}return r.text();}).then(function(h){var d=new DOMParser().parseFromString(h,'text/html'),y=scroll?scroll.scrollTop:0;
 if(!scroll||!d.getElementById('scroll')){location.reload();return;}
 ['words','cities','who'].concat(D.city?['found']:[]).forEach(function(id){if($(id)&&d.getElementById(id))$(id).innerHTML=d.getElementById(id).innerHTML;});
 if(D.city){D.lists=[].slice.call(document.querySelectorAll('#words [data-list]')).map(function(b){return b.dataset.list}).filter(Boolean);if(D.lists.indexOf(list)<0)list='';mark();refit();}else if($('q').value.trim())look();scroll.scrollTop=y;});}
function mark(){document.querySelectorAll('#words button').forEach(function(b){var on=b.dataset.list===list;b.classList.toggle('on',on);if(on)b.parentNode.scrollLeft=b.offsetLeft-app.clientWidth/2+b.offsetWidth/2;});}
var turn=0,wait;function waitAsk(q){clearTimeout(soon);if(q.trim().length>3)soon=setTimeout(ask,900);}
var soon;function look(){var q=$('q').value.trim(),mine=++turn;$('picks').hidden=true;$('found').hidden=false;if(!q){$('found').innerHTML='';$('cities').hidden=false;return;}
 fetch(D.base+'/find?q='+encodeURIComponent(q)).then(function(r){if(!r.ok)throw 0;return r.text();}).then(function(h){if(mine!==turn)return;$('found').innerHTML=h;$('cities').hidden=true;if(!$('found').querySelector('.row,a'))waitAsk(q);}).catch(function(){});}
if($('q')){$('q').addEventListener('input',function(){clearTimeout(soon);if(D.city){turn++;scroll.scrollTop=0;refit();if(!rows().some(function(r){return !r.hidden}))waitAsk(this.value);}else{clearTimeout(wait);wait=setTimeout(look,120);}});$('q').addEventListener('keydown',function(ev){if(ev.key!=='Enter')return;if(this.value.trim().split(/\s+/).length<3&&(D.city?rows().some(function(r){return !r.hidden}):document.querySelector('#found .row,#found a')))this.blur();else ask();});}

// Been, or want to try: the circle on each place. With a filter on, the place leaves after a moment.
function been(b){var r=b.closest('.row'),p=data(r);p.been=!p.been;function paint(){r.dataset.p=JSON.stringify(p);r.p=p;b.setAttribute('aria-pressed',p.been);}paint();if(be)setTimeout(refit,450);
 post('/place/'+p.id+'/been',{been:p.been?1:''}).catch(function(){p.been=!p.been;paint();if(be)refit();trouble();});}

// Who sees a list: this city, or the one list you're looking at.
function seen(){return D.shared.indexOf('')>=0?'':D.shared.indexOf(list)>=0?list:null;}
function who(){var b=$('who');if(b)b.textContent=seen()===null?'Only you':'Friends see it';}
function seenSheet(){var l=D.shared.indexOf('')>=0?'':list,on=seen()!==null;show('<h1>Who sees '+esc(l||D.city)+'?</h1><p class="det">Friends are people you’ve sent a rec to, or had one from. They never see your notes.</p><div class="pick" style="margin-top:12px">'+opt('data-see','Only you',!on)+opt('data-see','Friends',on)+'</div>');sheet.dataset.of=l;}
// Saving from a friend: one place, or all that's showing.
function save(rs){post('/save',{ids:rs.map(function(r){return data(r).id}).join(' ')}).then(function(x){rs.forEach(function(r){var p=data(r);p.saved=true;r.dataset.p=JSON.stringify(p);r.p=p;r.querySelector('.save').setAttribute('aria-pressed',true);});
 toast(x.n?'Saved to My Lists':'Already in My Lists',x.n?function(){post('/undo',{batch:x.batch}).then(function(){location.reload()}).catch(trouble)}:null);}).catch(trouble);}

// The sheets.
function show(h){sheet.innerHTML=h;if(!sheet.open)sheet.showModal();sheet.scrollTop=0;}
function opt(attr,t,on,sub,shown){return '<button class="opt" '+attr+'="'+esc(t)+'"><span class="grow">'+esc(shown||t)+'</span>'+(sub?'<span class="where">'+esc(sub)+'</span>':'')+(on?TICK:'')+'</button>';}
function typed(what,label){return '<form class="opt new" data-form="'+what+'"><input name="v" class="grow" placeholder="'+label+'" aria-label="'+label+'" autocomplete="off" maxlength="60" required><button aria-label="'+label+'">'+ADD+'</button></form>';}
function theirSheet(){var p=open;show('<h1 class="p">'+esc(p.name)+'</h1><p class="det">'+esc(p.city)+'</p>'+(p.note?'<p class="q">“'+esc(p.note)+'”</p>':'')+'<p class="by"><i class="face">'+esc(p.who[0].toUpperCase())+'</i>'+(p.id[0]==='r'?esc(p.who)+' vouched for it':'From '+esc(p.who)+'’s lists')+'</p><button class="btn" data-do="save"'+(p.saved?' disabled':'')+'>'+(p.saved?'In My Lists':'Save to My Lists')+'</button><div class="two"><a class="quiet" href="'+esc(p.maps)+'" target="_blank" rel="noopener">Google Maps</a></div>');}
function placeSheet(){var p=open;if(p.who)return theirSheet();show('<h1 class="p">'+esc(p.name)+'</h1><button class="det" data-do="where">'+esc(p.city||'Which city?')+'</button>'+(p.note?'<p class="q">“'+esc(p.note)+'”</p>':'')+(p.friends.length?'<p class="by"><i class="face">'+esc(p.friends[0][0].toUpperCase())+'</i>'+esc(p.friends.slice(0,3).join(', '))+' vouched for it</p>':p.from?'<p class="by">From '+esc(p.from)+'</p>':'')+(p.lists.length?'<div class="in">'+p.lists.map(function(l){return '<button data-tolist="'+esc(l)+'">'+esc(l)+'</button>'}).join('')+'</div>':'')+
 '<button class="btn" data-do="who">Vouch for it</button><div class="two"><button class="quiet" data-do="move">'+(p.lists.length?'Move':'Add to a list')+'</button>'+'<button class="quiet" data-do="remove">Remove</button><a class="quiet" href="'+esc(p.maps)+'" target="_blank" rel="noopener">Google Maps</a></div>');}
function whoSheet(){show('<h1>Who’s '+esc(open.name)+' for?</h1><input class="words2" id="tip" value="'+esc(open.note)+'" placeholder="In your words" aria-label="In your words" autocomplete="off" maxlength="500"><div class="pick" style="margin-top:8px">'+D.friends.map(function(n){return opt('data-to',n)}).join('')+'</div>'+typed('to',D.friends.length?'Someone else':'Their name'));}
function moveSheet(){var ls=D.lists||open.lists;show('<h1>Where does '+esc(open.name)+' go?</h1><div class="pick">'+ls.map(function(l){return opt('data-into',l,open.lists.indexOf(l)>=0)}).join('')+'</div>'+typed('into','New list'));}
function whereSheet(){show('<h1>'+(open?'Where is '+esc(open.name)+'?':'Where are these?')+'</h1><form data-form="in"><input class="words2" name="v" id="town" placeholder="City" aria-label="City" autocomplete="off" autocorrect="off" maxlength="60"></form><div class="pick" id="towns"></div>');towns('');}
// Real cities as you type, the ones you already have first. What you typed is offered only when there's no such city.
var asked=0;function towns(v){var mine=++asked,q=plain(v).trim(),own=D.cities.filter(function(c){return !q||plain(c).indexOf(q)===0}).map(function(c){return [c,c,'']});
 return (q.length<2?Promise.resolve([]):fetch(D.base+'/cities?q='+encodeURIComponent(v)).then(function(r){return r.ok?r.json():[];})).catch(function(){return [];}).then(function(all){if(mine!==asked||!$('towns'))return null;
  all=own.concat(all.filter(function(c){return D.cities.indexOf(c[0])<0}));if(!all.length&&q.length>1)all=[[v.trim(),'','']];
  $('towns').innerHTML=all.map(function(c){return opt('data-in',c[0],false,c[2],c[1])}).join('');$('towns').scrollTop=0;return all;});}
sheet.addEventListener('input',function(ev){if(ev.target.id==='town')towns(ev.target.value);});
var act={
 to:function(n){var tip=$('tip').value;sheet.querySelectorAll('button').forEach(function(b){b.disabled=true});post('/place/'+open.id+'/vouch',{to:n,note:tip}).then(function(){location.href=D.chat;}).catch(function(){sheet.close();trouble();});},
 into:function(l){post('/place/'+open.id+'/move',{to:l}).then(function(){sheet.close();return again();}).then(function(){toast('Moved to '+l);}).catch(trouble);},
 'in':function(c){post(open?'/place/'+open.id+'/city':'/city',{city:c}).then(function(r){sheet.close();if(open)return again().then(function(){toast('Added to '+r.city)});later({t:'Added to '+r.city});location.replace(D.base+'?city='+encodeURIComponent(r.city));}).catch(function(x){if(x!==0)trouble();});},
 remove:function(){var id=open.id;post('/place/'+id+'/remove',{}).then(function(){sheet.close();toast('Removed',function(){post('/place/'+id+'/remove',{undo:1}).then(function(){location.reload()}).catch(trouble)});return again();}).catch(function(){});},
 save:function(){sheet.close();save([opened]);},saveall:function(){save(rows().filter(function(r){return !r.hidden&&!data(r).saved}));},seen:seenSheet,
 who:whoSheet,move:moveSheet,where:whereSheet};
document.addEventListener('click',function(ev){var t=ev.target,b=t.closest('button,a');if(t.tagName==='DIALOG'&&ev.detail){if(ev.clientY<t.getBoundingClientRect().top)t.close();return;}if(!b)return;var d=b.dataset;
 if('add'in d){$('say').hidden=true;$('add').showModal();$('add').querySelector('textarea').focus();}
 else if('list'in d){list=d.list;mark();scroll.scrollTop=0;refit();}
 else if('open'in d){opened=b.closest('.row');open=data(opened);placeSheet();}
 else if('been'in d)been(b);else if('save'in d){if(b.getAttribute('aria-pressed')!=='true')save([b.closest('.row')]);}
 else if(d.see){var l=sheet.dataset.of,yes=d.see==='Friends';post('/share',{city:D.city,list:l,yes:yes?1:''}).then(function(){D.shared=D.shared.filter(function(x){return x!==l});if(yes)D.shared.push(l);who();sheet.close();toast(yes?'Friends see '+(l||D.city):'Only you see '+(l||D.city));}).catch(trouble);}
 else if(d.beenIs){be=be===d.beenIs?'':d.beenIs;document.querySelectorAll('.been button').forEach(function(x){x.setAttribute('aria-pressed',x.dataset.beenIs===be)});scroll.scrollTop=0;refit();}
 else if(b.id==='where'){open=null;whereSheet();}
 else if(d['do'])act[d['do']]();else if(d.to)act.to(d.to);else if(d.into)act.into(d.into);else if(d['in'])act['in'](d['in']);
 else if(d.tolist){sheet.close();if(D.city&&(D.lists||[]).indexOf(d.tolist)>=0){list=d.tolist;mark();scroll.scrollTop=0;refit();}else{sessionStorage.setItem('list',d.tolist);location.href=D.base+'?city='+encodeURIComponent(open.city||'-');}}
 else if(b.matches('.cities a')){sessionStorage.setItem('from',b.querySelector('span').textContent);b.querySelector('span').style.viewTransitionName='title';}});
document.addEventListener('submit',function(ev){ev.preventDefault();var f=ev.target;if(f.dataset.form){var v=f.elements.v.value.trim();if(v&&f.dataset.form==='in'){towns(v).then(function(all){if(all&&all.length)act['in'](all[0][0]);});return;}if(v)act[f.dataset.form](v);return;}
 if(f.elements.text.value.trim())bring([]);});

// Adding a list: what's in the box, and any photos or files.
function bring(files){var f=$('addform'),b=f.querySelector('.btn'),say=$('say');if(b.disabled)return;b.disabled=$('files').disabled=true;b.classList.add('busy');b.innerHTML=SPIN+'Reading it';say.hidden=true;if(document.activeElement)document.activeElement.blur();
 var slow=setTimeout(function(){say.textContent='A long list takes a few seconds.';say.hidden=false;},4000);
 function stop(t){clearTimeout(slow);b.classList.remove('busy');b.disabled=$('files').disabled=false;b.textContent='Add';$('files').value='';say.textContent=t;say.hidden=false;}
 Promise.all(files.map(shrink)).then(function(parts){var d=new FormData();d.append('text',f.elements.text.value);d.append('called',f.elements.called.value);d.append('city',D.city);[].concat.apply([],parts).forEach(function(x){d.append('files',x,x.name)});
  return fetch(D.base+'/paste',{method:'POST',body:d});}).then(function(r){if(!r.ok)throw 0;return r.json();}).then(function(r){if(r.say)return stop(r.say);later({t:r.done,batch:r.batch,ask:r.ask&&r.city==='-'});location.href=D.base+(r.city?'?city='+encodeURIComponent(r.city):'');}).catch(function(){stop('That one got away from me. Try again?');});}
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
(function(){var s=sessionStorage.getItem('said'),l=sessionStorage.getItem('list'),title=document.querySelector('.title span');sessionStorage.removeItem('said');sessionStorage.removeItem('list');
 if(title)title.style.viewTransitionName='title';else{var from=sessionStorage.getItem('from');document.querySelectorAll('#cities span').forEach(function(x){if(x.textContent===from)x.style.viewTransitionName='title'});setTimeout(function(){document.querySelectorAll('#cities span').forEach(function(x){x.style.viewTransitionName=''})},700);}
 if(l&&D.city&&D.lists.indexOf(l)>=0){list=l;mark();refit();}
 if(s){s=JSON.parse(s);toast(s.t,s.batch&&s.t.indexOf('Added')===0?function(){post('/undo',{batch:s.batch}).then(function(){location.replace(D.base)}).catch(trouble)}:null);if(s.ask){open=null;whereSheet();}}})();
// Shared to Vouch from another app: it's in the box, ready to add.
(function(){var q=new URLSearchParams(location.search),t=['title','add','link'].map(function(k){return q.get(k)}).filter(Boolean).join('\n');if(!q.has('add')&&!q.has('link'))return;
 history.replaceState(null,'',D.base);$('add').showModal();$('addform').elements.text.value=t;if(/goo\.gl|google\./.test(t))bring([]);})();
window.addEventListener('pageshow',function(ev){if(ev.persisted){document.querySelectorAll('dialog[open]').forEach(function(x){x.close()});location.reload();}});
"""
