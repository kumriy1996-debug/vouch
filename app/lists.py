"""My Lists: the places people already keep in their notes, brought into Vouch by pasting them.

Imported as they are: no Google lookup, and nothing is lost. Their own headings become the lists. Only places
without a heading are sorted by Claude, into plain kinds like Restaurants. If it isn't sure, a place is just in the city.
Saved is not vouched: nothing here counts as a rec until they vouch for it, which goes through the chat as always.

/app/u/<token>/lists            every city
/app/u/<token>/lists?city=Paris the places there, A to Z (city=- is the ones Vouch doesn't know the city of)
"""

import json
import re
import secrets
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import db, pages, services, webapp

e = pages.e
MAX_LINES = 1000
CHUNK = 50  # lines Claude reads at a time, side by side, so a long list doesn't take minutes
NOWHERE = "-"
LONG = 40  # from here on, a city gets the alphabet

HELLO = "Bring the lists you already have."
QUIET = "Your friends don’t see them."
NO_PLACES = "I don’t see any places in that."
TOO_LONG = "That’s a lot, even for me. Paste it in two halves."
TROUBLE = "That one got away from me. Try again?"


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


def read(text, cities=()):
    """A pasted list as places: name, note, city ("" if it doesn't say) and lists. cities: ones they already have."""
    lines = [l.strip()[:300].replace("|", "/") for l in text.splitlines() if _bare(l)]
    starts = range(0, len(lines), CHUNK)
    numbered = lambda a: "\n".join(f"{n}. {lines[n]}" for n in range(a, min(a + CHUNK, len(lines))))
    with ThreadPoolExecutor(max_workers=6) as pool:
        said = "\n".join(pool.map(lambda a: services.sort_lines(numbered(a), "\n".join(lines[max(0, a - 5):a])), starts))
    answers = {}
    for row in said.splitlines():
        n, _, rest = row.partition("|")
        if n.strip().isdecimal() and rest:
            answers.setdefault(int(n), []).append([p.strip() for p in rest.split("|")] + [""] * 5)
    known = {_bare(c): c for c in cities}
    out, city, heading, fresh = [], "", "", False
    for n, line in enumerate(lines):
        for what, a, b, c, d, *_ in answers.get(n) or [["place", "", "", "", "", ""]]:  # Claude missed a line: keep it as it is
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
            kind = c if sure and c in services.KINDS else ""
            there = known.get(_bare(d)) or (d if _bare(d) in _bare(line) else "") if d else ""
            out.append({"name": name[:120], "note": note[:300], "city": there or city, "lists": [heading or kind] if heading or kind else []})
    return out


def add(phone, text):
    """Saves a pasted list. Returns the batch, for undo, and the places in it."""
    batch, mine = secrets.token_urlsafe(6), all_places(phone)
    places = read(text, list(dict.fromkeys(p["city"] for p in mine if p["city"])))
    have = {(p["city"], _bare(p["name"])): p for p in mine}
    names = {(p["city"], _bare(l)): l for p in mine for l in p["lists"]}  # "coffee" joins their "Coffee"
    for p in places:
        p["lists"] = [names.setdefault((p["city"], _bare(l)), l) for l in p["lists"]]
        old = have.get((p["city"], _bare(p["name"])))
        if old:  # already there: only what's new about it
            old["lists"] += [l for l in p["lists"] if l not in old["lists"]]
            old["note"] = old["note"] or p["note"]
            db.x("UPDATE saved_places SET lists=?, note=? WHERE id=?", (json.dumps(old["lists"]), old["note"], old["id"]))
            continue
        p["id"] = db.x("INSERT INTO saved_places (owner, city, name, note, lists, batch, created_at) VALUES (?,?,?,?,?,?,?)",
                       (phone, p["city"], p["name"], p["note"], json.dumps(p["lists"]), batch, db.iso()))
        have[(p["city"], _bare(p["name"]))] = p
    return batch, places


