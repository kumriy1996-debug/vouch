"""The Vouch app: a web app people add to their Home Screen. No WhatsApp, Meta or Twilio needed.

Nobody signs up, and everything happens in one chat. You tell Vouch the place and who it's for, Vouch makes
the card, you add your first name, and "Send to Sam" opens the phone's share sheet so it goes out from your
own iMessage or WhatsApp. Sam opens the link (/r/<id>) and can save it. If Sam uses Vouch too, it's
also in their own chat. Later Vouch asks how it was, and you hear back. You can also ask Vouch for a place: it only answers with
places your friends have vouched for.

/app                      first visit: one box for your first rec. Then you're sent to your own secret link:
/app/u/<token>            your Vouch chat (add this page to your Home Screen)
/app/u/<token>/rec/<id>   fix or delete a rec, until your friend has been
/r/<id>                   what your friend sees (for recs made in the app)
App users are stored with a phone of "app:<random>", so the rest of Vouch (pages, /admin) just works.
"""

import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta

from . import db, pages, posts, services

e = pages.e
first = pages.first
APP_PREFIX = "app:"
DAY = timedelta(hours=float(os.environ.get("APP_DAY_HOURS", "24")))  # make it tiny to test the timing below
SOON = ("Restaurants", "Coffee", "Bars")  # if they didn't say: a week for these, a month for anything else
MAX_NUDGES = 2
log = logging.getLogger("vouch")

# How Vouch talks: the friend who remembers. See "Vouch's persona" in BRIEF.md before changing a line.
OPENER = "Where do you send everyone?"
HELLO = "Send a friend somewhere you love. I’ll tell you when they love it."
ASK = "A place, and who it’s for"
NOT_UNDERSTOOD = "Give me a place and a person. I’ll take it from there."
NO_VOICE = "I can’t hear voice notes yet. Type it for now."
TROUBLE = "That one got away from me. Send it again?"
AGREE = 'By continuing, you accept the <a href="/privacy">privacy policy</a>.'
LISTENING = "•••"  # in your bubble, until your words are there
NOT_HEARD = "I didn’t hear anything. Try again, a little closer."
SAY_AGAIN = "Tell me again, or type it."
ELSEWHERE = "Somewhere else"
NONE_YET = "None of your friends have sent you one yet."
SAVE = "someday"  # the only thing a friend can tap before they've been: nobody is asked if they'll go
PLANS = {SAVE: "Save", "yes": "I’ll try it", "week": "This week", "month": "This month"}  # the rest: answers from before this
ANSWERS = {"loved": "Loved it", "fine": "It was fine", "not_yet": "Not yet"}


def is_app_rec(r):
    return (r["sender"] or "").startswith(APP_PREFIX)


# ---------------------------------------------------------------- people

def new_user(name=""):
    return db.touch_user(APP_PREFIX + secrets.token_urlsafe(8), name.strip()[:40])


def agree(u):
    """They tapped a button with the consent line (AGREE) next to it, so we record when."""
    db.x("UPDATE users SET agreed_at=COALESCE(agreed_at, ?) WHERE phone=?", (db.iso(), u["phone"]))


def set_name(u, name):
    if name.strip():
        db.x("UPDATE users SET name=? WHERE phone=?", (name.strip()[:40], u["phone"]))
        agree(u)


def set_email(u, email, base_url):
    """Saves it. Once an email service is set up, also emails their private link, which is how they get back in on a new phone."""
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return
    db.x("UPDATE users SET email=? WHERE phone=?", (email, u["phone"]))
    agree(u)
    if services.email_on():
        send_link(db.user(u["phone"]), base_url)


def send_link(u, base_url):
    services.send_email(u["email"], "Your Vouch link", f"This opens your Vouch. Keep it to yourself.\n{base_url}/app/u/{u['token']}" + stop_line(u, base_url))


def stop_line(u, base_url):
    return f"\n\nStop emails: {base_url}/app/u/{u['token']}/email-off"


def lost_link(email, base_url):
    if services.email_on() and email.strip():
        for u in db.q("SELECT * FROM users WHERE email=? AND phone LIKE 'app:%' ORDER BY created_at DESC LIMIT 3", (email.strip().lower(),)):
            send_link(u, base_url)


def friend_name(r):
    friend = db.user(r["recipient"]) if r["recipient"] else None
    return (friend["name"] if friend else "") or r["recipient_name"] or "a friend"


def user(token):
    u = db.user_by_token(token)
    return u if u and u["phone"].startswith(APP_PREFIX) else None


# ---------------------------------------------------------------- what happens when you tell Vouch something

def handle(u, text, readings=(), message=None):
    """Turns what they typed or said into a rec card (not sent yet: they send it), or a question if Vouch isn't sure.
    For a voice note, readings is each way it was heard, and message the chat line to put the words in."""
    phone = u["phone"]
    text = (text or "").strip()
    if not text:
        return
    if message is None:
        message = db.log_message(phone, "in", text)
    if not readings and posts.link_in(text):  # a TikTok or a Reel, dropped in the chat
        from . import lists
        return db.log_message(phone, "out", lists.share_in(u, text))
    asked = open_question(phone)
    db.clear_pending(phone)
    earlier = ""
    if asked and "forward" in asked:  # "Who's Potenza for?"
        name = a_name(text)
        if name:
            if readings:
                show_words(message, text)
            return add_rec(phone, asked["forward"], name, asked["note"])
        earlier = f"They said: {asked['said']}\nVouch asked: {asked['question']}"
    elif asked and "options" in asked:  # "Which Potenza?"
        pick = named(asked["options"], text)
        if pick:
            if readings:
                show_words(message, text)
            return use_place(phone, pick, asked)
        earlier = f"They said: {asked['said']}\nVouch asked: {asked['question']}"
    elif asked:  # "Did you mean …?"
        short = re.sub(r"[^a-z ]", "", text.lower()).strip()
        yes = short in ("yes", "yes please", "yeah", "yep", "yup", "ya", "correct", "thats right", "right")
        if yes or short in ("no", "nope", "nah"):
            if readings:
                show_words(message, text)
            return use_place(phone, asked["place"], asked) if yes else db.log_message(phone, "out", SAY_AGAIN)
    # If Vouch just asked something else ("Who's it for?"), read the answer together with what came before.
    last = db.q("SELECT direction, text, created_at FROM messages WHERE phone=? ORDER BY id DESC LIMIT 3", (phone,))
    if not earlier and len(last) == 3 and last[1]["direction"] == "out" and last[1]["text"].rstrip().endswith("?") and last[2]["direction"] == "in" \
            and db.now() - datetime.fromisoformat(last[1]["created_at"]) < timedelta(minutes=15):
        earlier = f"They said: {last[2]['text']}\nVouch asked: {last[1]['text']}"
    more = {"readings": readings, "known_contacts": friends_of(phone), "known_places": places_of(phone)} if readings else {}
    try:
        intent = services.interpret(text, can_ask=True, earlier=earlier, **more)
    except Exception:
        log.exception("app: could not read %r", text)
        if readings:
            show_words(message, text)
        return db.log_message(phone, "out", TROUBLE)
    if readings:  # what they said, with the names put right
        show_words(message, intent.get("said") or text)
    if intent.get("intent") == "find_rec":
        from . import lists
        where = intent.get("location_hint", "")
        if lists.ask_where(phone, where, text):
            return db.log_message(phone, "out", "Which city?")
        found = [] if lists.is_about_lists(phone, text) else find_recs(phone, where, intent.get("category", ""))
        found = (found + lists.for_chat(phone, f"{earlier}\n{text}".strip(), where, found))[:3]
        return db.log_message(phone, "found", " ".join(found)) if found else db.log_message(phone, "out", NONE_YET)
    if intent.get("intent") != "send_rec" or not intent.get("business_name") or not intent.get("recipient_name"):
        return db.log_message(phone, "out", intent.get("chat_reply") or NOT_UNDERSTOOD)
    to = intent["recipient_name"].strip()
    if to.lower() in ("me", "myself"):
        to = u["name"] or "you"
    business = intent["business_name"].strip()
    if asked and "forward" in asked and services.same_place(business, asked["business"]):
        return add_rec(phone, asked["forward"], to, asked["note"])
    rec = asked.get("rec") if asked and services.same_place(asked["business"], business) else None  # still fixing that card
    said = asked["said"] if rec or (earlier and asked and "options" in asked) else (intent.get("said") or text)
    choose_place(phone, business, intent.get("location_hint", ""), {"to": to, "note": intent.get("note", ""), "rec": rec, "said": said},
                 spoken=bool(readings), unsure=bool(readings and intent.get("unsure")))


