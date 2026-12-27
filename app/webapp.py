"""The Vouch app: a web app people add to their Home Screen. No WhatsApp, Meta or Twilio needed.

Nobody signs up, and everything happens in one chat. You tell Vouch the place and who it's for, Vouch makes
the card, you add your first name, and "Send to Sam" opens the phone's share sheet so it goes out from your
own iMessage or WhatsApp. Sam opens the link (/r/<id>) and says "I'll try it" or "Save for later". Around
then Vouch asks how it was, and you hear back. You can also ask Vouch for a place: it only answers with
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

from . import db, pages, services

e = pages.e
first = pages.first
APP_PREFIX = "app:"
DAY = timedelta(hours=float(os.environ.get("APP_DAY_HOURS", "24")))  # make it tiny to test the timing below
WAIT = {"week": 7, "month": 30}  # days until we ask, by what the friend said
SOON = ("Restaurants", "Coffee", "Bars")  # if they didn't say: a week for these, a month for anything else
MAX_NUDGES = 2
log = logging.getLogger("vouch")

# How Vouch talks: the friend who remembers. See "Vouch's persona" in BRIEF.md before changing a line.
OPENER = "Where do you send everyone?"
ASK = "A place, and who it’s for"
NOT_UNDERSTOOD = "Give me a place and a person. I’ll take it from there."
NO_VOICE = "I can’t hear voice notes yet. Type it for now."
TROUBLE = "That one got away from me. Send it again?"
AGREE = 'By continuing, you accept the <a href="/privacy">privacy policy</a>.'
NONE_YET = "None of your friends have sent you one yet."
PLANS = {"yes": "I’ll try it", "someday": "Save for later", "week": "This week", "month": "This month"}
FIRST = {k: PLANS[k] for k in ("yes", "someday")}  # nobody has to turn a friend down: not answering is the no
WHEN = {k: PLANS[k] for k in ("week", "month")}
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
    """Saves it and emails their private link, which is also how they get back in on a new phone."""
    email = email.strip().lower()
    if not (services.email_on() and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
        return
    db.x("UPDATE users SET email=? WHERE phone=?", (email, u["phone"]))
    agree(u)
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

def handle(u, text, logged=False):
    """Turns a typed message or voice-note transcript into a rec card (not sent yet: you send it)."""
    phone = u["phone"]
    text = (text or "").strip()
    if not text:
        return
    if not logged:
        db.log_message(phone, "in", text)
    # If Vouch just asked a question ("Who's it for?"), read the answer together with what came before.
    last = db.q("SELECT direction, text, created_at FROM messages WHERE phone=? ORDER BY id DESC LIMIT 3", (phone,))
    context = text
    if len(last) == 3 and last[1]["direction"] == "out" and last[1]["text"].rstrip().endswith("?") and last[2]["direction"] == "in" \
            and db.now() - datetime.fromisoformat(last[1]["created_at"]) < timedelta(minutes=15):
        context = last[2]["text"] + " " + text
    try:
        intent = services.interpret(context, can_ask=True)
    except Exception:
        log.exception("app: could not read %r", text)
        return db.log_message(phone, "out", TROUBLE)
    if intent.get("intent") == "find_rec":
        found = find_recs(phone, intent.get("location_hint", ""), intent.get("category", ""))
        return db.log_message(phone, "found", " ".join(found)) if found else db.log_message(phone, "out", NONE_YET)
    if intent.get("intent") != "send_rec" or not intent.get("business_name") or not intent.get("recipient_name"):
        return db.log_message(phone, "out", intent.get("chat_reply") or NOT_UNDERSTOOD)
    to = intent["recipient_name"].strip()
    if to.lower() in ("me", "myself"):
        to = u["name"] or "you"
    place = services.find_place(intent["business_name"], intent.get("location_hint", ""))
    db.new_rec(sender=phone, recipient="", recipient_name=to,
               business=place["name"], category=place["category"], city=place["city"], area=place["area"],
               address=place["address"], maps_url=place["maps_url"], place_id=place["place_id"],
               photo_name=place["photo_name"], note=intent.get("note", ""), checkin_due="")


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


def handle_voice(u, audio, content_type):
    db.log_message(u["phone"], "in", "Voice note")
    friends = [r["recipient_name"] for r in db.q("SELECT DISTINCT recipient_name FROM recs WHERE sender=? LIMIT 50", (u["phone"],)) if r["recipient_name"]]
    try:
        text = services.transcribe(audio, content_type.split(";")[0] or "audio/mp4", names=friends)
    except Exception:  # e.g. the OpenAI account ran out of credit
        log.exception("app: could not transcribe a voice note")
        return db.log_message(u["phone"], "out", TROUBLE)
    if text is None:
        return db.log_message(u["phone"], "out", NO_VOICE)
    db.x("UPDATE messages SET text=? WHERE id=(SELECT MAX(id) FROM messages WHERE phone=?)", ("“" + text + "”", u["phone"]))
    handle(u, text, logged=True)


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
    if business and business != r["business"]:
        p = services.find_place(business)
        db.x("UPDATE recs SET business=?, category=?, city=?, area=?, address=?, maps_url=?, place_id=?, photo_name=? WHERE id=?",
             (p["name"], p["category"], p["city"], p["area"], p["address"], p["maps_url"], p["place_id"], p["photo_name"], r["id"]))
    if to and to != r["recipient_name"]:  # someone else now: back to an unsent card, out of the first person's Received
        db.x("UPDATE recs SET recipient_name=?, recipient='', opened_at=NULL, answer=NULL, answered_at=NULL, "
             "plan=NULL, plan_at=NULL WHERE id=?", (to, r["id"]))
        db.x("DELETE FROM events WHERE rec_id=? AND kind IN ('shared','nudged')", (r["id"],))
    db.x("UPDATE recs SET note=? WHERE id=?", (note, r["id"]))


def delete(r):
    db.x("DELETE FROM recs WHERE id=?", (r["id"],))
    db.log_event(r["id"], "deleted")


def claim(r, token):
    """If the friend opening the link is on the Vouch app too, the rec shows in their Received list."""
    me = user(token) if token else None
    if me and not r["recipient"] and me["phone"] != r["sender"]:
        db.x("UPDATE recs SET recipient=? WHERE id=? AND recipient=''", (me["phone"], r["id"]))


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
    """When it makes sense to ask, or None. The friend's own timing if they gave one, else a guess from the kind of place."""
    if not r["opened_at"] or r["answer"] in db.WENT or r["plan"] == "someday":
        return None
    days = WAIT.get(r["plan"]) or (7 if pages.bucket(r["category"], r["business"]) in SOON else 30)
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

