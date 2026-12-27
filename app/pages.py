"""Web pages, rendered on the server as plain HTML (no framework, no build step).

/me/<token>            Riya's page: what she vouched for (and a Received tab)
/me/<token>/received   What friends sent her
/l/<share_token>?city=&cat=  A read-only list she can share ("my New York restaurants")

Design rules live in BRIEF.md. Short version: black, white, grey, and marigold when a friend went; Inter; one primary button;
no summaries or stats sentences; people's words over ours.
"""

import html
import re
from collections import Counter, OrderedDict
from urllib.parse import urlencode

from . import db, services

CATEGORY_WORDS = [
    ("Restaurants", ("restaurant", "diner", "bistro", "pizz", "sushi", "steak", "food", "eatery", "oyster")),
    ("Nails", ("nail",)),
    ("Hair", ("hair", "salon", "barber")),
    ("Coffee", ("coffee", "cafe", "café", "bakery", "tea")),
    ("Bars", ("bar", "pub", "wine", "cocktail", "brewery", "lounge")),
    ("Fitness", ("gym", "fitness", "yoga", "pilates", "boxing", "climbing")),
    ("Spa", ("spa", "massage", "facial", "beauty", "skin")),
    ("Doctors", ("doctor", "dentist", "dental", "clinic", "medical", "physio", "dermatolog")),
    ("Shopping", ("store", "shop", "boutique", "market")),
    ("Hotels", ("hotel", "inn", "lodging")),
]
ALL_PLACES = "All places"
PAGE = 40  # rows at a time


def bucket(category, business=""):
    """Google's category first ("Gym"); the business name only as a fallback ("Barry's" is not a bar)."""
    for text in ((category or "").lower(), (business or "").lower()):
        for name, words in CATEGORY_WORDS:
            if text and any(w in text for w in words):
                return name
    return "Other"


def e(s):
    return html.escape(str(s or ""))


def first(name):
    return (name or "").split()[0] if name else ""


# ---------------------------------------------------------------- data

def vouched_items(phone):
    groups = OrderedDict()
    for r in db.q(f"SELECT * FROM recs WHERE sender=? AND {db.SENT} ORDER BY created_at DESC", (phone,)):
        key = r["place_id"] or r["business"].lower()
        g = groups.setdefault(key, {"name": r["business"], "area": r["area"], "city": r["city"] or "",
                                    "cat": bucket(r["category"], r["business"]), "went": [], "to": [], "photo": "", "link": r["maps_url"], "new": False,
                                    "words": [r["business"], r["area"], r["city"], r["category"]]})
        if r["recipient_name"] and first(r["recipient_name"]) not in g["to"]:
            g["to"].append(first(r["recipient_name"]))
        g["words"].append(r["recipient_name"])
        if r["answer"] in db.WENT:
            g["went"].append(r["recipient_name"] or "A friend")
        if r["photo_name"] and not g["photo"]:
            g["photo"] = r["id"]
    return list(groups.values())


def received_items(phone):
    out = []
    for r in db.q("SELECT recs.*, users.name AS sender_name FROM recs LEFT JOIN users ON users.phone = recs.sender "
                  "WHERE recipient=? ORDER BY created_at DESC", (phone,)):
        sender = first(r["sender_name"]) or "A friend"
        out.append({"name": r["business"], "area": r["area"], "city": r["city"] or "", "cat": bucket(r["category"], r["business"]),
                    "from": sender, "went": ["You"] if r["answer"] in db.WENT else [], "new": not r["opened_at"],
                    "photo": r["id"] if r["photo_name"] else "", "link": f"/r/{r['id']}",
                    "words": [r["business"], r["area"], r["city"], r["category"], r["sender_name"]]})
    return out


def apply_filters(items, city, cat, frm="", area=""):
    return [i for i in items if (city == ALL_PLACES or i["city"] == city) and (not cat or i["cat"] == cat)
            and (not area or i["area"] == area) and (not frm or i.get("from") == frm or frm in i.get("to", []))]


def search(items, q):
    """The places where every word typed starts a word of the name, the kind, where it is, or a friend's name."""
    plain = lambda t: " " + re.sub(r"[^\w&]+", " ", services._plain(t))
    typed = plain(q).split()
    if not typed:
        return items
    texts = ((i, plain(" ".join([i["cat"], *(w for w in i["words"] if w)]))) for i in items)
    return [i for i, text in texts if all(f" {w}" in text for w in typed)]


