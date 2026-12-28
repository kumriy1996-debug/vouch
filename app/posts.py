"""A TikTok or an Instagram post shared to Vouch: which places it names, and where they are.

Vouch reads the caption, and on TikTok the words written on the video. A place has to be named there, and a city is only given when the caption says it or
Google knows just one place by that name. Otherwise the place waits for them to say, like any place without a city.
lists.paste calls this, so the iPhone Shortcut, Android's share sheet, My Lists, the chat and one day an iPhone app all work the same.
"""

import re
from concurrent.futures import ThreadPoolExecutor

from . import services

SHORTCUT = ""  # the iCloud link of the "Vouch" Shortcut. Until it's here, nobody is offered it.
MAX_PLACES = 20
LINK = re.compile(r"https://(?:(?:www\.|m\.|vm\.|vt\.)?tiktok\.com|(?:www\.)?instagram\.com|instagr\.am)/[^\s<>\"]+", re.I)


def link_in(text):
    """The post they shared, if that's all this is. A list that has such a link somewhere in it is still a list."""
    links = list(dict.fromkeys(LINK.findall(text)))
    return links[0] if len(links) == 1 and len([l for l in text.splitlines() if l.strip()]) <= 3 else ""


def app_of(link):
    return "TikTok" if "tiktok" in link.lower() else "Instagram"


def _bare(t):
    return re.sub(r"\W|_", "", services._plain(t))


def read(link, here=""):
    """The places a post names: name, city, kind and Google's number for the exact place. None if the app won't show the post.
    here: the city they're looking at, for a post that doesn't say."""
    post = services.read_post(link)
    if not post or not post["caption"]:
        return None
    named = [p for p in services.places_in(post["caption"]) if _bare(p["name"]) and _bare(p["name"]) in _bare(post["caption"])]
    once = list({_bare(p["name"]): p for p in reversed(named)}.values())[::-1][:MAX_PLACES]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return [{**p, "post": post["url"]} for p in pool.map(lambda p: _find(p, here), once)]


def _find(p, here):
    hint = ", ".join(dict.fromkeys(x for x in (p["where"], p["city"]) if x)) or here
    found = [f for f in services.find_places(p["name"], hint) or [] if services.right_area(hint, f)]
    towns = {f["city"] for f in found if f["city"]}
    cid = re.search(r"[?&]cid=(\d+)", found[0]["maps_url"]) if len(found) == 1 else None
    return {"name": found[0]["name"] if len(found) == 1 else p["name"], "kind": p["kind"] if p["kind"] in services.KINDS else "",
            "city": p["city"] or here or (towns.pop() if len(towns) == 1 else ""), "cid": cid[1] if cid else ""}
