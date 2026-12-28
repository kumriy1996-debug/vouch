"""End-to-end test of the whole Vouch flow with fake Claude / Google / Twilio.

Run:  pytest -q
"""

import json
import importlib
import os
import re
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
    for m in ["app", "app.db", "app.services", "app.bot", "app.pages", "app.tryout", "app.webapp", "app.posts", "app.lists", "app.main"]:
        sys.modules.pop(m, None)
    from app import bot, db, main, services
    db.init()

    sent = []
    monkeypatch.setattr(services, "send", lambda to, body="", media_url="", content_sid="", variables=None, quick_replies=None: sent.append((to, body, media_url)) or True)
    monkeypatch.setattr(services, "transcribe", lambda audio, t: "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona, she's my favorite.")
    monkeypatch.setattr(services, "hear", lambda audio, t, names=(), places=(): ["Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona, she's my favorite."])
    media_store = {}
    monkeypatch.setattr(services, "download_media", lambda url: media_store.get(url, b"audio"))
    services.real = {"find_place": services.find_place, "find_places": services.find_places}
    monkeypatch.setattr(services, "find_place", lambda business, hint="": {
        "name": "V&O Salon" if "v" in business.lower() else business, "address": "Newbury St, Boston, MA",
        "area": "Back Bay", "city": "Boston", "category": "Hair salon",
        "maps_url": "https://maps.google.com/?cid=123", "place_id": "place-vo" if "v" in business.lower() else "place-" + business,
        "photo_name": "places/vo/photos/1"})
    monkeypatch.setattr(services, "find_places", lambda business, hint="", near=(): [
        p for p in [services.find_place(business, hint)] if p["place_id"] and services.same_place(business, p["name"])])

    def fake_interpret(text, image_b64=None, image_type=None, known_contacts=(), can_ask=False, **more):
        t = text.lower()
        if can_ask and "?" in t:
            return {"intent": "find_rec", "location_hint": "Back Bay, Boston" if "back bay" in t else ("Nolita" if "nolita" in t else ""),
                    "category": "Hair" if "hair" in t else ""}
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
    assert "V&amp;O Salon" in page and "Back Bay" in page and 'aria-label="Alexandra Zaoui went"' in page and "Share this list" in page
    assert "/photo/" in page  # every row has a photo, so photos are shown
    page = env.client.get(f"/me/{token}?cat=Hair").text
    assert 'class="chip on"' in page
    alex_token = env.db.user(ALEX)["token"]
    rec_page = env.client.get(f"/me/{alex_token}/received").text
    assert "V&amp;O Salon" in rec_page and 'aria-label="You went"' in rec_page and "Riya" in rec_page
    share_token = env.db.user(RIYA)["share_token"]
    public = env.client.get(f"/l/{share_token}?city=Boston&cat=Hair").text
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


def signup(env, name):
    """Someone who has already sent a rec, so Vouch knows their first name. Their phone has the cookie."""
    webapp = sys.modules["app.webapp"]
    u = webapp.new_user()
    webapp.set_name(u, name)
    env.client.cookies.set("vouch", u["token"])
    return "/app/u/" + u["token"]


def test_an_empty_chat_says_what_vouch_is(env):
    page = env.client.get(signup(env, "Riya")).text
    assert "Send a friend somewhere you love. I’ll tell you when they love it." in page and ">Recs</a>" in page


def test_app_send_by_share_sheet(env):
    """The Home Screen app: tell Vouch, send the card yourself, the friend opens and answers, you see Good call."""
    c = env.client
    hello = "Send a friend somewhere you love. I’ll tell you when they love it."
    assert hello in c.get("/app").text
    r = c.post("/app/start", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona."}, follow_redirects=False)
    assert r.status_code == 303
    path = r.headers["location"]
    token = path.rsplit("/", 1)[1]
    assert "vouch=" + token in r.headers["set-cookie"]  # remembered on this phone
    assert '"start_url": "' + path in c.get(path + "/manifest.json").text.replace('":"', '": "')
    assert c.get("/app/icon-180.png").status_code == 200
    rec = env.db.q1("SELECT * FROM recs")
    assert rec["recipient"] == "" and rec["checkin_due"] == ""
    log = c.get(path + "/log").text
    assert hello not in log  # the first message replaces it
    assert "Send to Alexandra" in log and "Your first name" in log and "you accept the" in log
    assert not env.sent  # nothing goes out over WhatsApp: Riya sends it herself

    c.post(f"{path}/shared/{rec['id']}", data={"name": "Riya"})
    log = c.get(path + "/log").text
    assert "Sent to Alexandra" in log and "Your first name" not in log
    assert env.db.user_by_token(token)["agreed_at"]
    c.cookies.clear()

    # Alexandra taps the link Riya texted her: the rec card, not a redirect
    page = c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}, follow_redirects=False)
    assert page.status_code == 200 and "Riya vouched for" in page.text and ">Save</button>" in page.text and "try it" not in page.text and "When" not in page.text
    assert 'og:title" content="Riya vouched for V&amp;O Salon' in page.text
    assert "Alexandra opened your rec" in c.get(path + "/log").text
    assert not env.sent

    assert "Did you make it?" in c.get(f"/r/{rec['id']}?went=1").text  # the link in Riya's nudge
    done = c.post(f"/r/{rec['id']}/went", data={"a": "loved"})
    assert "Riya will love that." in done.text
    log = c.get(path + "/log").text
    assert "Alexandra went to V&amp;O Salon and loved it." in log and "Good call." in log
    assert "Riya" in c.get(f"/me/{token}").text  # the Vouched page works for app users too


def test_app_asks_when_something_is_missing(env):
    c = env.client
    path = signup(env, "Riya")
    c.post(path + "/say", data={"text": "hello"})
    assert "Tell me a place and who it" in c.get(path + "/log").text
    assert not env.db.q("SELECT * FROM recs")
    c.post(path + "/say", files={"audio": ("note", b"x" * 2000, "audio/mp4")})  # voice note (fake transcript)
    assert env.db.q1("SELECT * FROM recs")["recipient_name"] == "Alexandra Zaoui"
    assert c.get("/app/u/nope").status_code == 404


def test_voice_note_that_fails_says_so(env, monkeypatch):
    def broken(audio, content_type, names=()):
        raise RuntimeError("no credit")
    monkeypatch.setattr(sys.modules["app.services"], "hear", broken)
    path = signup(env, "Riya")
    assert env.client.post(path + "/say", files={"audio": ("note", b"x" * 2000, "audio/mp4")}).status_code == 200
    assert "That one got away from me." in env.client.get(path + "/log").text


def test_only_an_answer_to_a_question_is_read_with_what_came_before(env, monkeypatch):
    read, replies = [], ["Who’s it for?", "None of your friends have sent you one yet.", "Hello."]
    monkeypatch.setattr(sys.modules["app.services"], "interpret", lambda text, earlier="", **k: read.append((earlier + " " + text).strip()) or {"intent": "chat", "chat_reply": replies[len(read) - 1]})
    path = signup(env, "Riya")
    for text in ("V&O", "Sam", "what do you do"):
        env.client.post(path + "/say", data={"text": text})
    assert read == ["V&O", "They said: V&O\nVouch asked: Who’s it for? Sam", "what do you do"]


def _fake_openai(monkeypatch, answers):
    """answers: model -> text, or a status code for a model that fails."""
    from app import services
    sent = {}

    def post(url, headers, files, data, timeout):
        sent[data["model"]] = data
        a = answers[data["model"]]

        def check():
            if isinstance(a, int):
                raise RuntimeError(a)
        return type("R", (), {"raise_for_status": staticmethod(check), "json": staticmethod(lambda: {"text": a})})()
    monkeypatch.setattr(services, "OPENAI_API_KEY", "k")
    monkeypatch.setattr(services.httpx, "post", post)
    return services, sent


def test_voice_notes_are_heard_twice_with_known_names(monkeypatch):
    services, sent = _fake_openai(monkeypatch, {"gpt-transcribe": " a ", "whisper-1": "b"})
    assert services.hear(b"x", "audio/mp4", ["Simone"], ["Ganesh Emporium, <Udaipur>"]) == ["a", "b"]
    assert sent["gpt-transcribe"]["keywords[]"] == ["Vouch", "Simone", "Ganesh Emporium, Udaipur"] and sent["gpt-transcribe"]["languages[]"] == "en"
    assert "Vouch Ganesh Emporium, Udaipur to Simone." in sent["whisper-1"]["prompt"] and sent["whisper-1"]["language"] == "en"


def test_voice_notes_survive_a_retired_model(monkeypatch):
    services, _ = _fake_openai(monkeypatch, {"gpt-transcribe": "a", "whisper-1": 404})
    assert services.hear(b"x", "audio/mp4") == ["a"]
    services, _ = _fake_openai(monkeypatch, {"gpt-transcribe": 429, "whisper-1": 429})
    with pytest.raises(RuntimeError):
        services.hear(b"x", "audio/mp4")


def test_photos_are_remembered_by_the_browser(env, monkeypatch):
    monkeypatch.setattr(sys.modules["app.services"], "photo_url", lambda name, width=800: f"https://photos.test/{width}.jpg")
    c, _, rec_id = app_user_with_rec(env)
    r = c.get(f"/photo/{rec_id}", follow_redirects=False)
    assert c.get(f"/photo/{rec_id}?small=1", follow_redirects=False).headers["location"] == "https://photos.test/240.jpg"  # rows load a small one
    assert r.headers["location"] == "https://photos.test/800.jpg" and "max-age=3600" in r.headers["cache-control"]


def test_app_sender_opening_own_link_is_not_an_open(env):
    c = env.client
    path = signup(env, "Riya")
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
    simone = signup(env, "Simone").rsplit("/", 1)[1]
    c.get(f"/r/{rec['id']}", headers={"user-agent": "iPhone Safari"}, cookies={"vouch": simone})
    assert env.db.rec(rec["id"])["opened_at"]
    assert "V&amp;O Salon" in c.get(f"/app/u/{simone}/recs/received").text
    page = c.get(f"/app/u/{token}/recs").text
    assert "V&amp;O Salon" in page and f'href="/app/u/{token}"' in page  # My recs, with a way back to the chat
    chat = c.get(path).text
    assert 'id="send"' in chat and 'id="mic"' not in chat  # no voice key: a send button, no mic


def test_app_vouched_page_filters_by_friend(env):
    c = env.client
    path = signup(env, "Riya")
    c.post(path + "/say", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui."})
    c.post(path + "/say", data={"text": "Send Neptune Oyster to Sam."})
    c.post(path + "/say", data={"text": "Vouch V&O to me"})
    for r in env.db.q("SELECT id FROM recs"):
        c.post(f"{path}/shared/{r['id']}")
    page = c.get(path + "/recs").text
    assert "Alexandra" in page and "Sam" in page and "Neptune Oyster" in page
    only_sam = c.get(path + "/recs?from=Sam").text
    assert "Neptune Oyster" in only_sam and "V&amp;O Salon" not in only_sam
    assert "padding:0 16px;font-size:16px" in c.get(path).text  # 17px text box: iPhones don't zoom in when you tap it


def app_user_with_rec(env, shared=True):
    c = env.client
    path = signup(env, "Riya")
    c.post(path + "/say", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui."})
    rec_id = env.db.q1("SELECT id FROM recs")["id"]
    if shared:
        c.post(f"{path}/shared/{rec_id}")
    c.cookies.clear()  # from here on, the friend's phone
    return c, path, rec_id


def test_forwarding_a_rec_makes_a_new_one_for_that_friend(env):
    c, path, rec_id = app_user_with_rec(env)
    first = env.db.rec(rec_id)
    log = c.get(path + "/log").text
    assert f'data-rec="{rec_id}"' in log and f"/r/{rec_id}" not in re.findall('data-copy="(.*?)"', log, re.S)[0]  # Copy never gives the friend's own link
    c.post(path + "/forward", data={"rec": rec_id})
    assert "Who’s V&amp;O Salon for?" in c.get(path + "/log").text
    c.post(path + "/say", data={"text": "To Maya."})
    new = env.db.q("SELECT * FROM recs ORDER BY rowid")[-1]
    assert new["id"] != rec_id and new["recipient_name"] == "Maya" and not new["recipient"]
    assert all(new[k] == first[k] for k in ("business", "address", "place_id", "photo_name", "note"))
    assert "Send to Maya" in c.get(path + "/log").text and env.db.rec(rec_id)["recipient_name"] == first["recipient_name"]
    c.post(f"{path}/shared/{new['id']}")
    c.post(path + "/forward", data={"rec": rec_id})
    c.post(path + "/guess", data={"a": "Maya"})  # friends they've sent recs to are one tap
    assert env.db.q1("SELECT COUNT(*) n FROM recs WHERE recipient_name='Maya'")["n"] == 2


def test_only_your_own_recs_can_be_forwarded_and_a_friends_words_stay_theirs(env):
    c, path, rec_id = app_user_with_rec(env)
    other = signup(env, "Sam")
    c.post(other + "/forward", data={"rec": rec_id})
    assert "for?" not in c.get(other + "/log").text
    env.db.x("UPDATE recs SET recipient=(SELECT phone FROM users WHERE token=?) WHERE id=?", (other.rsplit("/", 1)[1], rec_id))
    c.post(other + "/forward", data={"rec": rec_id})
    c.post(other + "/say", data={"text": "Jo"})
    new = env.db.q("SELECT * FROM recs ORDER BY rowid")[-1]
    assert new["recipient_name"] == "Jo" and env.db.rec(rec_id)["note"] and new["note"] == ""


def test_shared_list_does_not_give_away_the_private_link(env):
    import re
    c, path, _ = app_user_with_rec(env)
    private = path.rsplit("/", 1)[1]
    public = re.search(r"/l/([\w-]+)", c.get(path + "/recs").text).group(1)
    assert public != private
    page = c.get(f"/l/{public}").text
    assert "V&amp;O Salon" in page and private not in page
    assert c.get(f"/app/u/{public}").status_code == 404 and c.get(f"/me/{public}").status_code == 404
    assert c.get(f"/l/{private}").status_code == 404


def test_old_database_gets_share_tokens(env):
    env.db.x("DROP TABLE users")
    env.db.x("CREATE TABLE users (phone TEXT PRIMARY KEY, name TEXT, token TEXT UNIQUE, created_at TEXT, last_inbound_at TEXT)")
    env.db.x("INSERT INTO users VALUES ('app:old', 'Riya', 'private', '', '')")
    env.db.init()
    first = env.db.user("app:old")["share_token"]
    env.db.init()
    assert "email" in env.db.user("app:old").keys()
    assert first and first != "private" and env.db.user("app:old")["share_token"] == first


def test_unsent_card_is_not_counted(env):
    c, path, rec_id = app_user_with_rec(env, shared=False)
    public = env.db.q1("SELECT share_token FROM users")["share_token"]
    assert "0 recs sent" in c.get("/admin?key=secret").text
    assert "V&amp;O" not in c.get(path + "/recs").text and "V&amp;O" not in c.get(f"/l/{public}").text
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})  # the friend has it, so it was sent
    assert "1 recs sent" in c.get("/admin?key=secret").text and "Alexandra opened your rec" in c.get(path + "/log").text


