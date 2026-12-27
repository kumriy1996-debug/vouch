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

ASK = "Who’s it for, and what’s the rec?"
NOT_UNDERSTOOD = "Tell me a place and who it’s for. A voice note works too."
NO_VOICE = "Voice notes aren’t on yet. Type it for now: the place and who it’s for."
AGREE = 'By continuing, you agree to <a href="/privacy">how Vouch uses your recs</a>.'
PLANS = {"week": "This week", "month": "This month", "someday": "Someday", "no": "Not for me"}
VISIT = {"went": "Yes", "not_yet": "Not yet"}
RATINGS = {"loved": "Loved it", "fine": "It was fine", "not_for_me": "Not for me"}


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
        return db.log_message(phone, "out", "Something went wrong on my side. Mind sending that again?")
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
body{background:#F5F5F7;color:#111;font-family:Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
a{color:#111;text-decoration:none}button{font-family:inherit}
.app{max-width:480px;margin:0 auto;height:100dvh;overflow:hidden;display:flex;flex-direction:column;background:#F5F5F7}
.head{display:flex;align-items:center;gap:10px;padding:calc(env(safe-area-inset-top) + 12px) 16px 12px;background:#FFF;border-bottom:1px solid #E5E5EA}
.head b{font-size:16px;font-weight:600;flex-grow:1}
.seal{width:36px;height:36px;border-radius:18px;background:#111;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.seal.s{width:20px;height:20px}
.myrecs{font-size:14px;font-weight:500;color:#6E6E73;margin-right:4px}
[hidden]{display:none!important}
.av{width:32px;height:32px;border-radius:16px;background:#E8E4DE;font-size:13px;font-weight:600;display:flex;align-items:center;justify-content:center}
.log{flex:1 1 0;min-height:0;overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding:16px 14px 8px;display:flex;flex-direction:column;gap:8px}
.log:before{content:"";flex-grow:1}
.log>*{flex-shrink:0}
.when{align-self:center;font-size:12px;color:#6E6E73;margin:8px 0 2px}
.me{align-self:flex-end;max-width:80%;background:#111;color:#FFF;border-radius:18px;padding:10px 14px;font-size:15px;line-height:1.4;white-space:pre-wrap}
.vo{align-self:flex-start;max-width:80%;background:#FFF;border:1px solid #E5E5EA;border-radius:18px;padding:10px 14px;font-size:15px;line-height:1.4}
.typing{color:#6E6E73;letter-spacing:2px}
.card{align-self:flex-start;width:78%;max-width:320px;background:#FFF;border:1px solid #E5E5EA;border-radius:20px;overflow:hidden}
.card img.photo{display:block;width:100%;height:190px;object-fit:cover}
.card .in{padding:14px 16px 16px}
.by{display:flex;align-items:center;gap:7px;font-size:13px;color:#3A3A3C}
.by span{width:20px;height:20px;border-radius:10px;background:#E8E4DE;font-size:10px;font-weight:600;display:flex;align-items:center;justify-content:center;color:#111}
.card h2{margin:8px 0 0;font-size:22px;font-weight:700;letter-spacing:-.02em}
.det{font-size:13px;color:#6E6E73;margin-top:4px}
.quote{font-size:15px;margin-top:12px;line-height:1.4}
.btn{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;height:46px;margin-top:14px;border:none;border-radius:23px;background:#111;color:#FFF;font-size:15px;font-weight:600;cursor:pointer}
.sent{align-self:flex-start;width:78%;max-width:300px;background:#FFF;border:1px solid #E5E5EA;border-radius:18px;padding:12px}
.sent .t{display:flex;align-items:center;gap:8px;font-size:15px;font-weight:600}
.mini{display:flex;gap:10px;align-items:center;background:#F5F5F7;border-radius:12px;padding:8px;margin-top:10px}
.tile{width:46px;height:46px;border-radius:9px;background:#E5E5EA;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-size:18px;font-weight:600;color:#3A3A3C;object-fit:cover}
.mini b{font-size:14px;font-weight:600}.mini div div{font-size:13px;color:#6E6E73;margin-top:2px;line-height:1.35}
.pill{align-self:center;background:#FFF;border:1px solid #E5E5EA;border-radius:16px;padding:6px 12px;font-size:12px;color:#6E6E73}
.pill b{color:#111;font-weight:600}
.ask{align-self:center;background:none;border:1px solid #E5E5EA;border-radius:16px;padding:6px 12px;font-size:12px;font-weight:600;color:#111;cursor:pointer}
.good{align-self:flex-start;width:78%;max-width:300px;background:#FFF;border:1px solid #E5E5EA;border-radius:20px}
.good .in{padding:18px 18px 16px}.good h3{margin:14px 0 0;font-size:22px;font-weight:700;letter-spacing:-.02em}
.good p{margin:6px 0 0;font-size:15px;line-height:1.45;color:#3A3A3C}
.good .n{display:flex;align-items:center;justify-content:space-between;border-top:1px solid #EFEFF2;padding:12px 18px;font-size:12px;color:#6E6E73;line-height:1.5}
.good .n b{font-size:24px;color:#111;font-weight:700}
.foot{background:#FFF;border-top:1px solid #E5E5EA;padding:10px 14px calc(env(safe-area-inset-bottom) + 10px)}
.kb .foot{padding-bottom:10px}.kb .hint{display:none}
.foot form{display:flex;gap:10px;align-items:center}
.foot input{flex-grow:1;height:42px;border:1px solid #E5E5EA;background:#F5F5F7;border-radius:21px;padding:0 16px;font:16px Inter,-apple-system,sans-serif;color:#111;outline:none;min-width:0}
.mic{width:44px;height:44px;border-radius:22px;border:none;background:#111;display:flex;align-items:center;justify-content:center;flex-shrink:0;cursor:pointer}
.mic.rec{background:#6E6E73}
.mic[hidden]{display:none}
.hint{font-size:12px;color:#6E6E73;text-align:center;padding:8px 20px 0}
.checkin{width:78%;max-width:320px;display:flex;flex-direction:column;gap:6px;align-self:flex-start}
.checkin form{margin:0;display:flex;flex-direction:column;gap:6px}
.who{height:44px;border:1px solid #E5E5EA;border-radius:14px;padding:0 14px;font:16px Inter,-apple-system,sans-serif;outline:none}
.checkin .q{background:#FFF;border:1px solid #E5E5EA;border-radius:18px;padding:10px 14px;font-size:15px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:6px}.two button:last-child:nth-child(odd){grid-column:1/-1}
.card .btn.soft{background:#F2F2F4;color:#111}.btn.soft svg{stroke:#111}
.checkin .quiet{border:none;background:none;height:auto;font-size:13px;font-weight:500;color:#6E6E73;padding:6px 0 0}
.checkin button.btn{background:#111;color:#FFF;border:none;height:46px;border-radius:23px;margin-top:0}
.card .who{width:100%;margin-top:14px}.card .who+.btn{margin-top:8px}
.vo form{display:flex;gap:8px;margin-top:10px}.vo .who{flex-grow:1;min-width:0}
.vo form button{height:44px;border:none;border-radius:14px;padding:0 14px;background:#F2F2F4;font-size:15px;font-weight:600;color:#111;cursor:pointer}
.checkin button{width:100%;height:44px;background:#FFF;border:1px solid #E5E5EA;border-radius:14px;font-size:15px;font-weight:600;color:#111;cursor:pointer}
.start{max-width:480px;margin:0 auto;min-height:100dvh;display:flex;flex-direction:column;justify-content:center;padding:32px 24px;background:#FFF}
.start h1{font-size:40px;font-weight:700;letter-spacing:-.04em;margin:24px 0 0;line-height:1.05}
.start p{font-size:17px;color:#6E6E73;margin:12px 0 28px;line-height:1.4}
.start input{height:50px;border:1px solid #E5E5EA;border-radius:14px;padding:0 16px;font:17px Inter,-apple-system,sans-serif;width:100%;outline:none}
.start .btn{height:50px;border-radius:25px;font-size:16px}
.quiet{display:block;width:100%;border:none;background:none;padding:12px 0 0;text-align:center;font-size:13px;font-weight:500;color:#6E6E73;cursor:pointer}
.sent .quiet{width:auto;padding:0;margin-left:auto}
.start label{display:block;font-size:13px;color:#6E6E73;margin:0 0 14px}
.start label input{margin-top:6px;color:#111}
.start p.agree,.agree{font-size:13px;color:#6E6E73;margin:14px 0 0;text-align:center;line-height:1.4}
.agree a{text-decoration:underline}
.start h2{font-size:17px;font-weight:600;margin:20px 0 0}.start h2+p{font-size:15px;margin:6px 0 0}
.get{align-self:center;font-size:13px;color:#6E6E73;margin:14px 0 4px}
.get a{color:#111;font-weight:600}
"""

CHECK = pages.CHECK
MIC = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>'
SEND = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5.5 11.5 12 5l6.5 6.5"/></svg>'
PIN = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#FFF" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></svg>'


def shell(title, body, head_extra="", body_class=""):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{e(title)}</title>{head_extra}
<meta name="theme-color" content="#FFFFFF">
<link rel="apple-touch-icon" href="/app/icon-180.png"><link rel="icon" href="/app/icon-192.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body class="{body_class}">{body}</body></html>"""


def start_page(error=""):
    body = f"""<main class="start"><div class="seal">{CHECK}</div>
<h1>Vouch</h1><p>Who are you recommending what to?</p>
<form method="post" action="/app/start" onsubmit="this.querySelector('.btn').disabled=true"><input name="text" placeholder="V&amp;O Salon for Simone" aria-label="Your rec" autocomplete="off" enterkeyhint="go" required maxlength="500" autofocus>
<button class="btn">Continue</button></form>{'<a class="quiet" href="/app/lost">Already on Vouch</a>' if services.email_on() else ''}{f'<p>{e(error)}</p>' if error else ''}</main>"""
    return shell("Vouch", body)


def lost_page(sent=False):
    form = """<form method="post" action="/app/lost"><input type="email" name="email" placeholder="Your email" autocomplete="email" required maxlength="200">
<button class="btn">Email me my link</button></form>"""
    return shell("Vouch", f"""<main class="start"><p>{"If that email is on Vouch, your link is on its way." if sent else "Get back to your Vouch."}</p>{"" if sent else form}</main>""")


def email_off_page(done=False):
    form = '<form method="post"><button class="btn">Stop emails</button></form>'
    return shell("Vouch", f"""<main class="start"><p>{"Done. Vouch won’t email you." if done else "Vouch will forget your email address."}</p>{"" if done else form}</main>""")


def edit_page(u, r):
    base = f"/app/u/{e(u['token'])}"
    body = f"""<main class="start"><form method="post" action="{base}/rec/{e(r["id"])}">
<label>Place<input name="business" value="{e(r["business"])}" maxlength="120" autocomplete="off" required></label>
<label>Who it’s for<input name="to" value="{e(r["recipient_name"])}" maxlength="80" autocomplete="off" required></label>
<label>Your words<input name="note" value="{e(r["note"])}" maxlength="500" autocomplete="off"></label>
<button class="btn">Save</button></form>
<form method="post" action="{base}/rec/{e(r["id"])}/delete"><button class="quiet">Delete</button></form>
<a class="quiet" href="{base}">Back</a></main>"""
    return shell("Edit rec", body)


def gone_page():
    return shell("Vouch", '<main class="start"><p>This rec isn’t here anymore.</p></main>')


def privacy_page():
    body = f"""<main class="start"><div class="seal">{CHECK}</div><h1>Your recs</h1>
<h2>What Vouch keeps</h2><p>Your first name, what you tell Vouch, the recs you send and receive, when a rec link is opened and on what kind of phone or browser, when you think you’ll go, whether you went, and how it was. Your email, only if you give it.</p>
<h2>What it’s for</h2><p>To deliver recs, to ask if you made it, and to learn what kind of places you like. Your email is for reminders and for getting back into Vouch.</p>
<h2>Who sees it</h2><p>A friend sees the rec you send them. When a friend sends you one, they see that you opened it, when you plan to go, and whether you went. They see “Loved it”, but never “It was fine” or “Not for me”. If you share a list, anyone with its link sees the places on it. Riya and Alexandra, who run Vouch, can see everything during the pilot.</p>
<h2>Who helps run it</h2><p>Anthropic reads your message to understand it. Google finds the place. OpenAI turns voice notes into text. Resend delivers email. Railway stores the data.</p>
<h2>Leaving</h2><p>Ask Riya or Alexandra and they’ll delete what Vouch has about you.</p></main>"""
    return shell("How Vouch uses your recs", body)


def tile(r, cls="tile"):
    if r["photo_name"]:
        return f'<img class="{cls}" src="/photo/{e(r["id"])}" alt="">'
    return f'<div class="{cls}">{e((r["business"] or "?")[:1].upper())}</div>'


def details(r):
    where = ", ".join(x for x in (r["address"].split(",")[0] if r["address"] else "", r["area"]) if x and x != "")
    return " · ".join(x for x in (r["category"], where) if x)


def rec_card(r, sender_name, button):
    photo = f'<img class="photo" src="/photo/{e(r["id"])}" alt="">' if r["photo_name"] else ""
    who = first(sender_name) or "You"  # friends only ever see a card after its sender has added a name
    note = f'<div class="quote">“{e(r["note"])}”</div>' if r["note"] else ""
    det = f'<div class="det">{e(details(r))}</div>' if details(r) else ""
    return f"""<div class="card">{photo}<div class="in"><div class="by"><span>{e(who[:1].upper())}</span>{e(who)} vouched for</div>
<h2>{e(r["business"])}</h2>{det}{note}{button}</div></div>"""


def timeline(u, base_url):
    """Your Vouch chat, built from what you said and what happened to each rec."""
    items = []  # (time, html)
    for m in db.q("SELECT * FROM messages WHERE phone=? ORDER BY id", (u["phone"],)):
        cls = "me" if m["direction"] == "in" else "vo"
        items.append((m["created_at"], f'<div class="{cls}">{e(m["text"])}</div>'))
    verified, sent = 0, 0
    for r in db.q("SELECT * FROM recs WHERE sender=? ORDER BY created_at", (u["phone"],)):
        link = f"{base_url}/r/{r['id']}"
        to = friend_name(r)
        fix = f'<a class="quiet" href="/app/u/{e(u["token"])}/rec/{e(r["id"])}">Edit</a>'
        if not was_shared(r["id"]):
            share = {"url": link, "text": f"“{r['note']}”" if r["note"] else "", "id": r["id"]}
            name = "" if u["name"] else '<input class="who" placeholder="Your first name" autocomplete="given-name" maxlength="40">'
            agree_line = "" if u["name"] else f'<div class="agree">{AGREE}</div>'
            btn = f"{name}<button class=\"btn\" onclick='share({e(json.dumps(share))}, this)'>Send to {e(first(to))}</button>{agree_line}{fix}"
            items.append((r["created_at"] + "z", rec_card(r, u["name"], btn)))
            continue
        sent += 1
        note = f'<div>{e(r["note"])}</div>' if r["note"] else ""
        items.append((r["created_at"] + "z", f'<div class="sent"><div class="t"><span class="seal s">{CHECK}</span>Sent to {e(to)}{"" if r["answer"] in db.WENT else fix}</div>'
                                              f'<div class="mini">{tile(r)}<div><b>{e(r["business"])}</b>{note}</div></div></div>'))
        if sent == 1 and services.email_on() and not u["email"]:
            items.append((r["created_at"] + "zz", f'<div class="vo">Want to know if {e(first(to))} goes?<form method="post" action="/app/u/{e(u["token"])}/email">'
                                                  '<input class="who" type="email" name="email" placeholder="Your email" autocomplete="email" required><button>Tell me</button></form></div>'))
        if r["opened_at"]:
            items.append((r["opened_at"], f'<div class="pill"><b>{e(first(to))} opened your rec</b> · {e(r["business"])}</div>'))
        going = {"week": "plans to go this week", "month": "plans to go this month", "someday": "wants to go someday"}.get(r["plan"])
        if going and r["answer"] not in db.WENT:  # "Not for me" stays between the friend and Vouch
            items.append((r["plan_at"], f'<div class="pill"><b>{e(first(to))} {going}</b> · {e(r["business"])}</div>'))
        if r["answer"] in db.WENT:
            verified += 1
            head = f'<h3>Good call.</h3><p>{e(first(to))} went to {e(r["business"])} and loved it.</p>' if r["answer"] == "loved" \
                else f'<p>{e(first(to))} went to {e(r["business"])}.</p>'
            items.append((r["answered_at"], f'<div class="good"><div class="in"><span class="seal">{CHECK}</span>{head}</div>'
                                            f'<div class="n"><span>Verified recs<br>Friends who went because of you</span><b>{verified}</b></div></div>'))
            continue
        if r["answer"] == "not_yet":
            items.append((r["answered_at"], f'<div class="pill"><b>{e(first(to))} hasn’t been yet</b> · {e(r["business"])}</div>'))
        due = None if friend_gets_email(r) else ask_at(r)
        if due and db.now() >= due:
            ask = {"url": link + "?went=1", "text": f"Did you make it to {r['business']}?", "id": r["id"], "nudge": 1}
            items.append((db.iso(due), f"<button class=\"ask\" onclick='share({e(json.dumps(ask))}, this)'>Ask {e(first(to))} if they went</button>"))
    if not items:
        return '<div class="vo">Who are you recommending what to?</div>'
    items.sort(key=lambda i: i[0])
    out, prev = [], None
    for t, h in items:
        ts = t.rstrip("z")  # the z's only put a card after the message that made it
        if prev is None or datetime.fromisoformat(ts) - datetime.fromisoformat(prev) > timedelta(minutes=30):
            out.append(f'<div class="when" data-ts="{e(ts)}"></div>')
        prev = ts
        out.append(h)
    return "".join(out)


def chat_page(u, base_url):
    token = u["token"]
    # The Home Screen hint waits until the second rec: by then it's worth having.
    regular = db.q1(f"SELECT COUNT(*) n FROM recs WHERE sender=? AND {db.SENT}", (u["phone"],))["n"] >= 2
    voice = bool(services.OPENAI_API_KEY)  # the mic shows only once speech-to-text is set up
    head = f'<link rel="manifest" href="/app/u/{e(token)}/manifest.json"><meta name="apple-mobile-web-app-capable" content="yes">' \
           f'<meta name="apple-mobile-web-app-title" content="Vouch"><meta name="apple-mobile-web-app-status-bar-style" content="default">'
    body = f"""<div class="app">
<div class="head"><span class="seal">{CHECK}</span><b>Vouch</b><a class="myrecs" href="/app/u/{e(token)}/recs">My recs</a><a class="av" href="/app/u/{e(token)}/recs" aria-label="My recs"{"" if u["name"] else " hidden"}>{e(u["name"][:1].upper())}</a></div>
<div class="log" id="log">{timeline(u, base_url)}</div>
<div class="foot"><form id="f"><input id="t" placeholder="{ASK}" autocomplete="off" enterkeyhint="send">
<button type="submit" class="mic" id="send" aria-label="Send"{' hidden' if voice else ''}>{SEND}</button>
{f'<button type="button" class="mic" id="mic" aria-label="Voice note">{MIC}</button>' if voice else ''}</form>
<div class="hint" id="hint" hidden>Add Vouch to your Home Screen: tap Share, then Add to Home Screen.</div></div>
</div>
<script>
var T={json.dumps(token)}, log=document.getElementById('log'), busy=false;
function times(){{document.querySelectorAll('.when').forEach(function(w){{var d=new Date(w.dataset.ts),n=new Date();
 var day=d.toDateString()==n.toDateString()?'Today':d.toLocaleDateString([], {{weekday:'long'}});
 w.textContent=day+' '+d.toLocaleTimeString([], {{hour:'numeric',minute:'2-digit'}});}});}}
function down(){{log.scrollTop=log.scrollHeight;}}
function typing(){{return [].some.call(log.querySelectorAll('input'),function(i){{return i.value||i===document.activeElement;}});}}
function refresh(now){{if(busy||(now!==true&&typing()))return;fetch('/app/u/'+T+'/log').then(function(r){{return r.text()}}).then(function(h){{
 if(h!==log.dataset.h){{var b=log.scrollHeight-log.scrollTop-log.clientHeight<80;log.innerHTML=h;log.dataset.h=h;times();if(b)down();}}}});}}
function bubble(cls,text){{var d=document.createElement('div');d.className=cls;d.textContent=text;log.appendChild(d);down();return d;}}
function post(body){{busy=true;var dots=bubble('vo typing','•••');
 return fetch('/app/u/'+T+'/say',{{method:'POST',body:body}}).finally(function(){{busy=false;dots.remove();refresh(true);}});}}
document.getElementById('f').onsubmit=function(ev){{ev.preventDefault();var i=document.getElementById('t'),v=i.value.trim();if(!v)return;
 i.value='';i.dispatchEvent(new Event('input'));bubble('me',v);var fd=new FormData();fd.append('text',v);post(fd);}};
function share(s,btn){{
 var who=btn.previousElementSibling,name='';
 if(who&&who.classList.contains('who')){{name=who.value.trim();if(!name){{who.focus();return;}}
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
var app=document.querySelector('.app'),vv=window.visualViewport,full=0;
function fit(){{if(!vv)return;app.style.height=vv.height+'px';full=Math.max(full,vv.height);document.body.classList.toggle('kb',vv.height<full-120);window.scrollTo(0,0);down();setTimeout(down,60);}}
if(vv){{window.addEventListener('orientationchange',function(){{full=0}});vv.addEventListener('resize',fit);vv.addEventListener('scroll',function(){{window.scrollTo(0,0)}});fit();}}
log.dataset.h=log.innerHTML;times();down();setInterval(refresh,8000);
document.addEventListener('visibilitychange',function(){{if(!document.hidden)refresh();}});
</script>"""
    return shell("Vouch", body, head, "chat")


def buttons(r, choices, two=False):
    return f'<form method="post" action="/r/{e(r["id"])}/went"><div class="{"two" if two else "checkin"}">' + \
        "".join(f'<button name="a" value="{k}">{v}</button>' for k, v in choices.items()) + "</div></form>"


def friend_question(r, who, known, just_tapped, ask_visit, change, saved):
    """The one thing to ask this friend right now."""
    place, link = e(r["business"]), f'/r/{e(r["id"])}'
    agree_line = "" if known else f'<div class="agree">{AGREE}</div>'

    def ask(text, choices, more=""):
        return f'<div class="checkin"><div class="q">{text}</div>{buttons(r, choices, two=True)}{more}{"" if just_tapped else agree_line}</div>'

    def save(label, email=False):
        box = '<input class="who" type="email" name="email" placeholder="Your email, for a reminder" autocomplete="email" maxlength="200">' if email else ""
        return f'<form method="post" action="{link}/save">{box}<button class="btn">{label}</button></form>'

    been = f'<a class="quiet" href="{link}?went=1">I’ve been</a>'
    if r["answer"] in RATINGS:
        thanks = f"Love that. I’ll let {e(who)} know." if r["answer"] == "loved" else f"Thanks. I’ll let {e(who)} know you went."
        return f'<div class="checkin"><div class="q">{thanks}</div>{save("Save this and send your own")}{agree_line}</div>'
    if r["answer"] == "went":
        return ask("How was it?", RATINGS)
    last = max(t for t in (r["opened_at"], r["plan_at"], r["answered_at"], "") if t is not None)
    back_later = bool(last) and db.now() - datetime.fromisoformat(last) >= DAY  # they came back: maybe they've been
    if not change and not just_tapped and (ask_visit or back_later):
        return ask(f"Did you make it to {place}?", VISIT)
    if r["plan"] and not change:
        change_link = f'<a class="quiet" href="{link}?change=1">Change</a>'
        if r["plan"] == "someday" and not saved:
            return f'<div class="checkin"><div class="q">Save it so you don’t lose it.</div>{save("Save", services.email_on())}{been}{change_link}{agree_line}</div>'
        text = "Got it." if r["plan"] == "no" else "Saved." if r["plan"] == "someday" else "Good. Come back to this link when you’ve been."
        return f'<div class="checkin"><div class="q">{text}</div>{been if r["plan"] != "no" else ""}{change_link}</div>'
    return ask("Think you’ll go?", PLANS, been)


def friend_page(r, sender_name, base_url, known=False, just_tapped=False, ask_visit=False, change=False, saved=False):
    who = first(sender_name) or "A friend"
    checkin = friend_question(r, who, known, just_tapped, ask_visit, change, saved)
    saving = "/save" in checkin  # one black button per screen: Maps steps back when Save is there
    maps = f'<a class="btn{" soft" if saving else ""}" href="{e(r["maps_url"])}">{PIN}Open in Google Maps</a>'
    footer = '<div class="get">Vouch for a place yourself · <a href="/app">Get Vouch</a></div>' if r["plan"] and "<button" not in checkin else ""
    desc = r["note"] or details(r)
    og = f'<meta property="og:title" content="{e(who)} vouched for {e(r["business"])}"><meta property="og:description" content="{e(desc)}">' \
         f'<meta property="og:site_name" content="Vouch">' + \
         (f'<meta property="og:image" content="{e(base_url)}/photo/{e(r["id"])}">' if r["photo_name"] else "")
    body = f"""<div class="app"><div class="head"><span class="seal">{CHECK}</span><b>Vouch</b></div>
<div class="log">{rec_card(r, who, maps)}{checkin}{footer}</div></div>"""
    return shell(f"{who} vouched for {r['business']}", body, og)


def manifest(u):
    return {"name": "Vouch", "short_name": "Vouch", "start_url": f"/app/u/{u['token']}", "scope": "/app/",
            "display": "standalone", "background_color": "#F5F5F7", "theme_color": "#FFFFFF",
            "icons": [{"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png"}]}


SERVICE_WORKER = "self.addEventListener('fetch', function () {});\n"  # lets Android offer "Install app"
