"""Everything that talks to the outside world: Claude, Google Places, Twilio, speech-to-text.

Each function is small and swappable, and tests replace them with fakes.
"""

import base64
import json
import logging
import os
import re
import unicodedata
from urllib.parse import quote_plus

import httpx

log = logging.getLogger("vouch")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
# Tried in order. whisper-1 heard place names better in our tests, but OpenAI turns it off on February 26, 2027.
TRANSCRIBE_MODELS = ("whisper-1", "gpt-transcribe")
VOICE_HINT = "Someone recommending a place, such as a restaurant, cafe, bar, shop or hair salon, to a friend."
# Email (resend.com), optional. Until both are set, Vouch never asks anyone for an email address.
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "")  # e.g. Vouch <hello@yourdomain.com>, on a domain verified in Resend
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_WHATSAPP_FROM = os.environ.get("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")

# Meta WhatsApp Cloud API (developers.facebook.com). If these are set, Vouch talks to WhatsApp
# through Meta directly instead of Twilio.
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "")
META_PHONE_NUMBER_ID = os.environ.get("META_PHONE_NUMBER_ID", "")
META_APP_SECRET = os.environ.get("META_APP_SECRET", "")      # checks that webhooks really come from Meta
META_VERIFY_TOKEN = os.environ.get("META_VERIFY_TOKEN", "")  # any phrase; type the same one in Meta's webhook setup
META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v24.0")
META_TEMPLATE_LANG = os.environ.get("META_TEMPLATE_LANG", "en_US")
# Telegram bot (from @BotFather). People on Telegram are stored with "tg:<chat id>" in place of a phone number.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


def telegram_secret():
    """A secret derived from the bot token; Telegram sends it back on every webhook so we know it's real."""
    import hashlib
    return hashlib.sha256(("vouch:" + TELEGRAM_BOT_TOKEN).encode()).hexdigest()[:48]


def telegram_set_webhook(url):
    r = httpx.post(f"{TG}/setWebhook", json={"url": url, "secret_token": telegram_secret(),
                                              "allowed_updates": ["message"]}, timeout=30)
    log.info("Telegram setWebhook: %s %s", r.status_code, r.text[:200])
    return r.status_code < 300


TEST_PREFIX = "+1555010"  # pretend phones used by the /try test page (555-01xx numbers are never real)
USE_META = bool(META_ACCESS_TOKEN and META_PHONE_NUMBER_ID)
GRAPH = f"https://graph.facebook.com/{META_GRAPH_VERSION}"


# ---------------------------------------------------------------- Claude: understand the message

INTERPRET_TOOL = {
    "name": "interpret",
    "description": "Say what the user wants.",
    "input_schema": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": ["send_rec", "my_recs", "chat"],
                       "description": "send_rec: they want Vouch to send a place to someone. my_recs: they want to see their recs/list/page. chat: anything else."},
            "recipient_name": {"type": "string", "description": "Who the rec is for, exactly as they said it (e.g. 'Alexandra Zaoui' or 'Alex')."},
            "business_name": {"type": "string", "description": "The place, cleaned up (e.g. 'V&O Salon' for 'vno', 'v and o')."},
            "location_hint": {"type": "string", "description": "Street, neighborhood or city they mentioned, e.g. 'Newbury Street, Boston'."},
            "note": {"type": "string", "description": "Their tip/reason for the friend, rewritten as 1-2 short sentences addressed to the friend, in the sender's voice. 'tell her to ask for bona she's my favorite' -> 'Ask for Bona. She's my favorite.' Empty if none."},
            "chat_reply": {"type": "string", "description": "For chat/unclear messages only: a short, calm reply in Vouch's voice (no exclamation marks, no emoji)."},
        },
        "required": ["intent"],
    },
}