def paste(u, text):
    """What the page needs after a paste: where to go, or what to say if it didn't work."""
    lines = [l for l in text.splitlines() if _bare(l)]
    if len(lines) > MAX_LINES:
        return {"say": TOO_LONG}
    if not lines:
        return {"say": NO_PLACES}
    try:
        batch, places = add(u["phone"], text)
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
.cities{padding:4px 24px 120px}.cities a{display:flex;flex-wrap:wrap;align-items:baseline;padding:15px 0;font-size:22px;border-bottom:.5px solid var(--edge)}.cities a:last-child{border:0}.cities em{margin-left:auto;font-size:17px}.cities small{width:100%;margin-top:2px;font:400 15px/1.3 -apple-system,Geist,sans-serif;letter-spacing:-.01em;color:var(--grey)}
.cities.near{padding-bottom:8px}.cities span,.title span{display:inline-block;overflow-wrap:anywhere}
.title{padding:2px 24px 12px;font-size:29px}.title em{margin-left:.35em}
.row{width:100%;display:flex;align-items:center;gap:14px;min-height:52px;padding:7px 24px;font-weight:500;line-height:1.3}.row small{display:block;font-size:15px;font-weight:400;color:var(--grey)}.grow{flex:1;overflow-wrap:anywhere}
.names{padding-bottom:170px}.long .names{padding-right:20px}
.seal{width:22px;height:22px;border-radius:50%;background:var(--mark);color:var(--on-mark);display:grid;place-items:center;flex:none}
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
.btn{display:grid;place-items:center;width:100%;height:54px;border-radius:27px;background:var(--ink);color:var(--on-ink);font-weight:600}.btn:disabled{opacity:.5}
.quiet{min-height:48px;display:grid;place-items:center;font-size:16px;color:var(--grey)}
dialog{width:100%;max-width:480px;max-height:calc(92dvh - var(--kb));margin:auto auto var(--kb);border:0;border-radius:32px 32px 0 0;padding:32px 24px calc(env(safe-area-inset-bottom) + 14px);background:var(--card);color:var(--ink);overscroll-behavior:contain}dialog[open]{animation:up .4s cubic-bezier(.2,.85,.25,1)}@keyframes up{from{transform:translateY(100%)}}dialog::backdrop{background:rgba(0,0,0,.5)}
dialog h1{font-size:25px;margin-bottom:16px;overflow-wrap:anywhere}dialog h1.p{font-size:29px;margin:0}dialog .btn{margin:16px 0 8px}
.det{color:var(--grey);margin-top:5px}.q{font:400 19px/1.35 var(--serif);margin-top:18px}.in{display:flex;flex-wrap:wrap;gap:0 18px;margin-top:10px}.in button{min-height:44px;font-size:16px;color:var(--grey)}.two{display:flex;justify-content:center;gap:26px}
textarea{display:block;width:100%;height:min(40dvh,calc(100dvh - var(--kb) - 240px));padding:16px;border-radius:18px;background:var(--fill);resize:none;line-height:1.45}.say{color:var(--grey);font-size:15px;margin-top:12px}
.opt{width:100%;min-height:54px;display:flex;align-items:center;gap:14px;font-weight:500}.opt input{flex:1;height:48px;font-weight:500}.opt.new button{width:44px;height:44px;margin-right:-13px;display:grid;place-items:center}.pick{max-height:42dvh;overflow-y:auto}
.words2{width:100%;height:50px;padding:0 16px;border-radius:16px;background:var(--fill)}
#toast{position:absolute;z-index:5;left:50%;transform:translateX(-50%);white-space:nowrap;bottom:calc(env(safe-area-inset-bottom) + 146px);padding:0 18px;height:42px;display:flex;align-items:center;gap:16px;border-radius:21px;background:var(--mark);color:var(--on-mark);font-size:15px;font-weight:500}#toast button{height:42px;font-weight:600}
@view-transition{navigation:auto}::view-transition-group(title){animation-duration:.38s;animation-timing-function:cubic-bezier(.3,.9,.25,1)}
@media(prefers-reduced-motion:reduce){*,::view-transition-group(*),::view-transition-old(*),::view-transition-new(*){animation:none!important;transition:none!important}}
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
        return big("a", city, len(places), attrs=f'href="{e(pages.link(base, city=city))}"')
    lists = {l for p in places for l in p["lists"]}
    return big("a", lists.pop() if len(lists) == 1 else "Somewhere", len(places), "Which city?", f'href="{e(pages.link(base, city=NOWHERE))}"')


def row(p, vouched, sub=""):
    """One place. Everything its sheet shows travels with it, so opening one never waits."""
    data = {"id": p["id"], "name": p["name"], "note": p["note"] or "", "city": p["city"], "lists": p["lists"], "maps": services.maps_search(f"{p['name']} {p['city']}".strip())}
    letter = _key(p["name"])[:1].upper()
    small = f"<small>{e(sub or p['note'])}</small>" if sub or p["note"] else ""
    seal = f'<span class="seal" role="img" aria-label="You vouched for it">{pages.CHECK}</span>' if vouched(p) else ""
    return f'<button class="row" data-l="{e(letter) if letter.isalpha() else "#"}" data-p="{e(json.dumps(data))}"><span class="grow">{e(p["name"])}{small}</span>{seal}</button>'