def choose_place(phone, business, where, about, spoken=False, unsure=False):
    """Makes the card only when there's one place it can be. Otherwise Vouch asks, and the card waits for the answer.
    about: who it's for and their words, or the rec being edited."""
    def ask(question, **more):
        db.set_pending(phone, "app_guess", json.dumps({**about, "business": business, "question": question, **more}))
        db.log_message(phone, "out", question)

    places = services.find_places(business, where, near=() if where else near(phone))
    if places:
        here = [p for p in places if services.right_area(where, p)]
        exact = [p for p in here if services.same_name(business, p["name"])] if where else []
        known = {r["place_id"] for r in db.q(f"SELECT place_id FROM recs WHERE sender=? AND {db.SENT}", (phone,))}
        before = [p for p in here if p["place_id"] in known]
        fits = next((ps for ps in (here, exact, before) if len(ps) == 1), None)
        if fits and not unsure:
            return use_place(phone, fits[0], about)
        if len(places) > 1 and not fits:
            return ask(f"Which {business[:1].upper() + business[1:]}?", options=(here or places)[:3])
        place = (fits or places)[0]
    else:
        place = services.find_place(business, where)  # another name, or not on Google
        if places is not None and not place["place_id"] and not where:
            return ask(f"Where is {business[:1].upper() + business[1:]}?", options=[])
        if not place["place_id"] and not spoken:
            return use_place(phone, place, about)
    spot = place["city"] or place["area"]
    ask(f"Did you mean {place['name']}{f' in {spot}' if spot else ''}, for {about['to']}?", place=place)


def use_place(phone, place, about):
    if about.get("rec"):
        if editable({"phone": phone}, about["rec"]):
            set_place(about["rec"], place)
    else:
        rec_id = add_rec(phone, place, about["to"], about["note"])
        if about.get("saved"):  # vouched for from My Lists, which shows a check for it once it's sent
            db.x("UPDATE saved_places SET rec_id=? WHERE id=? AND owner=?", (rec_id, about["saved"], phone))


def near(phone):
    """Where this person's recs are: the latest city, then the latest two countries."""
    rows = db.q(f"SELECT city, address FROM recs WHERE sender=? AND {db.SENT} ORDER BY created_at DESC LIMIT 40", (phone,))
    countries = list(dict.fromkeys(r["address"].split(",")[-1].strip() for r in rows if r["address"]))
    return list(dict.fromkeys([r["city"] for r in rows if r["city"]][:1] + countries[:2]))


def spot(p, options=()):
    """Tells two places apart: the neighborhood and city, or the full address if that's not enough."""
    short = lambda o: ", ".join(dict.fromkeys(x for x in (o["area"], o["city"]) if x)) or o["address"]
    twin = any(o is not p and (o["name"], short(o)) == (p["name"], short(p)) for o in options)
    return p["address"] if twin else short(p)


def named(options, text):
    """The one option they typed, by name or by where it is."""
    words = lambda t: set(re.findall(r"\w+", services._plain(t))) - {"the", "in", "one", "at", "on"}
    hits = [p for p in options if words(text) and words(text) <= words(f"{p['name']} {p['area']} {p['city']} {p['address']}")]
    return hits[0] if len(hits) == 1 else None


def pick(u, choice):
    """They tapped one of the places under "Which …?", or "Somewhere else", or a friend's name when forwarding."""
    asked = open_question(u["phone"])
    if asked and choice in asked.get("names", ()):
        return handle(u, choice)
    if not asked or not asked.get("options"):
        return
    if choice == "else":
        db.log_message(u["phone"], "in", ELSEWHERE)
        db.log_message(u["phone"], "out", "Where is it?")
        return db.set_pending(u["phone"], "app_guess", json.dumps({**asked, "options": [], "question": f"Where is {asked['business']}?"}))
    place = next((p for p in asked["options"] if p["place_id"] == choice), None)
    if place:
        db.log_message(u["phone"], "in", f"{place['name']}, {spot(place, asked['options'])}")
        db.clear_pending(u["phone"])
        use_place(u["phone"], place, asked)


def show_words(message, words):
    db.x("UPDATE messages SET text=? WHERE id=?", ("“" + words.strip(" “”\"") + "”", message))


def add_rec(phone, place, to, note):
    return db.new_rec(sender=phone, recipient="", recipient_name=to,
               business=place["name"], category=place["category"], city=place["city"], area=place["area"],
               address=place["address"], maps_url=place["maps_url"], place_id=place["place_id"],
               photo_name=place["photo_name"], note=note, checkin_due="")


def forward(u, rec_id):
    """Passing a rec on makes a new one for that friend, with its own link, so you hear back from the right person."""
    r, phone = db.rec(rec_id), u["phone"]
    if not r or phone not in (r["sender"], r["recipient"]):
        return
    place = {"name": r["business"], **{k: r[k] or "" for k in ("category", "city", "area", "address", "maps_url", "place_id", "photo_name")}}
    skip = friend_name(r) if r["sender"] == phone else (db.user(r["sender"]) or {"name": ""})["name"]
    others = [n for n in friends_of(phone) if n != skip]
    question = f"Who’s {r['business']} for?"
    db.set_pending(phone, "app_guess", json.dumps({"forward": place, "business": r["business"], "question": question, "names": others[:3], "said": f"Vouch {r['business']}",
                                                   "note": (r["note"] or "") if r["sender"] == phone else ""}))  # a friend's words stay theirs
    db.log_message(phone, "out", question)


def a_name(text):
    """The friend's name, if that's all they said."""
    name = re.sub(r"^(it[’']?s )?(to|for) ", "", text.strip(" .,“”\""), flags=re.I).strip()
    return name if name and len(name.split()) <= 3 and not re.search(r"[?!,.\d]|\b(vouch|send|no|nobody|never|cancel|nevermind)\b", name, re.I) else ""


def set_place(rec_id, p):
    db.x("UPDATE recs SET business=?, category=?, city=?, area=?, address=?, maps_url=?, place_id=?, photo_name=? WHERE id=?",
         (p["name"], p["category"], p["city"], p["area"], p["address"], p["maps_url"], p["place_id"], p["photo_name"], rec_id))


def open_question(phone):
    """What's behind a "Which …?" or "Did you mean …?" they haven't answered yet."""
    p = db.get_pending(phone)
    q = json.loads(p["data"]) if p and p["kind"] == "app_guess" else None
    return {"business": q["place"]["name"], "said": "", **q} if q and "place" in q else q


def friends_of(phone):
    """Names this person uses, the latest first: people they sent recs to, and people who sent them one.
    Cards they never sent don't count, here or in places_of: those may be Vouch's own mistakes."""
    rows = db.q("SELECT CASE WHEN sender=:me THEN recipient_name ELSE (SELECT name FROM users WHERE phone=sender) END AS n "
                f"FROM recs WHERE recipient=:me OR (sender=:me AND {db.SENT}) ORDER BY created_at DESC LIMIT 60", {"me": phone})
    return list(dict.fromkeys(r["n"] for r in rows if r["n"]))[:20]


def places_of(phone):
    rows = db.q(f"SELECT business, city, area FROM recs WHERE recipient=:me OR (sender=:me AND {db.SENT}) ORDER BY created_at DESC LIMIT 60", {"me": phone})
    return list(dict.fromkeys(", ".join(x for x in (r["business"], r["city"] or r["area"]) if x) for r in rows))[:20]


