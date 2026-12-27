"""The Vouch app: a web app people add to their Home Screen. No WhatsApp, Meta or Twilio needed.

Nobody signs up. You tell Vouch the place and who it's for, Vouch makes the rec card, you add your first
name, and "Send to Sam" opens the phone's share sheet so the card goes out from your own iMessage or
WhatsApp. Sam opens the link (/r/<id>) and says when they might go ("Think you'll go?"). Around then,
Vouch gives you a "Did you make it?" text to send. Sam answers and rates it, and you see "Good call."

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
AGREE = 'By continuing, you agree to <a href="/privacy">how Vouch uses your recs</a>.'
PLANS = {"week": "This week", "month": "This month", "someday": "Someday", "no": "Not for me"}
VISIT = {"went": "Yes", "not_yet": "Not yet"}
RATINGS = {"loved": "Loved it", "fine": "Fine", "not_for_me": "Not for me"}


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
    if len(last) == 3 and last[1]["direction"] == "out" and last[2]["direction"] == "in" \
            and db.now() - datetime.fromisoformat(last[1]["created_at"]) < timedelta(minutes=15):
        context = last[2]["text"] + " " + text
    try:
        intent = services.interpret(context)
    except Exception:
        log.exception("app: could not read %r", text)
        return db.log_message(phone, "out", TROUBLE)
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


def handle_voice(u, audio, content_type):
    db.log_message(u["phone"], "in", "Voice note")
    text = services.transcribe(audio, content_type.split(";")[0] or "audio/mp4")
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
    """The friend tapped something on the rec page: when they'll go, whether they went, or how it was."""
    now = db.iso()
    if r["answer"] in RATINGS or (r["answer"] == "went" and choice not in RATINGS):
        return
    if choice in PLANS:
        db.x("UPDATE recs SET plan=?, plan_at=? WHERE id=?", (choice, now, r["id"]))
    elif choice in VISIT or choice in RATINGS:
        db.x("UPDATE recs SET answer=?, answered_at=? WHERE id=?", (choice, now, r["id"]))
        if choice == "not_yet":  # ask again when they might go
            db.x("UPDATE recs SET plan=NULL, plan_at=NULL WHERE id=?", (r["id"],))
        elif r["answer"] != "went":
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
    if not r["opened_at"] or r["answer"] in db.WENT or r["plan"] in ("someday", "no"):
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