def cities_of(items):
    counts = {}
    for i in items:
        if i["city"]:
            counts[i["city"]] = counts.get(i["city"], 0) + 1
    return sorted(counts, key=lambda c: -counts[c]) + [ALL_PLACES]


def cats_of(items):
    counts = {}
    for i in items:
        counts[i["cat"]] = counts.get(i["cat"], 0) + 1
    return sorted(counts, key=lambda c: -counts[c])


# ---------------------------------------------------------------- html pieces

# Light or black, whichever the phone is set to. In black, white is kept for the main button; the rest is grey. Marigold (--went) means one thing: a friend went. Every color on every page comes from here.
BLACK = "--bg:#000;--chat:#000;--card:#1C1C1E;--inset:#2C2C2E;--menu:#2C2C2E;--field:#1C1C1E;--fill:#2C2C2E;--raised:#48484A;--line:#2C2C2E;--ink:#E5E5EA;--on-ink:#111;--mark:#3A3A3C;--on-mark:#E5E5EA;--title:600;--soft:#D1D1D6;--grey:#98989D;--face:#3A3A3C;--went:#FFBE3D;--on-went:#111"
THEME = """
:root{color-scheme:light dark;--bg:#FFF;--chat:#F5F5F7;--card:#FFF;--inset:#F5F5F7;--menu:#FFF;--field:#F5F5F7;--fill:#F2F2F4;--raised:#FFF;--line:#E5E5EA;--ink:#111;--on-ink:#FFF;--mark:#111;--on-mark:#FFF;--title:700;--soft:#3A3A3C;--grey:#6E6E73;--face:#E8E4DE;--went:#FFB92E;--on-went:#111}
@media (prefers-color-scheme:dark){:root{""" + BLACK + """}}
.seal.visited{background:var(--went);color:var(--on-went)}
"""


def bar_color(light="#FFFFFF"):
    """Blends the phone's status bar into the page."""
    return f'<meta name="theme-color" content="{light}" media="(prefers-color-scheme:light)"><meta name="theme-color" content="#000000" media="(prefers-color-scheme:dark)">'