def tap(c, rec_id, a):
    return c.post(f"/r/{rec_id}/went", data={"a": a}).text


def days_pass(env, days):
    """Moves everything that has happened so far into the past."""
    from datetime import datetime, timedelta
    for table, cols in {"recs": ("created_at", "opened_at", "plan_at", "answered_at"), "events": ("created_at",)}.items():
        for row in env.db.q(f"SELECT * FROM {table}"):
            for col in cols:
                if row[col]:
                    env.db.x(f"UPDATE {table} SET {col}=? WHERE id=?", ((datetime.fromisoformat(row[col]) - timedelta(days=days)).isoformat(), row["id"]))


ASK = "Has Alexandra been to V&amp;O Salon?"


def test_vouch_times_the_question_by_the_kind_of_place(env):
    c, path, rec_id = app_user_with_rec(env)
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    days_pass(env, 8)
    assert ASK not in c.get(path + "/log").text  # a hair salon: a month
    days_pass(env, 23)
    assert ASK in c.get(path + "/log").text
    c.post(f"{path}/shared/{rec_id}", data={"nudge": "1"})
    assert ASK not in c.get(path + "/log").text  # asked: leave them be
    page = tap(c, rec_id, "not_yet")
    assert "No rush." in page and "When" not in page
    days_pass(env, 31)
    assert ASK in c.get(path + "/log").text
    c.post(f"{path}/shared/{rec_id}", data={"nudge": "1"})
    days_pass(env, 90)
    assert ASK not in c.get(path + "/log").text  # twice at most


def test_old_answers_about_when_are_not_news(env):
    c, path, rec_id = app_user_with_rec(env)
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    for old in ("yes", "week", "month"):
        env.db.x("UPDATE recs SET plan=?, plan_at=?", (old, env.db.iso()))
        log = c.get(path + "/log").text
        assert "Alexandra opened your rec" in log and "says this" not in log and "wants to try" not in log
    env.db.x("UPDATE recs SET plan='someday'")
    assert "Alexandra saved it" in c.get(path + "/log").text


def test_the_chat_keeps_what_was_said_and_sent(env):
    c, path, rec_id = app_user_with_rec(env, shared=False)
    log = c.get(path + "/log").text
    assert '<div class="me">Vouch V&amp;O on Newbury' in log and "Send to Alexandra" in log and "Edit" in log
    c.post(f"{path}/shared/{rec_id}")
    log = c.get(path + "/log").text
    assert "Sent to Alexandra" in log and "Send to" not in log
    page = tap(c, rec_id, "someday")
    assert "I’ve got it." in page and "Open in Google Maps" in page
    assert "Alexandra saved it" in c.get(path + "/log").text


def test_ask_vouch_answers_only_from_friends(env):
    c, _, rec_id = app_user_with_rec(env)
    sam = signup(env, "Sam")
    ask = lambda path, text: c.post(path + "/say", data={"text": text}) and c.get(path + "/log").text
    assert "None of your friends have sent you one yet." in ask(sam, "Good hair in Back Bay?")
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})  # Riya's link, opened on Sam's phone
    log = ask(sam, "Good hair in Back Bay?")
    assert ">Riya vouched for" in log and "V&amp;O Salon" in log and f'href="/r/{rec_id}"' in log
    cards = log.count('class="card"')
    assert ask(sam, "Good hair in Nolita?").count('class="card"') == cards  # wrong neighborhood
    other = signup(env, "Mallory")
    assert "V&amp;O Salon" not in ask(other, "Good hair in Back Bay?")  # not sent to them
    assert not env.sent


def test_a_friend_who_uses_vouch_finds_the_rec_in_their_own_chat(env):
    c, path, rec_id = app_user_with_rec(env)
    sam = signup(env, "Sam")
    page = c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"}).text
    assert f'href="{sam}"' in page and "It’s in your Vouch." in page and ">Save</button>" not in page  # nothing to tap or answer
    log = c.get(sam + "/log").text
    assert ">Riya vouched for" in log and "Open in Google Maps" in log and "Did you make it" not in log
    days_pass(env, 31)
    assert "Did you make it to V&amp;O Salon?" in c.get(sam + "/log").text
    mallory = signup(env, "Mallory")
    c.post(f"{mallory}/went/{rec_id}", data={"a": "fine"})
    assert not env.db.rec(rec_id)["answer"]  # not theirs to answer
    r = c.post(f"{sam}/went/{rec_id}", data={"a": "loved"}, follow_redirects=False)
    assert r.headers["location"] == sam  # stays in the app
    log = c.get(sam + "/log").text
    assert "Did you make it" not in log and "Riya will love that." in log and "Good call." in c.get(path + "/log").text


def test_recs_page_filters(env):
    c, path, rec_id = app_user_with_rec(env)
    c.post(path + "/say", data={"text": "Send Neptune Oyster to Sam."})
    other = env.db.q1("SELECT id FROM recs WHERE recipient_name='Sam'")["id"]
    c.post(f"{path}/shared/{other}")
    env.db.x("UPDATE recs SET area='North End', category='Seafood restaurant' WHERE id=?", (other,))
    names = lambda q: [n for n in ("V&amp;O Salon", "Neptune Oyster") if f'class="name">{n}' in c.get(f"{path}/recs{q}").text]
    assert len(names("")) == 2
    assert names("?city=Boston&area=North+End") == ["Neptune Oyster"] and names("?cat=Hair") == ["V&amp;O Salon"]
    assert len(names("?city=Boston&area=Nolita")) == 2  # a neighborhood that isn't in this city is ignored
    page = c.get(path + "/recs").text
    for label in ("City", "Neighborhood", "Type"):
        assert f"<label>{label}<select" in page
    assert '<label>Sent to<input name="from"' in page and '<option value="Sam">' in page
    assert "Neptune Oyster" in c.get(path + "/recs?from=sa").text and names("?from=sa") == ["Neptune Oyster"]  # typed, so the start is enough


def test_recs_are_never_hidden_behind_a_filter(env):
    """Simone's screen, Dec 27: one rec in New Delhi, a shop in Udaipur, and "Shopping" showed an empty New Delhi."""
    c = env.client
    path = signup(env, "Simone")
    phone = env.db.user_by_token(path.rsplit("/", 1)[1])["phone"]
    for name, cat, city, to in (("Ganesh Emporium", "Store", "Udaipur", "Riya"), ("Indian Accent", "Restaurant", "New Delhi", "Maya")):
        env.db.log_event(env.db.new_rec(sender=phone, recipient="", recipient_name=to, business=name, category=cat, city=city, area="", address="",
                                        maps_url="m", place_id=name, photo_name="", note="", checkin_due=""), "shared")
    def names(q):
        page = c.get(path + "/recs" + q).text
        return [n for n in ("Ganesh Emporium", "Indian Accent") if f'class="name">{n}' in page], page
    shown, page = names("")
    assert len(shown) == 2 and "All places" in page
    assert names("?cat=Shopping")[0] == ["Ganesh Emporium"]
    shown, page = names("?city=New+Delhi&cat=Shopping")  # their screen: the city wins, and Shopping isn't offered there
    assert shown == ["Indian Accent"] and "Shopping" not in page
    assert names("?city=Udaipur&from=Maya")[0] == ["Ganesh Emporium"]
    links = [html_link.replace("&amp;", "&") for html_link in re.findall(r'class="chip[^"]*" href="[^"?]*(\?[^"]*)"', names("?cat=Shopping")[1])]
    assert links and all(names(q)[0] for q in links)


def test_picking_a_friend_shows_only_what_they_sent(env):
    c = env.client
    path = signup(env, "Riya")
    phone = env.db.user_by_token(path.rsplit("/", 1)[1])["phone"]
    for who, name, cat in (("Simone", "Indian Accent", "Restaurant"), ("Alexandra", "Rika", "Coffee shop"), ("Alexandra", "Via Carota", "Restaurant")):
        sender = env.db.q1("SELECT phone FROM users WHERE name=?", (who,)) or env.db.user_by_token(signup(env, who).rsplit("/", 1)[1])
        env.db.new_rec(sender=sender["phone"], recipient=phone, recipient_name="Riya", business=name, category=cat, city="", area="Center", address="",
                       maps_url="m", place_id=name, photo_name="", note="", checkin_due="")
    page = c.get(path + "/recs/received").text
    assert "from Simone" in page and "Center" not in page.split('class="list"')[1] and ">Coffee</a>" in page
    page = c.get(path + "/recs/received?from=Simone").text
    assert "Indian Accent" in page and "from Simone" not in page and ">Coffee</a>" not in page  # you already picked them
    assert ">Coffee</a>" in c.get(path + "/recs/received?from=Alexandra").text


def test_recs_page_explains_itself(env):
    """riya's screen, Dec 27: an unexplained "S", no photos because two places had none, and friends missing from the row."""
    c = env.client
    path = signup(env, "Riya")
    phone = env.db.user_by_token(path.rsplit("/", 1)[1])["phone"]
    friends = ["Yuval", "Alexandra", "Eileen", "Anant", "Sofia", "Simone Weil"]
    for n, to in enumerate(friends + ["Maya", "Sofia"]):
        place = "V&O Salon" if n >= 5 else f"Place {n}"
        rec = env.db.new_rec(sender=phone, recipient="", recipient_name=to, business=place, category="", city="Boston", area="Back Bay", address="",
                             maps_url="m", place_id=place, photo_name="" if n == 4 else "p", note="", checkin_due="")
        env.db.log_event(rec, "shared")
        if to == "Simone Weil":
            env.db.x("UPDATE recs SET answer='fine' WHERE id=?", (rec,))
    from app import pages
    assert pages.bucket("Nail salon") == "Nails" and pages.bucket("Hair salon") == "Hair"
    page = c.get(path + "/recs").text
    assert 'aria-label="Simone Weil went"' in page and page.count(" went\"") == 1 and "fine" not in page  # one friend: a tick
    assert 'class="face"' not in page and "verified" not in page
    assert page.count('<img class="tile"') == 5 and page.count('<div class="tile">P</div>') == 1  # one missing photo doesn't hide the others
    assert "Back Bay" not in page.split('class="list"')[1] and len(re.findall('<option value="[^"]', page)) == 7  # the name is enough, and everyone is in the filter
    env.db.x("UPDATE recs SET answer='loved' WHERE recipient_name='Maya'")
    page = c.get(path + "/recs").text
    assert page.count('class="face"') == 2 and 'class="more"' not in page  # two: their initials
    for to in ("Eileen", "Yuval"):
        rec = env.db.new_rec(sender=phone, recipient="", recipient_name=to, business="V&O Salon", category="", city="Boston", area="Back Bay", address="",
                             maps_url="m", place_id="V&O Salon", photo_name="", note="", checkin_due="")
        env.db.log_event(rec, "shared")
    env.db.x("UPDATE recs SET answer='loved' WHERE business='V&O Salon'")
    page = c.get(path + "/recs").text
    assert page.count('class="face"') == 3 and '<span class="more">+2</span>' in page  # five: three, and the rest as a number