CSS = """
*{box-sizing:border-box}html,body{margin:0;height:100%;overflow-x:hidden}
body.chat{position:fixed;inset:0;overflow:hidden;overscroll-behavior:none}
body{background:#FFF;color:#111;font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
a{color:#111;text-decoration:none}button{font-family:inherit;color:#111;cursor:pointer}input{border-radius:0;-webkit-appearance:none}
[hidden]{display:none!important}
.seal{width:28px;height:28px;border-radius:14px;background:#111;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.seal.s{width:20px;height:20px}

/* shared pieces */
.btn{display:flex;align-items:center;justify-content:center;width:100%;height:50px;border:none;border-radius:25px;background:#111;color:#FFF;font-size:16px;font-weight:600}
.btn.soft,.picks button{background:#F2F2F4;color:#111}
.quiet{border:none;background:none;padding:0;font-size:15px;color:#6E6E73}
.agree{font-size:12px;line-height:1.4;color:#6E6E73}.agree a{color:#6E6E73;text-decoration:underline}
.line{width:100%;height:48px;border:none;border-bottom:1px solid #C7C7CC;background:none;padding:0;font:17px Inter,-apple-system,sans-serif;color:#111;outline:none}.line:focus{border-color:#111}
.tile{width:48px;height:48px;border-radius:12px;background:#F2F2F4;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:18px;font-weight:600;object-fit:cover}

/* the chat: Vouch speaks in plain text, you speak in a bubble */
.app{max-width:480px;margin:0 auto;height:100dvh;overflow:hidden;display:flex;flex-direction:column}
.head{display:flex;align-items:center;justify-content:space-between;padding:calc(env(safe-area-inset-top) + 14px) 24px 10px;font-size:15px;font-weight:500}
.log{flex:1 1 0;min-height:0;overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding:16px 24px 20px;display:flex;flex-direction:column;gap:16px}
.log:before{content:"";flex-grow:1}
.log>*{flex-shrink:0}
.when{font-size:12px;color:#6E6E73;margin-top:16px}
.me{align-self:flex-end;max-width:82%;background:#F2F2F4;border-radius:20px;padding:11px 16px;font-size:16px;line-height:1.4;white-space:pre-wrap}.log>*+.me{margin-top:16px}
.vo{font-size:17px;line-height:1.4}
.vo form{display:flex;gap:12px;align-items:center}.vo form button{border:none;background:none;padding:0;font-size:15px;font-weight:600;white-space:nowrap}
.hello{font-size:34px;font-weight:700;letter-spacing:-.035em;line-height:1.1;margin:0}
.typing{color:#6E6E73;letter-spacing:2px}
.draft{display:flex;flex-direction:column;gap:16px}
.card{border:1px solid #E5E5EA;border-radius:22px;overflow:hidden}
.card img{display:block;width:100%;height:150px;object-fit:cover}
.card .in{padding:18px 20px 20px}
.by{display:flex;justify-content:space-between;gap:12px;font-size:15px;color:#6E6E73}
.card h2{margin:6px 0 0;font-size:26px;font-weight:700;letter-spacing:-.03em;line-height:1.12}
.det{font-size:15px;color:#6E6E73;margin-top:5px}
.quote{font-size:17px;margin-top:14px;line-height:1.4}
.rec{display:flex;flex-direction:column;gap:12px}
.row{display:flex;gap:12px;align-items:center}
.row>div:not(.tile){flex-grow:1;min-width:0}.row b{display:block;font-size:16px;font-weight:600;letter-spacing:-.01em}.row small{display:block;font-size:14px;color:#6E6E73;margin-top:2px}
.rec p{margin:0;font-size:17px;line-height:1.4}
.good h3{margin:0;font-size:34px;font-weight:700;letter-spacing:-.035em}.good p{margin-top:4px}
.foot{padding:8px 24px calc(env(safe-area-inset-bottom) + 16px)}
.kb .foot{padding-bottom:10px}.kb .hint{display:none}
.foot form{display:flex;align-items:center;background:#F2F2F4;border-radius:26px;padding:5px}
.foot input{flex-grow:1;height:42px;border:none;background:none;padding:0 14px;font:16px Inter,-apple-system,sans-serif;color:#111;outline:none;min-width:0}
.mic{width:42px;height:42px;border-radius:21px;border:none;background:#111;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.mic.rec{background:#6E6E73}
.hint{font-size:12px;color:#6E6E73;padding:10px 14px 0}

/* what the friend sees */
.friend{max-width:480px;margin:0 auto;min-height:100dvh;display:flex;flex-direction:column}
.place{flex-grow:1;display:flex;flex-direction:column;justify-content:center;padding:32px 24px}
.hero{display:block;width:100%;flex:1 1 0;min-height:150px;object-fit:cover}.hero+.place{flex-grow:0;padding:22px 24px}
.hero+.place .btn{margin-top:20px}.hero+.place blockquote{margin-top:14px;font-size:19px}.hero+.place h1{font-size:34px;margin-top:8px}
.from{display:flex;align-items:center;gap:8px;font-size:15px;color:#6E6E73}
.friend h1{font-size:38px;font-weight:700;letter-spacing:-.035em;line-height:1.08;margin:12px 0 0}
.friend .det{margin-top:8px}
.friend blockquote{margin:24px 0 0;font-size:21px;line-height:1.4;letter-spacing:-.01em}
.place .btn{margin-top:28px}
.talk{border-top:1px solid #E5E5EA;padding:22px 24px calc(env(safe-area-inset-bottom) + 24px);display:flex;flex-direction:column;align-items:flex-start;gap:14px;min-height:196px}
.talk h2{font-size:19px;font-weight:600;letter-spacing:-.015em;line-height:1.3;margin:0}
.talk form{width:100%}.talk .line{margin-bottom:14px}
.picks{display:grid;gap:8px;grid-template-columns:1fr 1fr}.picks.n3{grid-template-columns:1fr 1fr 1fr}
.picks button{height:48px;border:none;border-radius:14px;font-size:15px;font-weight:600}

/* small pages: edit, privacy, lost link */
.start{max-width:480px;margin:0 auto;min-height:100dvh;display:flex;flex-direction:column;justify-content:center;gap:20px;padding:32px 24px}
.start h1{font-size:34px;font-weight:700;letter-spacing:-.035em;margin:0;line-height:1.1}
.start h2{font-size:17px;font-weight:600;margin:0 0 4px}.start p{font-size:16px;color:#6E6E73;margin:0;line-height:1.45}
.start form{display:flex;flex-direction:column;gap:20px}
.start label{font-size:13px;color:#6E6E73}
.start nav{display:flex;justify-content:space-between}
"""

