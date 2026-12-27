"""Web pages, rendered on the server as plain HTML (no framework, no build step).

/me/<token>            Riya's page: what she vouched for (and a Received tab)
/me/<token>/received   What friends sent her
/l/<share_token>?city=&cat=  A read-only list she can share ("my New York restaurants")

Design rules live in BRIEF.md. Short version: black, white, grey; Inter; one primary button;
no summaries or stats sentences; people's words over ours.
"""

import html
from collections import OrderedDict
from urllib.parse import urlencode

from . import db

CATEGORY_WORDS = [
    ("Restaurants", ("restaurant", "diner", "bistro", "pizz", "sushi", "steak", "food", "eatery", "oyster")),
    ("Hair", ("hair", "salon", "barber")),
    ("Coffee", ("coffee", "cafe", "café", "bakery", "tea")),
    ("Bars", ("bar", "pub", "wine", "cocktail", "brewery", "lounge")),
    ("Nails", ("nail",)),
    ("Fitness", ("gym", "fitness", "yoga", "pilates", "boxing", "climbing")),
    ("Spa", ("spa", "massage", "facial", "beauty", "skin")),
    ("Doctors", ("doctor", "dentist", "dental", "clinic", "medical", "physio", "dermatolog")),
    ("Shopping", ("store", "shop", "boutique", "market")),
    ("Hotels", ("hotel", "inn", "lodging")),
]
ALL_PLACES = "All places"
FACE_COLORS = ["#DDE3E8", "#E3E8ED", "#ECE6EE", "#E8E4DE", "#E6EAE3", "#EEE7E1"]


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


def face_color(name):
    return FACE_COLORS[sum(map(ord, name or "x")) % len(FACE_COLORS)]


# ---------------------------------------------------------------- data

def vouched_items(phone):
    groups = OrderedDict()
    for r in db.q(f"SELECT * FROM recs WHERE sender=? AND {db.SENT} ORDER BY created_at DESC", (phone,)):
        key = r["place_id"] or r["business"].lower()
        g = groups.setdefault(key, {"name": r["business"], "area": r["area"], "city": r["city"] or "",
                                    "cat": bucket(r["category"], r["business"]), "went": [], "to": [], "photo": "", "maps": r["maps_url"]})
        if r["recipient_name"] and first(r["recipient_name"]) not in g["to"]:
            g["to"].append(first(r["recipient_name"]))
        if r["answer"] in ("loved", "fine"):
            g["went"].append(r["recipient_name"])
        if r["photo_name"] and not g["photo"]:
            g["photo"] = r["id"]
    return list(groups.values())


def received_items(phone):
    out = []
    for r in db.q("SELECT recs.*, users.name AS sender_name FROM recs LEFT JOIN users ON users.phone = recs.sender "
                  "WHERE recipient=? ORDER BY created_at DESC", (phone,)):
        status = "went" if r["answer"] in ("loved", "fine") else ("new" if not r["opened_at"] else "")
        out.append({"name": r["business"], "area": r["area"], "city": r["city"] or "", "cat": bucket(r["category"], r["business"]),
                    "from": first(r["sender_name"]) or "A friend", "status": status, "photo": r["id"] if r["photo_name"] else "",
                    "rec_id": r["id"]})
    return out


def apply_filters(items, city, cat, frm=""):
    return [i for i in items if (city == ALL_PLACES or i["city"] == city) and (not cat or i["cat"] == cat)
            and (not frm or i.get("from") == frm or frm in i.get("to", []))]


def people_html(base, counts, city, cat, frm, everyone="Everyone"):
    """A row of faces to filter by friend: top four, plus everyone."""
    top = sorted(counts, key=lambda n: -counts[n])[:4]
    out = f'<a class="person{" on" if not frm else ""}" href="{e(link(base, city=city, cat=cat))}"><span style="background:#111;color:#FFF">All</span>{everyone}</a>'
    out += "".join(f'<a class="person{" on" if n == frm else ""}" href="{e(link(base, city=city, cat=cat, **{"from": n}))}"><span style="background:{face_color(n)}">{e(n[:1])}</span>{e(n)}</a>' for n in top)
    return f'<div class="people">{out}</div>'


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

