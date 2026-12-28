"""Web server: the WhatsApp webhook, rec links, photos, web pages, and the check-in timer."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from . import bot, db, lists, pages, services, tryout, webapp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vouch")

PUBLIC_BASE_URL = bot.PUBLIC_BASE_URL
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
CHECK_SIGNATURE = os.environ.get("CHECK_TWILIO_SIGNATURE", "true").lower() == "true"
CHECKIN_POLL_SECONDS = int(os.environ.get("CHECKIN_POLL_SECONDS", "300"))


@asynccontextmanager
async def lifespan(app):
    db.init()
    if services.TELEGRAM_BOT_TOKEN:
        try:
            await asyncio.to_thread(services.telegram_set_webhook, f"{PUBLIC_BASE_URL}/telegram")
        except Exception:
            log.exception("could not register the Telegram webhook")
    task = asyncio.create_task(checkin_loop()) if CHECKIN_POLL_SECONDS > 0 else None
    yield
    if task:
        task.cancel()


async def checkin_loop():
    try:
        await asyncio.to_thread(webapp.fill_in_old_places)
    except Exception:
        log.exception("looking up old places failed")
    while True:
        try:
            await asyncio.to_thread(db.daily_backup)
        except Exception:
            log.exception("backup failed")
        try:
            await asyncio.to_thread(webapp.send_due_emails, PUBLIC_BASE_URL)
        except Exception:
            log.exception("reminder emails failed")
        try:
            n = await asyncio.to_thread(bot.send_due_checkins)
            if n:
                log.info("sent %d check-ins", n)
        except Exception:
            log.exception("check-in loop failed")
        await asyncio.sleep(CHECKIN_POLL_SECONDS)


app = FastAPI(title="Vouch", lifespan=lifespan)
db.init()


def signature_ok(url, params, signature):
    token = services.TWILIO_AUTH_TOKEN
    if not (CHECK_SIGNATURE and token):
        return True
    payload = url + "".join(k + params[k] for k in sorted(params))
    expected = base64.b64encode(hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected, signature or "")


@app.get("/whatsapp")
def meta_verify(request: Request):
    """Meta calls this once when you save the webhook URL, to check it's really ours."""
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and services.META_VERIFY_TOKEN and q.get("hub.verify_token") == services.META_VERIFY_TOKEN:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