CHECK = pages.CHECK
MIC = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>'
SEND = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5.5 11.5 12 5l6.5 6.5"/></svg>'


def shell(title, body, head_extra="", body_class=""):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{e(title)}</title>{head_extra}
<meta name="theme-color" content="#FFFFFF">
<link rel="apple-touch-icon" href="/app/icon-180.png"><link rel="icon" href="/app/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body class="{body_class}">{body}</body></html>"""


HEAD = f'<div class="head"><span class="seal">{CHECK}</span>%s</div>'
# Keeps the header and text box in place when the iPhone keyboard opens.
FIT = """var app=document.querySelector('.app'),vv=window.visualViewport,full=0,log=document.getElementById('log');
function down(){log.scrollTop=log.scrollHeight;}
function fit(){if(!vv)return;app.style.height=vv.height+'px';full=Math.max(full,vv.height);document.body.classList.toggle('kb',vv.height<full-120);window.scrollTo(0,0);down();setTimeout(down,60);}
if(vv){window.addEventListener('orientationchange',function(){full=0});vv.addEventListener('resize',fit);vv.addEventListener('scroll',function(){window.scrollTo(0,0)});fit();}
"""


def start_page():
    """The first screen is already the chat: Vouch asks, you answer."""
    lost = '<a class="quiet" href="/app/lost">Been here before</a>' if services.email_on() else ""
    body = f"""<div class="app">{HEAD % lost}<div class="log" id="log"><h1 class="hello">{OPENER}</h1></div>
<div class="foot"><form method="post" action="/app/start"><input name="text" placeholder="{ASK}" aria-label="{ASK}" autocomplete="off" enterkeyhint="send" required maxlength="500">
<button class="mic" aria-label="Send">{SEND}</button></form></div></div>
<script>{FIT}
document.querySelector('form').onsubmit=function(){{log.innerHTML='<div class="me"></div><div class="vo typing">•••</div>';
 log.firstChild.textContent=this.text.value;this.querySelector('button').disabled=true;}};
window.addEventListener('pageshow',function(ev){{if(ev.persisted)location.reload();}});
</script>"""
    return shell("Vouch", body, body_class="chat")


def lost_page(sent=False):
    form = """<form method="post" action="/app/lost"><input class="line" type="email" name="email" placeholder="Your email" aria-label="Your email" autocomplete="email" required maxlength="200">
<button class="btn">Send my link</button></form>"""
    return shell("Vouch", f"""<main class="start"><h1>{"Check your email." if sent else "Good to have you back."}</h1><p>{"If I know that address, your link is on its way." if sent else "Tell me your email and I’ll send your link."}</p>{"" if sent else form}</main>""")


def email_off_page(done=False):
    form = '<form method="post"><button class="btn">Stop emails</button></form>'
    return shell("Vouch", f"""<main class="start"><h1>{"Done." if done else "Too much?"}</h1><p>{"No more emails from me." if done else "I’ll stop writing and forget your address."}</p>{"" if done else form}</main>""")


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
    return shell("Vouch", '<main class="start"><h1>This one’s gone.</h1><p>Whoever sent it took it back.</p></main>')


def privacy_page():
    parts = (("What I keep", "Your first name, what you tell me, the recs you send and receive, when a rec link is opened and on what kind of phone or browser, when you think you’ll go, whether you went, and how it was. Your email, only if you give it."),
             ("What it’s for", "Delivering recs, asking if you made it, and learning what kind of places you like. Your email is for reminders and for getting back in."),
             ("Who sees it", "A friend sees the rec you send them. When a friend sends you one, they see that you opened it, when you plan to go, and whether you went. They see “Loved it”, but never “Fine” or “Not for me”. If you share a list, anyone with its link sees the places on it. Riya and Alexandra, who run Vouch, can see everything during the pilot."),
             ("Who helps", "Anthropic reads your message to understand it. Google finds the place. OpenAI turns voice notes into text. Resend delivers email. Railway stores the data."),
             ("Leaving", "Ask Riya or Alexandra and they’ll delete what I have about you."))
    body = '<main class="start"><h1>How I use your recs</h1>' + "".join(f"<section><h2>{h}</h2><p>{t}</p></section>" for h, t in parts) + "</main>"
    return shell("How Vouch uses your recs", body)