CSS = """
*{box-sizing:border-box}body{margin:0;background:#FFF;color:#111;font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;-webkit-font-smoothing:antialiased}
a{color:#111;text-decoration:none}
.wrap{max-width:430px;margin:0 auto;min-height:100vh;display:flex;flex-direction:column;padding-bottom:110px}
.top{display:flex;align-items:center;justify-content:space-between;padding:22px 20px 0}
.brand{display:flex;align-items:center;gap:7px;font-size:16px;font-weight:700;letter-spacing:-.02em}
.seal{width:22px;height:22px;border-radius:11px;background:#111;display:flex;align-items:center;justify-content:center}
.me{display:flex;align-items:center;gap:8px;font-size:13px;color:#6E6E73}.me b{color:#111;font-weight:600}
.av{width:32px;height:32px;border-radius:16px;background:#E8E4DE;font-size:13px;font-weight:600;display:flex;align-items:center;justify-content:center;color:#111}
.seg{margin:20px 20px 0;padding:3px;background:#F2F2F4;border-radius:12px;display:grid;grid-template-columns:1fr 1fr}
.seg a{height:34px;border-radius:9px;font-size:14px;font-weight:500;color:#6E6E73;display:flex;align-items:center;justify-content:center}
.seg a.on{background:#FFF;box-shadow:0 1px 2px rgba(0,0,0,.08);font-weight:600;color:#111}
.city{margin:22px 20px 0;display:inline-flex;align-items:center;gap:8px;font-size:34px;font-weight:700;letter-spacing:-.035em;line-height:1.1}
.people{display:flex;gap:14px;padding:16px 20px 0;overflow:hidden}
.person{display:flex;flex-direction:column;align-items:center;gap:5px;width:52px;font-size:12px;font-weight:500;color:#6E6E73}
.person span{width:44px;height:44px;border-radius:22px;display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:600;color:#111}
.person.on{color:#111;font-weight:600}.person.on span{box-shadow:0 0 0 2px #FFF,0 0 0 4px #111}
.chips{display:flex;gap:6px;padding:14px 20px 0;flex-wrap:wrap}
.chip{height:34px;padding:0 12px;border-radius:17px;background:#F2F2F4;font-size:13px;font-weight:500;display:flex;align-items:center}
.chip.on{background:#111;color:#FFF;font-weight:600}
.chip.icon{width:34px;padding:0;justify-content:center}
.list{padding:14px 20px 0}
.row{display:flex;align-items:center;gap:12px;padding:9px 0;border-top:1px solid #EFEFF2}
.tile{width:46px;height:46px;border-radius:11px;background:#F2F2F4;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:18px;font-weight:600;color:#3A3A3C;object-fit:cover}
.name{font-size:16px;font-weight:600;letter-spacing:-.01em}.sub{font-size:13px;color:#6E6E73;margin-top:2px}
.grow{flex-grow:1;min-width:0}
.faces{display:flex}.face{width:26px;height:26px;border-radius:13px;border:2px solid #FFF;box-sizing:content-box;font-size:11px;font-weight:600;display:flex;align-items:center;justify-content:center;margin-left:-9px}.face:first-child{margin-left:0}
.more{font-size:13px;font-weight:500;color:#6E6E73;margin-left:6px}
.dot{width:9px;height:9px;border-radius:5px;background:#111;margin:0 6px}
.empty{padding:40px 0;text-align:center;font-size:15px;color:#6E6E73}
.bar{position:fixed;left:0;right:0;bottom:0;background:#FFF;border-top:1px solid #EFEFF2}
.bar div{max-width:430px;margin:0 auto;display:flex;gap:10px;padding:14px 20px 30px}
.btn{flex-grow:1;height:50px;border-radius:25px;border:none;background:#111;color:#FFF;font:600 16px Inter,-apple-system,sans-serif;cursor:pointer}
.toast{position:fixed;left:50%;bottom:110px;transform:translateX(-50%);width:calc(min(430px,100%) - 40px);background:#111;color:#FFF;border-radius:14px;padding:12px 14px;font-size:14px;font-weight:600;display:none}
.toast small{display:block;font-weight:400;color:#C7C7CC;font-size:13px;margin-top:2px}
h1.list-title{margin:28px 20px 0;font-size:34px;font-weight:700;letter-spacing:-.035em;line-height:1.1}
.by{margin:10px 20px 0;font-size:15px;color:#6E6E73}
"""

