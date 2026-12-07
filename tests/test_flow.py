"""End-to-end test of the whole Vouch flow with fake Claude / Google / Twilio.

Run:  pytest -q
"""

import importlib
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

RIYA, ALEX, ALEX_PARK, SAM = "+16175550100", "+16175550111", "+16175550122", "+16175550133"


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("DATA_DIR", tempfile.mkdtemp())
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://vouch.test")
    monkeypatch.setenv("ADMIN_KEY", "secret")
    monkeypatch.setenv("CHECKIN_POLL_SECONDS", "0")
    monkeypatch.setenv("CHECKIN_DELAY_HOURS", "72")
    for m in ["app", "app.db", "app.services", "app.bot", "app.pages", "app.tryout", "app.webapp", "app.main"]:
        sys.modules.pop(m, None)
    from app import bot, db, main, services
    db.init()

    sent = []
    monkeypatch.setattr(services, "send", lambda to, body="", media_url="", content_sid="", variables=None, quick_replies=None: sent.append((to, body, media_url)) or True)
    monkeypatch.setattr(services, "transcribe", lambda audio, t: "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona, she's my favorite.")
    media_store = {}
    monkeypatch.setattr(services, "download_media", lambda url: media_store.get(url, b"audio"))
    monkeypatch.setattr(services, "find_place", lambda business, hint="": {
        "name": "V&O Salon" if "v" in business.lower() else business, "address": "Newbury St, Boston, MA",
        "area": "Back Bay", "city": "Boston", "category": "Hair salon",
        "maps_url": "https://maps.google.com/?cid=123", "place_id": "place-vo" if "v" in business.lower() else "place-" + business,
        "photo_name": "places/vo/photos/1"})

    def fake_interpret(text, image_b64=None, image_type=None, known_contacts=()):
        t = text.lower()
        if "my recs" in t:
            return {"intent": "my_recs"}
        if "vouch" in t or "send" in t:
            who = "me" if " to me" in t else ("Alexandra Zaoui" if "zaoui" in t else ("Alex" if "alex" in t else "Sam"))
            biz = "V&O" if "v&o" in t else "Neptune Oyster"
            return {"intent": "send_rec", "recipient_name": who, "business_name": biz,
                    "location_hint": "Newbury Street", "note": "Ask for Bona. She's my favorite."}
        return {"intent": "chat", "chat_reply": "Tell me a place and who it's for. A voice note works too."}
    monkeypatch.setattr(services, "interpret", fake_interpret)

    from fastapi.testclient import TestClient
    client = TestClient(main.app)

    def msg(phone, name, body="", media=None, button=""):
        data = {"From": "whatsapp:" + phone, "ProfileName": name, "Body": body, "NumMedia": str(len(media or []))}
        for i, (url, ctype, content) in enumerate(media or []):
            media_store[url] = content
            data[f"MediaUrl{i}"] = url
            data[f"MediaContentType{i}"] = ctype
        if button:
            data["ButtonText"] = button
        r = client.post("/whatsapp", data=data)
        assert r.status_code == 200

    return type("Env", (), {"bot": bot, "db": db, "sent": sent, "msg": staticmethod(msg), "client": client})


def last_to(env, phone):
    return [b for (to, b, m) in env.sent if to == phone][-1]