def many_recs(env, n):
    path = signup(env, "Riya")
    phone = env.db.user_by_token(path.rsplit("/", 1)[1])["phone"]
    for k in range(n):
        rec = env.db.new_rec(sender=phone, recipient="", recipient_name="Simone Weil" if k == 3 else "Maya", business=f"Place {k:03}", category="Cafe",
                             city="Boston", area="Back Bay" if k % 2 else "North End", address="", maps_url="m", place_id=f"p{k}", photo_name="", note="", checkin_due="")
        env.db.log_event(rec, "shared")
        env.db.x("UPDATE recs SET created_at=? WHERE id=?", (f"2026-01-01T{k // 60:02}:{k % 60:02}:00+00:00", rec))
    return path, phone


def test_recs_load_a_page_at_a_time(env):
    c = env.client
    path, _ = many_recs(env, 90)
    page, seen = c.get(path + "/recs").text, []
    assert "Vouched · 90" in page
    while True:
        seen += re.findall(r'class="name">([^<]*)', page)
        more = re.search(r'id="next" data-url="([^"]*)"', page)
        if not more:
            break
        page = c.get(more[1].replace("&amp;", "&")).text
        assert "<html" not in page  # only the rows
    assert len(seen) == 90 and seen == sorted(seen, reverse=True)
    share = c.get(re.search(r'data-url="[^"]*(/l/[^"]*)"', c.get(path + "/recs").text)[1]).text
    assert share.count('class="row"') == 40 and 'id="next"' in share


def test_search_finds_a_place_a_friend_or_a_city(env):
    c = env.client
    path, phone = many_recs(env, 5)
    sender = env.db.user_by_token(signup(env, "Alexandra").rsplit("/", 1)[1])["phone"]
    for name, city, area in (("Café Zoë", "New Delhi", "Khan Market"), ("Place 003", "Paris", "Le Marais")):
        env.db.new_rec(sender=sender, recipient=phone, recipient_name="Riya", business=name, category="", city=city, area=area, address="",
                       maps_url="m", place_id=name + city, photo_name="", note="", checkin_due="")
    def found(q, tab=""):
        page = c.get(path + "/recs" + tab, params={"q": q}).text
        return re.findall(r'class="name">([^<]*)', page), re.findall(r"(?:Vouched|Received) · (\d+)", page)
    assert found("place 003") == (["Place 003"], ["1", "1"])  # both tabs say what's in them
    assert found("weil") == (["Place 003"], ["1", "0"])
    assert found("cafe zoe", "/received") == (["Café Zoë"], ["0", "1"])
    assert found("delhi", "/received")[0] == found("alex kh", "/received")[0] == ["Café Zoë"]
    assert found("lace") == ([], ["0", "0"]) and "Nothing by that name." in c.get(path + "/recs?q=lace").text


def test_the_area_shows_only_when_two_places_share_a_name(env):
    c = env.client
    path, phone = many_recs(env, 2)
    rows = lambda: c.get(path + "/recs").text.split('class="list"')[1]
    assert "Back Bay" not in rows()
    env.db.x("UPDATE recs SET business='Tatte'")
    assert "Back Bay" in rows() and "North End" in rows()


def test_a_long_history_keeps_the_chat_quick_and_right(env):
    c = env.client
    path, _ = many_recs(env, 250)
    env.db.x("UPDATE recs SET opened_at=created_at, answer='loved', answered_at=created_at")
    first = env.db.q1("SELECT id FROM recs WHERE business='Place 000'")["id"]
    env.db.x("UPDATE recs SET answered_at=? WHERE id=?", (env.db.iso(), first))  # an old rec with news today
    log = c.get(path + "/log").text
    assert log.rfind("Place 000") > log.rfind("Place 249") and re.findall(r"<b>(\d+)</b>", log)[-1] == "250"


def test_recs_opened_before_starting_are_waiting(env):
    c, path, rec_id = app_user_with_rec(env)
    c.cookies.clear()
    seen = c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"}).headers["set-cookie"]
    c.cookies.set("opened", seen.split("opened=")[1].split(";")[0])
    r = c.post("/app/start", data={"text": "Send Neptune Oyster to Sam."}, follow_redirects=False)
    assert "V&amp;O Salon" in c.get(r.headers["location"] + "/recs/received").text


def test_no_answer_means_a_guess_from_the_kind_of_place(env):
    c, path, rec_id = app_user_with_rec(env)
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    days_pass(env, 8)
    assert ASK not in c.get(path + "/log").text  # a hair salon: a month
    env.db.x("UPDATE recs SET category='Seafood restaurant'")
    assert ASK in c.get(path + "/log").text  # a restaurant: a week


def test_friend_coming_back_later_is_asked_if_they_went(env):
    c, _, rec_id = app_user_with_rec(env)
    ua = {"user-agent": "iPhone Safari"}
    assert ">Save</button>" in c.get(f"/r/{rec_id}", headers=ua).text
    assert ">Save</button>" in c.get(f"/r/{rec_id}", headers=ua).text  # a minute later: same question
    days_pass(env, 20)
    assert "Did you make it?" in c.get(f"/r/{rec_id}", headers=ua).text


def test_saving_takes_one_tap(env):
    c, path, rec_id = app_user_with_rec(env)
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    r = c.post(f"/r/{rec_id}/went", data={"a": "someday"})
    assert "I’ve got it. And you are?" in r.text and 'value="Alexandra"' in r.text and "Not now" in r.text
    token = r.headers["set-cookie"].split("vouch=")[1].split(";")[0]  # their phone remembers them, with no sign-up
    assert "V&amp;O Salon" in c.get(f"/app/u/{token}/recs/received").text
    chat = c.get(f"/app/u/{token}").text  # kept, even if they stop here
    assert ">Riya vouched for" in chat and "if(true&&!standalone" in chat  # and offered the Home Screen
    c.cookies.set("vouch", token)
    r = c.post(f"/r/{rec_id}/save", data={"name": "Alex", "email": "Alex@Example.com"}, follow_redirects=False)
    assert r.headers["location"] == f"/app/u/{token}"
    me = env.db.user_by_token(token)
    assert (me["name"], me["email"]) == ("Alex", "alex@example.com") and me["agreed_at"]
    assert "And you are?" not in tap(c, rec_id, "someday")  # once
    assert "Alex saved it" in c.get(path + "/log").text and "example.com" not in c.get(path + "/log").text
    days_pass(env, 31)
    assert ASK.replace("Alexandra", "Alex") in c.get(path + "/log").text


def test_a_second_person_saving_the_same_link_gets_their_own(env):
    c, path, rec_id = app_user_with_rec(env)
    first = tap(c, rec_id, "someday")
    c.cookies.clear()
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    second = c.post(f"/r/{rec_id}/went", data={"a": "someday"})
    assert "And you are?" in first and "And you are?" in second.text and 'value="Alexandra"' not in second.text
    a, b = env.db.q("SELECT * FROM recs ORDER BY rowid")
    assert a["id"] == rec_id and a["recipient"] != b["recipient"] and b["business"] == a["business"] and b["plan"]
    c.cookies.set("vouch", second.headers["set-cookie"].split("vouch=")[1].split(";")[0])
    tap(c, rec_id, "someday")
    assert env.db.q1("SELECT COUNT(*) n FROM recs")["n"] == 2  # not a new one each time
    c.post(f"/r/{b['id']}/save", data={"name": "Maya", "email": "maya@example.com"})
    log = c.get(path + "/log").text
    assert "Alexandra saved it" in log and "Maya saved it" in log


def test_fine_stays_private(env):
    c, path, rec_id = app_user_with_rec(env)
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    assert "Vouch for a place" in tap(c, rec_id, "fine")
    log = c.get(path + "/log").text
    assert "Alexandra went to V&amp;O Salon." in log and "fine" not in log and "loved" not in log
    tap(c, rec_id, "loved")  # a rating is final
    assert env.db.rec(rec_id)["answer"] == "fine"


def test_emails(env, monkeypatch):
    out = []
    services = sys.modules["app.services"]
    webapp = sys.modules["app.webapp"]
    monkeypatch.setattr(services, "email_on", lambda: True)
    monkeypatch.setattr(services, "send_email", lambda to, subject, text: out.append((to, subject, text)) or True)
    c, path, rec_id = app_user_with_rec(env)
    assert "Want me to write when Alexandra goes?" in c.get(path + "/log").text
    c.post(path + "/email", data={"email": "not an email"})
    assert not out
    c.post(path + "/email", data={"email": "Riya@Example.com"})
    assert out[-1][:2] == ("riya@example.com", "Your Vouch link") and path in out[-1][2]
    assert "Want me to write" not in c.get(path + "/log").text
    c.cookies.clear()
    c.get(f"/r/{rec_id}", headers={"user-agent": "iPhone Safari"})
    token = c.post(f"/r/{rec_id}/went", data={"a": "someday"}).headers["set-cookie"].split("vouch=")[1].split(";")[0]
    c.cookies.set("vouch", token)
    c.post(f"/r/{rec_id}/save", data={"email": "alex@example.com"})
    assert webapp.send_due_emails("https://vouch.test") == 0
    days_pass(env, 31)
    assert webapp.send_due_emails("https://vouch.test") == 1 and webapp.send_due_emails("https://vouch.test") == 0
    assert out[-1][:2] == ("alex@example.com", "Still want to try V&O Salon?")
    tap(c, rec_id, "loved")
    assert out[-1][:2] == ("riya@example.com", "Alexandra went to V&O Salon")
    n = len(out)
    c.post("/app/lost", data={"email": "nobody@example.com"})
    assert len(out) == n
    c.post("/app/lost", data={"email": "riya@example.com"})
    assert path in out[-1][2]
    c.get(path + "/email-off")
    assert env.db.user_by_token(path.rsplit("/", 1)[1])["email"]  # only the button turns it off
    c.post(path + "/email-off")
    assert not env.db.user_by_token(path.rsplit("/", 1)[1])["email"]


def test_home_screen_hint_waits_for_the_second_rec(env):
    c, path, _ = app_user_with_rec(env)
    assert "if(false&&!standalone" in c.get(path).text
    c.post(path + "/say", data={"text": "Send Neptune Oyster to Sam."})
    c.post(f"{path}/shared/" + env.db.q1("SELECT id FROM recs WHERE recipient_name='Sam'")["id"])
    assert "if(true&&!standalone" in c.get(path).text


def test_edit_and_delete_a_rec(env):
    c, path, rec_id = app_user_with_rec(env)
    url = f"{path}/rec/{rec_id}"
    assert url in c.get(path + "/log").text and 'value="Alexandra Zaoui"' in c.get(url).text
    c.post(url, data={"business": "Neptune Oyster", "to": "Sam", "note": "Get the <lobster> roll."})
    r = env.db.rec(rec_id)
    assert (r["business"], r["place_id"], r["recipient_name"]) == ("Neptune Oyster", "place-Neptune Oyster", "Sam")
    assert "Send to Sam" in c.get(path + "/log").text  # a new person: it's a card to send again
    assert "Get the &lt;lobster&gt; roll." in c.get(f"/r/{rec_id}").text
    other = signup(env, "Mallory")
    assert c.get(f"{other}/rec/{rec_id}").status_code == 404 and c.post(f"{other}/rec/{rec_id}/delete").status_code == 404
    c.post(url + "/delete")
    assert not env.db.rec(rec_id)
    gone = c.get(f"/r/{rec_id}")
    assert gone.status_code == 404 and "This one’s gone." in gone.text


def test_a_verified_rec_cannot_be_changed(env):
    c, path, rec_id = app_user_with_rec(env)
    c.post(f"/r/{rec_id}/went", data={"a": "loved"})
    assert f"/rec/{rec_id}" not in c.get(path + "/log").text
    assert c.get(f"{path}/rec/{rec_id}").status_code == 404 and c.post(f"{path}/rec/{rec_id}/delete").status_code == 404


def test_consent_line_and_privacy_page(env):
    c, path, rec_id = app_user_with_rec(env)
    assert "you accept the" in c.get(f"/r/{rec_id}").text
    assert "What I keep" in c.get("/privacy").text


def test_admin_makes_a_new_private_link(env):
    c, path, _ = app_user_with_rec(env)
    phone = env.db.q1("SELECT phone FROM users")["phone"]
    assert c.post("/admin/new-link?key=wrong", data={"phone": phone}).status_code == 403
    new = c.post("/admin/new-link?key=secret", data={"phone": phone}).text.split("https://vouch.test")[1]
    assert c.get(path).status_code == 404
    assert "Sent to Alexandra" in c.get(new + "/log").text  # same person, same recs