def meta_signature_ok(raw, header):
    if not services.META_APP_SECRET:
        return True
    expected = "sha256=" + hmac.new(services.META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")


def meta_messages(payload):
    """Turns Meta's webhook JSON into (phone, name, body, media, button) tuples, one per incoming message."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            v = change.get("value", {})
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name", "") for c in v.get("contacts", [])}
            for m in v.get("messages", []):
                t, body, media, button = m.get("type"), "", [], ""
                if t == "text":
                    body = m["text"].get("body", "")
                elif t in ("audio", "image"):
                    media = [{"url": "meta:" + m[t]["id"], "type": m[t].get("mime_type", t + "/")}]
                    body = m[t].get("caption", "")
                elif t == "contacts":
                    for c in m.get("contacts", []):
                        phones = c.get("phones") or [{}]
                        tel = phones[0].get("wa_id") or phones[0].get("phone", "")
                        name = (c.get("name") or {}).get("formatted_name", "")
                        media.append({"type": "text/vcard", "data": f"BEGIN:VCARD\nFN:{name}\nTEL:{tel}\nEND:VCARD"})
                elif t == "button":
                    button = m["button"].get("text", "")
                elif t == "interactive":
                    i = m.get("interactive", {})
                    button = (i.get("button_reply") or i.get("list_reply") or {}).get("title", "")
                else:
                    continue
                out.append(("+" + m["from"], names.get(m["from"], ""), body, media, button))
    return out


@app.post("/whatsapp")
async def whatsapp(request: Request, background: BackgroundTasks):
    if "json" in request.headers.get("content-type", ""):  # Meta Cloud API
        raw = await request.body()
        if not meta_signature_ok(raw, request.headers.get("X-Hub-Signature-256")):
            raise HTTPException(403, "bad signature")
        for args in meta_messages(json.loads(raw or b"{}")):
            background.add_task(bot.handle, *args)
        return {"ok": True}
    params = {k: str(v) for k, v in (await request.form()).items()}
    if not signature_ok(f"{PUBLIC_BASE_URL}/whatsapp", params, request.headers.get("X-Twilio-Signature")):
        raise HTTPException(403, "bad signature")
    phone = params.get("From", "").replace("whatsapp:", "")
    media = [{"url": params[f"MediaUrl{i}"], "type": params.get(f"MediaContentType{i}", "")}
             for i in range(int(params.get("NumMedia", "0") or 0)) if f"MediaUrl{i}" in params]
    background.add_task(bot.handle, phone, params.get("ProfileName", ""), params.get("Body", ""), media,
                        params.get("ButtonText", "") or params.get("ButtonPayload", ""))
    return Response("<Response></Response>", media_type="application/xml")


def telegram_message(update):
    """Turns a Telegram update into (phone, name, body, media, button), or None to ignore it."""
    m = update.get("message") or {}
    chat = m.get("chat") or {}
    if chat.get("type") != "private":
        return None
    sender = m.get("from") or {}
    name = " ".join(x for x in (sender.get("first_name"), sender.get("last_name")) if x)
    body, media = m.get("text") or m.get("caption") or "", []
    if body.startswith("/start"):
        body = "hi"
    for kind in ("voice", "audio"):
        if m.get(kind):
            media.append({"url": "tg:" + m[kind]["file_id"], "type": m[kind].get("mime_type") or "audio/ogg"})
    if m.get("photo"):
        media.append({"url": "tg:" + m["photo"][-1]["file_id"], "type": "image/jpeg"})
    c = m.get("contact")
    if c:
        cname = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
        tel = f"tg:{c['user_id']}" if c.get("user_id") else c.get("phone_number", "")
        media.append({"type": "text/vcard", "data": f"BEGIN:VCARD\nFN:{cname}\nTEL:{tel}\nEND:VCARD"})
    if not (body or media):
        return None
    return (f"tg:{chat['id']}", name, body, media, "")


@app.post("/telegram")
async def telegram(request: Request, background: BackgroundTasks):
    if not services.TELEGRAM_BOT_TOKEN or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != services.telegram_secret():
        raise HTTPException(403)
    args = telegram_message(await request.json())
    if args:
        background.add_task(bot.handle, *args)
    return {"ok": True}


BOTS = ("whatsapp", "facebookexternalhit", "bot", "crawler", "preview", "slack", "telegram", "twitter", "discord", "applebot")


@app.get("/r/{rec_id}")
def open_rec(rec_id: str, request: Request, went: str = ""):
    """The link in the friend's message. Records the open, then goes straight to Google Maps.
    Recs made in the Vouch app show the rec card instead (the friend got a plain link, not a chat card)."""
    r = db.rec(rec_id)
    if not r:
        return HTMLResponse(webapp.gone_page(), status_code=404)
    ua = request.headers.get("user-agent", "")
    viewer = webapp.user(request.cookies.get("vouch", ""))
    is_sender = bool(viewer and viewer["phone"] == r["sender"])  # you checking your own link isn't an open
    if not any(b in ua.lower() for b in BOTS) and not is_sender:
        db.log_event(rec_id, "open", ua)
        bot.on_open(r)
    if webapp.is_app_rec(r):
        webapp.claim(r, request.cookies.get("vouch", ""))  # a friend who also uses Vouch: it lands in their Received
        sender = db.user(r["sender"])
        page = HTMLResponse(webapp.friend_page(db.rec(rec_id), sender["name"] if sender else "", PUBLIC_BASE_URL, viewer=viewer,
                                               known=bool(viewer and viewer["agreed_at"]), ask_visit=bool(went)))
        if not viewer:  # so it's waiting for them if they start their own Vouch later
            seen = [rec_id] + [i for i in _opened(request) if i != rec_id]
            page.set_cookie("opened", ".".join(seen[:20]), max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax", secure=PUBLIC_BASE_URL.startswith("https"))
        return page
    return RedirectResponse(r["maps_url"], status_code=302)


def _opened(request):
    return [i for i in request.cookies.get("opened", "").split(".") if i][:20]


def _new_user(request):
    """Someone new, with the recs this browser opened before they started already in their Received."""
    u = webapp.new_user()
    for rec_id in _opened(request):
        r = db.rec(rec_id)
        if r and webapp.is_app_rec(r):
            webapp.claim(r, u["token"])
    return u


def _friend(rec_id, request):
    """The app rec and whoever is looking at it (None if this browser is new to Vouch)."""
    r = db.rec(rec_id)
    if not r or not webapp.is_app_rec(r):
        raise HTTPException(404)
    return r, webapp.user(request.cookies.get("vouch", ""))


@app.post("/r/{rec_id}/went", response_class=HTMLResponse)
def rec_answer(rec_id: str, request: Request, a: str = Form("")):
    """One tap from the friend: save it, or how it was. No account needed."""
    r, viewer = _friend(rec_id, request)
    if a == webapp.SAVE and not viewer:  # saving a place gives them somewhere to find it again
        viewer = _new_user(request)
    if viewer:
        webapp.claim(r, viewer["token"])
        webapp.agree(viewer)
        r = db.rec(rec_id)
        if a == webapp.SAVE and viewer["phone"] not in (r["sender"], r["recipient"]):
            r = webapp.passed_on(r, viewer)
    if not (viewer and viewer["phone"] == r["sender"]):  # only the friend's answer counts
        webapp.answer(r, a, PUBLIC_BASE_URL)
    sender = db.user(r["sender"])
    page = HTMLResponse(webapp.friend_page(db.rec(r["id"]), sender["name"] if sender else "", PUBLIC_BASE_URL, viewer=viewer, known=True, just_tapped=True))
    return _remember(page, viewer["token"]) if viewer else page


@app.post("/r/{rec_id}/save")
def rec_save(rec_id: str, request: Request, name: str = Form(""), email: str = Form("")):
    """The friend's small profile after Save, or "Vouch for a place". Either way they're a Vouch user, and it goes to their chat."""
    r, viewer = _friend(rec_id, request)
    viewer = viewer or _new_user(request)
    webapp.agree(viewer)
    webapp.claim(r, viewer["token"])
    if not viewer["name"]:
        webapp.set_name(viewer, name)
    if email.strip():
        webapp.set_email(viewer, email, PUBLIC_BASE_URL)
    return _remember(RedirectResponse(f"/app/u/{viewer['token']}", status_code=303), viewer["token"])


@app.get("/photo/{rec_id}")
def photo(rec_id: str, small: bool = False):
    r = db.rec(rec_id)
    if not r or not r["photo_name"]:
        raise HTTPException(404)
    url = services.photo_url(r["photo_name"], 240 if small else 800)
    if not url:
        raise HTTPException(404)
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, max-age=3600"})  # Google charges per lookup


@app.get("/me/{token}", response_class=HTMLResponse)
def my_page(token: str, request: Request):
    return pages.recs_page(db.user_by_token(token) or _404(), PUBLIC_BASE_URL, request.query_params)


@app.get("/me/{token}/received", response_class=HTMLResponse)
def my_received(token: str, request: Request):
    return pages.recs_page(db.user_by_token(token) or _404(), PUBLIC_BASE_URL, request.query_params, received=True)


@app.get("/l/{token}", response_class=HTMLResponse)
def shared_list(token: str, request: Request):
    return pages.public_list_page(db.user_by_share_token(token) or _404(), request.query_params)


@app.get("/admin", response_class=HTMLResponse)
def admin(key: str = ""):
    _key_ok(key)
    rows = db.q("SELECT recs.*, u.name AS sender_name FROM recs LEFT JOIN users u ON u.phone=recs.sender "
                f"WHERE {db.SENT} ORDER BY recs.created_at DESC")
    n = len(rows)
    opened = sum(1 for r in rows if r["opened_at"])
    going = sum(1 for r in rows if r["plan"] == webapp.SAVE)
    went = sum(1 for r in rows if r["answer"] in db.WENT)
    trs = "".join(
        f"<tr><td>{pages.e(r['created_at'][:16].replace('T', ' '))}</td><td>{pages.e(r['sender_name'])}</td><td>{pages.e(r['recipient_name'])}</td>"
        f"<td>{pages.e(r['business'])}</td><td>{'✓' if r['opened_at'] else ''}</td><td>{pages.e(webapp.PLANS.get(r['plan'], ''))}</td><td>{pages.e(r['answer'] or '')}</td></tr>" for r in rows)
    k = pages.e(quote(key))
    people = "".join(
        f"<tr><td>{pages.e(u['name'])}</td><td>{pages.e((u['created_at'] or '')[:10])}</td>"
        f"<td><form method=post action='/admin/new-link?key={k}'><input type=hidden name=phone value='{pages.e(u['phone'])}'>"
        f"<button>New private link</button></form></td></tr>"
        for u in db.q("SELECT * FROM users WHERE phone LIKE 'app:%' ORDER BY created_at DESC"))
    on = lambda ok: "on" if ok else "off"
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "")
    safe = bool(volume) and os.path.abspath(db.DATA_DIR).startswith(os.path.abspath(volume))
    setup = f"Google Maps {on(services.GOOGLE_MAPS_API_KEY)} · Voice notes {on(services.OPENAI_API_KEY)} · Email {on(services.email_on())} · Storage " + \
        ("on a Railway volume" if safe else "not on a Railway volume, so an update can erase it")
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Vouch pilot</title>
<style>body{{font-family:Inter,-apple-system,sans-serif;margin:24px;color:#111}}table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{text-align:left;padding:8px;border-bottom:1px solid #eee}}</style>
<h2>Vouch pilot</h2><p>{n} recs sent · {opened} opened · {going} saved · {went} verified</p>
<table><tr><th>When (UTC)</th><th>From</th><th>To</th><th>Place</th><th>Opened</th><th>Plan</th><th>Answer</th></tr>{trs}</table>
<h2>People</h2><p>If someone loses their link, make a new one and text it to them. Their old link stops working.</p>
<table><tr><th>Name</th><th>Joined</th><th></th></tr>{people}</table>
<h2>Setup</h2><p>{setup}</p><p><a href="/admin/backup?key={k}">Download a backup</a></p>"""


def _key_ok(key):
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(403, "Add ?key=YOUR_ADMIN_KEY")


@app.post("/admin/new-link")
def admin_new_link(key: str = "", phone: str = Form("")):
    """Someone lost their private link (or it got out): make a new one, and the old one stops working."""
    _key_ok(key)
    u = db.user(phone)
    if not u or not phone.startswith(webapp.APP_PREFIX):
        raise HTTPException(404)
    return PlainTextResponse(f"Text this to {u['name']}. Only they should have it.\n\n{PUBLIC_BASE_URL}/app/u/{db.new_token(phone)}")


@app.get("/admin/backup")
def admin_backup(background: BackgroundTasks, key: str = ""):
    _key_ok(key)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db.backup(path)
    background.add_task(os.remove, path)
    return FileResponse(path, filename=f"vouch-{db.now():%Y-%m-%d}.db", background=background)


@app.post("/admin/run-checkins")
def run_checkins(key: str = ""):
    """Send any due check-ins right now (handy when testing)."""
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(403)
    return {"sent": bot.send_due_checkins()}


# ---------------------------------------------------------------- test chat (no WhatsApp needed)

@app.get("/try", response_class=HTMLResponse)
def try_page(key: str = ""):
    _key_ok(key)
    return tryout.page(key)


@app.post("/try/send")
async def try_send(request: Request, background: BackgroundTasks, key: str = ""):
    _key_ok(key)
    d = await request.json()
    who = tryout.person(d.get("who", ""))
    background.add_task(bot.handle, who["phone"], who["name"], d.get("text", ""), [], d.get("button", ""))
    return {"ok": True}


@app.get("/try/messages")
def try_messages(key: str = "", who: str = ""):
    _key_ok(key)
    return tryout.messages(tryout.person(who)["phone"])


@app.post("/try/reset")
def try_reset(key: str = ""):
    _key_ok(key)
    tryout.reset()
    return {"ok": True}


# ---------------------------------------------------------------- the Vouch app (Home Screen web app)

STATIC = os.path.join(os.path.dirname(__file__), "static")


@app.get("/app", response_class=HTMLResponse)
def app_start(request: Request):
    u = webapp.user(request.cookies.get("vouch", ""))
    if u:
        return RedirectResponse(f"/app/u/{u['token']}", status_code=302)
    return webapp.start_page()


@app.post("/app/start")
def app_start_post(request: Request, text: str = Form("")):
    """Their first rec. No sign-up: the name comes later, on the card, when they send it."""
    if not text.strip():
        return HTMLResponse(webapp.start_page())
    u = _new_user(request)
    webapp.handle(u, text[:500])
    return _remember(RedirectResponse(f"/app/u/{u['token']}", status_code=303), u["token"])


def _app_user(token):
    return webapp.user(token) or _404()


def _remember(resp, token):
    """Remembers who you are in this browser, so your own taps on your links don't count as opens."""
    resp.set_cookie("vouch", token, max_age=60 * 60 * 24 * 365 * 2, httponly=True, samesite="lax", secure=PUBLIC_BASE_URL.startswith("https"))
    return resp


@app.get("/app/u/{token}", response_class=HTMLResponse)
def app_chat(token: str):
    return _remember(HTMLResponse(webapp.chat_page(_app_user(token), PUBLIC_BASE_URL)), token)


@app.get("/app/u/{token}/recs", response_class=HTMLResponse)
def app_recs(token: str, request: Request):
    return pages.recs_page(_app_user(token), PUBLIC_BASE_URL, request.query_params, root=f"/app/u/{token}/recs", back=f"/app/u/{token}")


@app.get("/app/u/{token}/recs/received", response_class=HTMLResponse)
def app_recs_received(token: str, request: Request):
    return pages.recs_page(_app_user(token), PUBLIC_BASE_URL, request.query_params, received=True, root=f"/app/u/{token}/recs", back=f"/app/u/{token}")


@app.get("/app/u/{token}/log", response_class=HTMLResponse)
def app_log(token: str):
    return webapp.timeline(_app_user(token), PUBLIC_BASE_URL)


@app.post("/app/u/{token}/say")
async def app_say(token: str, request: Request):
    u = _app_user(token)
    form = await request.form()
    audio = form.get("audio")
    if audio is not None and hasattr(audio, "read"):
        data = await audio.read()
        await asyncio.to_thread(webapp.handle_voice, u, data, audio.content_type or "audio/mp4")
    else:
        await asyncio.to_thread(webapp.handle, u, str(form.get("text", "")))
    return {"ok": True}


@app.post("/app/u/{token}/went/{rec_id}")
def app_went(token: str, rec_id: str, a: str = Form("")):
    """How it was, answered in their own chat, so a Home Screen app never leaves it."""
    u, r = _app_user(token), db.rec(rec_id)
    if r and r["recipient"] == u["phone"] and a in webapp.ANSWERS:
        webapp.answer(r, a, PUBLIC_BASE_URL)
    return RedirectResponse(f"/app/u/{token}", status_code=303)


@app.post("/app/u/{token}/forward")
def app_forward(token: str, rec: str = Form("")):
    webapp.forward(_app_user(token), rec)
    return {"ok": True}


@app.post("/app/u/{token}/guess")
def app_guess(token: str, a: str = Form("")):
    """Their answer to "Did you mean …?" or "Which …?" """
    u = _app_user(token)
    if a not in ("yes", "no"):
        webapp.pick(u, a)
    elif "place" in (webapp.open_question(u["phone"]) or {}):
        webapp.handle(u, a.capitalize())
    return RedirectResponse(f"/app/u/{token}", status_code=303)


@app.post("/app/u/{token}/shared/{rec_id}")
def app_shared(token: str, rec_id: str, name: str = Form(""), nudge: str = Form("")):
    u = _app_user(token)
    webapp.set_name(u, name)
    webapp.mark_shared(u, rec_id, nudge=bool(nudge))
    return {"ok": True}


@app.post("/app/u/{token}/name")
def app_name(token: str, name: str = Form("")):
    webapp.set_name(_app_user(token), name)
    return {"ok": True}


@app.post("/app/u/{token}/email")
def app_email(token: str, email: str = Form("")):
    webapp.set_email(_app_user(token), email, PUBLIC_BASE_URL)
    return RedirectResponse(f"/app/u/{token}", status_code=303)


@app.get("/app/u/{token}/email-off", response_class=HTMLResponse)
def app_email_off(token: str):
    _app_user(token)
    return webapp.email_off_page()


@app.post("/app/u/{token}/email-off", response_class=HTMLResponse)
def app_email_off_save(token: str):
    db.x("UPDATE users SET email=NULL WHERE phone=?", (_app_user(token)["phone"],))
    return webapp.email_off_page(done=True)


@app.get("/app/lost", response_class=HTMLResponse)
def app_lost():
    return webapp.lost_page()


@app.post("/app/lost", response_class=HTMLResponse)
def app_lost_send(background: BackgroundTasks, email: str = Form("")):
    background.add_task(webapp.lost_link, email, PUBLIC_BASE_URL)  # same answer either way, so it doesn't reveal who's on Vouch
    return webapp.lost_page(sent=True)


@app.get("/app/u/{token}/rec/{rec_id}", response_class=HTMLResponse)
def app_edit(token: str, rec_id: str):
    u = _app_user(token)
    return webapp.edit_page(u, webapp.editable(u, rec_id) or _404())


@app.post("/app/u/{token}/rec/{rec_id}")
def app_edit_save(token: str, rec_id: str, business: str = Form(""), to: str = Form(""), note: str = Form("")):
    webapp.edit(webapp.editable(_app_user(token), rec_id) or _404(), business, to, note)
    return RedirectResponse(f"/app/u/{token}", status_code=303)


@app.post("/app/u/{token}/rec/{rec_id}/delete")
def app_delete(token: str, rec_id: str):
    webapp.delete(webapp.editable(_app_user(token), rec_id) or _404())
    return RedirectResponse(f"/app/u/{token}", status_code=303)


# My Lists

@app.get("/app/u/{token}/lists", response_class=HTMLResponse)
def app_lists(token: str, city: str = "", of: int = 0, list: str = ""):
    u = _app_user(token)
    page = lists.friend_page(u, of, city, list) if of else lists.lists_page(u, city, list)
    return HTMLResponse(page) if page else RedirectResponse(f"/app/u/{token}/lists", status_code=302)


@app.get("/app/u/{token}/lists/find", response_class=HTMLResponse)
def app_lists_find(token: str, q: str = ""):
    return lists.found(_app_user(token), q[:80])


@app.get("/app/u/{token}/lists/cities")
def app_lists_cities(token: str, q: str = ""):
    _app_user(token)
    return lists.cities_like(q[:60])


@app.get("/app/u/{token}/lists/ask", response_class=HTMLResponse)
def app_lists_ask(token: str, q: str = "", city: str = "", of: int = 0, list: str = ""):
    return lists.asked(_app_user(token), q, city, of, list)


@app.post("/app/u/{token}/lists/paste")
def app_lists_paste(token: str, text: str = Form(""), files: list[UploadFile] = File([]), called: str = Form(""), city: str = Form("")):
    return lists.paste(_app_user(token), text, [(f.filename or "", f.file.read(lists.MAX_BYTES + 1)) for f in files], city, called)


@app.get("/app/u/{token}/share", response_class=HTMLResponse)
def app_share_setup(token: str):
    return lists.share_page(_app_user(token))


@app.post("/app/u/{token}/share")
def app_share(token: str, text: str = Form("")):
    """A TikTok, a Reel or a list shared from another app. Answers in plain words, which the iPhone Shortcut shows as they are."""
    u = webapp.user(token)
    return PlainTextResponse(lists.share_in(u, text[:5000]) if u else lists.OLD_LINK, status_code=200 if u else 404)


@app.post("/app/u/{token}/lists/share")
def app_lists_share(token: str, city: str = Form(""), list: str = Form(""), yes: str = Form("")):
    lists.share(_app_user(token)["phone"], city, list, bool(yes))
    return {"ok": True}


@app.post("/app/u/{token}/lists/save")
def app_lists_save(token: str, ids: str = Form("")):
    batch, n = lists.save(_app_user(token)["phone"], set(ids.split()))
    return {"batch": batch, "n": n}


@app.post("/app/u/{token}/lists/sort")
def app_lists_sort(token: str):
    return {"n": lists.sort_old(_app_user(token)["phone"])}


@app.post("/app/u/{token}/lists/delete")
def app_lists_delete(token: str, city: str = Form(""), list: str = Form("")):
    return lists.delete(_app_user(token)["phone"], city, list)


@app.post("/app/u/{token}/lists/restore")
def app_lists_restore(token: str, city: str = Form(""), was: str = Form(...), batch: str = Form("")):
    lists.restore(_app_user(token)["phone"], city, json.loads(was), batch)
    return {"ok": True}


@app.get("/app/u/{token}/lists/pick", response_class=HTMLResponse)
def app_lists_pick(token: str, city: str = "", list: str = ""):
    return lists.pick_rows(_app_user(token)["phone"], city, list)


@app.post("/app/u/{token}/lists/put")
def app_lists_put(token: str, city: str = Form(""), ids: str = Form(""), to: str = Form("[]"), off: str = Form("[]"), lists_: str = Form("[]", alias="lists"), new: str = Form("")):
    return lists.put(_app_user(token)["phone"], city, ids.split(), json.loads(to), json.loads(off), json.loads(lists_), bool(new))


@app.post("/app/u/{token}/lists/edit")
def app_lists_edit(token: str, city: str = Form(""), list: str = Form(""), to: str = Form(""), order: str = Form(""), out: str = Form("")):
    return lists.edit(_app_user(token)["phone"], city, list, to, order.split(), set(out.split()))


@app.post("/app/u/{token}/lists/undo")
def app_lists_undo(token: str, batch: str = Form("")):
    lists.undo_paste(_app_user(token)["phone"], batch)
    return {"ok": True}


@app.post("/app/u/{token}/lists/city")
def app_lists_city(token: str, city: str = Form("")):
    return {"city": lists.set_city(_app_user(token)["phone"], city)}


@app.post("/app/u/{token}/lists/place/{place_id}/{what}")
def app_lists_place(token: str, place_id: int, what: str, to: str = Form(""), city: str = Form(""), note: str = Form(""),
                    undo: str = Form(""), been: str = Form("")):
    u = _app_user(token)
    if not lists.place(u["phone"], place_id):
        raise HTTPException(404)
    if what == "kind":
        lists.set_kind(u["phone"], place_id, to)
    elif what == "city":
        city = lists.set_city(u["phone"], city, place_id)
    elif what == "been":
        lists.been(u["phone"], place_id, bool(been))
    elif what == "remove":
        lists.remove(u["phone"], place_id, undo=bool(undo))
    elif what == "vouch":
        lists.vouch(u, place_id, to, note)
    else:
        raise HTTPException(404)
    return {"ok": True, "city": city}


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    return webapp.privacy_page()


@app.get("/app/u/{token}/manifest.json")
def app_manifest(token: str):
    return JSONResponse(webapp.manifest(_app_user(token)), media_type="application/manifest+json")


@app.get("/app/sw.js")
def app_sw():
    return Response(webapp.SERVICE_WORKER, media_type="application/javascript")


@app.get("/app/icon-{size}.png")
def app_icon(size: int):
    if size not in (180, 192, 512):
        raise HTTPException(404)
    return FileResponse(os.path.join(STATIC, f"icon-{size}.png"), media_type="image/png")


@app.get("/")
def home():
    return PlainTextResponse("Vouch is running.")


def _404():
    raise HTTPException(404)
