"""The conversation. Every message to Vouch comes through handle().

Flow (see BRIEF.md):
  1. Riya: "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona."  (text or voice note)
  2. Vouch -> Alexandra: "Riya vouched for V&O Salon ..." + link that opens Google Maps
     Vouch -> Riya:      "Sent to Alexandra Zaoui ✓"
  3. Alexandra taps the link -> Riya: "Alexandra opened your rec"
  4. Days later, Vouch -> Alexandra: "Did you make it to V&O Salon?" 1/2/3
  5. Alexandra: "1" -> Riya: "Good call. Alexandra went to V&O Salon and loved it."
"""

import json
import logging
import os
import re
from datetime import timedelta

from . import db, services

log = logging.getLogger("vouch")

PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
CHECKIN_DELAY_HOURS = float(os.environ.get("CHECKIN_DELAY_HOURS", "72"))
# Approved WhatsApp templates (Twilio Content SIDs). Leave empty while testing in the sandbox.
TEMPLATE_REC = os.environ.get("TWILIO_TEMPLATE_REC") or os.environ.get("META_TEMPLATE_REC", "")          # {{1}} sender first name, {{2}} place, {{3}} note, {{4}} rec id
TEMPLATE_CHECKIN = os.environ.get("TWILIO_TEMPLATE_CHECKIN") or os.environ.get("META_TEMPLATE_CHECKIN", "")  # {{1}} place  (quick replies: Yes, loved it / Yes, it was fine / Not yet)
TEMPLATE_UPDATE = os.environ.get("TWILIO_TEMPLATE_UPDATE") or os.environ.get("META_TEMPLATE_UPDATE", "")    # {{1}} one line of news for the sender

ANSWERS = {
    "loved": ("1", "yes, loved it", "loved it", "loved", "yes loved it"),
    "fine": ("2", "yes, it was fine", "it was fine", "fine", "yes"),
    "not_yet": ("3", "not yet", "no", "nope", "not yet!"),
}


def first(name):
    return (name or "").split()[0] if name else "A friend"


def rec_link(rec_id):
    return f"{PUBLIC_BASE_URL}/r/{rec_id}"


def say(phone, text):
    """Free-form reply. Fine for replies: the person just messaged us."""
    services.send(phone, text)
    db.log_message(phone, "out", text)


def notify(phone, text):
    """A message Vouch starts (opened / went). Outside the 24h window it needs the update template."""
    if phone.startswith("app:"):  # app users see this in their Vouch chat instead
        return
    if TEMPLATE_UPDATE and not db.in_reply_window(phone):
        services.send(phone, content_sid=TEMPLATE_UPDATE, variables={"1": text})
    else:
        services.send(phone, text)
    db.log_message(phone, "out", text)


def normalize_phone(raw):
    if (raw or "").strip().startswith("tg:"):  # a Telegram user id
        return raw.strip()
    digits = re.sub(r"[^\d+]", "", raw or "")
    if digits.startswith("+"):
        return digits
    digits = digits.lstrip("0")
    if len(digits) == 10:  # assume US
        return "+1" + digits
    return "+" + digits if digits else ""


def parse_vcard(text):
    name = re.search(r"^FN[^:]*:(.+)$", text, re.M)
    tel = re.search(r"^TEL[^:]*:(.+)$", text, re.M)
    return ((name.group(1).strip() if name else ""), normalize_phone(tel.group(1)) if tel else "")


def parse_answer(text):
    t = (text or "").strip().lower().rstrip(".!")
    for key, words in ANSWERS.items():
        if t in words:
            return key
    return None


# ---------------------------------------------------------------- entry point