INTERPRET_SYSTEM = """You read WhatsApp messages (and voice-note transcripts) sent to Vouch.
Vouch sends a person's recommendation of a place to a friend, then checks later whether the friend went.
Typical message: "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona, she's my favorite."
Only use send_rec when both a place and a person are named. If something is missing, use chat and ask for just that, in one short line (e.g. "Who's it for?").
Vouch's voice: the friend who remembers every good rec. Warm, a little dry, very few words. Speaks as "I". One sentence, two at most.
Never gives its own opinion of a place, never flatters, never explains itself, no exclamation marks, no emoji, never "Great choice!" or "I found...".
Missing the person: "Who's it for?" Missing the place: "Where are you sending them?" A greeting or "how does this work": "Give me a place and a person. I'll take it from there." """
INTERPRET_SYSTEM += "\nIf they send it to themselves (\"to me\", \"send me\"), use send_rec with recipient_name \"me\"."
INTERPRET_SYSTEM += "\nAnswer with the JSON object only. Use an empty string for any field that doesn't apply."


# In the app you can also ask Vouch for a place. It answers from what friends vouched for, never from Claude.
ASK_CATEGORIES = ["Restaurants", "Hair", "Coffee", "Bars", "Nails", "Fitness", "Spa", "Doctors", "Shopping", "Hotels", ""]
ASK_SYSTEM = """
If they're asking you for a place ("Dinner in Nolita on Friday?", "Who does good hair in Boston?"), use find_rec, with where in location_hint (only the neighborhood or city, spelled out: New York, not NYC) and the kind of place in category. Never name a place yourself."""


def interpret(text, image_b64=None, image_type=None, known_contacts=(), can_ask=False):
    import anthropic

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    content = []
    if image_b64:
        content.append({"type": "image", "source": {"type": "base64", "media_type": image_type, "data": image_b64}})
    content.append({"type": "text", "text": text or "(no text)"})
    system = INTERPRET_SYSTEM + ("\nPeople this user has sent recs to before: " + ", ".join(known_contacts) if known_contacts else "")
    schema = dict(INTERPRET_TOOL["input_schema"])
    if can_ask:
        system += ASK_SYSTEM
        schema["properties"] = {**schema["properties"], "intent": {"type": "string", "enum": ["send_rec", "my_recs", "find_rec", "chat"]},
                                "category": {"type": "string", "enum": ASK_CATEGORIES, "description": "For find_rec only: the kind of place. Empty if they didn't say."}}
    schema["required"] = list(schema["properties"])  # structured outputs: every field present ("" when unused)
    schema["additionalProperties"] = False
    resp = client.messages.create(
        model=CLAUDE_MODEL, max_tokens=4000, system=system,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": content}],
    )
    for block in resp.content:
        if block.type == "text":
            return json.loads(block.text)
    return {"intent": "chat", "chat_reply": "Tell me a place and who it's for."}


# ---------------------------------------------------------------- Google Places: the real place

def same_place(asked, found):
    """Is it the place they named? Every telling word of the name has to be there ("the" and "hotel" don't tell)."""
    words = lambda t: set(re.findall(r"\w+", unicodedata.normalize("NFKD", t.lower()).encode("ascii", "ignore").decode()))
    asked = words(asked) - {"the", "and", "hotel", "restaurant", "cafe", "bar", "salon"}
    return bool(asked) and asked <= words(found)