FONT = "-apple-system,BlinkMacSystemFont,Inter,'Segoe UI',sans-serif"  # San Francisco on iPhone, Inter elsewhere
# Type: 28 for a page title, 20 for a place, 17 to read, 13 for the small print. Black, white and grey.
CSS = """
*{box-sizing:border-box}html,body{margin:0;height:100%;overflow-x:hidden}
body.chat{position:fixed;inset:0;overflow:hidden;overscroll-behavior:none}
body{background:#FFF;color:#111;font:400 17px/1.38 FONT;letter-spacing:-.01em;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
a{color:#111;text-decoration:none}button,input{font:inherit;letter-spacing:inherit;color:#111}button{cursor:pointer}input{border-radius:0;-webkit-appearance:none}
[hidden]{display:none!important}
h1{font-size:28px;font-weight:600;letter-spacing:-.022em;line-height:1.2;margin:0}
p{margin:0}
.grey{color:#6E6E73}
.small,.agree{font-size:13px;color:#6E6E73;letter-spacing:0}.agree{text-align:center;text-wrap:balance}.agree a{color:inherit;text-decoration:underline}
.seal{width:24px;height:24px;border-radius:12px;background:#111;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.btn{display:flex;align-items:center;justify-content:center;width:100%;height:48px;border:none;border-radius:24px;background:#111;color:#FFF;font-weight:600}
.btn.soft{background:#FFF;color:#111}
.quiet{display:block;border:none;background:none;padding:0;color:#6E6E73;text-align:center}
.line{width:100%;height:48px;border:none;border-bottom:1px solid #D1D1D6;background:none;padding:0;outline:none}.line:focus{border-color:#111}
::placeholder{color:#737378;opacity:1}

/* the chat: yours, and the one your friend sees */
.app{max-width:480px;margin:0 auto;height:100dvh;display:flex;flex-direction:column;overflow:hidden}
.head{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;height:calc(env(safe-area-inset-top) + 60px);padding:env(safe-area-inset-top) 20px 0;flex-shrink:0}
.head b{display:flex;align-items:center;gap:8px;font-weight:600;grid-column:2}.head .right{grid-column:3;justify-self:end;padding:10px 0}
.head .back{grid-column:1;justify-self:start;padding:12px 16px 12px 0;display:flex}
.log{flex:1 1 0;min-height:0;overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding:16px 20px 22px;display:flex;flex-direction:column;gap:14px}
.log:before{content:"";flex-grow:1}.log>*{flex-shrink:0}
.me,.vo{max-width:80%;border-radius:22px;padding:11px 17px;white-space:pre-wrap;overflow-wrap:anywhere}
.me{align-self:flex-end;background:#111;color:#FFF}.vo{align-self:flex-start;background:#F2F2F4}
.typing{color:#737378;letter-spacing:2px}
.card{align-self:flex-start;width:290px;max-width:88%;background:#F2F2F4;border-radius:24px;overflow:hidden}
.card img{display:block;width:100%;height:190px;object-fit:cover}
.card .in{padding:17px 18px 18px}.card h2{font-size:20px;font-weight:600;letter-spacing:-.02em;line-height:1.25;margin:0;overflow-wrap:anywhere}.card .in>*+h2{margin-top:3px}.card h2+*{margin-top:4px}
.card .map{display:inline-block;margin-top:8px}
.card .act{margin-top:16px;display:flex;flex-direction:column;gap:14px}
.sent{align-self:flex-start;max-width:88%;display:flex;gap:13px;align-items:center;background:#F2F2F4;border-radius:22px;padding:11px 18px 11px 11px}
.sent b{display:block;font-weight:600}.sent>div:last-child{min-width:0}
.tile{width:46px;height:46px;border-radius:13px;background:#FFF;color:#6E6E73;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-weight:600;object-fit:cover}
.chips{display:flex;gap:8px;flex-wrap:wrap}
.chip{height:44px;border:none;border-radius:22px;padding:0 17px;background:#F2F2F4;font-weight:500;display:flex;align-items:center}.chip.on{background:#111;color:#FFF}
.mail{display:flex;gap:12px;align-items:center}.mail button{border:none;background:none;padding:0;font-weight:600}
.foot{padding:0 20px calc(env(safe-area-inset-bottom) + 18px);flex-shrink:0}
.kb .foot{padding-bottom:10px}.kb .hint{display:none}
.foot form{display:flex;gap:8px}
.foot input{flex:1;height:48px;border:none;border-radius:24px;background:#F2F2F4;padding:0 20px;outline:none;min-width:0}
.mic{width:48px;height:48px;border-radius:24px;border:none;background:#111;display:flex;align-items:center;justify-content:center;flex-shrink:0;padding:0}
.foot input:placeholder-shown+.send{display:none}
.mic.rec{background:#6E6E73}
.hint{padding:12px 14px 0;text-align:center}

/* small pages: edit, privacy, lost link */
.start{max-width:480px;margin:0 auto;min-height:100dvh;display:flex;flex-direction:column;justify-content:center;gap:28px;padding:40px 28px}
.start form{display:flex;flex-direction:column;gap:28px}
.start label{font-size:13px;color:#6E6E73}.start label input{font-size:17px}
.start h2{font-size:17px;font-weight:600;margin:0}.start section p{color:#6E6E73}
.start nav{display:flex;justify-content:space-between}
""".replace("FONT", FONT)