CHECK = '<svg width="11" height="11" viewBox="0 0 16 16" fill="none" stroke="#FFF" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8.5 6.5 12 13 4.5"/></svg>'
CHEVRON = '<svg width="14" height="9" viewBox="0 0 14 9" fill="none" stroke="#111" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m1.5 1.5 5.5 5.5 5.5-5.5"/></svg>'
BACK = '<svg width="10" height="17" viewBox="0 0 10 17" fill="none" stroke="#111" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="margin-right:6px"><path d="M8.5 1.5 1.5 8.5l7 7"/></svg>'
SLIDERS = '<svg width="16" height="14" viewBox="0 0 16 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M1 3h9M13 3h2M1 11h3M7 11h8"/><circle cx="11.5" cy="3" r="1.8"/><circle cx="5.5" cy="11" r="1.8"/></svg>'


def page(title, body):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title>
<meta property="og:title" content="{e(title)}"><meta property="og:site_name" content="Vouch">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><div class="wrap">{body}</div></body></html>"""


def tile(item, use_photos):
    if use_photos:
        return f'<img class="tile" src="/photo/{e(item["photo"])}" alt="">'
    return f'<div class="tile">{e((item["name"] or "?")[0].upper())}</div>'


def link(base, **params):
    params = {k: v for k, v in params.items() if v}
    return base + ("?" + urlencode(params) if params else "")


def filters_html(base, items, city, cat, show_all, extra=None):
    extra = extra or {}
    cities = cities_of(items)
    nxt = cities[(cities.index(city) + 1) % len(cities)] if city in cities else cities[0]
    out = f'<a class="city" href="{e(link(base, city=nxt, cat=cat, **extra))}" aria-label="Change city">{e(city)}{CHEVRON}</a>'
    return out, cities


def chips_html(base, items, city, cat, show_all, extra=None):
    extra = extra or {}
    cats = [c for c in cats_of(items) if c != "Other"]
    shown = cats if show_all else cats[:4]
    if cat and cat not in shown:
        shown = shown[:3] + [cat]
    chips = "".join(f'<a class="chip{" on" if c == cat else ""}" href="{e(link(base, city=city, cat="" if c == cat else c, **extra))}">{e(c)}</a>' for c in shown)
    if len(cats) > 4 and not show_all:
        chips += f'<a class="chip icon" href="{e(link(base, city=city, cat=cat, all="1", **extra))}" aria-label="More categories">{SLIDERS}</a>'
    return f'<div class="chips">{chips}</div>'


def share_bar(share_url, label="Share this list"):
    return f"""<div class="toast" id="toast">Link copied<small>{e(share_url)}</small></div>
<div class="bar"><div><button class="btn" onclick="share()">{e(label)}</button></div></div>
<script>
function share(){{var u={share_url!r};
 if(navigator.share){{navigator.share({{url:u}}).catch(function(){{}});return;}}
 (navigator.clipboard?navigator.clipboard.writeText(u):Promise.resolve()).then(function(){{var t=document.getElementById('toast');t.style.display='block';setTimeout(function(){{t.style.display='none'}},2200)}});}}
</script>"""


def header(u, active, verified, root=None, back=""):
    token = u["token"]
    root = root or f"/me/{token}"
    n_v = db.q1("SELECT COUNT(DISTINCT COALESCE(NULLIF(place_id,''), lower(business))) n FROM recs "
                f"WHERE sender=? AND {db.SENT}", (u["phone"],))["n"]
    n_r = db.q1("SELECT COUNT(*) n FROM recs WHERE recipient=?", (u["phone"],))["n"]
    initial = e((u["name"] or "?")[0].upper())
    brand = f'<a class="brand" href="{e(back)}" aria-label="Back to your Vouch chat">{BACK}' if back else '<div class="brand">'
    return f"""<div class="top">{brand}<div class="seal">{CHECK}</div>vouch{'</a>' if back else '</div>'}
