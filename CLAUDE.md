# Working on Vouch

Read `BRIEF.md` first. It is the source of truth for the flow, the exact message wording, the design principles and the WhatsApp rules.

## Who you're working with
Riya (product lead, CS background, former Goldman engineer, doesn't want to hand-code) and her cofounder Alexandra. Explain changes in plain language, show what changed in the chat flow or on the page, and keep the codebase small and readable.

## Rules for this repo
- **Message wording is product.** Use the copy in BRIEF.md. Vouch's voice is short, calm and confident, with no exclamation marks, emoji, "Great choice!" or "I found…". If you add a message, write it in that voice and add it to BRIEF.md.
- **Design principles apply to every page** (BRIEF.md): black/white/grey with marigold only where a friend went, Inter, one primary button, no summary sentences or stats lines, people's words over ours, a place's photo when there is one, its first letter when there isn't.
- Keep it simple: plain FastAPI + SQLite + server-rendered HTML. No frontend framework, no ORM, no build step, unless Riya asks.
- External services live only in `app/services.py`, so tests can fake them.
- Never invent facts about a place; leave a field empty instead.
- Run `pytest -q` before saying something works, and add a test for every new behaviour in `tests/test_flow.py`.
- Secrets live only in environment variables (`.env` locally, Railway Variables in production). Never commit `.env`.

## Useful commands
```
pip install -r requirements.txt
pytest -q
uvicorn app.main:app --reload            # local server on :8000
```
To try the WhatsApp flow locally, expose the server (e.g. `ngrok http 8000`) and set the Twilio sandbox webhook to `<url>/whatsapp` and `PUBLIC_BASE_URL` to the same URL.