CHECK = pages.CHECK
MIC = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>'
SEND = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5.5 11.5 12 5l6.5 6.5"/></svg>'


def shell(title, body, head_extra="", body_class=""):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{e(title)}</title>{head_extra}
<meta name="theme-color" content="#FFFFFF">
<link rel="apple-touch-icon" href="/app/icon-180.png"><link rel="icon" href="/app/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body class="{body_class}">{body}</body></html>"""


def head_bar(back="", right=""):
    back = f'<a class="back" href="{e(back)}" aria-label="Back to your chat">{pages.BACK}</a>' if back else ""
    return f'<div class="head">{back}<b><span class="seal">{CHECK}</span>Vouch</b>{right}</div>'


# Keeps the header and text box in place when the iPhone keyboard opens.
FIT = """var app=document.querySelector('.app'),vv=window.visualViewport,full=0,log=document.getElementById('log');
function down(){log.scrollTop=log.scrollHeight;}
function fit(){if(!vv)return;app.style.height=vv.height+'px';full=Math.max(full,vv.height);document.body.classList.toggle('kb',vv.height<full-120);window.scrollTo(0,0);down();setTimeout(down,60);}
if(vv){window.addEventListener('orientationchange',function(){full=0});vv.addEventListener('resize',fit);vv.addEventListener('scroll',function(){window.scrollTo(0,0)});fit();}
"""