def test_backups(env):
    import sqlite3
    c, _, rec_id = app_user_with_rec(env)
    assert c.get("/admin/backup").status_code == 403
    copy = os.path.join(tempfile.mkdtemp(), "copy.db")
    with open(copy, "wb") as f:
        f.write(c.get("/admin/backup?key=secret").content)
    assert sqlite3.connect(copy).execute("SELECT id FROM recs").fetchone()[0] == rec_id
    folder = os.path.join(env.db.DATA_DIR, "backups")
    os.makedirs(folder)
    for d in range(1, 20):
        open(os.path.join(folder, f"vouch-2026-01-{d:02}.db"), "w").close()
    env.db.daily_backup()
    kept = sorted(os.listdir(folder))
    assert len(kept) == 14 and kept[-1] == f"vouch-{env.db.now():%Y-%m-%d}.db"
    assert "Voice notes off" in c.get("/admin?key=secret").text


def test_the_chat_keeps_the_original_cards(env):
    """Sent card, a quiet line when it's opened, and Good call with the running count, as in the first mockups."""
    import re
    c = env.client
    path = c.post("/app/start", data={"text": "Vouch V&O on Newbury to Alexandra Zaoui"}, follow_redirects=False).headers["location"]
    env.db.x("UPDATE users SET name='Riya'")
    rec = env.db.q1("SELECT * FROM recs")["id"]
    assert "Riya vouched for" in c.get(path + "/log").text and "Hair salon · Newbury St, Back Bay" in c.get(path + "/log").text
    c.post(f"{path}/shared/{rec}")
    log = c.get(path + "/log").text
    assert "Sent to Alexandra Zaoui" in log and 'class="mini"' in log and "pill" not in log
    env.db.x("UPDATE recs SET opened_at=?, answer='loved', answered_at=?", (env.db.iso(), env.db.iso()))
    log = c.get(path + "/log").text
    assert "Alexandra opened your rec</b>" in log and re.search("Good call.*Verified recs.*<b>1</b>", log)
    recs = c.get(path + "/recs").text
    assert "Vouched · 1" in recs


def test_old_recs_get_their_place_once_and_only_when_sure(env, monkeypatch):
    from app import services, webapp
    new = lambda business, area: env.db.new_rec(sender="app:x", recipient="", recipient_name="Sofia", business=business, category="", city="",
                                                area=area, address="", maps_url="m", place_id="", photo_name="", note="", checkin_due="")
    oberoi, avos = new("Oberoi Hotel", "New Delhi"), new("Avos Kitchen", "")
    asked = []

    def find(business, hint="", sure=False):
        asked.append((business, hint, sure))
        ok = business == "Oberoi Hotel"
        return {"name": "The Oberoi, New Delhi", "address": "a", "area": "", "city": "New Delhi", "category": "Hotel", "maps_url": "g",
                "place_id": "p" if ok else "", "photo_name": "ph"}
    monkeypatch.setattr(services, "find_place", find)
    monkeypatch.setattr(services, "GOOGLE_MAPS_API_KEY", "k")
    webapp.fill_in_old_places()
    webapp.fill_in_old_places()
    assert asked == [("Oberoi Hotel", "New Delhi", True), ("Avos Kitchen", "", True)]  # once each
    assert env.db.rec(oberoi)["photo_name"] == "ph" and env.db.rec(avos)["photo_name"] == "" and env.db.rec(avos)["business"] == "Avos Kitchen"


def test_a_sure_match_needs_the_same_name():
    from app.services import same_place
    assert same_place("Oberoi Hotel", "The Oberoi, New Delhi") and same_place("Abraco", "Abraço")
    assert same_place("TimeOut Market", "Time Out Market Boston") and same_place("Barrys", "Barry's")
    assert same_place("Karim's", "Karim Hotel")
    assert not same_place("Kanish Emporium", "Bookish Emporium of Arkansas")
    assert not same_place("Avos Kitchen", "Avo Cafe") and not same_place("The Hotel", "Taj Hotel")


def _voice(env, monkeypatch, heard, understood, place=None):
    """Someone who once sent Ganesh Emporium to Simone sends a voice note. Returns their chat and what Claude was told."""
    from app import services, webapp
    u = webapp.new_user("Riya")
    for name, sent in (("Ganesh Emporium", True), ("Bookish Emporium", False)):  # the second is a card they never sent
        rec = env.db.new_rec(sender=u["phone"], recipient="", recipient_name="Simone", business=name, category="Store", city="Udaipur",
                             area="", address="", maps_url="m", place_id=name, photo_name="", note="", checkin_due="")
        if sent:
            env.db.log_event(rec, "shared")
    told = {}
    monkeypatch.setattr(services, "hear", lambda audio, t, names=(), places=(): told.update(names=names, places=places) or heard)
    monkeypatch.setattr(services, "interpret", lambda text, **k: told.update(k) or {"intent": "send_rec", "note": "", **understood})
    if place:
        monkeypatch.setattr(services, "find_place", lambda b, hint="": {"category": "", "maps_url": "m", "photo_name": "", "area": "", "address": "", **place})
    path = f"/app/u/{u['token']}"
    env.client.post(path + "/say", files={"audio": ("note", b"x" * 2000, "audio/mp4")})
    return path, told


GANESH = {"name": "Ganesh Emporium", "city": "Udaipur", "address": "Udaipur, Rajasthan", "place_id": "g"}


def test_voice_note_uses_what_vouch_knows_and_shows_the_clean_words(env, monkeypatch):
    path, told = _voice(env, monkeypatch, ["Vouchkanish Emporium to Simone and Oedipor.", "Valch Ganesh"],
                        {"business_name": "Ganesh Emporium", "recipient_name": "Simone", "location_hint": "Udaipur", "unsure": False,
                         "said": "Vouch Ganesh Emporium to Simone in Udaipur."}, GANESH)
    assert told["names"] == ["Simone"] and told["places"] == ["Ganesh Emporium, Udaipur"] and len(told["readings"]) == 2
    log = env.client.get(path + "/log").text
    assert "“Vouch Ganesh Emporium to Simone in Udaipur.”" in log and "Oedipor" not in log and "Did you mean" not in log


def test_vouch_asks_when_the_place_does_not_fit(env, monkeypatch):
    wrong = {"name": "Bookish Emporium of Arkansas", "city": "Heber Springs", "address": "514 W Main St", "place_id": "b"}
    said = {"business_name": "Kanish Emporium", "recipient_name": "Simone", "location_hint": "", "unsure": False, "said": "Vouch Kanish Emporium to Simone."}
    path, _ = _voice(env, monkeypatch, ["Vouchkanish Emporium to Simone"], said, wrong)
    count = lambda: env.db.q1("SELECT COUNT(*) n FROM recs")["n"]
    log = env.client.get(path + "/log").text
    assert "Did you mean Bookish Emporium of Arkansas in Heber Springs, for Simone?" in log and count() == 2
    env.client.post(path + "/guess", data={"a": "no"})
    log = env.client.get(path + "/log").text
    assert "Tell me again, or type it." in log and 'value="yes"' not in log and count() == 2
    env.client.post(path + "/say", data={"text": "Kanish Emporium for Simone"})
    env.client.post(path + "/say", data={"text": "Yes."})  # typing it works too
    assert count() == 3


def _google(env, monkeypatch, name, *said):
    """Someone who has sent a rec in Udaipur types to Vouch, with Google's answers for Potenza and what Claude reads in each message."""
    from app import services
    for k, f in services.real.items():
        monkeypatch.setattr(services, k, f)
    monkeypatch.setattr(services, "GOOGLE_MAPS_API_KEY", "k")
    def google(name, spot, city, country, *types):
        return {"id": f"{name}-{spot}", "displayName": {"text": name}, "formattedAddress": f"{spot}, {city}, {country}", "types": list(types),
                "addressComponents": [{"longText": spot, "types": ["sublocality_level_1"]}, {"longText": city, "types": ["locality"]}]}
    italy = google("Potenza", "85100", "Potenza", "Italy", "locality", "political")
    hauz, vasant = (google("Potenza Wellness", a, "New Delhi", "India", "wellness_center") for a in ("Hauz Khas", "Vasant Vihar"))
    pizza, gym = google("Potenza Pizza", "Palermo", "Buenos Aires", "Argentina", "restaurant"), google("Zen Gym", "Saket", "New Delhi", "India", "gym")
    answers = {"Potenza": [italy, pizza], "Potenza India": [hauz, vasant, gym], "Potenza Udaipur": [gym], "Potenza New Delhi": [hauz, vasant],
               "Potenza Buenos Aires": [pizza], "Potenza Vasant Vihar": [vasant, hauz], "Avos": [italy], "Avos Udaipur": [], "Avos India": []}
    asked = []

    class Answer:
        def __init__(self, places): self.places = places
        def raise_for_status(self): pass
        def json(self): return {"places": self.places}
    monkeypatch.setattr(services.httpx, "post", lambda url, json=None, **k: asked.append(json["textQuery"]) or Answer(answers[json["textQuery"]]))
    told, said = [], list(said)
    monkeypatch.setattr(services, "interpret", lambda text, **k: told.append(k.get("earlier")) or
                        {"intent": "send_rec", "business_name": name, "recipient_name": "Simone", "note": "", "location_hint": said.pop(0)})
    path = signup(env, "Riya")
    phone = env.db.q1("SELECT phone FROM users ORDER BY created_at DESC, rowid DESC")["phone"]
    env.db.log_event(env.db.new_rec(sender=phone, recipient="", recipient_name="Simone", business="Ganesh Emporium", category="Store", city="Udaipur",
                                    area="", address="Old City, Udaipur, India", maps_url="m", place_id="g", photo_name="", note="", checkin_due=""), "shared")
    say = lambda text: env.client.post(path + "/say", data={"text": text}) and env.client.get(path + "/log").text
    made = lambda: [(r["business"], r["area"]) for r in env.db.q("SELECT * FROM recs WHERE place_id!='g' ORDER BY rowid")]
    return path, say, made, told, asked


def test_vouch_asks_which_one_when_a_name_fits_more_than_one_place(env, monkeypatch):
    path, say, made, _, asked = _google(env, monkeypatch, "Potenza", "")
    log = say("Vouch potenza to Simone")
    assert "Which Potenza?" in log and made() == []  # no card until it knows
    assert log.index("Hauz Khas, New Delhi") < log.index("Vasant Vihar, New Delhi") < log.index("Palermo, Buenos Aires") < log.index("Somewhere else")
    assert "85100" not in log and "Zen Gym" not in log  # the Italian city isn't a rec, and neither is another name
    assert sorted(asked) == ["Potenza", "Potenza India", "Potenza Udaipur"]  # near what Riya has sent before
    env.client.post(path + "/guess", data={"a": "Potenza Wellness-Vasant Vihar"})
    env.client.post(path + "/guess", data={"a": "Potenza Wellness-Vasant Vihar"})  # a double tap makes one card
    log = env.client.get(path + "/log").text
    assert made() == [("Potenza Wellness", "Vasant Vihar")] and "Send to Simone" in log and "Somewhere else" not in log


def test_the_answer_to_which_one_can_be_typed(env, monkeypatch):
    path, say, made, told, _ = _google(env, monkeypatch, "Potenza", "", "New Delhi")
    say("Vouch potenza to Simone")
    log = say("New Delhi")  # still two of them
    assert "They said: Vouch potenza to Simone" in told[1] and "Which Potenza?" in told[1]
    assert log.count("Which Potenza?") == 2 and "Buenos Aires" not in log and made() == []
    say("Hauz Khas")
    assert made() == [("Potenza Wellness", "Hauz Khas")] and len(told) == 2


def test_somewhere_else_asks_where(env, monkeypatch):
    path, say, made, told, _ = _google(env, monkeypatch, "Potenza", "", "Buenos Aires")
    say("Vouch potenza to Simone")
    env.client.post(path + "/guess", data={"a": "else"})
    log = env.client.get(path + "/log").text
    assert "Where is it?" in log and 'class="replies"' not in log
    say("Buenos Aires")
    assert "They said: Vouch potenza to Simone" in told[1] and made() == [("Potenza Pizza", "Palermo")]


def test_one_place_with_that_name_there_needs_no_question(env, monkeypatch):
    _, say, made, _, _ = _google(env, monkeypatch, "Potenza", "Buenos Aires", "Vasant Vihar")
    assert "Which" not in say("Vouch potenza in Buenos Aires to Simone")
    assert "Which" not in say("Vouch potenza in Vasant Vihar to Simone")
    assert made() == [("Potenza Pizza", "Palermo"), ("Potenza Wellness", "Vasant Vihar")]


def test_vouch_asks_where_a_place_is_when_it_cannot_find_it(env, monkeypatch):
    _, say, made, _, _ = _google(env, monkeypatch, "Avos", "")
    assert "Where is Avos?" in say("Vouch avos to Simone") and made() == []


def test_a_place_changed_in_edit_is_asked_about_too(env, monkeypatch):
    path, say, made, _, _ = _google(env, monkeypatch, "Potenza", "Buenos Aires")
    say("Vouch potenza in Buenos Aires to Simone")
    rec = env.db.q1("SELECT id FROM recs WHERE place_id!='g'")["id"]
    env.client.post(f"{path}/rec/{rec}", data={"business": "Potenza, New Delhi", "to": "Simone", "note": "Ask for the sauna."})
    assert "Which Potenza?" in env.client.get(path + "/log").text and made() == [("Potenza Pizza", "Palermo")]
    env.client.post(path + "/guess", data={"a": "Potenza Wellness-Hauz Khas"})
    assert made() == [("Potenza Wellness", "Hauz Khas")] and env.db.rec(rec)["note"] == "Ask for the sauna."