def tile(r, cls="tile"):
    if r["photo_name"]:
        return f'<img class="{cls}" src="/photo/{e(r["id"])}" alt="">'
    return f'<div class="{cls}">{e((r["business"] or "?")[:1].upper())}</div>'


def details(r):
    where = ", ".join(x for x in (r["address"].split(",")[0] if r["address"] else "", r["area"]) if x and x != "")
    return " · ".join(x for x in (r["category"], where) if x)


def rec_card(r, sender_name, edit=""):
    """The rec as the friend will see it."""
    photo = f'<img src="/photo/{e(r["id"])}" alt="">' if r["photo_name"] else ""
    note = f'<div class="quote">“{e(r["note"])}”</div>' if r["note"] else ""
    det = f'<div class="det">{e(details(r))}</div>' if details(r) else ""
    return f"""<div class="card">{photo}<div class="in"><div class="by"><span><i class="from-name" style="font-style:normal">{e(first(sender_name) or "You")}</i> vouched for</span>{edit}</div>
<h2>{e(r["business"])}</h2>{det}{note}</div></div>"""


def share_button(label, share, soft=False):
    return f"<button class=\"btn{' soft' if soft else ''}\" onclick='share({e(json.dumps(share))}, this)'>{e(label)}</button>"


def draft(r, u, link, edit):
    """A rec you haven't sent yet: the card, one question if we don't know your name, one button."""
    to = first(friend_name(r))
    send = share_button(f"Send to {to}", {"url": link, "text": f"“{r['note']}”" if r["note"] else "", "id": r["id"]})
    ask = "" if u["name"] else '<div class="vo">Who should I say it’s from?<input class="line name" placeholder="Your first name" aria-label="Your first name" autocomplete="given-name" maxlength="40"></div>'
    return f'<div class="draft">{rec_card(r, u["name"], edit)}{ask}{send}{"" if u["name"] else f"""<div class="agree">{AGREE}</div>"""}</div>'


def news(r, link):
    """The latest on a sent rec, as (when, html): one line from Vouch, never a trail of them."""
    to, place = e(first(friend_name(r))), e(r["business"])
    if r["answer"] == "loved":
        return r["answered_at"], f'<div class="good"><h3>Good call.</h3><p>{to} went and loved it.</p></div>'
    if r["answer"] in db.WENT:
        return r["answered_at"], f"<p>{to} went.</p>"
    due = None if friend_gets_email(r) else ask_at(r)
    if due and db.now() >= due:
        ask = {"url": link + "?went=1", "text": f"Did you make it to {r['business']}?", "id": r["id"], "nudge": 1}
        return db.iso(due), f"<p>{to} might have been by now.</p>" + share_button(f"Ask {first(friend_name(r))}", ask, soft=True)
    if r["plan"] in ("week", "month", "someday"):
        return r["plan_at"], {"week": f"<p>{to} says this week.</p>", "month": f"<p>{to} says this month.</p>",
                              "someday": f"<p>{to} is keeping it for someday.</p>"}[r["plan"]]
    if r["answer"] == "not_yet":
        return r["answered_at"], f"<p>{to} hasn’t made it yet.</p>"
    if r["opened_at"]:
        return r["opened_at"], f"<p>{to} opened it.</p>"
    return r["created_at"], f"<p>It’s with {to}. I’ll tell you when there’s news.</p>"