def start_page():
    """The first screen is already the chat: Vouch asks, you answer."""
    lost = '<a class="right grey" href="/app/lost">Been here before</a>' if services.email_on() else ""
    body = f"""<div class="app">{head_bar(right=lost)}<div class="log" id="log"><div class="vo">{OPENER}</div></div>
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
    parts = (("What I keep", "Your first name, what you tell me, the recs you send and receive, when a rec link is opened and on what kind of phone or browser, when you think you’ll go, and how it was. Your email, only if you give it."),
             ("What it’s for", "Delivering recs, asking if you made it, finding you a place when you ask, and learning what kind of places you like. Your email is for reminders and for getting back in."),
             ("Who sees it", "A friend sees the rec you send them. When a friend sends you one, they see that you opened it, when you plan to go, and whether you went. They see “Loved it”, but never “It was fine”. If you share a list, anyone with its link sees the places on it. Riya and Alexandra, who run Vouch, can see everything during the pilot."),
             ("Who helps", "Anthropic reads your message to understand it. Google finds the place. OpenAI turns voice notes into text. Resend delivers email. Railway stores the data."),
             ("Leaving", "Ask Riya or Alexandra and they’ll delete what I have about you."))
    body = '<main class="start"><h1>How I use your recs</h1>' + "".join(f"<section><h2>{h}</h2><p>{t}</p></section>" for h, t in parts) + "</main>"
    return shell("How Vouch uses your recs", body)


def tile(r, cls="tile"):
    if r["photo_name"]:
        return f'<img class="{cls}" src="/photo/{e(r["id"])}" alt="">'
    return f'<div class="{cls}">{e((r["business"] or "?")[:1].upper())}</div>'


def details(r):
    where = ", ".join(x for x in (r["address"].split(",")[0] if r["address"] else "", r["area"]) if x)
    return " · ".join(x for x in (r["category"], where) if x)


def card(r, who="", action="", maps=False):
    """A rec in the chat: photo, who vouched, the place, their words, and at most one button."""
    photo = f'<img src="/photo/{e(r["id"])}" alt="">' if r["photo_name"] else ""
    by = f'<p class="grey"><span class="from-name">{e(who)}</span> vouched for</p>' if who else ""
    note = f'<p class="grey">“{e(r["note"])}”</p>' if r["note"] else ""
    where = r["area"] or (r["address"].split(",")[0] if r["address"] else "") or "Map"
    link = f'<a class="map" href="{e(r["maps_url"])}">{e(where)} ›</a>' if maps else ""
    act = f'<div class="act">{action}</div>' if action else ""
    return f'<div class="card">{photo}<div class="in">{by}<h2>{e(r["business"])}</h2>{note}{link}{act}</div></div>'


def chips(url, choices, main=""):
    """Quick replies under Vouch's question."""
    return f'<form class="chips" method="post" action="{e(url)}">' + "".join(
        f'<button class="chip{" on" if k == main else ""}" name="a" value="{k}">{v}</button>' for k, v in choices.items()) + "</form>"


