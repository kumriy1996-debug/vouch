"""Web server: the WhatsApp webhook, rec links, photos, web pages, and the check-in timer."""

import asyncio
import base64
import hashlib
import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from . import bot, db, pages, services

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vouch")

PUBLIC_BASE_URL = bot.PUBLIC_BASE_URL
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
CHECK_SIGNATURE = os.environ.get("CHECK_TWILIO_SIGNATURE", "true").lower() == "true"
CHECKIN_POLL_SECONDS = int(os.environ.get("CHECKIN_POLL_SECONDS", "300"))


@asynccontextmanager
async def lifespan(app):
    db.init()
    task = asyncio.create_task(checkin_loop()) if CHECKIN_POLL_SECONDS > 0 else None
    yield
    if task:
        task.cancel()


async def checkin_loop():
    while True:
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


@app.post("/whatsapp")
async def whatsapp(request: Request, background: BackgroundTasks):
    params = {k: str(v) for k, v in (await request.form()).items()}
    if not signature_ok(f"{PUBLIC_BASE_URL}/whatsapp", params, request.headers.get("X-Twilio-Signature")):
        raise HTTPException(403, "bad signature")
    phone = params.get("From", "").replace("whatsapp:", "")
    media = [{"url": params[f"MediaUrl{i}"], "type": params.get(f"MediaContentType{i}", "")}
             for i in range(int(params.get("NumMedia", "0") or 0)) if f"MediaUrl{i}" in params]
    background.add_task(bot.handle, phone, params.get("ProfileName", ""), params.get("Body", ""), media,
                        params.get("ButtonText", "") or params.get("ButtonPayload", ""))
    return Response("<Response></Response>", media_type="application/xml")


BOTS = ("whatsapp", "facebookexternalhit", "bot", "crawler", "preview", "slack", "telegram", "twitter", "discord", "applebot")


@app.get("/r/{rec_id}")
def open_rec(rec_id: str, request: Request):
    """The link in the friend's message. Records the open, then goes straight to Google Maps."""
    r = db.rec(rec_id)
    if not r:
        raise HTTPException(404)
    ua = request.headers.get("user-agent", "")
    if not any(b in ua.lower() for b in BOTS):
        db.log_event(rec_id, "open", ua)
        bot.on_open(r)
    return RedirectResponse(r["maps_url"], status_code=302)


@app.get("/photo/{rec_id}")
def photo(rec_id: str):
    r = db.rec(rec_id)
    if not r or not r["photo_name"]:
        raise HTTPException(404)
    url = services.photo_url(r["photo_name"])
    if not url:
        raise HTTPException(404)
    return RedirectResponse(url, status_code=302)


@app.get("/me/{token}", response_class=HTMLResponse)
def my_page(token: str, city: str = "", cat: str = "", all: str = ""):
    u = db.user_by_token(token) or _404()
    return pages.vouched_page(u, PUBLIC_BASE_URL, city or None, cat, bool(all))


@app.get("/me/{token}/received", response_class=HTMLResponse)
def my_received(token: str, city: str = "", cat: str = "", all: str = "", request: Request = None):
    u = db.user_by_token(token) or _404()
    frm = request.query_params.get("from", "") if request else ""
    return pages.received_page(u, PUBLIC_BASE_URL, city or None, cat, frm, bool(all))


@app.get("/l/{token}", response_class=HTMLResponse)
def shared_list(token: str, city: str = "", cat: str = ""):
    u = db.user_by_token(token) or _404()
    return pages.public_list_page(u, city, cat)


@app.get("/admin", response_class=HTMLResponse)
def admin(key: str = ""):
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(403, "Add ?key=YOUR_ADMIN_KEY")
    rows = db.q("SELECT recs.*, u.name AS sender_name FROM recs LEFT JOIN users u ON u.phone=recs.sender ORDER BY created_at DESC")
    n = len(rows)
    opened = sum(1 for r in rows if r["opened_at"])
    went = sum(1 for r in rows if r["answer"] in ("loved", "fine"))
    trs = "".join(
        f"<tr><td>{pages.e(r['created_at'][:16].replace('T', ' '))}</td><td>{pages.e(r['sender_name'])}</td><td>{pages.e(r['recipient_name'])}</td>"
        f"<td>{pages.e(r['business'])}</td><td>{'✓' if r['opened_at'] else ''}</td><td>{pages.e(r['answer'] or '')}</td></tr>" for r in rows)
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Vouch pilot</title>
<style>body{{font-family:Inter,-apple-system,sans-serif;margin:24px;color:#111}}table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{text-align:left;padding:8px;border-bottom:1px solid #eee}}</style>
<h2>Vouch pilot</h2><p>{n} recs sent · {opened} opened · {went} verified</p>
<table><tr><th>When (UTC)</th><th>From</th><th>To</th><th>Place</th><th>Opened</th><th>Answer</th></tr>{trs}</table>"""


@app.post("/admin/run-checkins")
def run_checkins(key: str = ""):
    """Send any due check-ins right now (handy when testing)."""
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(403)
    return {"sent": bot.send_due_checkins()}


@app.get("/")
def home():
    return PlainTextResponse("Vouch is running.")


def _404():
    raise HTTPException(404)