def find_recs(phone, where="", category=""):
    """Asking Vouch for a place: ids of up to three recs that fit, the ones friends sent you before your own."""
    skip = {"the", "in", "near", "around", "area", "city", "st", "street", "ave", "avenue"}
    words = [w for w in re.findall(r"[a-z0-9&]+", where.lower()) if w not in skip]
    out, seen = [], set()
    for r in db.q(f"SELECT * FROM recs WHERE recipient=? OR (sender=? AND {db.SENT}) ORDER BY recipient=? DESC, created_at DESC", (phone, phone, phone)):
        place = f"{r['area']} {r['city']} {r['address']}".lower()
        key = r["place_id"] or r["business"].lower()
        if key in seen or (category and pages.bucket(r["category"], r["business"]) != category) or not all(w in place for w in words):
            continue
        seen.add(key)
        out.append(r["id"])
    return out[:3]


def fill_in_old_places():
    """Recs made before the Google key was set have no photo or address. Looks each one up once, and only
    keeps a sure match: a rec without a photo is better than a photo of somewhere else."""
    if not services.GOOGLE_MAPS_API_KEY:
        return
    for r in db.q("SELECT * FROM recs WHERE COALESCE(place_id,'')='' AND NOT EXISTS (SELECT 1 FROM events WHERE rec_id=recs.id AND kind='looked_up')"):
        p = services.find_place(r["business"], r["area"] or "", sure=True)
        db.log_event(r["id"], "looked_up")
        if p["place_id"]:
            set_place(r["id"], p)


def handle_voice(u, audio, content_type):
    phone = u["phone"]
    message = db.log_message(phone, "in", LISTENING)
    def failed(reply):  # there are no words to show, so only Vouch's answer stays
        db.x("DELETE FROM messages WHERE id=?", (message,))
        db.log_message(phone, "out", reply)
    try:
        heard = services.hear(audio, content_type.split(";")[0] or "audio/mp4", friends_of(phone), places_of(phone))
    except Exception:  # e.g. the OpenAI account ran out of credit
        log.exception("app: could not transcribe a voice note")
        return failed(TROUBLE)
    if heard is None:
        return failed(NO_VOICE)
    if not heard:
        return failed(NOT_HEARD)
    handle(u, heard[0], readings=heard, message=message)


def mark_shared(u, rec_id, nudge=False):
    r = db.rec(rec_id)
    if r and r["sender"] == u["phone"] and (nudge or not was_shared(rec_id)):
        db.log_event(rec_id, "nudged" if nudge else "shared")


def was_shared(rec_id):
    return bool(db.q1(f"SELECT 1 FROM recs WHERE id=? AND {db.SENT}", (rec_id,)))


def editable(u, rec_id):
    """Your own rec, as long as your friend hasn't been yet."""
    r = db.rec(rec_id)
    return r if r and r["sender"] == u["phone"] and r["answer"] not in db.WENT else None


def edit(r, business, to, note):
    business, to, note = business.strip()[:120], to.strip()[:80], note.strip()[:500]
    if to and to != r["recipient_name"]:  # someone else now: back to an unsent card, out of the first person's Received
        db.x("UPDATE recs SET recipient_name=?, recipient='', opened_at=NULL, answer=NULL, answered_at=NULL, "
             "plan=NULL, plan_at=NULL WHERE id=?", (to, r["id"]))
        db.x("DELETE FROM events WHERE rec_id=? AND kind IN ('shared','nudged')", (r["id"],))
    db.x("UPDATE recs SET note=? WHERE id=?", (note, r["id"]))
    if business and business != r["business"]:  # last, since Vouch may have to ask which one
        name, _, where = business.partition(",")  # "Potenza, New Delhi"
        to = to or r["recipient_name"]
        choose_place(r["sender"], name.strip(), where.strip(), {"to": to, "note": note, "rec": r["id"], "said": f"{business} for {to}"})


def delete(r):
    db.x("DELETE FROM recs WHERE id=?", (r["id"],))
    db.log_event(r["id"], "deleted")


def claim(r, token):
    """If the friend opening the link is on the Vouch app too, the rec shows in their Received list."""
    me = user(token) if token else None
    if me and not r["recipient"] and me["phone"] != r["sender"]:
        db.x("UPDATE recs SET recipient=? WHERE id=? AND recipient=''", (me["phone"], r["id"]))


def passed_on(r, viewer):
    """Someone else saves a link that was meant for another friend, say in a group chat. They get their own
    copy from the same sender, so nobody's visit counts as someone else's."""
    mine = db.q1("SELECT * FROM recs WHERE sender=? AND recipient=? AND business=? AND place_id=?", (r["sender"], viewer["phone"], r["business"], r["place_id"]))
    if mine:
        return mine
    same = {k: r[k] for k in ("sender", "business", "category", "city", "area", "address", "maps_url", "place_id", "photo_name", "note")}
    rec_id = db.new_rec(**same, recipient=viewer["phone"], recipient_name="", checkin_due="")
    db.log_event(rec_id, "shared")
    return db.rec(rec_id)


def answer(r, choice, base_url):
    """The friend tapped something on the rec page: when they might go, or how it was."""
    now = db.iso()
    if r["answer"] in db.WENT:  # a rating is final
        return
    if choice in PLANS:
        db.x("UPDATE recs SET plan=?, plan_at=? WHERE id=?", (choice, now, r["id"]))
    elif choice in ANSWERS:
        db.x("UPDATE recs SET answer=?, answered_at=? WHERE id=?", (choice, now, r["id"]))
        if choice == "not_yet":  # ask again when they might go
            db.x("UPDATE recs SET plan=NULL, plan_at=NULL WHERE id=?", (r["id"],))
        else:
            u = db.user(r["sender"])
            if services.email_on() and u and u["email"]:
                services.send_email(u["email"], f"{first(friend_name(r))} went to {r['business']}",
                                    f"Good call.\n{base_url}/app/u/{u['token']}" + stop_line(u, base_url))
    else:
        return
    if not r["opened_at"]:
        db.x("UPDATE recs SET opened_at=? WHERE id=?", (now, r["id"]))


# ---------------------------------------------------------------- when to ask "Did you make it?"

def ask_at(r):
    """When it makes sense to ask, or None. Guessed from the kind of place."""
    if not r["opened_at"] or r["answer"] in db.WENT:
        return None
    days = 7 if pages.bucket(r["category"], r["business"]) in SOON else 30
    nudges = db.q("SELECT created_at FROM events WHERE rec_id=? AND kind='nudged' ORDER BY id", (r["id"],))
    if len(nudges) >= MAX_NUDGES:
        return None
    start = max(t for t in (r["opened_at"], r["plan_at"], r["answered_at"], nudges[-1]["created_at"] if nudges else None) if t)
    return datetime.fromisoformat(start) + days * DAY


def friend_gets_email(r):
    u = db.user(r["recipient"]) if r["recipient"] else None
    return u if services.email_on() and u and u["email"] else None


def send_due_emails(base_url):
    """Friends who left an email hear from Vouch itself, once per rec. For everyone else the sender does the asking."""
    n = 0
    for r in db.q("SELECT * FROM recs WHERE recipient LIKE 'app:%' AND sender LIKE 'app:%' "
                  "AND NOT EXISTS (SELECT 1 FROM events WHERE rec_id=recs.id AND kind='emailed')"):
        u = friend_gets_email(r)
        due = datetime.fromisoformat(r["plan_at"]) + 30 * DAY if r["plan"] == "someday" and r["answer"] not in db.WENT else ask_at(r)
        if not (u and due and db.now() >= due):
            continue
        sender = db.user(r["sender"])
        who = (first(sender["name"]) if sender else "") or "A friend"
        subject = f"Still want to try {r['business']}?" if r["plan"] == "someday" else f"Did you make it to {r['business']}?"
        db.log_event(r["id"], "emailed")  # first, so a problem never means emailing someone twice
        services.send_email(u["email"], subject, f"{who} vouched for it.\n{base_url}/r/{r['id']}?went=1" + stop_line(u, base_url))
        n += 1
    return n


# ---------------------------------------------------------------- html