def share_button(label, share, cls="btn"):
    return f"<button class=\"{cls}\" onclick='share({e(json.dumps(share))}, this)'>{e(label)}</button>"


def draft(r, u, link, newest):
    """A rec you haven't sent yet: the card your friend will get, with a button to send it."""
    to = first(friend_name(r))
    send = share_button(f"Send to {to}", {"url": link, "text": f"“{r['note']}”" if r["note"] else "", "id": r["id"]}, "btn" if newest else "btn soft")
    if u["name"]:
        return card(r, "", send + f'<a class="quiet" href="/app/u/{e(u["token"])}/rec/{e(r["id"])}">Edit</a>')
    name = '<input class="line name" placeholder="Who’s it from?" aria-label="Your first name" autocomplete="given-name" maxlength="40">'
    return card(r, "", name + send + f'<div class="agree">{AGREE}</div>')


def status(r):
    """The latest on a sent rec, in one line under its name."""
    to = e(first(friend_name(r)))
    if r["answer"] in db.WENT:  # the news has its own line in the chat
        return f"Sent to {to}"
    if r["plan"]:
        return {"yes": f"{to} wants to try it", "week": f"{to} says this week", "month": f"{to} says this month", "someday": f"{to} saved it for later"}.get(r["plan"], f"{to} opened it")
    return f"{to} opened it" if r["opened_at"] else f"Sent to {to}"