def handle(phone, profile_name, body, media, button_text=""):
    """phone: E.164. media: list of {url, type}. button_text: quick-reply button title, if any."""
    try:
        sender = db.touch_user(phone, profile_name)
        body = (body or "").strip()
        db.log_message(phone, "in", body or "[media]")

        vcards, image = [], None
        for m in media:
            t = (m.get("type") or "").lower()
            if "vcard" in t:
                vcards.append(m.get("data") or services.download_media(m["url"]).decode("utf-8", "ignore"))
            elif t.startswith("audio/"):
                text = services.transcribe(services.download_media(m["url"]), t)
                if text is None:
                    return say(phone, "Voice notes aren’t on yet. Type it for now: the place and who it’s for.")
                body = (body + " " + text).strip()
            elif t in ("image/jpeg", "image/png", "image/webp", "image/gif") and image is None:
                image = (services.b64(services.download_media(m["url"])), t)

        # 1. An answer to "Did you make it to …?"
        answer = parse_answer(button_text or body)
        if answer:
            open_q = db.q1("SELECT * FROM recs WHERE recipient=? AND checkin_sent_at IS NOT NULL AND checkin_sent_at != '' "
                           "AND (answered_at IS NULL OR answered_at = '') ORDER BY checkin_sent_at DESC", (phone,))
            if open_q:
                return record_answer(open_q, answer)

        # 2. Something Vouch asked for (a contact card, or which Alexandra)
        p = db.get_pending(phone)
        if p:
            data = json.loads(p["data"])
            if p["kind"] == "need_contact" and (vcards or re.fullmatch(r"[\d\s()+.-]{10,}", body or "")):
                name, number = parse_vcard(vcards[0]) if vcards else (data["recipient_name"], normalize_phone(body))
                if not number:
                    return say(phone, "I couldn’t read a number on that contact. Try sharing it again?")
                name = name or data["recipient_name"]
                db.add_contact(phone, name, number)
                db.clear_pending(phone)
                return send_rec(sender, {"name": name, "phone": number}, data, first_time=True)
            if p["kind"] == "choose":
                pick = choose(data["options"], body)
                if pick:
                    db.clear_pending(phone)
                    return send_rec(sender, pick, data)

        # 3. A new request
        known = [r["name"] for r in db.q("SELECT name FROM contacts WHERE owner=?", (phone,))]
        intent = services.interpret(body, *(image or (None, None)), known_contacts=known)
        kind = intent.get("intent")
        if kind == "my_recs":
            return say(phone, f"Everything you’ve vouched for, and everything friends sent you:\n{PUBLIC_BASE_URL}/me/{sender['token']}")
        if kind != "send_rec" or not intent.get("business_name") or not intent.get("recipient_name"):
            return say(phone, intent.get("chat_reply") or "Tell me a place and who it’s for. A voice note works too.")

        request = {k: intent.get(k, "") for k in ("recipient_name", "business_name", "location_hint", "note")}
        to = request["recipient_name"].strip().lower()
        if to in ("me", "myself") or (sender["name"] and to == sender["name"].strip().lower()):
            matches = [{"name": sender["name"] or "you", "phone": phone}]  # vouching to yourself: handy for solo testing
        else:
            matches = db.find_contacts(phone, request["recipient_name"])
        if len(matches) == 1:
            db.clear_pending(phone)
            return send_rec(sender, matches[0], request)
        if len(matches) > 1:
            options = matches[:4]
            db.set_pending(phone, "choose", json.dumps({**request, "options": options}))
            lines = "\n".join(f"{i + 1} · {o['name']}" for i, o in enumerate(options))
            return say(phone, f"Which {first(request['recipient_name'])}?\n{lines}")
        db.set_pending(phone, "need_contact", json.dumps(request))
        return say(phone, f"Which {request['recipient_name']}? Share their contact once and I’ll remember.")
    except Exception:
        log.exception("failed handling message from %s", phone)
        say(phone, "Something went wrong on my side. Mind sending that again?")


def choose(options, body):
    t = (body or "").strip().lower()
    if t.isdigit() and 1 <= int(t) <= len(options):
        return options[int(t) - 1]
    hits = [o for o in options if t and t in o["name"].lower()]
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------- sending a rec