def test_a_silent_note_and_a_guess_vouch_is_unsure_of(env, monkeypatch):
    path, _ = _voice(env, monkeypatch, [], {})
    log = env.client.get(path + "/log").text
    assert "I didn’t hear anything" in log and "•••" not in log and "Voice note" not in log
    path, _ = _voice(env, monkeypatch, ["x"], {"business_name": "Ganesh Emporium", "recipient_name": "Simon", "location_hint": "Udaipur", "unsure": True}, GANESH)
    assert "Did you mean Ganesh Emporium in Udaipur, for Simon?" in env.client.get(path + "/log").text


def test_every_page_follows_the_phones_light_or_dark_setting(env):
    import re
    from app import pages, webapp
    for css in (pages.CSS, webapp.CSS):
        assert "prefers-color-scheme:dark" in css
        rest = css.replace(pages.THEME, "")
        assert not re.findall(r"(?<!%23)#[0-9A-Fa-f]{3,6}\b", rest)  # a color written straight into a rule would not change
        assert set(re.findall(r"var\((--[\w-]+)\)", rest)) <= set(re.findall(r"(--[\w-]+):", pages.THEME))
    assert 'media="(prefers-color-scheme:dark)"' in env.client.get("/app").text


# ---------------------------------------------------------------- My Lists

PASTED = """Boston

Dinner
- Neptune Oyster: go early, sit at the bar
- The Hawthorne
Coffee
1. Tatte
nyc
Lucali - no reservations
Via Carota | get the svizzerina
here are a few more!
Le Bernardin (Paris trip: Septime)"""


def _sorter(said):
    """Claude, answering by what a line says. Every line it isn't told about is left out of the answer."""
    def sort_lines(numbered, before=""):
        rows = [l.split(". ", 1) for l in numbered.splitlines()]
        return "\n".join(f"{n} | {a}" for n, line in rows for key, answers in said.items() if key in line for a in answers)
    return sort_lines


SAID = {"Boston": ["heading | Boston |"], "Dinner": ["heading | | Dinner"], "Coffee": ["heading | | Coffee"], "nyc": ["heading | New York |"],
        "Neptune": ["place | Neptune Oyster | go early, sit at the bar | Restaurants |"], "Hawthorne": ["place | The Hawthorne | | Bars |"],
        "Tatte": ["place | Tatte | | Bakeries |"], "Lucali": ["place | Lucali | no reservations | Pizza |"],
        "Carota": ["place | Via Carota | the best pasta in town | Restaurants |"], "few more": ["skip"],
        "Bernardin": ["place | Le Bernardin | | Restaurants |", "place | Septime | | Restaurants | Paris"]}


def _lists(env, monkeypatch, said=None):
    from app import lists, services
    monkeypatch.setattr(services, "sort_lines", _sorter(said or SAID))
    path = env.client.post("/app/start", data={"text": "hi"}, follow_redirects=False).headers["location"].split("?")[0]
    phone = env.db.q1("SELECT phone FROM users WHERE token=?", (path.split("/")[-1],))["phone"]
    paste = lambda text=PASTED: env.client.post(path + "/lists/paste", data={"text": text}).json()
    mine = lambda: {p["name"]: p for p in lists.all_places(phone)}
    return path, paste, mine