def timeline(u, base_url):
    """Your chat with Vouch: what was said, the recs you made, and news about them, in the order it happened."""
    phone, items = u["phone"], []
    for m in db.q("SELECT * FROM messages WHERE phone=? ORDER BY id DESC LIMIT 40", (phone,)):
        if m["direction"] == "found":
            found = [r for r in map(db.rec, m["text"].split()) if r]
            for r in found:
                mine = r["sender"] == phone
                sender = db.user(r["sender"])
                who = "You" if mine else first(sender["name"] if sender else "") or "A friend"
                open_it = "" if mine else f'<a class="btn" href="/r/{e(r["id"])}">Open</a>'
                items.append((m["created_at"], 0, m["id"], card(r, who, open_it, maps=mine)))
        else:
            items.append((m["created_at"], 0, m["id"], f'<div class="{"me" if m["direction"] == "in" else "vo"}">{e(m["text"])}</div>'))
    recs = db.q("SELECT * FROM recs WHERE sender=? ORDER BY created_at, rowid", (phone,))
    unsent = [r["id"] for r in recs if not was_shared(r["id"])]
    latest_loved = max((r for r in recs if r["answer"] == "loved"), key=lambda r: (r["answered_at"], r["created_at"]), default=None)
    for n, r in enumerate(recs):
        link = f"{base_url}/r/{r['id']}"
        to, place = e(first(friend_name(r))), e(r["business"])
        if r["id"] in unsent:
            items.append((r["created_at"], 1, n, draft(r, u, link, r["id"] == unsent[-1])))
            continue
        inner = f'{tile(r)}<div><b>{place}</b><span class="grey">{status(r)}</span></div>'
        items.append((r["created_at"], 1, n, f'<div class="sent">{inner}</div>' if r["answer"] in db.WENT else
                      f'<a class="sent" href="/app/u/{e(u["token"])}/rec/{e(r["id"])}" aria-label="Edit {place}">{inner}</a>'))
        due = None if friend_gets_email(r) else ask_at(r)
        if r["answer"] in db.WENT:
            loved = r["answer"] == "loved"
            items.append((r["answered_at"], 2, n, f'<div class="vo">{to} went to {place}{" and loved it" if loved else ""}.</div>' + ('<div class="vo">Good call.</div>' if r is latest_loved else "")))
        elif due and db.now() >= due:
            ask = {"url": link + "?went=1", "text": f"Did you make it to {r['business']}?", "id": r["id"], "nudge": 1}
            items.append((db.iso(due), 2, n, f'<div class="vo">Has {to} been to {place}?</div><div class="chips">{share_button(f"Ask {first(friend_name(r))}", ask, "chip on")}</div>'))
    # Recs friends sent you: Vouch asks you directly.
    for n, r in enumerate(db.q("SELECT * FROM recs WHERE recipient=? AND sender LIKE 'app:%'", (phone,))):
        due = ask_at(r)
        if due and db.now() >= due:
            items.append((db.iso(due), 3, n, f'<div class="vo">Did you make it to {e(r["business"])}?</div>' + chips(f"/r/{r['id']}/went", ANSWERS)))
    items.sort(key=lambda i: i[:3])
    out = [i[3] for i in items[-40:]]
    if len(recs) == 1 and not unsent and services.email_on() and not u["email"]:
        out.append(f'<div class="vo">Want me to write when {e(first(friend_name(recs[0])))} goes?</div><form class="mail" method="post" action="/app/u/{e(u["token"])}/email">'
                   '<input class="line" type="email" name="email" placeholder="Your email" aria-label="Your email" autocomplete="email" required><button>Yes</button></form>')
    return "".join(out) or f'<div class="vo">{OPENER}</div>'


def chat_page(u, base_url):
    token = u["token"]
    # The Home Screen hint waits until the second rec: by then it's worth having.
    regular = db.q1(f"SELECT COUNT(*) n FROM recs WHERE sender=? AND {db.SENT}", (u["phone"],))["n"] >= 2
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
<div class="hint small" id="hint" hidden>Keep me close: Share, then Add to Home Screen.</div></div>
</div>
<script>{FIT}
var T={json.dumps(token)}, busy=false;
function typing(){{return [].some.call(log.querySelectorAll('input'),function(i){{return i.value||i===document.activeElement;}});}}
function refresh(now){{if(busy||(now!==true&&typing()))return;fetch('/app/u/'+T+'/log').then(function(r){{return r.text()}}).then(function(h){{
 if(h!==log.dataset.h){{var b=log.scrollHeight-log.scrollTop-log.clientHeight<80;log.innerHTML=h;log.dataset.h=h;if(b)down();}}}});}}