def send_rec(sender, recipient, request, first_time=False):
    place = services.find_place(request["business_name"], request.get("location_hint", ""))
    rec_id = db.new_rec(
        sender=sender["phone"], recipient=recipient["phone"], recipient_name=recipient["name"],
        business=place["name"], category=place["category"], city=place["city"], area=place["area"],
        address=place["address"], maps_url=place["maps_url"], place_id=place["place_id"],
        photo_name=place["photo_name"], note=request.get("note", ""),
        checkin_due=db.iso(db.now() + timedelta(hours=CHECKIN_DELAY_HOURS)),
    )
    db.add_contact(sender["phone"], recipient["name"], recipient["phone"])

    who = first(sender["name"]) if sender["name"] else "A friend"
    details = " · ".join(x for x in (place["category"], place["area"]) if x)
    note = request.get("note", "").strip()
    body = f"*{who} vouched for {place['name']}*" + (f"\n{details}" if details else "") + \
           (f"\n\n“{note}”" if note else "") + f"\n\nOpen in Google Maps: {rec_link(rec_id)}"

    if TEMPLATE_REC and not db.in_reply_window(recipient["phone"]):
        ok = services.send(recipient["phone"], content_sid=TEMPLATE_REC,
                           variables={"1": who, "2": place["name"], "3": note or details, "4": rec_id})
    else:
        media = f"{PUBLIC_BASE_URL}/photo/{rec_id}" if place["photo_name"] else ""
        ok = services.send(recipient["phone"], body, media_url=media)
    db.log_message(recipient["phone"], "out", body)

    if not ok:
        return say(sender["phone"], f"I couldn’t reach {recipient['name']}. "
                                    f"If they haven’t joined Vouch yet, send them this to open it: {rec_link(rec_id)}")
    tail = f"\nNext time, just say {first(recipient['name'])}." if first_time else ""
    say(sender["phone"], f"Sent to {recipient['name']} ✓\n{place['name']}" + (f" · “{note}”" if note else "") + tail)


# ---------------------------------------------------------------- opens, check-ins, answers

def on_open(rec_row):
    if rec_row["opened_at"]:
        return
    db.x("UPDATE recs SET opened_at=? WHERE id=?", (db.iso(), rec_row["id"]))
    notify(rec_row["sender"], f"{first(rec_row['recipient_name'])} opened your rec · {rec_row['business']}")


def send_due_checkins():
    """Called every few minutes. Asks friends whether they went."""
    due = db.q("SELECT * FROM recs WHERE checkin_due != '' AND checkin_due <= ? AND (answered_at IS NULL OR answered_at='') "
               "AND (checkin_sent_at IS NULL OR checkin_sent_at='')", (db.iso(),))
    for r in due:
        text = f"Did you make it to {r['business']}?\n1 · Yes, loved it\n2 · Yes, it was fine\n3 · Not yet"
        if TEMPLATE_CHECKIN and not db.in_reply_window(r["recipient"]):
            services.send(r["recipient"], content_sid=TEMPLATE_CHECKIN, variables={"1": r["business"]})
        else:
            services.send(r["recipient"], text, quick_replies=["Yes, loved it", "Yes, it was fine", "Not yet"])
        db.log_message(r["recipient"], "out", text)
        db.x("UPDATE recs SET checkin_sent_at=?, checkin_count=checkin_count+1 WHERE id=?", (db.iso(), r["id"]))
    return len(due)


def record_answer(r, answer):
    friend = first(r["recipient_name"])
    sender = db.user(r["sender"])
    sender_first = first(sender["name"]) if sender and sender["name"] else "them"
    if answer == "not_yet":
        if (r["checkin_count"] or 0) < 2:
            db.x("UPDATE recs SET checkin_due=?, checkin_sent_at='' WHERE id=?", (db.iso(db.now() + timedelta(hours=CHECKIN_DELAY_HOURS)), r["id"]))
            return say(r["recipient"], "No rush. I’ll check back in a few days.")
        db.x("UPDATE recs SET answer='not_yet', answered_at=? WHERE id=?", (db.iso(), r["id"]))
        return say(r["recipient"], "Got it.")
    db.x("UPDATE recs SET answer=?, answered_at=? WHERE id=?", (answer, db.iso(), r["id"]))
    n = db.verified_count(r["sender"])
    if answer == "loved":
        say(r["recipient"], f"Love that. I’ll let {sender_first} know.")
        notify(r["sender"], f"*Good call.*\n{friend} went to {r['business']} and loved it.\nVerified recs: {n}")
    else:
        say(r["recipient"], f"Thanks. I’ll let {sender_first} know.")
        notify(r["sender"], f"{friend} went to {r['business']}.\nVerified recs: {n}")