def test_a_pasted_list_is_sorted_by_its_own_headings_then_by_kind(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    assert "Bring the lists you already have." in env.client.get(path + "/lists").text
    r = paste()
    assert r["done"] == "Added 7 places" and r["city"] == "" and not r["ask"]
    got = {n: (p["city"], p["lists"], p["note"]) for n, p in mine().items()}
    assert got["Neptune Oyster"] == ("Boston", ["Dinner"], "go early, sit at the bar")
    assert got["The Hawthorne"] == ("Boston", ["Dinner"], "")  # their heading wins over Claude's kind
    assert got["Tatte"] == ("Boston", [], "") and mine()["Tatte"]["kind"] == "Cafes"  # "Coffee" is a kind, not a list
    assert got["Lucali"] == ("New York", [], "no reservations")  # a new city starts over, and "Pizza" isn't a kind Claude may use
    assert got["Via Carota"] == ("New York", [], "") and mine()["Via Carota"]["kind"] == "Restaurants"  # a note they never wrote is dropped
    assert got["Septime"][0] == "Paris" and got["Le Bernardin"][0] == "New York"
    page = env.client.get(path + "/lists").text
    assert page.index("Boston") < page.index("New York") < page.index("Paris<")  # most places first, then A to Z
    boston = env.client.get(path + "/lists?city=Boston").text
    assert boston.index(">The Hawthorne<") < boston.index(">Neptune Oyster<") < boston.index(">Tatte<")  # "The" doesn't count
    assert not env.db.q("SELECT * FROM recs")  # saved is not vouched


def test_nothing_in_a_pasted_list_is_lost_or_made_up(env, monkeypatch):
    _, paste, mine = _lists(env, monkeypatch, {"Boston": ["heading | Boston |"], "Tatte": ["place | Flour Bakery | | Bakeries |"]})
    paste("Boston\n- Tatte on Charles\n* Oleana, get the deviled eggs")
    assert {n: p["lists"] for n, p in mine().items()} == {"Tatte on Charles": [], "Oleana, get the deviled eggs": []}


def test_headings_hold_across_the_parts_of_a_long_list(env, monkeypatch):
    said = {"Boston": ["heading | Boston |"], "Dinner": ["heading | | Dinner"], **{f"Spot {i}x": [f"place | Spot {i}x | | |"] for i in range(130)}}
    _, paste, mine = _lists(env, monkeypatch, said)
    paste("Boston\nDinner\n" + "\n".join(f"Spot {i}x" for i in range(130)))
    assert len(mine()) == 130 and {(p["city"], tuple(p["lists"])) for p in mine().values()} == {("Boston", ("Dinner",))}


def test_pasting_again_adds_only_what_is_new_and_can_be_undone(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    paste("Boston\nDinner\nTatte")
    assert paste("Boston\nDinner\nTatte")["done"] == "Already in My Lists"
    r = paste("Boston\nCoffee\ntatte\nThe Hawthorne")
    assert r["done"] == "Added 1 place" and (mine()["Tatte"]["lists"], mine()["Tatte"]["kind"]) == (["Dinner"], "Bakeries")
    env.client.post(path + "/lists/undo", data={"batch": r["batch"]})
    assert list(mine()) == ["Tatte"]


def test_a_list_that_could_not_be_read_saves_nothing_and_says_so(env, monkeypatch):
    from app import lists, services
    path, paste, mine = _lists(env, monkeypatch)
    assert paste(" \n--\n")["say"] == lists.NO_PLACES and paste("here are a few more!")["say"] == lists.NO_PLACES
    assert paste("Tatte\n" * 1001)["say"] == lists.TOO_LONG
    def broken(numbered, before=""):
        if before:
            raise RuntimeError("no credit")
        return "0 | place | Tatte | | |"
    monkeypatch.setattr(services, "sort_lines", broken)
    assert paste("Tatte\n" * 60)["say"] == lists.TROUBLE and not mine()


def test_places_without_a_city_wait_for_one(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    paste("Boston\nDinner\nThe Hawthorne")
    r = paste("Coffee\nTatte\nLucali")
    assert r["city"] == "-" and r["ask"] and "Which city?" in env.client.get(path + "/lists").text
    assert env.client.post(path + "/lists/city", data={"city": "boston"}).json()["city"] == "Boston"  # the one they have
    assert {p["city"] for p in mine().values()} == {"Boston"}
    assert env.client.get(path + "/lists?city=-", follow_redirects=False).status_code == 302


def test_a_place_can_be_moved_and_removed(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    paste()
    act = lambda name, what, **f: env.client.post(f"{path}/lists/place/{ids[name]}/{what}", data=f)
    ids = {n: p["id"] for n, p in mine().items()}
    env.client.post(path + "/lists/put", data={"city": "New York", "ids": ids["Lucali"], "to": '["Date night"]'})
    assert mine()["Lucali"]["lists"] == ["Date night"] and "<span>Date night</span>" in env.client.get(path + "/lists").text
    act("Lucali", "remove")
    assert "Lucali" not in mine()
    act("Lucali", "remove", undo="1")
    assert "Lucali" in mine()
    other = env.client.post("/app/start", data={"text": "hi"}, follow_redirects=False).headers["location"].split("?")[0]
    assert other != path and env.client.post(f"{other}/lists/place/{ids['Lucali']}/remove").status_code == 404  # only their own
    assert "Lucali" not in env.client.get(other + "/lists/find?q=lucali").text


def test_search_in_my_lists_looks_at_names_not_notes(env, monkeypatch):
    path, paste, _ = _lists(env, monkeypatch)
    paste()
    find = lambda q: env.client.get(path + "/lists/find", params={"q": q}).text
    assert "Neptune Oyster" in find("nept") and "Boston" in find("bos")
    assert find("early") == find("zzz") and "Nothing by that name." in find("zzz")


def test_vouching_from_a_list_makes_the_card_and_marks_the_place(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    paste()
    env.client.post(f"{path}/lists/place/{mine()['Neptune Oyster']['id']}/vouch", data={"to": "Simone", "note": "Sit at the bar"})
    rec = env.db.q1("SELECT * FROM recs")
    assert (rec["business"], rec["recipient_name"], rec["note"]) == ("Neptune Oyster", "Simone", "Sit at the bar")
    assert "Send to Simone" in env.client.get(path).text or "Send to Simone" in env.client.get(path + "/log").text
    seal = lambda: "You vouched for it" in env.client.get(path + "/lists?city=Boston").text
    assert not seal()  # only once it's sent
    env.client.post(f"{path}/shared/{rec['id']}")
    assert seal()


def test_what_a_list_says_cannot_break_the_page(env, monkeypatch):
    path, paste, _ = _lists(env, monkeypatch, {"script": ["place | <script>alert(1)</script> | | |"], "Bo<": ["heading | Bo</script><b> |"]})
    paste("Bo</script><b>\n<script>alert(1)</script>")
    for page in (path + "/lists", path + "/lists?city=Bo</script><b>", path + "/lists/find?q=script"):
        text = env.client.get(page).text
        assert "<script>alert" not in text and "Bo</script>" not in text


def test_new_york_includes_its_boroughs(env):
    from app import services
    place = {"name": "Lucali", "address": "575 Henry St, Brooklyn, NY 11231, USA", "area": "Carroll Gardens", "city": "Brooklyn"}
    assert services.right_area("New York", place) and not services.right_area("Boston", place)


def test_my_lists_is_next_to_vouched_and_received(env, monkeypatch):
    path, _, _ = _lists(env, monkeypatch)
    assert f'href="{path}/lists">My Lists</a>' in env.client.get(path + "/recs").text


def test_a_list_can_come_from_photos_and_files(env, monkeypatch):
    import io, zipfile
    import openpyxl
    from app import lists, services
    path, _, mine = _lists(env, monkeypatch, {**SAID, "Want to go": ["heading | | Want to go"], "Date spots": ["heading | | Date spots"]})
    seen = []
    monkeypatch.setattr(services, "copy_list", lambda data, kind: seen.append(kind) or "Boston\nDinner\nNeptune Oyster")
    send = lambda *files, text="": env.client.post(path + "/lists/paste", data={"text": text}, files=[("files", f) for f in files]).json()
    assert send(("a.jpg", b"\xff\xd8\xff.."), ("b.PDF", b"%PDF-1.7"))["done"] == "Added 1 place" and sorted(seen) == ["application/pdf", "image/jpeg"]
    assert (mine()["Neptune Oyster"]["city"], mine()["Neptune Oyster"]["lists"]) == ("Boston", ["Dinner"])
    word, excel = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(word, "w") as z:
        z.writestr("word/document.xml", "<w:p><w:r><w:t>Boston</w:t></w:r></w:p><w:p><w:r><w:t>Tat</w:t></w:r><w:r><w:t>te</w:t></w:r></w:p>")
    book = openpyxl.Workbook()
    book.active.title = "Date spots"
    book.active.append(["Lucali", None, "no reservations"])
    book.save(excel)
    assert send(("list.docx", word.getvalue()))["city"] == "Boston" and mine()["Tatte"]["city"] == "Boston"
    send(("list.xlsx", excel.getvalue()))
    assert (mine()["Lucali"]["lists"], mine()["Lucali"]["note"]) == (["Date spots"], "no reservations")
    send(("Want to go.csv", "Title,Note,URL,Tags,Comment\nThe Hawthorne,,https://maps.google.com/x,,".encode()))  # from Google Maps
    assert mine()["The Hawthorne"]["lists"] == ["Want to go"] and "Title, Note, URL, Tags, Comment" not in mine()
    assert send(("notes.txt", "nyc\nVia Carota".encode("utf-16")))["city"] == "New York"


def test_a_file_vouch_cannot_read_saves_nothing_and_says_so(env, monkeypatch):
    from app import lists, services
    path, _, mine = _lists(env, monkeypatch)
    send = lambda *files: env.client.post(path + "/lists/paste", data={"text": "Tatte"}, files=[("files", f) for f in files]).json()["say"]
    assert send(("a.pages", b"PK..")) == send(("a.xlsx", b"not excel")) == lists.CANT_OPEN
    assert send(*[("a.txt", b"Tatte")] * 21) == send(("a.txt", b"x" * 20_000_001)) == lists.TOO_BIG
    def broken(data, kind):
        raise RuntimeError("no credit")
    monkeypatch.setattr(services, "copy_list", broken)
    assert send(("a.png", b"\x89PNG..")) == lists.TROUBLE and not mine()


def test_which_city_offers_real_cities(env, monkeypatch):
    path, _, _ = _lists(env, monkeypatch)
    find = lambda q: env.client.get(path + "/lists/cities", params={"q": q}).json()
    assert ["New York", "New York", "New York"] in find("New") and ["New Delhi", "New Delhi", "India"] in find("new de")
    assert find("nyc")[0][0] == "New York" and find("sao pau")[0] == ["São Paulo", "São Paulo", "Brazil"]
    portland = [keep for keep, _, _ in find("portland")]
    assert portland[0] == "Portland" and "Portland, Maine" in portland
    assert find("n") == find("zzzz") == find(".*") == []


def test_a_place_can_be_marked_as_been(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    paste("Boston\nDinner\nNeptune Oyster\nThe Hawthorne")
    page = lambda: env.client.get(path + "/lists?city=Boston").text
    be = lambda yes: env.client.post(f"{path}/lists/place/{mine()['The Hawthorne']['id']}/been", data={"been": yes})
    assert 'class="row been"' not in page()
    be("1")
    assert page().count('class="row been"') == 1 and not env.db.q("SELECT * FROM recs")  # been is not vouched
    be("")
    assert 'class="row been"' not in page()


def _friend_vouches(env, path, place, city):
    """Simone, on Vouch, sent this person a rec."""
    phone = env.db.q1("SELECT phone FROM users WHERE token=?", (path.split("/")[-1],))["phone"]
    env.db.x("INSERT INTO users (phone, name, token) VALUES ('app:simone','Simone Roy','tok-simone')")
    return env.db.new_rec(sender="app:simone", recipient=phone, recipient_name="Riya", business=place, city=city, area="", address=f"1 Main St, {city}",
                          category="Restaurant", maps_url="https://maps.google.com/?cid=9", place_id="p9", photo_name="", note="Go hungry.", checkin_due="")


def test_a_saved_place_shows_the_friend_who_vouched_for_it(env, monkeypatch):
    path, paste, _ = _lists(env, monkeypatch)
    paste("Boston\nDinner\nNeptune Oyster\nThe Hawthorne")
    _friend_vouches(env, path, "Neptune Oyster", "Boston")
    page = env.client.get(path + "/lists?city=Boston").text
    assert page.count('aria-label="Simone vouched for it"') == 1
    env.db.x("UPDATE recs SET city='Chicago', address='2 State St, Chicago'")  # another one, elsewhere
    assert "Simone vouched for it" not in env.client.get(path + "/lists?city=Boston").text


def test_asking_answers_only_from_their_own_lists(env, monkeypatch):
    from app import services
    path, paste, _ = _lists(env, monkeypatch)
    paste()
    asked = []
    monkeypatch.setattr(services, "pick", lambda q, places: asked.append((q, places)) or [i for i, p in enumerate(places) if "Neptune" in p or "Lucali" in p])
    page = env.client.get(path + "/lists/ask", params={"q": "somewhere to celebrate", "city": "Boston"}).text
    assert "Neptune Oyster" in page and "Lucali" not in page and len(asked[0][1]) == 3  # Boston only
    monkeypatch.setattr(services, "interpret", lambda text, **k: {"intent": "find_rec", "location_hint": "Boston" if "Boston" in text + k.get("earlier", "") else "", "category": ""})
    say = lambda t: env.client.post(path + "/say", data={"text": t}) and env.client.get(path + "/log").text
    assert "Which city?" in say("Where should we celebrate?")
    log = say("Boston")
    assert "From your lists" in log and "Neptune Oyster" in log and "celebrate" in asked[-1][0]
    _friend_vouches(env, path, "Oleana", "Boston")
    log = say("Dinner in Boston?").split("Dinner in Boston?")[-1]
    assert log.index("Simone vouched for") < log.index("From your lists")  # friends first


def test_a_question_that_fails_says_so(env, monkeypatch):
    from app import lists, services
    path, paste, _ = _lists(env, monkeypatch)
    paste()
    def broken(*a):
        raise RuntimeError("no credit")
    monkeypatch.setattr(services, "pick", broken)
    assert lists.TROUBLE in env.client.get(path + "/lists/ask?q=dinner").text


def test_a_list_can_be_named_and_added_inside_a_city(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch)
    paste("Boston\nDinner\nNeptune Oyster")
    add = lambda text, **f: env.client.post(path + "/lists/paste", data={"text": text, **f}).json()
    assert add("Tatte", called="Sunday mornings", city="Boston")["city"] == "Boston"
    assert (mine()["Tatte"]["city"], mine()["Tatte"]["lists"]) == ("Boston", ["Sunday mornings"])
    add("Dinner\nThe Hawthorne", called="Boston favorites")  # their own heading, and the city from the name
    assert (mine()["The Hawthorne"]["city"], mine()["The Hawthorne"]["lists"]) == ("Boston", ["Dinner", "Boston favorites"])
    page = env.client.get(path + "/lists").text
    assert page.index("<span>Dinner<") < page.index("<span>Boston favorites<")  # each list has its own row


def _sofia(env, monkeypatch):
    """Riya, and a friend with lists of her own. Sofia once sent Riya a rec."""
    path, paste, mine = _lists(env, monkeypatch, {**SAID, "Septime": ["place | Septime | ask for the counter | Restaurants |"], "Paris": ["heading | Paris |"]})
    sofia = env.client.post("/app/start", data={"text": "hi"}, follow_redirects=False).headers["location"].split("?")[0]
    me, her = (env.db.q1("SELECT phone FROM users WHERE token=?", (p.split("/")[-1],))["phone"] for p in (path, sofia))
    env.db.x("UPDATE users SET name='Sofia Lund' WHERE phone=?", (her,))
    env.client.post(sofia + "/lists/paste", data={"text": "Paris\nCoffee\nTatte\nDinner\nSeptime: ask for the counter"})
    env.client.post(sofia + "/lists/paste", data={"text": "Boston\nThe Hawthorne"})
    befriend = lambda: env.db.new_rec(sender=her, recipient=me, recipient_name="Riya", business="Oleana", city="Boston", area="", address="Boston", category="Restaurant",
                                      maps_url="https://m", place_id="po", photo_name="", note="The patio.", checkin_due="")
    see = lambda: "".join(env.client.get(path + "/lists", params={"of": n, "city": c}).text for n in (1, 2) for c in ("Paris", "Boston"))
    share = lambda name, yes="1": env.client.post(sofia + "/lists/share", data={"city": "Paris", "list": name, "yes": yes})
    return path, paste, mine, befriend, see, share


def test_friends_see_only_the_lists_opened_to_them(env, monkeypatch):
    path, _, _, befriend, see, share = _sofia(env, monkeypatch)
    share("")
    assert "Septime" not in see()  # not a friend
    share("", "")
    befriend()
    assert "Oleana" in see() and "Septime" not in see() and "Tatte" not in see()  # what she vouched for to them, no lists
    share("Dinner")
    page = see()
    assert "Septime" in page and "Tatte" not in page and "The Hawthorne" not in page and "counter" not in page  # one list, no notes
    share("")
    assert "Tatte" in see() and "The Hawthorne" not in see()
    share("", ""), share("Dinner", "")
    assert "Septime" not in see() and ">Sofia<" in env.client.get(path + "/lists").text


def test_saving_from_a_friend(env, monkeypatch):
    path, _, mine, befriend, _, share = _sofia(env, monkeypatch)
    hers = env.db.q1("SELECT id FROM saved_places WHERE name='Septime'")["id"]
    save = lambda: env.client.post(path + "/lists/save", data={"ids": f"s{hers}"}).json()
    befriend()
    assert save()["n"] == 0  # not hers to see yet, whatever is asked for
    share("Dinner")
    r = save()
    assert r["n"] == 1 and save()["n"] == 0
    p = mine()["Septime"]
    assert (p["city"], p["lists"], p["source"], p["note"]) == ("Paris", ["Dinner"], "Sofia", "")
    env.client.post(path + "/lists/undo", data={"batch": r["batch"]})
    assert not mine()


def test_asking_for_a_friends_list_or_their_own(env, monkeypatch):
    from app import services
    path, paste, _, befriend, _, share = _sofia(env, monkeypatch)
    paste("Paris\nCoffee\nLucali")
    befriend(), share("")
    seen = []
    monkeypatch.setattr(services, "pick", lambda q, places: seen.append([p.split(" | ")[0] for p in places]) or list(range(len(places))))
    ask = lambda q, **f: env.client.get(path + "/lists/ask", params={"q": q, **f}).text and sorted(seen[-1])
    assert ask("find me alll the cafes in paris from Sofia'ss list") == ["Septime", "Tatte"]
    assert ask("cafes in paris from my list") == ["Lucali"]
    assert ask("all the cafes in Paris") == ["Lucali", "Septime", "Tatte"]
    assert "from Sofia" in env.client.get(path + "/lists/ask", params={"q": "cafes in paris"}).text
    monkeypatch.setattr(services, "interpret", lambda text, **k: {"intent": "find_rec", "location_hint": "Paris", "category": "Coffee"})
    env.client.post(path + "/say", data={"text": "cafes in Paris from Sofia’s list"})
    assert "From Sofia’s lists" in env.client.get(path + "/log").text


def _google_list(monkeypatch, places, status=200):
    """Google, answering a shared list's link. Returns the addresses asked for."""
    import json
    import httpx
    from app import services
    asked = []
    body = [None] * 13
    body[4], body[8] = "Paris Restos", places

    def answer(request):
        asked.append(str(request.url))
        if request.url.host == "maps.app.goo.gl":
            to = {"/list": "https://consent.google.com/ml?continue=https%3A%2F%2Fwww.google.com%2Fmaps%2F%40%2Fdata%3D!4m3!11m2!2sAbCdEfGhIjKlMnOpQr!3e3",
                  "/away": "https://evil.example/maps", "/place": "https://www.google.com/maps/place/Septime"}[request.url.path]
            return httpx.Response(302, headers={"location": to})
        return httpx.Response(status, text=")]}'\n" + json.dumps([body])) if "getlist" in request.url.path else httpx.Response(200, text="a page")
    real = httpx.Client
    monkeypatch.setattr(services.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(answer), **k))
    return asked


def test_a_google_maps_list_comes_in_from_its_link(env, monkeypatch):
    from app import lists
    path, paste, mine = _lists(env, monkeypatch, {"Restos": ["heading | Paris | Restos"], "Septime": ["place | Septime | book early | Restaurants |"], "Clamato": ["place | Clamato | | Restaurants |"]})
    asked = _google_list(monkeypatch, [[None, [None, None, "", None, "80 Rue de Charonne, 75011 Paris"], "Septime", "book early"], [None, [None, None, "", None, "Paris"], "Clamato", None]])
    assert paste("Paris Restos · Alexandra Zaoui\nhttps://maps.app.goo.gl/list?g_st=i")["done"] == "Added 2 places"
    assert (mine()["Septime"]["city"], mine()["Septime"]["lists"], mine()["Septime"]["note"]) == ("Paris", ["Restos"], "book early")
    assert len(mine()) == 2 and "g_st=i" in asked[0]
    assert "AbCdEfGhIjKlMnOpQr" in asked[-1]


def test_a_maps_link_that_is_not_an_open_list(env, monkeypatch):
    from app import lists, services
    path, paste, mine = _lists(env, monkeypatch, {"Septime": ["place | Septime | | |"]})
    asked = _google_list(monkeypatch, [], status=404)
    assert paste("https://maps.app.goo.gl/list")["say"] == lists.NO_LIST and not mine()
    assert services.maps_list("https://maps.app.goo.gl/away") is None and not [u for u in asked if "evil" in u]  # only ever Google
    assert services.maps_list("https://maps.app.goo.gl/place") is None
    paste("Septime https://maps.app.goo.gl/place")
    assert list(mine()) == ["Septime"]


def test_android_can_share_to_vouch(env, monkeypatch):
    path, _, _ = _lists(env, monkeypatch)
    target = env.client.get(path + "/manifest.json").json()["share_target"]
    assert target["action"] == path + "/lists" and env.client.get(target["action"], params={"add": "x"}).status_code == 200


def test_a_google_maps_place_keeps_its_exact_name_and_note(env, monkeypatch):
    said = {"Restos": ["heading | Paris | Restos"], "Doki": ["place | DokiDoki Marbeuf | Finest Handroll Bar | Restaurants |"],
            "Grand": ["place | Le Grand Café | Rotonde Clémenceau | Restaurants |"], "Septime": ["skip"]}
    path, paste, mine = _lists(env, monkeypatch, said)
    paste("Restos\nDokiDoki Marbeuf - Finest Handroll Bar\nLe Grand Café, Rotonde Clémenceau")  # how they were saved before
    assert mine()["DokiDoki Marbeuf"]["note"] and mine()["Le Grand Café"]["note"]
    spot = lambda name, note, address: [None, [None, None, "", None, address], name, note]
    _google_list(monkeypatch, [spot("DokiDoki Marbeuf - Finest Handroll Bar", "", "11 Rue Marbeuf, 75008 Paris"),
                               spot("Le Grand Café", "", "Rotonde Clémenceau, 75008 Paris"), spot("Septime", "book early", "80 Rue de Charonne, 75011 Paris")])
    assert paste("https://maps.app.goo.gl/list")["done"] == "Added 1 place"  # the two are put right, not added again
    assert {n: (p["city"], p["note"]) for n, p in mine().items()} == {
        "DokiDoki Marbeuf - Finest Handroll Bar": ("Paris", ""), "Le Grand Café": ("Paris", ""), "Septime": ("Paris", "book early")}


def test_a_name_given_to_a_google_maps_list_shows_up(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch, {"Restos": ["heading | Paris | Restos"]})
    _google_list(monkeypatch, [[None, [None, None, "", None, "Paris"], "Clamato", None]])
    link = "https://maps.app.goo.gl/list"
    paste(link)
    assert mine()["Clamato"]["lists"] == ["Restos"]
    r = env.client.post(path + "/lists/paste", data={"text": link, "called": "Paris Restos (Alex list)"}).json()
    assert r["done"] == "Already in My Lists" and mine()["Clamato"]["lists"] == ["Paris Restos (Alex list)"]  # theirs, not Google's
    assert "<span>Paris Restos (Alex list)</span>" in env.client.get(path + "/lists").text
    assert "Clamato" in env.client.get(path + "/lists?city=Paris&list=Paris Restos (Alex list)").text


def test_friends_do_not_look_like_cities(env, monkeypatch):
    path, _, mine = _lists(env, monkeypatch)
    _friend_vouches(env, path, "Oleana", "Boston")
    page = env.client.get(path + "/lists").text
    assert "Friends’ lists" in page and '<a class="pal"' in page and "<span>Simone<small>Boston</small></span>" in page
    of = page.split("?of=")[1].split('"')[0]
    assert "Save all" not in env.client.get(path + f"/lists?of={of}").text  # there's only one


def _maps_places(places):
    return [[None, [None, None, "", None, address], name, note] for name, note, address in places]


def test_a_one_city_list_stays_in_one_city(env, monkeypatch):
    spots = [(f"Spot {i}x", "", "75001 Paris") for i in range(20)] + [("Veuve Clicquot", "", "51100 Reims")]
    said = {"Restos": ["heading | Paris | Restos"], "Veuve": ["place | Veuve Clicquot | | Sights | Reims"], **{n: [f"place | {n} | | | Paris"] for n, *_ in spots[:20]}}
    path, paste, mine = _lists(env, monkeypatch, said)
    _google_list(monkeypatch, _maps_places(spots))
    assert paste("https://maps.app.goo.gl/list")["city"] == "Paris"
    assert {p["city"] for p in mine().values()} == {"Paris"} and mine()["Veuve Clicquot"]["town"] == "Reims"
    page = env.client.get(path + "/lists?city=Paris").text
    assert "</span>Reims</small>" in page.replace("Reims · Sight", "Reims") and "Clicquot+Reims" in page.replace("%20", "+")  # still found where it really is


def test_a_list_of_several_cities_stays_several(env, monkeypatch):
    spots = [(f"Spot {i}x", "", "Paris") for i in range(8)] + [(f"Bar {i}x", "", "Lisbon") for i in range(4)]
    said = {"Restos": ["heading | | Restos"], **{n: [f"place | {n} | | | {a}"] for n, _, a in spots}}
    _, paste, mine = _lists(env, monkeypatch, said)
    _google_list(monkeypatch, _maps_places(spots))
    paste("https://maps.app.goo.gl/list")
    assert {p["city"] for p in mine().values()} == {"Paris", "Lisbon"}


def test_each_list_opens_on_its_own_and_filters_by_kind(env, monkeypatch):
    said = {"Tatte": ["place | Tatte | | Cafes |"], "Oleana": ["place | Oleana | | Restaurants |"], "Bobby": ["place | Bobby | | Vintage |"], "Toro": ["place | Toro | | Restaurants |"]}
    path, paste, mine = _lists(env, monkeypatch, said)
    add = lambda text, called: env.client.post(path + "/lists/paste", data={"text": text, "called": called, "city": "Boston"})
    add("Tatte\nOleana\nBobby", "Sofias recs")
    add("Toro\nOleana", "Restos")
    sofias = env.client.get(path + "/lists?city=Boston&list=Sofias recs").text
    assert "Bobby" in sofias and "Toro" not in sofias
    assert all(f'data-kind="{k}"' in sofias for k in ("Cafes", "Restaurants", "Vintage"))
    assert 'data-kind="Restaurants"' not in env.client.get(path + "/lists?city=Boston&list=Restos").text  # all of them are
    env.client.post(path + f"/lists/place/{mine()['Bobby']['id']}/kind", data={"to": "Shops"})
    assert mine()["Bobby"]["kind"] == "Shops"


def test_a_list_can_be_deleted_and_brought_back(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch, {n: [f"place | {n} | | |"] for n in ("Tatte", "Oleana", "Toro")})
    add = lambda text, called: env.client.post(path + "/lists/paste", data={"text": text, "called": called, "city": "Boston"})
    add("Tatte\nOleana", "Sofias recs")
    add("Toro\nOleana", "Restos")
    env.client.post(path + "/lists/share", data={"city": "Boston", "list": "Restos", "yes": "1"})
    shared = lambda: len(env.db.q("SELECT DISTINCT list FROM shared_lists"))
    assert 'data-delete="Restos"' in env.client.get(path + "/lists").text
    gone = env.client.post(path + "/lists/delete", data={"city": "Boston", "list": "Restos"}).json()
    assert {n: p["lists"] for n, p in mine().items()} == {"Tatte": ["Sofias recs"], "Oleana": ["Sofias recs"]} and not shared()
    other = env.client.post("/app/start", data={"text": "hi"}, follow_redirects=False).headers["location"].split("?")[0]
    env.client.post(other + "/lists/restore", data={"city": "Boston", "was": json.dumps(gone["was"])})
    assert "Toro" not in mine()  # only its owner can
    env.client.post(path + "/lists/restore", data={"city": "Boston", "was": json.dumps(gone["was"])})
    assert mine()["Toro"]["lists"] == ["Restos"] and set(mine()["Oleana"]["lists"]) == {"Restos", "Sofias recs"} and shared() == 1


def test_lists_from_before_kinds_are_sorted_once(env, monkeypatch):
    import json
    from app import lists
    said = {f"Spot {i}x": [f"place | Spot {i}x | | Restaurants |"] for i in range(20)} | {"Reims": ["place | Clicquot | | Sights |"]}
    path, _, mine = _lists(env, monkeypatch, said)
    phone = env.db.q1("SELECT phone FROM users WHERE token=?", (path.split("/")[-1],))["phone"]
    old = [(f"Spot {i}x", "Paris", ["Sofias recs"]) for i in range(20)] + [("Clicquot Reims", "Reims", ["Sofias recs"]), ("Tatte", "Boston", ["Coffee"])]
    for name, city, on in old:
        env.db.x("INSERT INTO saved_places (owner, city, name, note, lists, batch) VALUES (?,?,?,'',?,'b')", (phone, city, name, json.dumps(on)))
    assert '"sort": true' in env.client.get(path + "/lists").text
    assert env.client.post(path + "/lists/sort").json()["n"] == 22
    assert mine()["Spot 3x"]["kind"] == "Restaurants" and (mine()["Tatte"]["kind"], mine()["Tatte"]["lists"]) == ("Cafes", [])
    assert (mine()["Clicquot Reims"]["city"], mine()["Clicquot Reims"]["town"]) == ("Paris", "Reims")
    assert '"sort": false' in env.client.get(path + "/lists").text


def test_every_part_of_a_long_list_knows_its_name(env, monkeypatch):
    from app import lists, services
    seen = []
    monkeypatch.setattr(services, "sort_lines", lambda numbered, before="": seen.append(before) or "")
    lists.read("Restos\n" + "\n".join(services.EXACT.join((f"Spot {i}", "", "Paris")) for i in range(120)), called="Alex list")
    assert len(seen) == 3 and all("List: Alex list" in b for b in seen) and sum("List: Restos" in b for b in seen) == 2


def test_places_without_a_kind_are_sorted_once_more(env):
    env.db.x("INSERT INTO saved_places (owner, city, name, lists, kind) VALUES ('app:x','Paris','CoCo','[]','')")
    env.db.x("PRAGMA user_version=0")
    env.db.init()
    kind = lambda: env.db.q1("SELECT kind FROM saved_places")["kind"]
    assert kind() is None
    env.db.x("UPDATE saved_places SET kind=''")
    env.db.init()
    assert kind() == ""


def test_a_city_without_lists_can_be_deleted_too(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch, {"NYC": ["heading | New York |"], "Boston": ["heading | Boston |"], **{n: [f"place | {n} | | |"] for n in ("Lucali", "Via", "Tatte")}})
    paste("NYC\nLucali\nVia\nBoston\nTatte")
    env.client.post(path + "/lists/share", data={"city": "New York", "yes": "1"})
    assert 'data-delete="" data-in-city="New York"' in env.client.get(path + "/lists").text
    gone = env.client.post(path + "/lists/delete", data={"city": "New York"}).json()
    assert list(mine()) == ["Tatte"] and not env.db.q("SELECT * FROM shared_lists")
    env.client.post(path + "/lists/restore", data={"city": "New York", "was": json.dumps(gone["was"])})
    assert len(mine()) == 3 and mine()["Lucali"]["lists"] == [] and len(env.db.q("SELECT * FROM shared_lists")) == 1


def test_a_google_maps_place_opens_the_exact_branch(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch, {"Restos": ["heading | Paris | Restos"], "Relais": ["place | Relais | | Restaurants |"]})
    paste("Restos\nRelais")  # from before Vouch kept Google's number
    spot = lambda address, n: [None, [None, None, "", None, address, None, ["51", n]], "Relais", ""]
    _google_list(monkeypatch, [spot("15 Rue Marbeuf, 75008 Paris", "5198"), spot("20 Rue Saint-Benoît, 75006 Paris", "-1")])
    assert paste("https://maps.app.goo.gl/list")["done"] == "Added 1 place"  # the old one is a branch now, and there's one more
    assert paste("https://maps.app.goo.gl/list")["done"] == "Already in My Lists"
    page = env.client.get(path + "/lists?city=Paris").text
    assert "maps.google.com/?cid=5198&" in page and f"maps.google.com/?cid={2**64 - 1}&" in page and "maps/search" not in page
    assert "</span>15 Rue Marbeuf · Restaurant</small>" in page and "</span>20 Rue Saint-Benoît · Restaurant</small>" in page
    assert paste("Restos\nRelais")["done"] == "Already in My Lists"


def test_a_list_has_its_own_name_on_top(env, monkeypatch):
    path, paste, _ = _lists(env, monkeypatch, {n: [f"place | {n} | | |"] for n in ("Tatte", "Toro")})
    add = lambda text, called: env.client.post(path + "/lists/paste", data={"text": text, "called": called, "city": "Boston"}).json()
    assert add("Tatte", "Sofias list")["list"] == "Sofias list"
    title = lambda: env.client.get(path + "/lists?city=Boston").text.split("<title>")[1].split("<")[0]
    assert title() == "Sofias list"
    add("Toro", "Restos")
    assert title() == "Boston"  # both lists together


def _boston(env, monkeypatch):
    """Two lists in Boston: Sofias recs (Tatte, Oleana, Bobby) and Restos (Toro, Oleana)."""
    names = ("Tatte", "Oleana", "Bobby", "Toro", "Giulia")
    path, _, mine = _lists(env, monkeypatch, {n: [f"place | {n} | | |"] for n in names})
    paste = lambda text, called: env.client.post(path + "/lists/paste", data={"text": text, "called": called, "city": "Boston"}).json()
    paste("Tatte\nOleana\nBobby", "Sofias recs")
    paste("Toro\nOleana", "Restos")
    def do(what, **f):
        f = {k: v if isinstance(v, str) else json.dumps(v) if k in ("to", "off", "lists", "was") and not isinstance(v, str) else " ".join(str(mine()[n]["id"]) for n in v) for k, v in f.items()}
        return env.client.post(f"{path}/lists/{what}", data={"city": "Boston", **f}).json()
    def on(name):
        page = env.client.get(path + "/lists", params={"city": "Boston", "list": name}).text
        return re.findall(r'data-open><span class="cv" aria-hidden="true">.</span><span><span>([^<]+)<', page)
    return path, paste, mine, do, on


def test_a_place_can_be_on_several_lists(env, monkeypatch):
    _, _, mine, do, on = _boston(env, monkeypatch)
    r = do("put", ids=["Tatte"], to=["Restos"])
    assert r["n"] == 1 and on("Restos") == ["Oleana", "Toro", "Tatte"] and on("Sofias recs") == ["Tatte", "Oleana", "Bobby"]  # last in, last on the list
    assert do("put", ids=["Tatte"], to=["Restos"])["n"] == 0 and len(on("Restos")) == 3  # not twice
    do("put", ids=["Tatte"], off=["Sofias recs", "Restos"])
    assert mine()["Tatte"]["lists"] == [] and "Tatte" not in on("Restos")  # still in Boston
    do("restore", was=r["was"])
    assert on("Restos") == ["Oleana", "Toro"] and mine()["Tatte"]["lists"] == ["Sofias recs"]


def test_lists_merge_into_a_new_one_and_stay_as_they_are(env, monkeypatch):
    path, _, mine, do, on = _boston(env, monkeypatch)
    do("share", list="Restos", yes="1")
    r = do("put", lists=["Sofias recs", "Restos"], to=["My Boston"], new="1")
    assert on("My Boston") == ["Tatte", "Oleana", "Bobby", "Toro"] and r["n"] == 4  # Oleana once
    assert len(on("Sofias recs")) == 3 and len(on("Restos")) == 2 and len(mine()) == 4
    assert [x["list"] for x in env.db.q("SELECT list FROM shared_lists")] == ["Restos"]  # a new one is private
    assert do("put", to=["my boston"], new="1")["say"] == "You have a list by that name."
    page = env.client.get(path + "/lists").text
    assert page.index("<span>My Boston<") < page.index("<span>Sofias recs<")  # theirs first
    do("restore", was=r["was"])
    assert "My Boston" not in env.client.get(path + "/lists").text and len(mine()) == 4


def test_a_new_list_starts_empty_and_stays_when_emptied(env, monkeypatch):
    path, paste, mine, do, on = _boston(env, monkeypatch)
    do("put", to=["Date night"], new="1")
    page = lambda: env.client.get(path + "/lists?city=Boston&list=Date night").text
    assert "Nothing yet. Tap Add to pick places." in page() and "0 places" in page()
    pick = env.client.get(path + "/lists/pick?city=Boston&list=Date night").text
    assert pick.count('aria-pressed="false"') == 4
    do("put", ids=["Toro"], to=["Date night"])
    assert env.client.get(path + "/lists/pick?city=Boston&list=Date night").text.count('aria-pressed="true"') == 1
    do("edit", list="Date night", out=["Toro"])
    assert on("Date night") == [] and "0 places" in page() and "Toro" in on("Restos")
    paste("Giulia", "date night")  # joins the one that's there
    assert on("Date night") == ["Giulia"]


def test_a_list_can_be_renamed_and_put_in_another_order(env, monkeypatch):
    path, _, mine, do, on = _boston(env, monkeypatch)
    do("share", list="Sofias recs", yes="1")
    assert do("edit", list="Sofias recs", to="restos")["say"] == "You have a list by that name."
    r = do("edit", list="Sofias recs", to="Boston, best", order=["Bobby", "Oleana"], out=["Tatte"])
    assert r["name"] == "Boston, best" and on("Boston, best") == ["Bobby", "Oleana"] and "Tatte" not in mine()  # it was on no other list
    assert [x["list"] for x in env.db.q("SELECT list FROM shared_lists")] == ["Boston, best"]  # who sees it doesn't change
    do("restore", was=r["was"])
    assert on("Sofias recs") == ["Tatte", "Oleana", "Bobby"] and "Boston, best" not in env.client.get(path + "/lists").text
    do("delete", list="Sofias recs")
    assert set(mine()) == {"Oleana", "Toro"}
    other = env.client.post("/app/start", data={"text": "hi"}, follow_redirects=False).headers["location"].split("?")[0]
    env.client.post(other + "/lists/restore", data={"city": "Boston", "was": json.dumps(r["was"])})
    env.client.post(other + "/lists/put", data={"city": "Boston", "ids": mine()["Toro"]["id"], "off": '["Restos"]'})
    assert set(mine()) == {"Oleana", "Toro"} and mine()["Toro"]["lists"] == ["Restos"]  # only its owner can


def test_a_friends_places_go_straight_on_their_own_list(env, monkeypatch):
    path, _, mine, befriend, _, share = _sofia(env, monkeypatch)
    befriend()
    put = lambda ids: env.client.post(path + "/lists/put", data={"city": "Paris", "ids": ids, "to": '["My Paris"]'}).json()
    pick = lambda: env.client.get(path + "/lists/pick?city=Paris&list=My Paris").text
    hers = "s%d" % env.db.q1("SELECT id FROM saved_places WHERE name='Septime'")["id"]
    assert put(hers)["n"] == 0 and "Septime" not in pick()  # not shared
    share("Dinner")
    assert "from Sofia" in pick()
    r = put(hers)
    p = mine()["Septime"]
    assert r["n"] == 1 and (p["lists"], p["source"], p["note"]) == (["My Paris"], "Sofia", "")
    env.client.post(path + "/lists/restore", data={"city": "Paris", "was": json.dumps(r["was"]), "batch": r["batch"]})
    assert not mine()


# ---------------------------------------------------------------- a TikTok or a Reel, shared to Vouch

REEL, TIKTOK = "https://www.instagram.com/reel/AbC123/?igsh=xyz", "https://vm.tiktok.com/ZMabc/"


def _post(env, monkeypatch, caption, *named):
    """The app, where a shared post has this caption and Claude finds these places in it: (name, where, city, kind)."""
    from app import services
    path, paste, mine = _lists(env, monkeypatch)
    monkeypatch.setattr(services, "read_post", lambda url: caption and {"url": url.split("?")[0], "caption": caption})
    monkeypatch.setattr(services, "places_in", lambda c: [dict(zip(("name", "where", "city", "kind"), n)) for n in named])
    return path, lambda text: env.client.post(path + "/share", data={"text": text}), mine


def _google_finds(monkeypatch, *found):
    """Google's answer to every search: (name, address, city, cid)."""
    from app import services
    monkeypatch.setattr(services, "find_places", lambda name, hint="", near=(): [
        {"name": n, "address": a, "area": "", "city": c, "maps_url": f"https://maps.google.com/?cid={cid}&g=1", "place_id": cid} for n, a, c, cid in found if services.same_place(name, n)])


def test_a_shared_reel_becomes_a_place(env, monkeypatch):
    path, share, mine = _post(env, monkeypatch, "best pizza ever 🍕 Lucali in Brooklyn #nyc", ("Lucali", "Brooklyn", "New York", "Restaurants"))
    _google_finds(monkeypatch, ("Lucali", "575 Henry St, Brooklyn, NY", "Brooklyn", "42"))
    r = share(REEL)
    assert r.text == "Added Lucali, New York." and r.headers["content-type"].startswith("text/plain")  # the Shortcut shows this as it is
    p = mine()["Lucali"]
    assert (p["city"], p["kind"], p["cid"], p["post"], p["lists"], p["note"]) == ("New York", "Restaurants", "42", "https://www.instagram.com/reel/AbC123/", [], "")
    assert "instagram.com/reel/AbC123" in env.client.get(path + "/lists?city=New York").text
    assert share(REEL).text == "Already in My Lists." and len(mine()) == 1
    assert not env.db.q("SELECT * FROM recs")  # saved is not vouched


def test_a_shared_post_says_which_friend_vouched_for_the_place(env, monkeypatch):
    path, share, mine = _post(env, monkeypatch, "Lucali, New York", ("Lucali", "New York", "New York", "Restaurants"))
    _google_finds(monkeypatch, ("Lucali", "575 Henry St, New York, NY", "New York", "42"))
    me = env.db.q1("SELECT phone FROM users WHERE token=?", (path.split("/")[-1],))["phone"]
    env.db.touch_user("app:simone", "Simone Roy")
    env.db.new_rec(sender="app:simone", recipient=me, recipient_name="Riya", business="Lucali", city="New York", address="575 Henry St, New York, NY")
    assert share(TIKTOK).text == "Added Lucali, New York. Simone vouched for it."


def test_a_post_vouch_is_not_sure_about_is_never_guessed(env, monkeypatch):
    from app import lists
    path, share, mine = _post(env, monkeypatch, "you need to go to Potenza", ("Potenza", "", "", "Restaurants"), ("Carbone", "", "", "Restaurants"))
    _google_finds(monkeypatch, ("Potenza", "Via Roma, Rome", "Rome", "1"), ("Potenza", "High St, London", "London", "2"))
    assert share(TIKTOK).text == "Added Potenza. " + lists.WHICH_CITY
    assert list(mine()) == ["Potenza"] and (mine()["Potenza"]["city"], mine()["Potenza"]["cid"]) == ("", "")  # Carbone isn't in the caption
    assert "Which city?" in env.client.get(path + "/lists").text


def test_a_post_with_several_places_or_none(env, monkeypatch):
    from app import lists, services
    path, share, mine = _post(env, monkeypatch, "Paris: Septime, then Clamato", ("Septime", "Paris", "Paris", "Restaurants"), ("Clamato", "Paris", "Paris", "Restaurants"))
    _google_finds(monkeypatch)
    assert share(TIKTOK).text == "Added 2 places."
    monkeypatch.setattr(services, "places_in", lambda c: [])
    assert share(REEL).text == lists.NO_NAMES
    monkeypatch.setattr(services, "read_post", lambda url: None)
    assert share(REEL).text == "Instagram won’t show me that one. Send me a screenshot in My Lists."
    assert len(mine()) == 2
    assert env.client.post("/app/u/nobody/share", data={"text": REEL}).status_code == 404


def test_a_post_works_from_the_chat_and_from_my_lists_too(env, monkeypatch):
    path, share, mine = _post(env, monkeypatch, "Septime, Paris", ("Septime", "Paris", "Paris", "Restaurants"))
    _google_finds(monkeypatch)
    env.client.post(path + "/say", data={"text": "Look at this! " + TIKTOK})
    assert "Added Septime, Paris." in env.client.get(path + "/log").text and list(mine()) == ["Septime"]
    r = env.client.post(path + "/lists/paste", data={"text": REEL}).json()
    assert r["city"] == "Paris" and r["done"] == "Already in My Lists"


def test_a_list_with_a_post_link_in_it_is_still_a_list(env, monkeypatch):
    path, paste, mine = _lists(env, monkeypatch, {**SAID, "tiktok": ["skip"]})
    paste(PASTED + "\n" + TIKTOK)
    assert len(mine()) == 7


def test_reading_a_post_stays_with_tiktok_and_instagram(env, monkeypatch):
    import httpx
    from app import services
    asked = []

    def answer(request):
        asked.append(str(request.url))
        to = {"/ZMabc/": "https://www.tiktok.com/@a/video/123?_r=1&u=me", "/ZMevil/": "https://evil.example/", "/share/reel/x/": "https://www.instagram.com/accounts/login/"}.get(request.url.path)
        if to:
            return httpx.Response(302, headers={"location": to})
        if "tiktok" in request.url.host:
            post = {"desc": "best pizza", "stickersOnItem": [{"stickerText": ["📍 Lucali"]}], "poi": {"name": "Lucali", "address": "575 Henry St", "city": "New York"}}
            return httpx.Response(200, text='<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">' + json.dumps(
                {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": post}}}}) + "</script>" if "/video/" in request.url.path else "a page")
        return httpx.Response(200, text='<meta property="og:title" content="Ana on Instagram: &quot;Tatte&#x27;s, Boston&quot;" />')
    real = httpx.Client
    monkeypatch.setattr(services.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(answer), **k))
    assert services.read_post(TIKTOK) == {"url": "https://www.tiktok.com/@a/video/123", "caption": "best pizza\nWritten on the video: 📍 Lucali\nTagged place: Lucali, 575 Henry St, New York"}
    assert "Tatte's, Boston" in services.read_post(REEL)["caption"] and asked[-1] == "https://www.instagram.com/p/AbC123/"  # /reel/ asks to sign in, /p/ doesn't
    assert services.read_post("https://vm.tiktok.com/ZMevil/") is None and services.read_post("https://www.instagram.com/share/reel/x/") is None
    assert services.read_post("https://evil.example/tiktok.com/") is None and not [u for u in asked if "evil.example" in u]


def test_setting_up_the_shortcut(env, monkeypatch):
    from app import posts
    path, _, _ = _lists(env, monkeypatch)
    assert '"shortcut": false' in env.client.get(path + "/lists").text  # nobody is offered it until there is one
    monkeypatch.setattr(posts, "SHORTCUT", "https://www.icloud.com/shortcuts/abc")
    page = env.client.get(path + "/share").text
    assert "https://www.icloud.com/shortcuts/abc" in page and f"https://vouch.test{path}/share" in page