# The look of the first mockups (docs/design-reference): white cards on light grey, a hairline around them, Inter.
CSS = pages.THEME + """
*{box-sizing:border-box}html,body{margin:0;height:100%;overflow-x:hidden}
body.chat{position:fixed;inset:0;overflow:hidden;overscroll-behavior:none;background:var(--chat)}
body{background:var(--bg);color:var(--ink);font:400 15px/1.45 Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;letter-spacing:-.006em;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
a{color:var(--ink);text-decoration:none}button,input{font:inherit;color:var(--ink)}button{cursor:pointer;-webkit-tap-highlight-color:transparent}button:active,a:active{opacity:.6}input{-webkit-appearance:none}
[hidden]{display:none!important}
p{margin:0}
.grey{color:var(--grey)}
.small,.agree{font-size:13px;color:var(--grey)}.agree{text-align:center;text-wrap:balance}.agree a,.small a{color:inherit;text-decoration:underline}
.seal,.mic{color:var(--on-mark)}
.seal{width:32px;height:32px;border-radius:16px;background:var(--mark);display:flex;align-items:center;justify-content:center;flex-shrink:0}
.seal svg{width:13px;height:13px}.seal.s{width:20px;height:20px}.seal.s svg{width:10px;height:10px}
.btn{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;height:46px;border:1px solid var(--ink);border-radius:23px;background:var(--ink);color:var(--on-ink);font-weight:600}
.btn.soft{background:var(--card);color:var(--ink);border-color:var(--line)}
.quiet{display:block;border:none;background:none;padding:0;font-size:13px;font-weight:500;color:var(--grey);text-align:center}
.line{width:100%;height:46px;border:1px solid var(--line);border-radius:14px;background:var(--card);padding:0 14px;font-size:16px;outline:none}.line:focus{border-color:var(--ink)}
::placeholder{color:var(--grey);opacity:1}

/* the chat: yours, and the one your friend sees */
.app{max-width:480px;margin:0 auto;height:100dvh;display:flex;flex-direction:column;overflow:hidden}
.head{display:flex;align-items:center;gap:10px;min-height:calc(env(safe-area-inset-top) + 60px);padding:env(safe-area-inset-top) 20px 0;flex-shrink:0}
.head b{font-size:16px;font-weight:600;flex-grow:1}.head .right{font-size:14px;font-weight:500;color:var(--grey);padding:10px 0}
.head .back{padding:10px 8px 10px 0;display:flex}
.log{flex:1 1 0;min-height:0;overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding:12px 16px 16px;display:flex;flex-direction:column;gap:8px}
.log{-webkit-mask-image:linear-gradient(transparent,black 14px);mask-image:linear-gradient(transparent,black 14px)}
.log:before{content:"";flex-grow:1}.log>*{flex-shrink:0}
.hello{margin:auto;padding-bottom:20px;text-align:center}.hello:not(:only-child){display:none}
.hello .seal{width:48px;height:48px;border-radius:24px;margin:0 auto 24px}.hello .seal svg{width:20px;height:20px}
.hello h1{margin:0;max-width:290px;font-size:24px;font-weight:600;line-height:1.3;letter-spacing:-.02em;text-wrap:balance}
.app:has(.hello:only-child) .log:before{display:none}.app:has(.hello:only-child) .head>.seal,.app:has(.hello:only-child) .head>b{visibility:hidden}
.when{align-self:center;font-size:12px;color:var(--grey);margin:10px 0 2px}
.me,.vo{max-width:80%;padding:10px 16px;white-space:pre-wrap;overflow-wrap:anywhere}
.me{align-self:flex-end;background:var(--mark);color:var(--on-mark);border-radius:20px 20px 6px 20px;margin-top:10px}
.vo{align-self:flex-start;background:var(--card);border-radius:20px 20px 20px 6px}
.typing{color:var(--grey);letter-spacing:2px}.me.typing{color:var(--on-mark)}
.card,.sent,.good{align-self:flex-start;width:78%;max-width:320px;background:var(--card);border-radius:20px 20px 20px 6px;overflow:hidden}
.card img{display:block;width:100%;height:210px;object-fit:cover}
.card .in{padding:16px}
.by{display:flex;align-items:center;gap:7px;font-size:13px;color:var(--soft);margin-bottom:8px}
.by i{font-style:normal;width:20px;height:20px;border-radius:10px;background:var(--face);font-size:10px;font-weight:600;display:flex;align-items:center;justify-content:center;color:var(--ink)}
h2{margin:0;font-size:22px;font-weight:var(--title);letter-spacing:-.02em;line-height:1.2;overflow-wrap:anywhere}
.det{font-size:13px;color:var(--grey);margin-top:4px}
.quote{margin-top:10px}
.act{margin-top:16px;display:flex;flex-direction:column;gap:12px}
.sent{padding:14px 16px 16px}
.sent .t{display:flex;align-items:center;gap:8px;font-weight:600}.sent .t span:nth-child(2){flex-grow:1;min-width:0}
.mini{display:flex;gap:12px;align-items:center;margin-top:12px}
.mini img{width:52px;height:52px;border-radius:12px;object-fit:cover;flex-shrink:0}
.mini div{min-width:0}.mini b{display:block;font-size:15px;font-weight:600}.mini span{display:block;font-size:13px;line-height:1.35;color:var(--grey);margin-top:2px}
.pill{align-self:center;max-width:100%;padding:6px 12px;font-size:12px;color:var(--grey);text-align:center}.pill b{color:var(--grey);font-weight:600}
.good .in{padding:16px 16px 14px}.good h2{margin-top:14px}.good p{margin-top:4px;color:var(--soft)}
.good .n{display:flex;align-items:center;justify-content:space-between;border-top:1px solid var(--line);margin:0 16px;padding:12px 0 14px;font-size:12px;line-height:1.5;color:var(--grey)}.good .n b{font-size:24px;font-weight:var(--title);color:var(--ink)}
.me,.vo,.card,.sent,.good,.pill{-webkit-touch-callout:none;-webkit-user-select:none;user-select:none;transition:transform .15s}.held{transform:scale(.97)}
.card input{-webkit-user-select:text;user-select:text}
.menu{position:fixed;z-index:5;width:190px;background:var(--menu);border-radius:14px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,.18)}
.menu button{width:100%;height:46px;padding:0 16px;display:flex;align-items:center;justify-content:space-between;border:none;background:none;color:var(--ink);font-size:16px}.menu button+button{box-shadow:inset 0 1px var(--fill)}
.replies{align-self:flex-start;width:78%;max-width:320px;display:flex;flex-direction:column;gap:6px}
.reply{width:100%;min-height:46px;padding:8px 16px;background:var(--card);border:none;border-radius:23px;font-weight:600}
.reply small{display:block;margin-top:1px;font-size:13px;font-weight:400;color:var(--grey)}
.card .line+.line{margin-top:8px}
.mail{align-self:flex-start;width:78%;max-width:320px;display:flex;gap:12px;align-items:center}.mail button{border:none;background:none;padding:0;font-weight:600}
.foot{padding:8px 16px calc(env(safe-area-inset-bottom) + 12px);flex-shrink:0}
.kb .foot{padding-bottom:10px}.kb .hint{display:none}
.foot form{display:flex;gap:10px;align-items:center}
.foot input{flex:1;height:44px;border:none;border-radius:22px;background:var(--card);padding:0 16px;font-size:16px;outline:none;min-width:0}
.mic{width:44px;height:44px;border-radius:22px;border:none;background:var(--mark);display:flex;align-items:center;justify-content:center;flex-shrink:0;padding:0}
#sendnote,.send{background:var(--ink);color:var(--on-ink)}
.foot input:placeholder-shown+.send{display:none}
.rec{display:flex;align-items:center;gap:10px}
.rec .drop{width:44px;height:44px;border:none;border-radius:22px;background:var(--card);display:flex;align-items:center;justify-content:center;flex-shrink:0;padding:0}
.rec .live{flex:1;min-width:0;height:44px;border-radius:22px;background:var(--card);display:flex;align-items:center;gap:10px;padding:0 16px}
.rec .live i{width:8px;height:8px;border-radius:4px;background:var(--ink);flex-shrink:0;animation:beat 1.2s ease-in-out infinite}@keyframes beat{50%{opacity:.2}}
.rec canvas{flex:1;min-width:0;height:26px}.rec time{font-size:14px;font-variant-numeric:tabular-nums;color:var(--grey)}
.hint{padding:8px 14px 0;text-align:center}

/* small pages: edit, privacy, lost link */
.start{max-width:480px;margin:0 auto;min-height:100dvh;display:flex;flex-direction:column;justify-content:center;gap:24px;padding:40px 24px}
.start h1{font-size:34px;font-weight:var(--title);letter-spacing:-.035em;line-height:1.1;margin:0}
.start form{display:flex;flex-direction:column;gap:18px}
.start label{font-size:13px;color:var(--grey)}.start label input{margin-top:6px}
.start h2{font-size:17px;font-weight:600;letter-spacing:0;margin:0 0 4px}.start section p{color:var(--grey)}
.start nav{display:flex;justify-content:space-between}
"""