def lists_page(u, city=""):
    phone, chat = u["phone"], f"/app/u/{u['token']}"
    base, everything = chat + "/lists", all_places(phone)
    by_city = {}
    for p in everything:
        by_city.setdefault(p["city"], []).append(p)
    order = sorted(by_city, key=lambda c: (c != "", -len(by_city[c]), c))  # the ones waiting for a city come first
    data = {"base": base, "chat": chat, "city": city, "cities": [c for c in order if c], "friends": webapp.friends_of(phone)[:6]}
    if city:
        places = by_city.get("" if city == NOWHERE else city)
        if not places:
            return None
        vouched, counts = vouched_for(phone), Counter(l for p in places for l in p["lists"])
        name = "Somewhere" if city == NOWHERE else city
        words = "".join(f'<button data-list="{e(l)}">{e(l)}</button>' for l, _ in counts.most_common())
        ask = '<button class="quiet" id="where">Which city?</button>' if city == NOWHERE else ""
        body = f"""<div class="top"><a class="back" href="{base}" aria-label="Back to every city">{pages.BACK}</a><div class="sm">{e(name)}<em>{len(places):,}</em></div></div>
<div class="scroll" id="scroll"><div class="title">{big("div", name, len(places))}{ask}</div><div class="names" id="found">{"".join(row(p, vouched) for p in places)}</div><div class="none" id="none" hidden>Nothing by that name.</div></div>
<div class="az" id="az" aria-hidden="true"></div>
<div class="dock"><div class="words" id="words">{f'<button class="on" data-list="">All</button>{words}' if words else ""}</div>{_bar("Search places", "")}</div>"""
        return shell(name, body, {**data, "lists": [l for l, _ in counts.most_common()]})
    tabs = f'<div class="top"><a class="back" href="{chat}" aria-label="Back to your chat">{pages.BACK}</a><a href="{chat}/recs">Vouched</a><a href="{chat}/recs/received">Received</a><a class="on" href="{base}">My Lists</a></div>'
    if not everything:
        return shell("My Lists", tabs + f'<div class="hello"><h1>{HELLO}</h1><p>{QUIET}</p></div><div class="foot"><button class="btn" data-add>Add a list</button></div>', data)
    cities = "".join(city_link(base, c, by_city[c]) for c in order)
    add_button = f'<button data-add aria-label="Add a list">{ADD}</button>'
    return shell("My Lists", tabs + f'<div class="scroll" id="scroll"><div id="found"></div><div class="cities" id="cities">{cities}</div></div><div class="dock">{_bar("Place or city", add_button)}</div>', data)


def _bar(hint, button):
    return f'<div class="bar"><label>{pages.LENS}<input id="q" type="text" placeholder="{hint}" aria-label="{hint}" autocomplete="off" autocorrect="off" enterkeyhint="search"></label>{button}</div>'


def found(u, q):
    """Search from the front: cities by name, then places by name, in every city."""
    typed = services._plain(q).split()
    fits = lambda name: all(f" {w}" in f" {services._plain(name)}" for w in typed)
    everything, vouched = all_places(u["phone"]), vouched_for(u["phone"])
    counts = Counter(p["city"] for p in everything if p["city"] and fits(p["city"]))
    base = f"/app/u/{u['token']}/lists"
    cities = "".join(big("a", c, n, attrs=f'href="{e(pages.link(base, city=c))}"') for c, n in counts.most_common())
    rows = "".join(row(p, vouched, p["city"] or "Which city?") for p in [p for p in everything if fits(p["name"])][:LONG])
    return (f'<div class="cities near">{cities}</div>' if cities else "") + (f'<div class="names">{rows}</div>' if rows else "") or '<div class="none">Nothing by that name.</div>'


SHEETS = f"""<dialog id="add" aria-label="Add a list"><form id="addform"><h1>Add a list</h1><textarea name="text" aria-label="Your list" placeholder="Paste it here, from Notes or an AI chat."></textarea><p class="say" id="say" role="status" hidden></p><button class="btn">Add</button></form></dialog>
<dialog id="place"></dialog>"""