<div class="me"><span><b>{verified}</b> verified</span><div class="av">{initial}</div></div></div>
<nav class="seg"><a class="{'on' if active == 'v' else ''}" href="{e(root)}">Vouched · {n_v}</a><a class="{'on' if active == 'r' else ''}" href="{e(root)}/received">Received · {n_r}</a></nav>"""


# ---------------------------------------------------------------- pages

def vouched_page(u, base_url, city=None, cat="", show_all=False, root=None, back="", frm=""):
    items = vouched_items(u["phone"])
    cities = cities_of(items)
    city = city if city in cities else cities[0]
    base = root or f"/me/{u['token']}"
    city_html, _ = filters_html(base, items, city, cat, show_all, {"from": frm})
    counts = {}
    for i in items:
        for n in i["to"]:
            counts[n] = counts.get(n, 0) + 1
    people = people_html(base, counts, city, cat, frm) if counts else ""
    shown = apply_filters(items, city, cat, frm)
    use_photos = bool(shown) and all(i["photo"] for i in shown)
    rows = ""
    for i in shown:
        faces = "".join(f'<span class="face" style="background:{face_color(n)}">{e(n[:1].upper())}</span>' for n in i["went"][:3])
        more = f'<span class="more">+{len(i["went"]) - 3}</span>' if len(i["went"]) > 3 else ""
        label = ("Went: " + ", ".join(i["went"])) if i["went"] else "No one has gone yet"
        rows += f'<a class="row" href="{e(i["maps"])}"><span>{tile(i, use_photos)}</span><div class="grow"><div class="name">{e(i["name"])}</div><div class="sub">{e(i["area"])}</div></div><div class="faces" aria-label="{e(label)}">{faces}{more}</div></a>'
    if not shown:
        rows = '<div class="empty">Nothing vouched here yet.</div>'
    share_url = base_url + link(f"/l/{u['share_token']}", city="" if city == ALL_PLACES else city, cat=cat)
    body = header(u, "v", db.verified_count(u["phone"]), root, back) + city_html + people + chips_html(base, items, city, cat, show_all, {"from": frm}) + \
        f'<div class="list">{rows}</div>' + share_bar(share_url)
    return page(f"{first(u['name']) or 'Your'} vouches", body)


def received_page(u, base_url, city=None, cat="", frm="", show_all=False, root=None, back=""):
    items = received_items(u["phone"])
    cities = cities_of(items)
    city = city if city in cities else cities[0]
    base = (root or f"/me/{u['token']}") + "/received"
    city_html, _ = filters_html(base, items, city, cat, show_all, {"from": frm})
    # top recommenders, plus everyone
    counts = {}
    for i in items:
        counts[i["from"]] = counts.get(i["from"], 0) + 1
    top = sorted(counts, key=lambda n: -counts[n])[:4]
    people = f'<a class="person{" on" if not frm else ""}" href="{e(link(base, city=city, cat=cat))}"><span style="background:#111;color:#FFF">All</span>Everyone</a>'
    people += "".join(f'<a class="person{" on" if n == frm else ""}" href="{e(link(base, city=city, cat=cat, **{"from": n}))}"><span style="background:{face_color(n)}">{e(n[:1])}</span>{e(n)}</a>' for n in top)
    shown = apply_filters(items, city, cat, frm)
    use_photos = bool(shown) and all(i["photo"] for i in shown)
    rows = ""
    for i in shown:
        mark = f'<div class="seal" aria-label="You went">{CHECK}</div>' if i["status"] == "went" else ('<div class="dot" aria-label="New"></div>' if i["status"] == "new" else "")
        rows += f'<a class="row" href="/r/{e(i["rec_id"])}"><span>{tile(i, use_photos)}</span><div class="grow"><div class="name">{e(i["name"])}</div><div class="sub">{e(i["area"])}</div></div>{mark}</a>'
    if not shown:
        rows = '<div class="empty">No recs here yet.</div>'
    body = header(u, "r", db.verified_count(u["phone"]), root, back) + city_html + f'<div class="people">{people}</div>' + \
        chips_html(base, items, city, cat, show_all, {"from": frm}) + f'<div class="list">{rows}</div>'
    return page("Recs for you", body)


def public_list_page(u, city="", cat=""):
    items = vouched_items(u["phone"])
    shown = apply_filters(items, city or ALL_PLACES, cat)
    title = " ".join(x for x in (city, (cat or "places").lower() if cat else "favorites") if x) or "Favorites"
    who = first(u["name"]) or "A friend"
    use_photos = bool(shown) and all(i["photo"] for i in shown)
    rows = "".join(f'<a class="row" href="{e(i["maps"])}"><span>{tile(i, use_photos)}</span><div class="grow"><div class="name">{e(i["name"])}</div><div class="sub">{e(i["area"])}</div></div></a>' for i in shown) \
        or '<div class="empty">Nothing here yet.</div>'
    body = f'<div class="top"><div class="brand"><div class="seal">{CHECK}</div>vouch</div></div>' + \
        f'<h1 class="list-title">{e(title[:1].upper() + title[1:])}</h1><div class="by">Vouched for by {e(who)}</div><div class="list">{rows}</div>'
    return page(f"{who}’s {title}", body)