CHECK = pages.CHECK
CROSS = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="m3 3 10 10M13 3 3 13"/></svg>'
COPY = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2.5"/><path d="M5.5 15H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v.5"/></svg>'
FORWARD = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m14 5 6 6-6 6M20 11h-9a7 7 0 0 0-7 7v1"/></svg>'
MIC = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>'
SEND = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5.5 11.5 12 5l6.5 6.5"/></svg>'
PIN = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></svg>'


def shell(title, body, head_extra="", body_class=""):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{e(title)}</title>{head_extra}
{pages.bar_color("#F5F5F7" if body_class == "chat" else "#FFFFFF")}
<link rel="apple-touch-icon" href="/app/icon-180.png"><link rel="icon" href="/app/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:opsz,wght@14..32,400..700&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body class="{body_class}">{body}</body></html>"""


def head_bar(back="", right=""):
    back = f'<a class="back" href="{e(back)}" aria-label="Back to your chat">{pages.BACK}</a>' if back else ""
    return f'<div class="head">{back}<span class="seal">{CHECK}</span><b>Vouch</b>{right}</div>'


# Keeps the header and text box in place when the iPhone keyboard opens.
# Also writes the times between messages the way the phone's owner would read them.
FIT = """function times(){document.querySelectorAll('.when').forEach(function(w){var d=new Date(w.dataset.ts),n=new Date(),days=Math.round((new Date(n.toDateString())-new Date(d.toDateString()))/864e5);
 w.textContent=(days<1?'Today':days<7?d.toLocaleDateString([],{weekday:'long'}):d.toLocaleDateString([],{month:'short',day:'numeric'}))+' '+d.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'});});}
times();
var app=document.querySelector('.app'),vv=window.visualViewport,full=0,log=document.getElementById('log');
function down(){log.scrollTop=log.scrollHeight;}
function fit(){if(!vv)return;app.style.height=vv.height+'px';full=Math.max(full,vv.height);document.body.classList.toggle('kb',vv.height<full-120);window.scrollTo(0,0);down();setTimeout(down,60);}
if(vv){window.addEventListener('orientationchange',function(){full=0});vv.addEventListener('resize',fit);vv.addEventListener('scroll',function(){window.scrollTo(0,0)});fit();}
"""


def hello():
    """An empty chat says what Vouch is, in one line. It leaves with the first message."""
    return f'<div class="hello"><span class="seal">{CHECK}</span><h1>{HELLO}</h1></div>'


def start_page():
    """The first screen is already the chat: what Vouch is, and the text box."""
    lost = '<a class="right grey" href="/app/lost">Been here before</a>' if services.email_on() else ""
    body = f"""<div class="app">{head_bar(right=lost)}<div class="log" id="log">{hello()}</div>
<div class="foot"><form method="post" action="/app/start"><input name="text" placeholder="{ASK}" aria-label="{ASK}" autocomplete="off" enterkeyhint="send" required maxlength="500">
<button class="mic send" aria-label="Send">{SEND}</button></form></div></div>
<script>{FIT}
document.querySelector('form').onsubmit=function(){{log.innerHTML='<div class="me"></div><div class="vo typing">•••</div>';
 log.firstChild.textContent=this.text.value;this.querySelector('button').disabled=true;}};
window.addEventListener('pageshow',function(ev){{if(ev.persisted)location.reload();}});
</script>"""
    return shell("Vouch", body, body_class="chat")


def lost_page(sent=False):
    form = """<form method="post" action="/app/lost"><input class="line" type="email" name="email" placeholder="Your email" aria-label="Your email" autocomplete="email" required maxlength="200">
<button class="btn">Send my link</button></form>"""
    return shell("Vouch", f"""<main class="start"><h1>{"Check your email." if sent else "Good to have you back."}</h1><p class="grey">{"If I know that address, your link is on its way." if sent else "Tell me your email and I’ll send your link."}</p>{"" if sent else form}</main>""")


def email_off_page(done=False):
    form = '<form method="post"><button class="btn">Stop emails</button></form>'
    return shell("Vouch", f"""<main class="start"><h1>{"Done." if done else "Too much?"}</h1><p class="grey">{"No more emails from me." if done else "I’ll stop writing and forget your address."}</p>{"" if done else form}</main>""")


def edit_page(u, r):
    base = f"/app/u/{e(u['token'])}"
    body = f"""<main class="start"><h1>What did I get wrong?</h1><form method="post" action="{base}/rec/{e(r["id"])}">
<label>Place<input class="line" name="business" value="{e(r["business"])}" maxlength="120" autocomplete="off" required></label>
<label>For<input class="line" name="to" value="{e(r["recipient_name"])}" maxlength="80" autocomplete="off" required></label>
<label>In your words<input class="line" name="note" value="{e(r["note"])}" maxlength="500" autocomplete="off"></label>
<button class="btn">Save</button></form>
<nav><a class="quiet" href="{base}">Back</a><form method="post" action="{base}/rec/{e(r["id"])}/delete"><button class="quiet">Take it back</button></form></nav></main>"""
    return shell("Edit", body)


def gone_page():
    return shell("Vouch", '<main class="start"><h1>This one’s gone.</h1></main>')


def privacy_page():
    parts = (("What I keep", "Your first name and email, if you give them. What you tell me, the lists you bring, the recs you send, receive and save, when a rec link is opened and on what kind of phone or browser, and how it was. Photos and files you add are read once, and I don’t keep them. When you share a TikTok or an Instagram post, I read its caption and the words on it, and keep its link."),
             ("What it’s for", "Delivering recs, asking if you made it, finding you a place when you ask, and learning what kind of places you like. Your email is so Vouch can reach you: reminders, and getting you back in. Nothing else."),
             ("Who sees it", "A friend sees the rec you send them. When a friend sends you one, they see that you opened or saved it, your first name, and whether you went. Never your email. They see “Loved it”, but never “It was fine”. Friends see a place in My Lists only if you turn that on, and never your notes. If you share your recs as a list, anyone with its link sees the places on it. Riya and Alexandra, who run Vouch, can see everything during the pilot."),
             ("Who helps", "Anthropic reads your messages, and the lists, photos and files you bring, and the captions of posts you share. Google finds the place. OpenAI turns voice notes into text. Resend delivers email. Railway stores the data. City names come from GeoNames."),
             ("Leaving", "Ask Riya or Alexandra and they’ll delete what I have about you."))
    body = '<main class="start"><h1>How I use your recs</h1>' + "".join(f"<section><h2>{h}</h2><p>{t}</p></section>" for h, t in parts) + "</main>"
    return shell("How Vouch uses your recs", body)


def details(r):
    where = ", ".join(dict.fromkeys(x for x in ((r["address"] or "").split(",")[0], r["area"]) if x))
    return " · ".join(x for x in (r["category"], where) if x)


def hold(r, mine=True):
    """What press and hold on a rec needs: its id, to forward it, and the words Copy takes. Copy gives the
    place's own Google Maps link, since the rec's link belongs to one friend."""
    words = "\n".join(x for x in (", ".join(x for x in (r["business"], r["area"], r["city"]) if x), r["note"] if mine else "", r["maps_url"]) if x)
    return f' data-rec="{e(r["id"])}" data-copy="{e(words)}"'


def card(r, who="", action="", held="", by=""):
    """A rec in the chat: the photo, who vouched, the place, their words, and at most one main button."""
    photo = f'<img src="/photo/{e(r["id"])}" alt="">' if r["photo_name"] else ""
    by = f'<div class="by"><i>{e(who[:1].upper())}</i><span>{e(who)} vouched for</span></div>' if who else by
    det = f'<div class="det">{e(details(r))}</div>' if details(r) else ""
    note = f'<div class="quote">“{e(r["note"])}”</div>' if r["note"] else ""
    act = f'<div class="act">{action}</div>' if action else ""
    return f'<div class="card"{held}>{photo}<div class="in">{by}<h2>{e(r["business"])}</h2>{det}{note}{act}</div></div>'