def timeline(u, base_url):
    """Your Vouch chat, built from what you said and the latest on each rec."""
    items = []  # (time, html)
    for m in db.q("SELECT * FROM messages WHERE phone=? ORDER BY id", (u["phone"],)):
        cls = "me" if m["direction"] == "in" else "vo"
        items.append((m["created_at"], f'<div class="{cls}">{e(m["text"])}</div>'))
    sent = 0
    for r in db.q("SELECT * FROM recs WHERE sender=? ORDER BY created_at", (u["phone"],)):
        link = f"{base_url}/r/{r['id']}"
        edit = "" if r["answer"] in db.WENT else f'<a class="quiet" href="/app/u/{e(u["token"])}/rec/{e(r["id"])}">Edit</a>'
        if not was_shared(r["id"]):
            items.append((r["created_at"] + "z", draft(r, u, link, edit)))
            continue
        sent += 1
        when, line = news(r, link)
        items.append((when + "z", f'<div class="rec"><div class="row">{tile(r)}<div><b>{e(r["business"])}</b><small>For {e(friend_name(r))}</small></div>{edit}</div>{line}</div>'))
        if sent == 1 and services.email_on() and not u["email"]:
            items.append((when + "zz", f'<div class="vo">Want me to write when {e(first(friend_name(r)))} goes?<form method="post" action="/app/u/{e(u["token"])}/email">'
                                       '<input class="line" type="email" name="email" placeholder="Your email" aria-label="Your email" autocomplete="email" required><button>Yes</button></form></div>'))
    if not items:
        return f'<h1 class="hello">{OPENER}</h1>'
    items.sort(key=lambda i: i[0])
    out, prev = [], None
    for t, h in items:
        ts = t.rstrip("z")  # the z's only put a card after the message that made it
        if prev and datetime.fromisoformat(ts) - datetime.fromisoformat(prev) > timedelta(hours=3):
            out.append(f'<div class="when" data-ts="{e(ts)}"></div>')
        prev = ts
        out.append(h)
    return "".join(out)


def chat_page(u, base_url):
    token = u["token"]
    # The Home Screen hint waits until the second rec: by then it's worth having.
    regular = db.q1(f"SELECT COUNT(*) n FROM recs WHERE sender=? AND {db.SENT}", (u["phone"],))["n"] >= 2
    recs = f'<a href="/app/u/{e(token)}/recs">My recs</a>'
    voice = bool(services.OPENAI_API_KEY)  # the mic shows only once speech-to-text is set up
    head = f'<link rel="manifest" href="/app/u/{e(token)}/manifest.json"><meta name="apple-mobile-web-app-capable" content="yes">' \
           f'<meta name="apple-mobile-web-app-title" content="Vouch"><meta name="apple-mobile-web-app-status-bar-style" content="default">'
    body = f"""<div class="app">{HEAD % recs}
<div class="log" id="log">{timeline(u, base_url)}</div>
<div class="foot"><form id="f"><input id="t" placeholder="{ASK}" aria-label="{ASK}" autocomplete="off" enterkeyhint="send">
<button type="submit" class="mic" id="send" aria-label="Send"{' hidden' if voice else ''}>{SEND}</button>
{f'<button type="button" class="mic" id="mic" aria-label="Voice note">{MIC}</button>' if voice else ''}</form>
<div class="hint" id="hint" hidden>Keep me on your Home Screen. Tap Share, then Add to Home Screen.</div></div>
</div>
<script>{FIT}
var T={json.dumps(token)}, busy=false;
function times(){{document.querySelectorAll('.when').forEach(function(w){{var d=new Date(w.dataset.ts),n=new Date();
 var day=d.toDateString()==n.toDateString()?'Today':d.toLocaleDateString([], {{weekday:'long'}});
 w.textContent=day+' '+d.toLocaleTimeString([], {{hour:'numeric',minute:'2-digit'}});}});}}
function typing(){{return [].some.call(log.querySelectorAll('input'),function(i){{return i.value||i===document.activeElement;}});}}
function refresh(now){{if(busy||(now!==true&&typing()))return;fetch('/app/u/'+T+'/log').then(function(r){{return r.text()}}).then(function(h){{
 if(h!==log.dataset.h){{var b=log.scrollHeight-log.scrollTop-log.clientHeight<80;log.innerHTML=h;log.dataset.h=h;times();if(b)down();}}}});}}
function bubble(cls,text){{var d=document.createElement('div');d.className=cls;d.textContent=text;log.appendChild(d);down();return d;}}
function post(body){{busy=true;var dots=bubble('vo typing','•••');
 return fetch('/app/u/'+T+'/say',{{method:'POST',body:body}}).finally(function(){{busy=false;dots.remove();refresh(true);}});}}
document.getElementById('f').onsubmit=function(ev){{ev.preventDefault();var i=document.getElementById('t'),v=i.value.trim();if(!v)return;
 i.value='';i.dispatchEvent(new Event('input'));bubble('me',v);var fd=new FormData();fd.append('text',v);post(fd);}};
function share(s,btn){{
 var card=btn.closest('.draft'),who=card&&card.querySelector('.name'),name='';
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
log.addEventListener('input',function(ev){{var i=ev.target,d=i.closest('.draft');if(d&&i.classList.contains('name'))d.querySelector('.from-name').textContent=i.value.trim()||'You';}});
log.dataset.h=log.innerHTML;times();down();setInterval(refresh,8000);
document.addEventListener('visibilitychange',function(){{if(!document.hidden)refresh();}});
</script>"""
    return shell("Vouch", body, head, "chat")