function bubble(cls,text){{var d=document.createElement('div');d.className=cls;d.textContent=text;log.appendChild(d);down();return d;}}
function post(body){{busy=true;var dots=bubble('vo typing','•••');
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
var rec=null,chunks=[],mic=document.getElementById('mic'),send=document.getElementById('send'),inp=document.getElementById('t');
if(mic)inp.addEventListener('input',function(){{var has=inp.value.trim()!=='';send.hidden=!has;mic.hidden=has;}});
if(mic)mic.onclick=function(){{
 if(rec){{rec.stop();return;}}
 if(!navigator.mediaDevices||!window.MediaRecorder){{document.getElementById('t').focus();return;}}
 navigator.mediaDevices.getUserMedia({{audio:true}}).then(function(st){{chunks=[];rec=new MediaRecorder(st);mic.classList.add('rec');
  rec.ondataavailable=function(ev){{chunks.push(ev.data)}};
  rec.onstop=function(){{st.getTracks().forEach(function(t){{t.stop()}});mic.classList.remove('rec');var type=(rec.mimeType||'audio/mp4').split(';')[0];rec=null;
   var blob=new Blob(chunks,{{type:type}});if(blob.size<1000)return;bubble('me','Voice note');var fd=new FormData();fd.append('audio',blob,'note');post(fd);}};
  rec.start();}}).catch(function(){{document.getElementById('t').focus();}});}};
var standalone=window.navigator.standalone||matchMedia('(display-mode: standalone)').matches;
if({json.dumps(regular)}&&!standalone&&/iPhone|iPad/.test(navigator.userAgent))document.getElementById('hint').hidden=false;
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
    maps = f'<div class="chips"><a class="chip on" href="{e(r["maps_url"])}">Open in Google Maps</a></div>'
    agree_line = "" if known or r["plan"] or r["answer"] else f'<div class="small">{AGREE}</div>'
    if r["answer"] in db.WENT:
        thanks = f"{e(who)} will love that." if r["answer"] == "loved" else "Good to know."
        return me(r["answer"], ANSWERS) + vo(f"{thanks} {OPENER}") + f'<form class="chips" method="post" action="{url}/save"><button class="chip on">Vouch for a place</button></form>'
    last = max(t for t in (r["opened_at"], r["plan_at"], r["answered_at"], "") if t is not None)
    back_later = bool(last) and db.now() - datetime.fromisoformat(last) >= DAY  # they came back: maybe they've been
    if not just_tapped and (ask_visit or back_later):
        return vo("Did you make it?") + chips(url + "/went", ANSWERS) + agree_line
    if r["answer"] == "not_yet" and not r["plan"]:
        return me("not_yet", ANSWERS) + vo("No rush. When, do you think?") + chips(url + "/went", WHEN)
    if not r["plan"]:
        return chips(url + "/went", FIRST, "yes") + agree_line
    if r["plan"] == "yes":
        return me("yes", PLANS) + vo("When, do you think?") + chips(url + "/went", WHEN)
    if r["plan"] == "someday":
        remind = ""
        if viewer and services.email_on() and not viewer["email"]:
            remind = vo("Want a reminder?") + f'<form class="mail" method="post" action="{url}/save"><input class="line" type="email" name="email" placeholder="Your email" aria-label="Your email" autocomplete="email" required maxlength="200"><button>Yes</button></form>'
        return me("someday", PLANS) + vo("I’ve got it.") + (remind or maps)
    return me(r["plan"], PLANS) + vo("Enjoy it.") + maps


def friend_page(r, sender_name, base_url, viewer=None, known=False, just_tapped=False, ask_visit=False):
    who = first(sender_name) or "A friend"
    desc = r["note"] or details(r)
    og = f'<meta property="og:title" content="{e(who)} vouched for {e(r["business"])}"><meta property="og:description" content="{e(desc)}">' \
         f'<meta property="og:site_name" content="Vouch">' + \
         (f'<meta property="og:image" content="{e(base_url)}/photo/{e(r["id"])}">' if r["photo_name"] else "")
    talk = friend_talk(r, who, known, just_tapped, ask_visit, viewer)
    body = f"""<div class="app">{head_bar(f"/app/u/{viewer['token']}" if viewer else "")}
<div class="log" id="log">{card(r, who, maps="Open in Google Maps" not in talk)}{talk}</div></div>
<script>var log=document.getElementById('log');log.scrollTop=log.scrollHeight;</script>"""
    return shell(f"{who} vouched for {r['business']}", body, og, "chat")


def manifest(u):
    return {"name": "Vouch", "short_name": "Vouch", "start_url": f"/app/u/{u['token']}", "scope": "/app/",
            "display": "standalone", "background_color": "#F5F5F7", "theme_color": "#FFFFFF",
            "icons": [{"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png"}]}


SERVICE_WORKER = "self.addEventListener('fetch', function () {});\n"  # lets Android offer "Install app"