def maps_button(r, cls="btn"):
    return f'<a class="{cls}" href="{e(r["maps_url"])}">{PIN}Open in Google Maps</a>'


def replies(url, choices):
    """Quick replies under Vouch's question, all the same weight."""
    return f'<form class="replies" method="post" action="{e(url)}">' + "".join(
        f'<button class="reply" name="a" value="{k}">{v}</button>' for k, v in choices.items()) + "</form>"


def share_button(label, share, cls="btn"):
    return f"<button class=\"{cls}\" onclick='share({e(json.dumps(share))}, this)'>{e(label)}</button>"


def draft(r, u, link, newest):
    """A rec you haven't sent yet: the card your friend will get, with a button to send it."""
    to = first(friend_name(r))
    send = share_button(f"Send to {to}", {"url": link, "text": f"“{r['note']}”" if r["note"] else "", "id": r["id"]}, "btn" if newest else "btn soft")
    if u["name"]:
        return card(r, first(u["name"]), send + f'<a class="quiet" href="/app/u/{e(u["token"])}/rec/{e(r["id"])}">Edit</a>', hold(r))
    name = '<input class="line name" placeholder="Who’s it from?" aria-label="Your first name" autocomplete="given-name" maxlength="40">'
    return card(r, "", name + send + f'<div class="agree">{AGREE}</div>', hold(r))


def sent_card(r, u):
    """What a card turns into once you've sent it. Tap Edit until your friend has been."""
    fix = "" if r["answer"] in db.WENT else f'<a class="quiet" href="/app/u/{e(u["token"])}/rec/{e(r["id"])}">Edit</a>'
    photo = f'<img src="/photo/{e(r["id"])}" alt="">' if r["photo_name"] else ""
    note = r["note"] or details(r)
    return f'<div class="sent"{hold(r)}><div class="t"><span class="seal s">{CHECK}</span><span>Sent to {e(friend_name(r))}</span>{fix}</div>' \
           f'<div class="mini">{photo}<div><b>{e(r["business"])}</b>{f"<span>{e(note)}</span>" if note else ""}</div></div></div>'


def status(r):
    """The latest from your friend about a sent rec: (when, a small line in the middle of the chat), or None."""
    if not r["opened_at"]:
        return None
    saved = r["plan"] == SAVE  # "this week" and "this month" are from when friends were still asked: not news
    return (r["plan_at"] or r["opened_at"]) if saved else r["opened_at"], \
        f'<div class="pill"><b>{e(first(friend_name(r)))} {"saved it" if saved else "opened your rec"}</b> · {e(r["business"])}</div>'


def went_card(r, verified):
    """The friend went. The sender is never told "It was fine", only that they went."""
    loved = r["answer"] == "loved"
    head = f'<span class="seal">{CHECK}</span>' + ("<h2>Good call.</h2>" if loved else "")
    return f'<div class="good"><div class="in">{head}<p>{e(first(friend_name(r)))} went to {e(r["business"])}{" and loved it" if loved else ""}.</p></div>' \
           f'<div class="n"><span>Verified recs<br>Friends who went because of you</span><b>{verified}</b></div></div>'


def lately(whose, phone):
    """The recs with the latest news, oldest first. The chat shows 40 things, so it never needs more than these."""
    latest = "MAX(created_at, COALESCE(opened_at,''), COALESCE(plan_at,''), COALESCE(answered_at,''))"
    return sorted(db.q(f"SELECT *, rowid AS n FROM recs WHERE {whose} ORDER BY {latest} DESC, rowid DESC LIMIT 200", (phone,)), key=lambda r: (r["created_at"], r["n"]))


def timeline(u, base_url):
    """Your chat with Vouch: what was said, the recs you made, and news about them, in the order it happened."""
    phone, items = u["phone"], []
    for m in db.q("SELECT * FROM messages WHERE phone=? ORDER BY id DESC LIMIT 40", (phone,)):
        if m["direction"] == "found":
            for part in m["text"].split():
                r = db.rec(part)
                if not r:
                    from . import lists
                    items.append((m["created_at"], 0, m["id"], lists.chat_card(phone, part)))
                    continue
                mine = r["sender"] == phone
                sender = db.user(r["sender"])
                who = "You" if mine else first(sender["name"] if sender else "") or "A friend"
                open_it = maps_button(r, "btn soft") if mine else f'<a class="btn soft" href="/r/{e(r["id"])}">Open</a>'
                items.append((m["created_at"], 0, m["id"], card(r, who, open_it, hold(r, mine))))
        else:
            items.append((m["created_at"], 0, m["id"], f'<div class="{"me" if m["direction"] == "in" else "vo"}">{e(m["text"])}</div>'))
    recs = lately("sender=?", phone)
    unsent = [r["id"] for r in recs if not was_shared(r["id"])]
    went = sorted((r["answered_at"], r["id"]) for r in recs if r["answer"] in db.WENT)
    verified = {rec_id: n for n, (_, rec_id) in enumerate(went, db.verified_count(phone) - len(went) + 1)}  # the count as it stood after each visit
    for n, r in enumerate(recs):
        link = f"{base_url}/r/{r['id']}"
        to, place = e(first(friend_name(r))), e(r["business"])
        if r["id"] in unsent:
            items.append((r["created_at"], 1, n, draft(r, u, link, r["id"] == unsent[-1])))
            continue
        items.append((r["created_at"], 1, n, sent_card(r, u)))
        if status(r):
            items.append((status(r)[0], 2, n, status(r)[1]))
        due = None if friend_gets_email(r) else ask_at(r)
        if r["answer"] in db.WENT:
            items.append((r["answered_at"], 3, n, went_card(r, verified[r["id"]])))
        elif due and db.now() >= due:
            ask = {"url": link + "?went=1", "text": f"Did you make it to {r['business']}?", "id": r["id"], "nudge": 1}
            items.append((db.iso(due), 4, n, f'<div class="vo">Has {to} been to {place}?</div><div class="replies">{share_button(f"Ask {first(friend_name(r))}", ask, "reply")}</div>'))
    # Recs friends sent you land here too, whichever browser the link opened in, and Vouch asks you directly.
    for n, r in enumerate(lately("recipient=? AND sender LIKE 'app:%'", phone)):
        sender = db.user(r["sender"])
        who = first(sender["name"] if sender else "") or "A friend"
        items.append((r["opened_at"] or r["created_at"], 5, n, card(r, who, maps_button(r, "btn soft"), hold(r, False))))
        due = ask_at(r)
        if r["answer"] in db.WENT:
            items.append((r["answered_at"], 6, n, f'<div class="me">{ANSWERS[r["answer"]]}</div><div class="vo">{e(thanks(r, who))}</div>'))
        elif due and db.now() >= due:
            items.append((db.iso(due), 6, n, f'<div class="vo">Did you make it to {e(r["business"])}?</div>' + replies(f"/app/u/{u['token']}/went/{r['id']}", ANSWERS)))
    items.sort(key=lambda i: i[:3])
    out, before = [], None
    for when, _, _, html in items[-40:]:
        if before is None or datetime.fromisoformat(when) - datetime.fromisoformat(before) > timedelta(minutes=30):
            out.append(f'<div class="when" data-ts="{e(when)}"></div>')
        before = when
        out.append(html)
    asked = open_question(phone)
    if asked and asked.get("options"):
        out.append(replies(f"/app/u/{u['token']}/guess", {
            **{e(p["place_id"]): f"{e(p['name'])}<small>{e(spot(p, asked['options']))}</small>" for p in asked["options"]}, "else": ELSEWHERE}))
    elif asked and asked.get("names"):
        out.append(replies(f"/app/u/{u['token']}/guess", {e(n): e(n) for n in asked["names"]}))
    elif asked and "place" in asked:
        out.append(replies(f"/app/u/{u['token']}/guess", {"yes": "Yes", "no": "No"}))
    if len(recs) == 1 and not unsent and services.email_on() and not u["email"]:
        out.append(f'<div class="vo">Want me to write when {e(first(friend_name(recs[0])))} goes?</div><form class="mail" method="post" action="/app/u/{e(u["token"])}/email">'
                   '<input class="line" type="email" name="email" placeholder="Your email" aria-label="Your email" autocomplete="email" required><button>Yes</button></form>')
    return "".join(out) or hello()