def find_place(business, location_hint="", sure=False):
    """Returns name, address, area, city, category, Google Maps link and a photo reference.
    Without a Google key it falls back to a Maps search link, which still works for the friend.
    With sure=True (nobody is there to check the card) it also falls back unless the name matches, and,
    when we don't know where it is, unless it's the only place with that name."""
    query = f"{business} {location_hint}".strip()
    fallback = {"name": business, "address": "", "area": location_hint, "city": "", "category": "",
                "maps_url": "https://www.google.com/maps/search/?api=1&query=" + quote_plus(query),
                "place_id": "", "photo_name": ""}
    if not GOOGLE_MAPS_API_KEY:
        return fallback
    try:
        r = httpx.post(
            "https://places.googleapis.com/v1/places:searchText",
            headers={"X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
                     "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress,places.googleMapsUri,"
                                         "places.primaryTypeDisplayName,places.addressComponents,places.photos"},
            json={"textQuery": query, "maxResultCount": 5 if sure else 1}, timeout=15,
        )
        r.raise_for_status()
        places = r.json().get("places") or []
        if sure:
            places = [p for p in places if same_place(business, (p.get("displayName") or {}).get("text", ""))]
            if len(places) > 1 and not location_hint:
                return fallback
        if not places:
            return fallback
        p = places[0]
        comps = {t: c.get("shortText") or c.get("longText") for c in p.get("addressComponents", []) for t in c.get("types", [])}
        area = comps.get("neighborhood") or comps.get("sublocality_level_1") or comps.get("sublocality") or comps.get("route") or ""
        return {
            "name": (p.get("displayName") or {}).get("text") or business,
            "address": p.get("formattedAddress", ""),
            "area": area,
            "city": comps.get("locality") or comps.get("postal_town") or "",
            "category": (p.get("primaryTypeDisplayName") or {}).get("text", ""),
            "maps_url": p.get("googleMapsUri") or fallback["maps_url"],
            "place_id": p.get("id", ""),
            "photo_name": (p.get("photos") or [{}])[0].get("name", ""),
        }
    except Exception:
        log.exception("Places lookup failed for %r", query)
        return fallback


def photo_url(photo_name, width=800):
    """Turns a Places photo reference into a short-lived image URL."""
    if not (GOOGLE_MAPS_API_KEY and photo_name):
        return ""
    r = httpx.get(f"https://places.googleapis.com/v1/{photo_name}/media",
                  params={"maxWidthPx": width, "skipHttpRedirect": "true", "key": GOOGLE_MAPS_API_KEY}, timeout=15)
    r.raise_for_status()
    return r.json().get("photoUri", "")


# ---------------------------------------------------------------- Twilio WhatsApp

def send(to_phone, body="", media_url="", content_sid="", variables=None, quick_replies=None):
    """Send a WhatsApp message. With content_sid it sends an approved template (needed outside
    WhatsApp's 24-hour window); otherwise a normal free-form message.
    With Meta, content_sid is the template's name and variables fill its body in order."""
    import json

    if to_phone.startswith(TEST_PREFIX):  # a pretend phone on the /try test page: the message is already logged
        return True
    if to_phone.startswith("tg:"):
        return _send_telegram(to_phone[3:], body, media_url, quick_replies)
    if USE_META:
        return _send_meta(to_phone, body, media_url, content_sid, variables)

    to = "whatsapp:" + to_phone if not to_phone.startswith("whatsapp:") else to_phone
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN):
        log.info("[would send to %s] %s %s", to, content_sid or "", body)
        return True
    data = {"From": TWILIO_WHATSAPP_FROM, "To": to}
    if content_sid:
        data["ContentSid"] = content_sid
        data["ContentVariables"] = json.dumps(variables or {})
    else:
        data["Body"] = body[:1500]
        if media_url:
            data["MediaUrl"] = media_url
    r = httpx.post(f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json",
                   data=data, auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN), timeout=30)
    if r.status_code >= 300:
        log.error("Twilio send to %s failed %s: %s", to, r.status_code, r.text[:400])
        return False
    return True