def friend_question(r, who, known, just_tapped, ask_visit, change, saved):
    """The one thing to say or ask this friend right now, with at most one quiet link under it."""
    link = f'/r/{e(r["id"])}'

    def show(text, controls="", agree=False):
        return f'<h2>{text}</h2>{controls}' + (f'<div class="agree">{AGREE}</div>' if agree and not known else "")

    def ask(text, choices):
        btns = "".join(f'<button name="a" value="{k}">{v}</button>' for k, v in choices.items())
        return show(text, f'<form method="post" action="{link}/went" class="picks n{len(choices)}">{btns}</form>', agree=not just_tapped)

    def save(label, email=False):
        box = '<input class="line" type="email" name="email" placeholder="Your email, if you’d like a reminder" autocomplete="email" maxlength="200">' if email else ""
        return f'<form method="post" action="{link}/save">{box}<button class="btn">{label}</button></form>'

    def quiet(label, query):
        return f'<a class="quiet" href="{link}?{query}=1">{label}</a>'

    if r["answer"] in RATINGS:
        thanks = f"{e(who)} will love that." if r["answer"] == "loved" else f"Good to know. I’ll tell {e(who)} you went."
        return show(f"{thanks} Now you. {OPENER}", save("Vouch for a place"), agree=True)
    if r["answer"] == "went":
        return ask("How was it?", RATINGS)
    last = max(t for t in (r["opened_at"], r["plan_at"], r["answered_at"], "") if t is not None)
    back_later = bool(last) and db.now() - datetime.fromisoformat(last) >= DAY  # they came back: maybe they've been
    if not change and not just_tapped and (ask_visit or back_later):
        return ask("Did you make it?", VISIT)
    if r["plan"] and not change:
        if r["plan"] == "someday":
            return show("I’ve got it. It’ll be here when you want it.", quiet("I’ve been", "went")) if saved else show("No rush. Want me to hold on to it?", save("Keep it", services.email_on()), agree=True)
        if r["plan"] == "no":
            return show("Fair enough.", quiet("Changed my mind", "change"))
        return show(f"Enjoy it. {e(who)} will want to hear.", quiet("I’ve been", "went"))
    return ask("Still thinking you’ll go?" if r["answer"] == "not_yet" else "Think you’ll go?", PLANS)


def friend_page(r, sender_name, base_url, known=False, just_tapped=False, ask_visit=False, change=False, saved=False):
    who = first(sender_name) or "A friend"
    question = friend_question(r, who, known, just_tapped, ask_visit, change, saved)
    # One black button per screen: Maps steps back when there's something to save or send.
    maps = f'<a class="btn{" soft" if "/save" in question else ""}" href="{e(r["maps_url"])}">Open in Google Maps</a>'
    photo = f'<img class="hero" src="/photo/{e(r["id"])}" alt="">' if r["photo_name"] else ""
    note = f'<blockquote>“{e(r["note"])}”</blockquote>' if r["note"] else ""
    det = f'<div class="det">{e(details(r))}</div>' if details(r) else ""
    desc = r["note"] or details(r)
    og = f'<meta property="og:title" content="{e(who)} vouched for {e(r["business"])}"><meta property="og:description" content="{e(desc)}">' \
         f'<meta property="og:site_name" content="Vouch">' + \
         (f'<meta property="og:image" content="{e(base_url)}/photo/{e(r["id"])}">' if r["photo_name"] else "")
    body = f"""<main class="friend">{photo}<div class="place"><div class="from"><span class="seal s">{CHECK}</span>{e(who)} vouched for</div>
<h1>{e(r["business"])}</h1>{det}{note}{maps}</div><div class="talk">{question}</div></main>"""
    return shell(f"{who} vouched for {r['business']}", body, og)


def manifest(u):
    return {"name": "Vouch", "short_name": "Vouch", "start_url": f"/app/u/{u['token']}", "scope": "/app/",
            "display": "standalone", "background_color": "#F5F5F7", "theme_color": "#FFFFFF",
            "icons": [{"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png"}]}


SERVICE_WORKER = "self.addEventListener('fetch', function () {});\n"  # lets Android offer "Install app"