# Press and hold (or right-click) anything said in the chat: Copy, or Forward. Nothing shows until you do.
MENU = f'<div class="menu" id="menu" role="menu" hidden><button type="button" role="menuitem" id="copy"><span>Copy</span>{COPY}</button><button type="button" role="menuitem" id="fwd"><span>Forward</span>{FORWARD}</button></div>'

MENU_JS = """
var menu=document.getElementById('menu'),held=null,opened=0,press,px,py;
function words(el){return el.dataset.copy||(el.querySelector('p')||el).textContent.trim().replace(/^“([^”]*)”$/,'$1');}
function letGo(){clearTimeout(press);if(held)held.classList.remove('held');held=null;menu.hidden=true;menu.querySelector('span').textContent='Copy';}
function lift(el){letGo();held=el;opened=Date.now();el.classList.add('held');menu.hidden=false;
 var r=el.getBoundingClientRect(),h=menu.offsetHeight,w=menu.offsetWidth,end=innerHeight-h-12,foot=document.querySelector('.foot').getBoundingClientRect().top-h-8;
 var top=r.bottom+8<=foot?r.bottom+8:r.top-h-8;if(top<12)top=Math.min(foot,end);
 menu.style.top=Math.max(12,top)+'px';menu.style.left=(el.classList.contains('me')?r.right-w:r.left)+'px';}
function target(ev){var t=ev.target;return t.closest('button,input,a')?null:t.closest('.log .me,.log .vo:not(.typing),.log .card,.log .sent,.log .good,.log .pill');}
log.addEventListener('pointerdown',function(ev){clearTimeout(press);var el=target(ev);if(!el||ev.button)return;px=ev.clientX;py=ev.clientY;press=setTimeout(function(){lift(el)},450);});
log.addEventListener('pointermove',function(ev){if(Math.abs(ev.clientX-px)+Math.abs(ev.clientY-py)>10)clearTimeout(press);});
['pointerup','pointercancel'].forEach(function(n){log.addEventListener(n,function(){clearTimeout(press)})});
log.addEventListener('scroll',function(){clearTimeout(press);if(held)letGo();});
log.addEventListener('contextmenu',function(ev){var el=target(ev);if(!el)return;ev.preventDefault();if(held!==el)lift(el);});
document.addEventListener('pointerdown',function(ev){if(held&&!menu.contains(ev.target)&&Date.now()-opened>50)letGo();},true);
document.addEventListener('keydown',function(ev){if(ev.key==='Escape')letGo();});
function copy(t){var done=function(){menu.querySelector('span').textContent='Copied';setTimeout(letGo,700);};
 if(navigator.clipboard)return navigator.clipboard.writeText(t).then(done,letGo);letGo();}
document.getElementById('copy').onclick=function(){if(held)copy(words(held));};
document.getElementById('fwd').onclick=function(){if(!held)return;var id=held.dataset.rec,t=words(held);
 if(id){letGo();var d=new FormData();d.append('rec',id);fetch('/app/u/'+T+'/forward',{method:'POST',body:d}).then(function(){refresh(true).then(down);});return;}
 if(navigator.share){letGo();navigator.share({text:t}).catch(function(){});}else copy(t);};
"""


# While you talk, this takes the text box's place: X to drop it, the wave shows it hears you, the arrow sends it.
RECORDER = f"""<div class="rec" id="rec" hidden><button type="button" class="drop" id="drop" aria-label="Cancel voice note">{CROSS}</button>
<div class="live"><i></i><canvas id="wave" aria-hidden="true"></canvas><time id="clock">0:00</time></div>
<button type="button" class="mic" id="sendnote" aria-label="Send voice note">{SEND}</button></div>"""

RECORDER_JS = """
var $=function(id){return document.getElementById(id)},mic=$('mic'),send=$('send'),inp=$('t'),form=$('f'),MAX=120;
function say(t){$('say').textContent=t||'';$('say').hidden=!t;}
if(mic){
 inp.addEventListener('input',function(){var has=inp.value.trim()!=='';send.hidden=!has;mic.hidden=has;});
 var note=null,sound=null;
 var clock=function(s){return Math.floor(s/60)+':'+('0'+Math.floor(s%60)).slice(-2);};
 var draw=function(){
  if(!note)return;var c=$('wave'),k=window.devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight,g=c.getContext('2d'),now=Date.now();
  if(note.ear&&now-note.last>70){var d=new Uint8Array(note.ear.fftSize),top=0;note.ear.getByteTimeDomainData(d);
   for(var i=0;i<d.length;i++)top=Math.max(top,Math.abs(d[i]-128)/128);note.bars.push(Math.min(1,top*1.6));note.last=now;}
  c.width=w*k;c.height=h*k;g.scale(k,k);g.lineCap='round';g.lineWidth=2.5;g.strokeStyle=getComputedStyle(c).color;
  var n=Math.floor(w/5),b=note.bars.slice(-n);
  for(var j=0;j<b.length;j++){var x=w-(b.length-j)*5+2,y=Math.max(1,b[j]*(h-4)/2);g.beginPath();g.moveTo(x,h/2-y);g.lineTo(x,h/2+y);g.stroke();}
  var s=(now-note.start)/1000;$('clock').textContent=clock(s);if(s>=MAX){finish(true);return;}
  requestAnimationFrame(draw);};
 var finish=function(keep){if(!note)return;var n=note;note=null;n.keep=keep;n.secs=(Date.now()-n.start)/1000;$('rec').hidden=true;form.hidden=false;
  if(n.mr.state!=='inactive')n.mr.stop();};
 $('drop').onclick=function(){finish(false);};$('sendnote').onclick=function(){finish(true);};
 mic.onclick=function(){
  if(note||mic.disabled)return;say();
  if(!navigator.mediaDevices||!window.MediaRecorder){say('This browser can’t record. Type it instead.');return;}
  mic.disabled=true;var Ctx=window.AudioContext||window.webkitAudioContext;
  try{sound=sound||(Ctx&&new Ctx());if(sound&&sound.state!=='running')sound.resume();}catch(x){sound=null;}
  navigator.mediaDevices.getUserMedia({audio:{noiseSuppression:true,autoGainControl:true}}).then(function(st){
   mic.disabled=false;var chunks=[],mr=new MediaRecorder(st,{audioBitsPerSecond:128000}),n={mr:mr,bars:[],last:0,start:Date.now()};
   try{if(sound){n.ear=sound.createAnalyser();n.ear.fftSize=1024;sound.createMediaStreamSource(st).connect(n.ear);}}catch(x){n.ear=null;}
   mr.ondataavailable=function(ev){chunks.push(ev.data)};
   mr.onstop=function(){st.getTracks().forEach(function(t){t.stop()});if(note===n)finish(false);
    if(!n.keep)return;var type=(mr.mimeType||'audio/mp4').split(';')[0],blob=new Blob(chunks,{type:type});
    if(n.secs<1||blob.size<1000){say('That was quick. Tap the mic, talk, then tap the arrow.');return;}
    var fd=new FormData();fd.append('audio',blob,'note');post(fd,bubble('me typing','•••'));};
   mr.start();n.start=Date.now();note=n;form.hidden=true;$('rec').hidden=false;$('hint').hidden=true;draw();
  }).catch(function(){mic.disabled=false;say('I can’t hear you yet. Allow the microphone for this page, or type it.');});};
}
"""