JS = f"var TICK={json.dumps(TICK)},ADD={json.dumps(ADD)},LONG={LONG};" + r"""
var $=function(id){return document.getElementById(id)},app=document.querySelector('.app'),scroll=$('scroll'),az=$('az'),sheet=$('place'),calm=matchMedia('(prefers-reduced-motion:reduce)').matches,list='',open=null,held=false;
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
 rows().forEach(function(r){var p=r.p||(r.p=data(r)),name=' '+plain(p.name),on=!list||p.lists.indexOf(list)>=0,hit=on&&q.every(function(w){return name.indexOf(' '+w)>=0});r.hidden=!hit;all+=on;n+=hit;});
 $('none').hidden=n>0;count(all);rail();}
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
 ['words','cities'].concat(D.city?['found']:[]).forEach(function(id){if($(id)&&d.getElementById(id))$(id).innerHTML=d.getElementById(id).innerHTML;});
 if(D.city){D.lists=[].slice.call(document.querySelectorAll('#words [data-list]')).map(function(b){return b.dataset.list}).filter(Boolean);if(D.lists.indexOf(list)<0)list='';mark();refit();}else if($('q').value.trim())look();scroll.scrollTop=y;});}
function mark(){document.querySelectorAll('#words button').forEach(function(b){var on=b.dataset.list===list;b.classList.toggle('on',on);if(on)b.parentNode.scrollLeft=b.offsetLeft-app.clientWidth/2+b.offsetWidth/2;});}
var turn=0,wait;function look(){var q=$('q').value.trim(),mine=++turn;if(!q){$('found').innerHTML='';$('cities').hidden=false;return;}
 fetch(D.base+'/find?q='+encodeURIComponent(q)).then(function(r){if(!r.ok)throw 0;return r.text();}).then(function(h){if(mine!==turn)return;$('found').innerHTML=h;$('cities').hidden=true;}).catch(function(){});}
if($('q')){$('q').addEventListener('input',function(){if(D.city){scroll.scrollTop=0;refit();}else{clearTimeout(wait);wait=setTimeout(look,120);}});$('q').addEventListener('keydown',function(ev){if(ev.key==='Enter')this.blur();});}

// The sheets.
function show(h){sheet.innerHTML=h;if(!sheet.open)sheet.showModal();sheet.scrollTop=0;}
function opt(attr,t,on){return '<button class="opt" '+attr+'="'+esc(t)+'"><span class="grow">'+esc(t)+'</span>'+(on?TICK:'')+'</button>';}
function typed(what,label){return '<form class="opt new" data-form="'+what+'"><input name="v" class="grow" placeholder="'+label+'" aria-label="'+label+'" autocomplete="off" maxlength="60" required><button aria-label="'+label+'">'+ADD+'</button></form>';}
function placeSheet(){var p=open;show('<h1 class="p">'+esc(p.name)+'</h1><p class="det">'+esc(p.city||'Somewhere')+'</p>'+(p.note?'<p class="q">“'+esc(p.note)+'”</p>':'')+(p.lists.length?'<div class="in">'+p.lists.map(function(l){return '<button data-tolist="'+esc(l)+'">'+esc(l)+'</button>'}).join('')+'</div>':'')+
 '<button class="btn" data-do="who">Vouch for it</button><div class="two"><button class="quiet" data-do="move">'+(p.lists.length?'Move':'Add to a list')+'</button>'+(p.city?'':'<button class="quiet" data-do="where">Which city?</button>')+'<button class="quiet" data-do="remove">Remove</button><a class="quiet" href="'+esc(p.maps)+'" target="_blank" rel="noopener">Google Maps</a></div>');}
function whoSheet(){show('<h1>Who’s '+esc(open.name)+' for?</h1><input class="words2" id="tip" value="'+esc(open.note)+'" placeholder="In your words" aria-label="In your words" autocomplete="off" maxlength="500"><div class="pick" style="margin-top:8px">'+D.friends.map(function(n){return opt('data-to',n)}).join('')+'</div>'+typed('to',D.friends.length?'Someone else':'Their name'));}
function moveSheet(){var ls=D.lists||open.lists;show('<h1>Where does '+esc(open.name)+' go?</h1><div class="pick">'+ls.map(function(l){return opt('data-into',l,open.lists.indexOf(l)>=0)}).join('')+'</div>'+typed('into','New list'));}
function whereSheet(){show('<h1>'+(open?'Where is '+esc(open.name)+'?':'Where are these?')+'</h1><div class="pick">'+D.cities.map(function(c){return opt('data-in',c)}).join('')+'</div>'+typed('in',D.cities.length?'Another city':'The city'));}
var act={
 to:function(n){var tip=$('tip').value;sheet.querySelectorAll('button').forEach(function(b){b.disabled=true});post('/place/'+open.id+'/vouch',{to:n,note:tip}).then(function(){location.href=D.chat;}).catch(function(){sheet.close();trouble();});},
 into:function(l){post('/place/'+open.id+'/move',{to:l}).then(function(){sheet.close();return again();}).then(function(){toast('Moved to '+l);}).catch(trouble);},
 'in':function(c){post(open?'/place/'+open.id+'/city':'/city',{city:c}).then(function(r){sheet.close();if(open)return again().then(function(){toast('Added to '+r.city)});later({t:'Added to '+r.city});location.replace(D.base+'?city='+encodeURIComponent(r.city));}).catch(function(x){if(x!==0)trouble();});},
 remove:function(){var id=open.id;post('/place/'+id+'/remove',{}).then(function(){sheet.close();toast('Removed',function(){post('/place/'+id+'/remove',{undo:1}).then(function(){location.reload()}).catch(trouble)});return again();}).catch(function(){});},
 who:whoSheet,move:moveSheet,where:whereSheet};
document.addEventListener('click',function(ev){var t=ev.target,b=t.closest('button,a');if(t.tagName==='DIALOG'&&ev.detail){if(ev.clientY<t.getBoundingClientRect().top)t.close();return;}if(!b)return;var d=b.dataset;
 if('add'in d){$('say').hidden=true;$('add').showModal();$('add').querySelector('textarea').focus();}
 else if('list'in d){list=d.list;mark();scroll.scrollTop=0;refit();}
 else if(d.p){open=data(b);placeSheet();}
 else if(b.id==='where'){open=null;whereSheet();}
 else if(d['do'])act[d['do']]();else if(d.to)act.to(d.to);else if(d.into)act.into(d.into);else if(d['in'])act['in'](d['in']);
 else if(d.tolist){sheet.close();if(D.city&&(D.lists||[]).indexOf(d.tolist)>=0){list=d.tolist;mark();scroll.scrollTop=0;refit();}else{sessionStorage.setItem('list',d.tolist);location.href=D.base+'?city='+encodeURIComponent(open.city||'-');}}
 else if(b.matches('.cities a')){sessionStorage.setItem('from',b.querySelector('span').textContent);b.querySelector('span').style.viewTransitionName='title';}});
document.addEventListener('submit',function(ev){ev.preventDefault();var f=ev.target;if(f.dataset.form){var v=f.elements.v.value.trim();if(v)act[f.dataset.form](v);return;}
 var b=f.querySelector('.btn'),say=$('say'),text=f.elements.text.value;if(!text.trim())return;b.disabled=true;b.textContent='Reading it';say.hidden=true;
 function stop(t){b.disabled=false;b.textContent='Add';say.textContent=t;say.hidden=false;}
 post('/paste',{text:text}).then(function(r){if(r.say)return stop(r.say);later({t:r.done,batch:r.batch,ask:r.ask&&r.city==='-'});location.href=D.base+(r.city?'?city='+encodeURIComponent(r.city):'');}).catch(function(){stop('That one got away from me. Try again?');});});

// What the last page left to say, and the name that travels between them.
(function(){var s=sessionStorage.getItem('said'),l=sessionStorage.getItem('list'),title=document.querySelector('.title span');sessionStorage.removeItem('said');sessionStorage.removeItem('list');
 if(title)title.style.viewTransitionName='title';else{var from=sessionStorage.getItem('from');document.querySelectorAll('#cities span').forEach(function(x){if(x.textContent===from)x.style.viewTransitionName='title'});setTimeout(function(){document.querySelectorAll('#cities span').forEach(function(x){x.style.viewTransitionName=''})},700);}
 if(l&&D.city&&D.lists.indexOf(l)>=0){list=l;mark();refit();}
 if(s){s=JSON.parse(s);toast(s.t,s.batch&&s.t.indexOf('Added')===0?function(){post('/undo',{batch:s.batch}).then(function(){location.replace(D.base)}).catch(trouble)}:null);if(s.ask){open=null;whereSheet();}}})();
window.addEventListener('pageshow',function(ev){if(ev.persisted){document.querySelectorAll('dialog[open]').forEach(function(x){x.close()});location.reload();}});
"""