CSS = THEME + """
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%;letter-spacing:-.006em}
a{color:var(--ink);text-decoration:none}button,select{font:inherit;color:var(--ink);cursor:pointer;-webkit-tap-highlight-color:transparent}button:active,a:active{opacity:.6}
.wrap{max-width:430px;margin:0 auto;min-height:100vh;display:flex;flex-direction:column;padding-bottom:110px}
.top{display:flex;align-items:center;justify-content:space-between;padding:22px 20px 0}
.brand{display:flex;align-items:center;gap:7px;font-size:16px;font-weight:var(--title);letter-spacing:-.02em}
.seal{color:var(--on-mark);width:22px;height:22px;border-radius:11px;background:var(--mark);display:flex;align-items:center;justify-content:center}
.av{width:32px;height:32px;border-radius:16px;background:var(--face);font-size:13px;font-weight:600;display:flex;align-items:center;justify-content:center;color:var(--ink)}
.seg{margin:20px 20px 0;padding:3px;background:var(--fill);border-radius:12px;display:grid;grid-auto-flow:column;grid-auto-columns:1fr}
.seg a{height:34px;border-radius:9px;font-size:14px;font-weight:500;color:var(--grey);display:flex;align-items:center;justify-content:center}
.seg a.on{background:var(--raised);box-shadow:0 1px 2px rgba(0,0,0,.08);font-weight:600;color:var(--ink)}
.city{margin:22px 20px 0;padding:0;border:none;background:none;align-self:flex-start;text-align:left;display:inline-flex;align-items:center;gap:8px;font-size:34px;font-weight:var(--title);letter-spacing:-.035em;line-height:1.1}
.find{margin:16px 20px 0;height:40px;border-radius:12px;background:var(--fill);color:var(--grey);display:flex;align-items:center;gap:8px;padding:0 12px}
.find input{flex-grow:1;min-width:0;height:100%;border:none;background:none;outline:none;font:400 16px Inter,-apple-system,sans-serif;color:var(--ink);-webkit-appearance:none;appearance:none}.find input::placeholder{color:var(--grey)}
.find input::-webkit-search-cancel-button{-webkit-appearance:none;width:16px;height:16px;background:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Ccircle cx='8' cy='8' r='8' fill='%238E8E93'/%3E%3Cpath d='m5.5 5.5 5 5m0-5-5 5' stroke='%23FFF' stroke-width='1.6' stroke-linecap='round'/%3E%3C/svg%3E")}
.chips{display:flex;gap:6px;padding:12px 20px 0;flex-wrap:wrap}
.chip{flex-shrink:0;border:none;height:34px;padding:0 12px;border-radius:17px;background:var(--fill);font-size:13px;font-weight:500;display:flex;align-items:center}
.chip.on{background:var(--mark);color:var(--on-mark);font-weight:600}
.chip svg{margin-left:6px}.chip.icon svg{margin:0}.chip.icon{width:34px;padding:0;justify-content:center}
.list{padding:14px 20px 0}
.row{display:flex;align-items:center;gap:14px;padding:8px 0}
.tile{width:52px;height:52px;border-radius:12px;background:var(--fill);flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:18px;font-weight:600;color:var(--soft);object-fit:cover}
.name{font-size:16px;font-weight:600;letter-spacing:-.01em}.sub{font-size:13px;color:var(--grey);margin-top:2px}
.grow{flex-grow:1;min-width:0}
.faces{display:flex;align-items:center;flex-shrink:0;margin-right:-2px}.face{background:var(--went);color:var(--on-went);width:24px;height:24px;border-radius:14px;border:2px solid var(--bg);box-sizing:content-box;font-size:11px;font-weight:600;display:flex;align-items:center;justify-content:center;margin-left:-9px}.face:first-child{margin-left:0}
.more{font-size:13px;font-weight:500;color:var(--grey);margin-left:5px}
.dot{width:9px;height:9px;border-radius:5px;background:var(--ink);margin:0 6px}
.empty{padding:40px 0;text-align:center;font-size:15px;color:var(--grey)}
.bar{position:fixed;left:0;right:0;bottom:0;background:linear-gradient(transparent,var(--bg) 24px);padding-top:16px}
.bar div{max-width:430px;margin:0 auto;display:flex;gap:10px;padding:14px 20px 30px}
.btn{flex-grow:1;height:50px;border-radius:25px;border:none;background:var(--ink);color:var(--on-ink);font:600 16px Inter,-apple-system,sans-serif;cursor:pointer;-webkit-tap-highlight-color:transparent}button:active,a:active{opacity:.6}
.toast{position:fixed;left:50%;bottom:110px;transform:translateX(-50%);width:calc(min(430px,100%) - 40px);background:var(--ink);color:var(--on-ink);border-radius:14px;padding:12px 14px;font-size:14px;font-weight:600;display:none}
.toast small{display:block;font-weight:400;opacity:.7;font-size:13px;margin-top:2px}
h1.list-title{margin:28px 20px 0;font-size:34px;font-weight:var(--title);letter-spacing:-.035em;line-height:1.1}
.by{margin:10px 20px 0;font-size:15px;color:var(--grey)}
dialog{background:var(--card);width:100%;max-width:480px;margin:auto auto 0;border:none;border-radius:32px 32px 0 0;padding:20px 24px calc(env(safe-area-inset-bottom) + 24px);color:var(--ink)}
dialog::backdrop{background:rgba(0,0,0,.28)}
dialog label{display:flex;align-items:center;justify-content:space-between;height:58px;gap:20px}
dialog input{border:none;background:none;outline:none;font:400 16px Inter,-apple-system,sans-serif;color:var(--ink);text-align:right;min-width:0;height:44px}dialog input::placeholder{color:var(--grey)}
dialog select{border:none;background:none;color:var(--grey);text-align:right;text-align-last:right;direction:rtl;height:44px;min-width:0;max-width:65%;padding:0 18px 0 0;-webkit-appearance:none;appearance:none;background:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='8' height='14' fill='none' stroke='%23A9A9AE' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m1 1 6 6-6 6'/%3E%3C/svg%3E") no-repeat right center}
dialog select:focus{outline:none;color:var(--ink)}
dialog .btn{width:100%;margin-top:18px}
"""