def chat_page(u, base_url):
    token = u["token"]
    # The Home Screen hint waits until the second rec, or comes with the first one a friend sent you: by then it's worth having.
    regular = db.q1(f"SELECT COUNT(*) n FROM recs WHERE sender=? AND {db.SENT}", (u["phone"],))["n"] >= 2
    came_for_a_rec = not regular and db.q1("SELECT 1 FROM recs WHERE recipient=?", (u["phone"],)) and not db.q1("SELECT 1 FROM recs WHERE sender=?", (u["phone"],))
    recs = f'<a class="right" href="/app/u/{e(token)}/recs">Recs</a>'
    ask = "Message" if regular else ASK  # they know what to say by now
    voice = bool(services.OPENAI_API_KEY)  # the mic shows only once speech-to-text is set up
    head = f'<link rel="manifest" href="/app/u/{e(token)}/manifest.json"><meta name="apple-mobile-web-app-capable" content="yes">' \
           f'<meta name="apple-mobile-web-app-title" content="Vouch"><meta name="apple-mobile-web-app-status-bar-style" content="default">'
    body = f"""<div class="app">{head_bar(right=recs)}
<div class="log" id="log">{timeline(u, base_url)}</div>
<div class="foot"><form id="f"><input id="t" placeholder="{ask}" aria-label="{ask}" autocomplete="off" enterkeyhint="send">
<button type="submit" class="mic send" id="send" aria-label="Send"{' hidden' if voice else ''}>{SEND}</button>
{f'<button type="button" class="mic" id="mic" aria-label="Voice note">{MIC}</button>' if voice else ''}</form>
{RECORDER if voice else ""}<div class="hint small" id="say" role="status" hidden></div><div class="hint small" id="hint" hidden>Keep me close: Share, then Add to Home Screen.</div></div>
{MENU}</div>
<script>{FIT}
var T={json.dumps(token)}, busy=false;
function typing(){{return [].some.call(log.querySelectorAll('input'),function(i){{return i.value||i===document.activeElement;}});}}
function refresh(now){{if(document.hidden||busy||(now!==true&&(typing()||held)))return Promise.resolve();return fetch('/app/u/'+T+'/log').then(function(r){{return r.text()}}).then(function(h){{
 if(h!==log.dataset.h){{var b=log.scrollHeight-log.scrollTop-log.clientHeight<80;log.innerHTML=h;log.dataset.h=h;times();if(b)down();}}}});}}
function bubble(cls,text){{var d=document.createElement('div');d.className=cls;d.textContent=text;log.appendChild(d);down();return d;}}
function post(body,dots){{busy=true;dots=dots||bubble('vo typing','•••');
 return fetch('/app/u/'+T+'/say',{{method:'POST',body:body}}).finally(function(){{busy=false;dots.remove();refresh(true);}});}}
document.getElementById('f').onsubmit=function(ev){{ev.preventDefault();var i=document.getElementById('t'),v=i.value.trim();if(!v)return;
 i.value='';i.dispatchEvent(new Event('input'));bubble('me',v);var fd=new FormData();fd.append('text',v);post(fd);}};
function share(s,btn){{
 var card=btn.closest('.card'),who=card&&card.querySelector('.name'),name='';
 if(who){{name=who.value.trim();if(!name){{who.focus();return;}}
  var n=new FormData();n.append('name',name);fetch('/app/u/'+T+'/name',{{method:'POST',body:n}});}}
 var done=function(){{var d=new FormData();d.append('name',name);if(s.nudge)d.append('nudge','1');
  fetch('/app/u/'+T+'/shared/'+s.id,{{method:'POST',body:d}}).then(function(){{refresh(true);}});}};
 if(navigator.share){{navigator.share({{text:s.text,url:s.url}}).then(done).catch(function(){{}});return;}}
 (navigator.clipboard?navigator.clipboard.writeText((s.text?s.text+' ':'')+s.url):Promise.resolve()).then(function(){{btn.textContent='Link copied';done();}});}}
{RECORDER_JS}{MENU_JS}var standalone=window.navigator.standalone||matchMedia('(display-mode: standalone)').matches;
if({json.dumps(bool(regular or came_for_a_rec))}&&!standalone&&/iPhone|iPad/.test(navigator.userAgent))document.getElementById('hint').hidden=false;
if('serviceWorker' in navigator)navigator.serviceWorker.register('/app/sw.js',{{scope:'/app/'}}).catch(function(){{}});
log.dataset.h=log.innerHTML;down();setInterval(refresh,8000);
document.addEventListener('visibilitychange',function(){{if(!document.hidden)refresh();}});
</script>"""
    return shell("Vouch", body, head, "chat")


def friend_talk(r, who, known, just_tapped, ask_visit, viewer):
    """What Vouch says to this friend under the card, and the quick replies for it."""
    url = f'/r/{e(r["id"])}'
    vo = lambda text: f'<div class="vo">{text}</div>'
    me = lambda key, words: f'<div class="me">{words[key]}</div>'
    agree_line = "" if known or r["plan"] or r["answer"] else f'<div class="small">{AGREE}</div>'
    if r["answer"] in db.WENT:
        return me(r["answer"], ANSWERS) + vo(f"{e(thanks(r, who))} {OPENER}") + f'<form class="replies" method="post" action="{url}/save"><button class="reply">Vouch for a place</button></form>'
    last = max(t for t in (r["opened_at"], r["plan_at"], r["answered_at"], "") if t is not None)
    back_later = bool(last) and db.now() - datetime.fromisoformat(last) >= DAY  # they came back: maybe they've been
    if not just_tapped and (ask_visit or back_later):
        return vo("Did you make it?") + replies(url + "/went", ANSWERS) + agree_line
    if just_tapped and r["answer"] == "not_yet":
        return me("not_yet", ANSWERS) + vo("No rush.")
    if viewer and r["recipient"] == viewer["phone"]:  # they use Vouch, so it's already in their chat and their Received list
        if just_tapped and not viewer["name"]:  # new here: a small profile, once. The place is kept either way
            return me(SAVE, PLANS) + vo("I’ve got it. And you are?") + profile_form(url, first(r["recipient_name"] or ""), f"/app/u/{e(viewer['token'])}")
        return (me(SAVE, PLANS) if just_tapped else "") + vo("I’ve got it. It’s in your Vouch.")
    if viewer and viewer["phone"] == r["sender"]:
        return ""
    return replies(url + "/went", {SAVE: PLANS[SAVE]}) + agree_line


def profile_form(url, name, chat):
    return f"""<form class="card" method="post" action="{url}/save"><div class="in"><input class="line" name="name" value="{e(name)}" placeholder="First name" aria-label="First name" autocomplete="given-name" required maxlength="40">
<input class="line" type="email" name="email" placeholder="Email" aria-label="Email" autocomplete="email" required maxlength="200">
<div class="act"><button class="btn">Done</button><a class="quiet" href="{chat}">Not now</a></div></div></form>"""


def thanks(r, who):
    return f"{who} will love that." if r["answer"] == "loved" else "Good to know."


def friend_page(r, sender_name, base_url, viewer=None, known=False, just_tapped=False, ask_visit=False):
    who = first(sender_name) or "A friend"
    desc = r["note"] or details(r)
    og = f'<meta property="og:title" content="{e(who)} vouched for {e(r["business"])}"><meta property="og:description" content="{e(desc)}">' \
         f'<meta property="og:site_name" content="Vouch">' + \
         (f'<meta property="og:image" content="{e(base_url)}/photo/{e(r["id"])}">' if r["photo_name"] else "")
    talk = friend_talk(r, who, known, just_tapped, ask_visit, viewer)
    body = f"""<div class="app">{head_bar(f"/app/u/{viewer['token']}" if viewer else "")}
<div class="log" id="log"><div class="when" data-ts="{e(r["created_at"])}"></div>{card(r, who, maps_button(r, "btn soft" if "And you are?" in talk else "btn"))}{talk}</div></div>
<script>{FIT}down();</script>"""
    return shell(f"{who} vouched for {r['business']}", body, og, "chat")


def manifest(u):
    return {"name": "Vouch", "short_name": "Vouch", "start_url": f"/app/u/{u['token']}", "scope": "/app/",
            # Android only: Vouch in the share sheet. iPhones don't offer this to web apps.
            "share_target": {"action": f"/app/u/{u['token']}/lists", "method": "GET", "params": {"title": "title", "text": "add", "url": "link"}},
            "display": "standalone", "background_color": "#F5F5F7", "theme_color": "#F5F5F7",
            "icons": [{"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png"}]}


SERVICE_WORKER = "self.addEventListener('fetch', function () {});\n"  # lets Android offer "Install app"