def _send_telegram(chat_id, body, media_url="", quick_replies=None):
    import html

    text = re.sub(r"\*(.+?)\*", r"<b>\1</b>", html.escape(body))  # WhatsApp-style *bold* -> Telegram HTML
    msg = {"chat_id": chat_id, "parse_mode": "HTML"}
    if quick_replies:
        msg["reply_markup"] = {"keyboard": [[{"text": q}] for q in quick_replies],
                               "one_time_keyboard": True, "resize_keyboard": True}
    if media_url:
        r = httpx.post(f"{TG}/sendPhoto", json={**msg, "photo": media_url, "caption": text[:1024]}, timeout=30)
        if r.status_code < 300:
            return True
        log.warning("Telegram photo failed, sending text only: %s", r.text[:200])
    r = httpx.post(f"{TG}/sendMessage", json={**msg, "text": text[:4096]}, timeout=30)
    if r.status_code >= 300:
        log.error("Telegram send to %s failed %s: %s", chat_id, r.status_code, r.text[:400])
        return False
    return True


def _send_meta(to_phone, body="", media_url="", template="", variables=None):
    to = to_phone.replace("whatsapp:", "").lstrip("+")
    msg = {"messaging_product": "whatsapp", "to": to}
    if template:
        params = [{"type": "text", "text": str(v)} for _, v in sorted((variables or {}).items())]
        msg.update(type="template", template={"name": template, "language": {"code": META_TEMPLATE_LANG},
                                              "components": [{"type": "body", "parameters": params}] if params else []})
    elif media_url:
        msg.update(type="image", image={"link": media_url, "caption": body[:1024]})
    else:
        msg.update(type="text", text={"body": body[:4096], "preview_url": True})
    r = httpx.post(f"{GRAPH}/{META_PHONE_NUMBER_ID}/messages", json=msg,
                   headers={"Authorization": f"Bearer {META_ACCESS_TOKEN}"}, timeout=30)
    if r.status_code >= 300:
        log.error("Meta send to %s failed %s: %s", to, r.status_code, r.text[:400])
        return False
    return True


def download_media(url):
    if url.startswith("tg:"):  # Telegram gives a file id; ask where the file is, then fetch it
        info = httpx.get(f"{TG}/getFile", params={"file_id": url[3:]}, timeout=30)
        info.raise_for_status()
        path = info.json()["result"]["file_path"]
        r = httpx.get(f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{path}", timeout=60)
        r.raise_for_status()
        return r.content
    if url.startswith("meta:"):  # Meta gives a media id; look up its short-lived URL, then fetch it
        auth = {"Authorization": f"Bearer {META_ACCESS_TOKEN}"}
        info = httpx.get(f"{GRAPH}/{url[5:]}", headers=auth, timeout=30)
        info.raise_for_status()
        r = httpx.get(info.json()["url"], headers=auth, follow_redirects=True, timeout=60)
        r.raise_for_status()
        return r.content
    r = httpx.get(url, auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN), follow_redirects=True, timeout=60)
    r.raise_for_status()
    return r.content


def transcribe(audio, content_type, names=()):
    """Voice note -> text. Uses OpenAI's speech-to-text; returns None if no key is set."""
    if not OPENAI_API_KEY:
        return None
    ext = "ogg" if "ogg" in content_type else content_type.split("/")[-1]
    hint = VOICE_HINT + (" Friends: " + ", ".join(names) + "." if names else "")
    for model in TRANSCRIBE_MODELS:
        r = httpx.post("https://api.openai.com/v1/audio/transcriptions",
                       headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                       files={"file": (f"note.{ext}", audio, content_type)}, data={"model": model, "prompt": hint}, timeout=120)
        if r.status_code not in (400, 403, 404):  # those can mean the model is gone: try the next one
            break
        log.warning("%s could not transcribe: %s", model, r.text[:200])
    r.raise_for_status()
    return r.json().get("text", "").strip()


def email_on():
    return bool(RESEND_API_KEY and EMAIL_FROM)


def send_email(to, subject, text):
    r = httpx.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
                   json={"from": EMAIL_FROM, "to": [to], "subject": subject, "text": text}, timeout=30)
    if r.status_code >= 300:
        log.error("email failed %s: %s", r.status_code, r.text[:400])
        return False
    return True


def b64(data):
    return base64.b64encode(data).decode()