CHECK = '<svg width="11" height="11" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8.5 6.5 12 13 4.5"/></svg>'
CHEVRON = '<svg width="14" height="9" viewBox="0 0 14 9" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m1.5 1.5 5.5 5.5 5.5-5.5"/></svg>'
BACK = '<svg width="10" height="17" viewBox="0 0 12 20" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 2 2 10l8 8"/></svg>'
LENS = '<svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><circle cx="6.8" cy="6.8" r="5"/><path d="m10.6 10.6 3.9 3.9"/></svg>'
CROSS = '<svg width="9" height="9" viewBox="0 0 10 10" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m1.5 1.5 7 7m0-7-7 7"/></svg>'
SLIDERS = '<svg width="16" height="14" viewBox="0 0 16 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M1 3h9M13 3h2M1 11h3M7 11h8"/><circle cx="11.5" cy="3" r="1.8"/><circle cx="5.5" cy="11" r="1.8"/></svg>'


def page(title, body):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title>
<meta property="og:title" content="{e(title)}"><meta property="og:site_name" content="Vouch">{bar_color()}
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:opsz,wght@14..32,400..700&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><div class="wrap">{body}</div></body></html>"""


def tile(item):
    letter = e((item["name"] or "?")[0].upper())
    if item["photo"]:  # the letter takes over if Google no longer has the photo
        return f'<img class="tile" src="/photo/{e(item["photo"])}?small=1" alt="" loading="lazy" data-letter="{letter}" onerror="this.outerHTML=`<div class=tile>${{this.dataset.letter}}</div>`">'
    return f'<div class="tile">{letter}</div>'


def link(base, **params):
    params = {k: v for k, v in params.items() if v}
    return base + ("?" + urlencode(params) if params else "")


def pick(name, label, options, chosen, every=""):
    """One line of the filter sheet. The phone's own picker does the rest."""
    opts = (f'<option value="">{every}</option>' if every else "") + "".join(
        f'<option{" selected" if o == chosen else ""}>{e(o)}</option>' for o in options)
    return f'<label>{label}<select name="{name}">{opts}</select></label>'


def friends_in(items):
    return sorted({n for i in items for n in i.get("to", [i.get("from")]) if n})


def top_html(items, city, area, cat, frm, q, base, received):
    """The city, the kinds of place, the friend if one is picked, and the filter sheet behind the icon."""
    everywhere, items = items, apply_filters(items, city, "", area=area)  # only offer what's there
    cats = [c for c in cats_of(apply_filters(items, ALL_PLACES, "", frm)) if c != "Other"]
    areas = sorted({i["area"] for i in everywhere if i["area"] and city in (i["city"], ALL_PLACES)})
    if len(cats) < 2 and not cat:
        cats = []
    fit = 3 if frm else 4  # one line; the rest are in the sheet
    shown = cats[:fit] if not cat or cat in cats[:fit] else cats[:fit - 1] + [cat]
    to = lambda **change: e(link(base, **{**dict(city=city, area=area, cat=cat, q=q, **{"from": frm}), **change}))
    chips = f'<a class="chip on" href="{to(**{"from": ""})}" aria-label="Everyone, not only {e(frm)}">{e(frm)}{CROSS}</a>' if frm else ""
    chips += "".join(f'<a class="chip{" on" if c == cat else ""}" href="{to(cat="" if c == cat else c)}">{e(c)}</a>' for c in shown)
    friends = "".join(f'<option value="{e(n)}">' for n in friends_in(items))
    sheet = f"""<dialog id="filter" aria-label="Filter" onclick="if(event.target===this)this.close()"><form action="{e(base)}"><input type="hidden" name="q" value="{e(q)}">
{pick("city", "City", cities_of(everywhere), city)}{pick("area", "Neighborhood", areas, area, "All")}{pick("cat", "Type", cats, cat, "All")}
<label>{"From" if received else "Sent to"}<input name="from" value="{e(frm)}" placeholder="Everyone" list="friends" autocomplete="off"></label><datalist id="friends">{friends}</datalist>
<button class="btn">Show</button></form></dialog>"""
    return f"""<div class="chips">{chips}<button class="chip icon" onclick="filter.showModal()" aria-label="Filter">{SLIDERS}</button></div>{sheet}"""