def test_full_flow(env):
    env.msg(ALEX, "Alexandra Zaoui", "hi")  # Alexandra joins Vouch
    assert "place and who" in last_to(env, ALEX)

    # 1. Riya sends a voice note naming Alexandra Zaoui. She's on Vouch, so the network finds her.
    env.msg(RIYA, "Riya Kumar", "", media=[("https://media/1", "audio/ogg", b"OggS...")])
    to_alex = last_to(env, ALEX)
    assert "*Riya vouched for V&O Salon*" in to_alex and "Ask for Bona" in to_alex and "https://vouch.test/r/" in to_alex
    assert last_to(env, RIYA).startswith("Sent to Alexandra Zaoui ✓")
    rec_id = to_alex.rsplit("/r/", 1)[1].strip()

    # photo goes with the message
    assert [m for (to, b, m) in env.sent if to == ALEX][-1] == f"https://vouch.test/photo/{rec_id}"

    # 2. WhatsApp's link preview must not count as an open; Alexandra tapping it does.
    r = env.client.get(f"/r/{rec_id}", headers={"user-agent": "WhatsApp/2.24"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://maps.google.com/?cid=123"
    assert env.db.rec(rec_id)["opened_at"] in (None, "")
    env.client.get(f"/r/{rec_id}", headers={"user-agent": "Mozilla/5.0 iPhone"}, follow_redirects=False)
    assert last_to(env, RIYA) == "Alexandra opened your rec · V&O Salon"
    n_before = len(env.sent)
    env.client.get(f"/r/{rec_id}", headers={"user-agent": "Mozilla/5.0 iPhone"}, follow_redirects=False)
    assert len(env.sent) == n_before  # only the first open notifies

    # 3. Check-in isn't due yet; then it is.
    assert env.bot.send_due_checkins() == 0
    env.db.x("UPDATE recs SET checkin_due=? WHERE id=?", ("2000-01-01T00:00:00+00:00", rec_id))
    assert env.bot.send_due_checkins() == 1
    assert last_to(env, ALEX).startswith("Did you make it to V&O Salon?")
    assert env.bot.send_due_checkins() == 0  # not sent twice

    # 4. She taps "Yes, loved it".
    env.msg(ALEX, "Alexandra Zaoui", "Yes, loved it", button="Yes, loved it")
    assert last_to(env, ALEX) == "Love that. I’ll let Riya know."
    assert last_to(env, RIYA) == "*Good call.*\nAlexandra went to V&O Salon and loved it.\nVerified recs: 1"


def test_unknown_friend_share_contact_then_remembered(env):
    env.msg(RIYA, "Riya Kumar", "vouch neptune oyster to sam")
    assert last_to(env, RIYA) == "Which Sam? Share their contact once and I’ll remember."
    vcard = b"BEGIN:VCARD\nVERSION:3.0\nFN:Sam Lee\nTEL;type=CELL:(617) 555-0133\nEND:VCARD"
    env.msg(RIYA, "Riya Kumar", "", media=[("https://media/v1", "text/vcard", vcard)])
    assert "Neptune Oyster" in last_to(env, SAM)
    assert last_to(env, RIYA) == "Sent to Sam Lee ✓\nNeptune Oyster · “Ask for Bona. She's my favorite.”\nNext time, just say Sam."
    env.msg(RIYA, "Riya Kumar", "send sam neptune oyster")
    assert last_to(env, RIYA).startswith("Sent to Sam Lee ✓")


def test_two_alexes(env):
    env.db.add_contact(RIYA, "Alex Chen", ALEX)
    env.db.add_contact(RIYA, "Alex Park", ALEX_PARK)
    env.msg(RIYA, "Riya Kumar", "vouch v&o to alex")
    assert last_to(env, RIYA) == "Which Alex?\n1 · Alex Chen\n2 · Alex Park"
    env.msg(RIYA, "Riya Kumar", "2")
    assert last_to(env, RIYA).startswith("Sent to Alex Park ✓")
    assert "V&O Salon" in last_to(env, ALEX_PARK)


def test_not_yet_then_rechecks(env):
    env.db.add_contact(RIYA, "Sam Lee", SAM)
    env.msg(RIYA, "Riya Kumar", "send sam neptune oyster")
    rec_id = env.db.q1("SELECT id FROM recs")["id"]
    env.db.x("UPDATE recs SET checkin_due='2000-01-01T00:00:00+00:00' WHERE id=?", (rec_id,))
    env.bot.send_due_checkins()
    env.msg(SAM, "Sam Lee", "3")
    assert last_to(env, SAM) == "No rush. I’ll check back in a few days."
    assert env.db.rec(rec_id)["answered_at"] in (None, "")
    env.db.x("UPDATE recs SET checkin_due='2001-01-01T00:00:00+00:00' WHERE id=?", (rec_id,))
    assert env.bot.send_due_checkins() == 1
    env.msg(SAM, "Sam Lee", "2")
    assert last_to(env, RIYA) == "Sam went to Neptune Oyster.\nVerified recs: 1"


def test_pages(env):
    env.msg(ALEX, "Alexandra Zaoui", "hi")
    env.msg(RIYA, "Riya Kumar", "Vouch V&O on Newbury to Alexandra Zaoui")
    rec_id = env.db.q1("SELECT id FROM recs")["id"]
    env.db.x("UPDATE recs SET answer='loved', answered_at='x' WHERE id=?", (rec_id,))
    env.msg(RIYA, "Riya Kumar", "my recs")
    link = last_to(env, RIYA).split("\n")[-1]
    token = link.rsplit("/me/", 1)[1]
    page = env.client.get(f"/me/{token}").text
    assert "V&amp;O Salon" in page and "Back Bay" in page and "Went: Alexandra" in page and "Share this list" in page
    assert "/photo/" in page  # every row has a photo, so photos are shown
    page = env.client.get(f"/me/{token}?cat=Hair").text
    assert 'class="chip on"' in page
    alex_token = env.db.user(ALEX)["token"]
    rec_page = env.client.get(f"/me/{alex_token}/received").text
    assert "V&amp;O Salon" in rec_page and 'aria-label="You went"' in rec_page and "Riya" in rec_page
    public = env.client.get(f"/l/{token}?city=Boston&cat=Hair").text
    assert "Boston hair" in public and "Vouched for by Riya" in public
    assert env.client.get("/admin?key=secret").status_code == 200
    assert env.client.get("/admin?key=nope").status_code == 403


def test_try_page_runs_the_real_flow(env):
    from app import tryout
    assert env.client.get("/try?key=nope").status_code == 403
    assert "Vouch test chat" in env.client.get("/try?key=secret").text
    alex, riya = tryout.PEOPLE["alexandra"]["phone"], tryout.PEOPLE["riya"]["phone"]
    env.client.post("/try/send?key=secret", json={"who": "alexandra", "text": "hi"})
    env.client.post("/try/send?key=secret", json={"who": "riya", "text": "Vouch V&O on Newbury to Alexandra Zaoui"})
    alex_msgs = env.client.get("/try/messages?key=secret&who=alexandra").json()
    assert any("Riya vouched for V&O Salon" in m["text"] for m in alex_msgs)
    assert env.client.get("/try/messages?key=secret&who=riya").json()[-1]["text"].startswith("Sent to Alexandra Zaoui ✓")
    env.client.post("/try/reset?key=secret")
    assert env.client.get("/try/messages?key=secret&who=riya").json() == []


def test_test_phones_are_never_sent_for_real():
    from app import services
    assert services.send(services.TEST_PREFIX + "0001", "hello") is True


def test_meta_webhook(env, monkeypatch):
    from app import services
    monkeypatch.setattr(services, "META_VERIFY_TOKEN", "vouch-verify")
    r = env.client.get("/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "vouch-verify", "hub.challenge": "42"})
    assert r.status_code == 200 and r.text == "42"
    assert env.client.get("/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "42"}).status_code == 403

    def wa(frm, name, msg):
        return {"entry": [{"changes": [{"value": {"contacts": [{"wa_id": frm, "profile": {"name": name}}], "messages": [{"from": frm, **msg}]}}]}]}
    env.client.post("/whatsapp", json=wa(ALEX[1:], "Alexandra Zaoui", {"type": "text", "text": {"body": "hi"}}))
    env.client.post("/whatsapp", json=wa(RIYA[1:], "Riya Kumar", {"type": "text", "text": {"body": "Vouch V&O on Newbury to Alexandra Zaoui"}}))
    assert "*Riya vouched for V&O Salon*" in last_to(env, ALEX)
    rec_id = env.db.q1("SELECT id FROM recs")["id"]
    env.db.x("UPDATE recs SET checkin_due='2000-01-01T00:00:00+00:00' WHERE id=?", (rec_id,))
    env.bot.send_due_checkins()
    env.client.post("/whatsapp", json=wa(ALEX[1:], "Alexandra Zaoui", {"type": "button", "button": {"text": "Yes, loved it"}}))
    assert last_to(env, RIYA).startswith("*Good call.*")
    # a shared contact card arrives as JSON, not a file
    env.client.post("/whatsapp", json=wa(RIYA[1:], "Riya Kumar", {"type": "text", "text": {"body": "vouch neptune oyster to sam"}}))
    env.client.post("/whatsapp", json=wa(RIYA[1:], "Riya Kumar", {"type": "contacts", "contacts": [{"name": {"formatted_name": "Sam Lee"}, "phones": [{"phone": "+1 617 555 0133", "wa_id": "16175550133"}]}]}))
    assert last_to(env, RIYA).startswith("Sent to Sam Lee ✓")


def test_meta_send_format(monkeypatch):
    from app import services
    calls = []
    monkeypatch.setattr(services, "USE_META", True)
    monkeypatch.setattr(services.httpx, "post", lambda url, json=None, headers=None, timeout=None: calls.append(json) or type("R", (), {"status_code": 200})())
    services.send("+16175550111", "hello")
    services.send("+16175550111", "caption", media_url="https://x/photo/1")
    services.send("+16175550111", content_sid="vouch_checkin", variables={"1": "V&O Salon"})
    assert calls[0] == {"messaging_product": "whatsapp", "to": "16175550111", "type": "text", "text": {"body": "hello", "preview_url": True}}
    assert calls[1]["image"] == {"link": "https://x/photo/1", "caption": "caption"}
    assert calls[2]["template"]["name"] == "vouch_checkin" and calls[2]["template"]["components"][0]["parameters"] == [{"type": "text", "text": "V&O Salon"}]


def test_telegram(env, monkeypatch):
    from app import services
    monkeypatch.setattr(services, "TELEGRAM_BOT_TOKEN", "123:abc")
    hdr = {"X-Telegram-Bot-Api-Secret-Token": services.telegram_secret()}

    def tg(chat_id, first, last, **msg):
        return {"message": {"chat": {"id": chat_id, "type": "private"}, "from": {"first_name": first, "last_name": last}, **msg}}
    assert env.client.post("/telegram", json=tg(1, "A", "B", text="hi")).status_code == 403  # no secret
    env.client.post("/telegram", json=tg(222, "Alexandra", "Zaoui", text="/start"), headers=hdr)
    assert "place and who" in last_to(env, "tg:222")
    env.client.post("/telegram", json=tg(111, "Riya", "Kumar", voice={"file_id": "v1", "mime_type": "audio/ogg"}), headers=hdr)
    # voice note -> transcribed -> sent to Alexandra by full-name match
    assert "*Riya vouched for V&O Salon*" in last_to(env, "tg:222")
    assert last_to(env, "tg:111").startswith("Sent to Alexandra Zaoui ✓")
    # shared Telegram contact goes straight to that person's chat
    env.client.post("/telegram", json=tg(111, "Riya", "Kumar", text="vouch neptune oyster to sam"), headers=hdr)
    env.client.post("/telegram", json=tg(111, "Riya", "Kumar", contact={"first_name": "Sam", "last_name": "Lee", "phone_number": "+16175550133", "user_id": 333}), headers=hdr)
    assert "Neptune Oyster" in last_to(env, "tg:333")
    assert env.db.in_reply_window("tg:999")  # no 24-hour rule on Telegram


def test_telegram_send_format(monkeypatch):
    from app import services
    calls = []
    monkeypatch.setattr(services.httpx, "post", lambda url, json=None, timeout=None: calls.append((url, json)) or type("R", (), {"status_code": 200})())
    services.send("tg:42", "*Good call.*\nA & B", quick_replies=["Yes, loved it"])
    url, body = calls[0]
    assert url.endswith("/sendMessage") and body["chat_id"] == "42" and body["text"] == "<b>Good call.</b>\nA &amp; B"
    assert body["reply_markup"]["keyboard"] == [[{"text": "Yes, loved it"}]]


def test_vouch_to_yourself(env):
    env.msg(RIYA, "Riya Kumar", "vouch v&o to me")
    mine = [b for (to, b, m) in env.sent if to == RIYA]
    assert any("*Riya vouched for V&O Salon*" in b for b in mine) and mine[-1].startswith("Sent to Riya Kumar ✓")
    rec_id = env.db.q1("SELECT id FROM recs")["id"]
    env.client.get(f"/r/{rec_id}", headers={"user-agent": "Mozilla/5.0 iPhone"}, follow_redirects=False)
    assert last_to(env, RIYA) == "Riya opened your rec · V&O Salon"
    env.db.x("UPDATE recs SET checkin_due='2000-01-01T00:00:00+00:00' WHERE id=?", (rec_id,))
    env.bot.send_due_checkins()
    env.msg(RIYA, "Riya Kumar", "Yes, loved it", button="Yes, loved it")
    assert last_to(env, RIYA).startswith("*Good call.*")


def test_app_send_by_share_sheet(env):
    """The Home Screen app: tell Vouch, send the card yourself, the friend opens and answers, you see Good call."""
    c = env.client
    assert "Your first name" in c.get("/app").text
    r = c.post("/app/start", data={"name": "Riya"}, follow_redirects=False)
    assert r.status_code == 303
    path = r.headers["location"]
    token = path.rsplit("/", 1)[1]
    assert "vouch=" + token in r.headers["set-cookie"]  # remembered on this phone
    assert '"start_url": "' + path in c.get(path + "/manifest.json").text.replace('":"', '": "')
    assert c.get("/app/icon-180.png").status_code == 200

    c.post(path + "/say", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona."})
    rec = env.db.q1("SELECT * FROM recs")
    assert rec["recipient"] == "" and rec["checkin_due"] == ""
    log = c.get(path + "/log").text
    assert "Send to Alexandra" in log and "Riya vouched for" in log
    assert not env.sent  # nothing goes out over WhatsApp: Riya sends it herself

    c.post(f"{path}/shared/{rec['id']}")
    assert "Sent to Alexandra Zaoui" in c.get(path + "/log").text

    # Alexandra taps the link Riya texted her: the rec card, not a redirect
    page = c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}, follow_redirects=False)
    assert page.status_code == 200 and "Riya vouched for" in page.text and "Did you make it to V&amp;O Salon?" in page.text
    assert 'og:title" content="Riya vouched for V&amp;O Salon' in page.text
    assert "Alexandra opened your rec" in c.get(path + "/log").text
    assert not env.sent

    done = c.post(f"/r/{rec['id']}/went", data={"a": "loved"})
    assert "Love that. I’ll let Riya know." in done.text
    log = c.get(path + "/log").text
    assert "Good call." in log and "Alexandra went to V&amp;O Salon and loved it." in log
    assert "Riya" in c.get(f"/me/{token}").text  # the Vouched page works for app users too


def test_app_asks_when_something_is_missing(env):
    c = env.client
    path = c.post("/app/start", data={"name": "Riya"}, follow_redirects=False).headers["location"]
    c.post(path + "/say", data={"text": "hello"})
    assert "Tell me a place and who it" in c.get(path + "/log").text
    assert not env.db.q("SELECT * FROM recs")
    c.post(path + "/say", files={"audio": ("note", b"x" * 2000, "audio/mp4")})  # voice note (fake transcript)
    assert env.db.q1("SELECT * FROM recs")["recipient_name"] == "Alexandra Zaoui"
    assert c.get("/app/u/nope").status_code == 404


def test_app_sender_opening_own_link_is_not_an_open(env):
    c = env.client
    path = c.post("/app/start", data={"name": "Riya"}, follow_redirects=False).headers["location"]
    token = path.rsplit("/", 1)[1]
    c.post(path + "/say", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui."})
    rec = env.db.q1("SELECT * FROM recs")
    c.post(f"{path}/shared/{rec['id']}")
    # Riya taps her own link (her phone has the Vouch cookie): not counted
    c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}, cookies={"vouch": token})
    c.post(f"/r/{rec['id']}/went", data={"a": "loved"}, cookies={"vouch": token})
    r = env.db.rec(rec["id"])
    assert not r["opened_at"] and not r["answer"]
    # Simone, also on Vouch, opens it: counted, and it lands in her Received list
    simone = c.post("/app/start", data={"name": "Simone"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}, cookies={"vouch": simone})
    assert env.db.rec(rec["id"])["opened_at"]
    assert "V&amp;O Salon" in c.get(f"/app/u/{simone}/recs/received").text
    page = c.get(f"/app/u/{token}/recs").text
    assert "V&amp;O Salon" in page and f'href="/app/u/{token}"' in page  # My recs, with a way back to the chat
    chat = c.get(path).text
    assert 'id="send"' in chat and 'id="mic"' not in chat  # no voice key: a send button, no mic


def test_app_vouched_page_filters_by_friend(env):
    c = env.client
    path = c.post("/app/start", data={"name": "Riya"}, follow_redirects=False).headers["location"]
    c.post(path + "/say", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui."})
    c.post(path + "/say", data={"text": "Send Neptune Oyster to Sam."})
    page = c.get(path + "/recs").text
    assert "Alexandra" in page and "Sam" in page and "Neptune Oyster" in page
    only_sam = c.get(path + "/recs?from=Sam").text
    assert "Neptune Oyster" in only_sam and "V&amp;O Salon" not in only_sam
    assert "font:16px" in c.get(path).text  # 16px text box: iPhones don't zoom in when you tap it


def test_app_friend_gives_name_once_then_known(env):
    c = env.client
    path = c.post("/app/start", data={"name": "Riya"}, follow_redirects=False).headers["location"]
    c.post(path + "/say", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui."})
    rec = env.db.q1("SELECT * FROM recs")
    c.post(f"{path}/shared/{rec['id']}")
    c.cookies.clear()  # Simone's phone
    page = c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}).text
    assert "Your first name" in page
    r = c.post(f"/r/{rec['id']}/went", data={"a": "loved", "name": "Simone"})
    assert "Love that." in r.text and "vouch=" in r.headers.get("set-cookie", "")
    simone = env.db.user(env.db.rec(rec["id"])["recipient"])
    assert simone["name"] == "Simone" and env.db.rec(rec["id"])["answer"] == "loved"
    log = c.get(path + "/log").text
    assert "Simone went to V&amp;O Salon and loved it." in log
    # next time, Simone's phone is recognised: no name box
    c.cookies.set("vouch", simone["token"])
    assert "Your first name" not in c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}).text