def settle(items, city, area, cat, frm):
    """What to show, dropping any filter that would leave the page empty: that looks like lost recs.
    At first that's everything, so the list matches the count on the tab; the city's name only if they're all in one."""
    cities = cities_of(items)
    if city not in cities:
        city = cities[0] if len(cities) == 2 and all(i["city"] for i in items) else ALL_PLACES
    area = area if apply_filters(items, city, "", area=area) else ""
    cat = cat if apply_filters(items, city, cat, area=area) else ""
    typed = frm.strip().lower()  # the friend's name is typed, so "sim" is Simone
    frm = next((n for n in friends_in(items) if typed and n.lower().startswith(typed)), "")
    return city, area, cat, frm if apply_filters(items, city, cat, frm, area) else ""


def spot(item, city):
    return ", ".join(dict.fromkeys(x for x in (item["area"], item["city"] if city == ALL_PLACES else "") if x))


def tick(label):
    return f'<div class="seal visited" role="img" aria-label="{e(label)}">{CHECK}</div>'


def went(names):
    """Who has been, on the right of a row: nothing, a tick for one friend, then their initials overlapping."""
    names = list(dict.fromkeys(names))
    label = f'{", ".join(names)} went'
    if len(names) < 2:
        return tick(label) if names else ""
    faces = "".join(f'<span class="face">{e(n[:1].upper())}</span>' for n in names[:3])
    more = f'<span class="more">+{len(names) - 3}</span>' if len(names) > 3 else ""
    return f'<div class="faces" role="img" aria-label="{e(label)}">{faces}{more}</div>'


def rows_html(shown, city, p, base, faces=True):
    """One page of rows: the photo, the name, and who has been. The rest load as you scroll."""
    start = int(p.get("start", "")) if p.get("start", "").isdecimal() else 0
    places = Counter(name for name, *_ in {(i["name"].lower(), i["area"], i["city"]) for i in shown})
    rows = ""
    for i in shown[start:start + PAGE]:
        where = spot(i, city) if places[i["name"].lower()] > 1 else ""  # only when the name alone doesn't tell
        sub = ", ".join(x for x in (where, f"from {i['from']}" if "from" in i and not p.get("from") else "") if x)
        mark = went(i["went"]) if faces else ""
        mark = mark or ('<div class="dot" role="img" aria-label="New"></div>' if i["new"] else "")
        rows += f'<a class="row" href="{e(i["link"])}">{tile(i)}<div class="grow"><div class="name">{e(i["name"])}</div>{f'<div class="sub">{e(sub)}</div>' if sub else ""}</div>{mark}</a>'
    if start + PAGE < len(shown):
        rows += f'<div id="next" data-url="{e(link(base, **{**p, "start": start + PAGE}))}"></div>'
    return rows


# Loads the next rows before you reach the end of these.
MORE = """
var see=window.IntersectionObserver&&new IntersectionObserver(function(on){on.forEach(function(x){if(!x.isIntersecting)return;var n=x.target;see.unobserve(n);
 fetch(n.dataset.url).then(function(r){if(!r.ok)throw 0;return r.text()}).then(function(h){n.insertAdjacentHTML('afterend',h);n.remove();more();}).catch(function(){setTimeout(function(){see.observe(n)},3000)});});},{rootMargin:'1200px'});
function more(){var n=document.getElementById('next');if(n&&see)see.observe(n);}
more();
"""

# Finds as you type, through everything: the filters start over.
FIND = """
var find=document.getElementById('q'),wait,turn=0;
if(find){find.addEventListener('input',function(){clearTimeout(wait);wait=setTimeout(look,180);});
 find.form.addEventListener('submit',function(ev){ev.preventDefault();find.blur();});}
function look(){var mine=++turn,u=find.form.action+(find.value.trim()?'?q='+encodeURIComponent(find.value.trim()):'');
 fetch(u).then(function(r){if(!r.ok)throw 0;return r.text()}).then(function(h){if(mine!==turn)return;var d=new DOMParser().parseFromString(h,'text/html');
  ['tabs','place','found'].forEach(function(id){document.getElementById(id).innerHTML=d.getElementById(id).innerHTML;});history.replaceState(null,'',u);more();}).catch(function(){});}
function share(){var u=document.getElementById('share').dataset.url;
 if(navigator.share){navigator.share({url:u}).catch(function(){});return;}
 (navigator.clipboard?navigator.clipboard.writeText(u):Promise.resolve()).then(function(){var t=document.getElementById('toast');t.style.display='block';setTimeout(function(){t.style.display='none'},2200)});}
"""


def share_bar(share_url, label="Share this list"):
    return f"""<div class="toast" id="toast">Link copied<small>{e(share_url)}</small></div>
<div class="bar"><div><button class="btn" id="share" data-url="{e(share_url)}" onclick="share()">{e(label)}</button></div></div>"""


# ---------------------------------------------------------------- pages

def recs_page(u, base_url, p, received=False, root=None, back=""):
    """Both tabs: Vouched, and Received. p is what the address asks for: q, city, area, cat, from, start."""
    root = root or f"/me/{u['token']}"
    base, q = root + ("/received" if received else ""), p.get("q", "").strip()[:80]
    everything = received_items(u["phone"]) if received else vouched_items(u["phone"])
    items = search(everything, q)
    city, area, cat, frm = settle(items, p.get("city"), p.get("area", ""), p.get("cat", ""), p.get("from", ""))
    shown = apply_filters(items, city, cat, frm, area)
    now = {"q": q, "city": "" if city == ALL_PLACES else city, "area": area, "cat": cat, "from": frm, "start": p.get("start", "")}
    rows = rows_html(shown, city, now, base)
    if now["start"]:
        return rows
    other = search(vouched_items(u["phone"]) if received else received_items(u["phone"]), q)
    vouched, got = (other, items) if received else (items, other)
    tab = lambda label, n, to, on: f'<a class="{"on" if on else ""}" href="{e(link(to, q=q))}">{label} · {n:,}</a>'
    brand = f'<a class="brand" href="{e(back)}" aria-label="Back to your Vouch chat">{BACK}' if back else '<div class="brand">'
    empty = "Nothing by that name." if q else "Nothing yet. Good friends are on it." if received else "Nothing here yet. I’m listening."
    share = share_bar(base_url + link(f"/l/{u['share_token']}", city=now["city"], area=area, cat=cat)) if shown and not (received or q) else ""
    find = f'<form class="find" role="search" action="{e(base)}">{LENS}<input type="search" id="q" name="q" value="{e(q)}" placeholder="Place, friend or city" aria-label="Search your recs" autocomplete="off" autocorrect="off" enterkeyhint="search"></form>'
    body = f"""<div class="top">{brand}<div class="seal">{CHECK}</div>vouch{"</a>" if back else "</div>"}<div class="av">{e((u["name"] or "?")[0].upper())}</div></div>
<nav class="seg" id="tabs">{tab("Vouched", len(vouched), root, not received)}{tab("Received", len(got), root + "/received", received)}{f'<a href="{e(back)}/lists">My Lists</a>' if back else ""}</nav>
<div id="place">{f'<button class="city" onclick="filter.showModal()" aria-label="{e(city)}, change">{e(area or city)}{CHEVRON}</button>' if items else ""}</div>{find if everything or other else ""}
<div id="found">{top_html(items, city, area, cat, frm, q, base, received) if items else ""}<div class="list">{rows or f'<div class="empty">{empty}</div>'}</div>{share}</div>
<script>{MORE}{FIND}</script>"""
    return page("Recs for you" if received else f"{first(u['name']) or 'Your'} vouches", body)


def public_list_page(u, p):
    city, area, cat = p.get("city", ""), p.get("area", ""), p.get("cat", "")
    items = vouched_items(u["phone"])
    shown = apply_filters(items, city or ALL_PLACES, cat, area=area)
    now = {"city": city, "area": area, "cat": cat, "start": p.get("start", "")}
    rows = rows_html(shown, city or ALL_PLACES, now, f"/l/{u['share_token']}", faces=False)
    if now["start"]:
        return rows
    title = " ".join(x for x in (area or city, (cat or "places").lower() if cat else "favorites") if x) or "Favorites"
    who = first(u["name"]) or "A friend"
    body = f'<div class="top"><div class="brand"><div class="seal">{CHECK}</div>vouch</div></div>' + \
        f'<h1 class="list-title">{e(title[:1].upper() + title[1:])}</h1><div class="by">Vouched for by {e(who)}</div>' + \
        f"""<div class="list">{rows or '<div class="empty">Nothing here yet.</div>'}</div><script>{MORE}</script>"""
    return page(f"{who}’s {title}", body)
