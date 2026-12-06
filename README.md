# Vouch MVP

Send a friend a rec by voice note on WhatsApp. Vouch delivers it, tracks when they open it, and checks later whether they went.

- **BRIEF.md**: what we're building and why, the exact flow and wording, design principles, WhatsApp rules, next steps
- **CLAUDE.md**: instructions for Claude Code when working in this repo

## Get it running (about an hour, no coding)

You need five accounts. The first two are required to start.

| Account | What it's for | Where |
|---|---|---|
| Anthropic API | understanding messages | console.anthropic.com → Billing ($10) → API Keys |
| Twilio | the WhatsApp number | twilio.com/try-twilio → copy Account SID + Auth Token |
| Google Cloud | real place names, Maps links, photos | console.cloud.google.com → enable **Places API (New)** → create an API key |
| OpenAI API | voice notes → text | platform.openai.com → API keys |
| Railway | runs the server | railway.com (sign in with GitHub) |

### Steps
1. **GitHub:** create a private repo `vouch` and push this folder (or upload the files on github.com).
2. **Railway:** New Project → Deploy from GitHub repo → `vouch`.
   - Settings → Networking → **Generate Domain** (copy it).
   - Attach a **Volume** mounted at `/data` (this is where recs are saved).
   - Variables → paste everything from `.env.example`, filled in. `PUBLIC_BASE_URL` = your domain, no trailing slash.
   - Open the domain: you should see "Vouch is running."
3. **Twilio WhatsApp sandbox:** Messaging → Try it out → Send a WhatsApp message (it may be in the *legacy* Console).
   - Note the join code and number (+1 415 523 8886).
   - Sandbox settings → *When a message comes in* → `https://<your-domain>/whatsapp`, POST → Save.
4. **Test with two phones:** both send `join <code>` to the sandbox number. Then from Riya's phone, send a voice note: "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona, she's my favorite."
   - While testing, set `CHECKIN_DELAY_HOURS=0.02` so the check-in arrives in about a minute (Vouch checks every `CHECKIN_POLL_SECONDS`; set that to 30 while testing too).
5. **Pilot dashboard:** `https://<your-domain>/admin?key=<ADMIN_KEY>`

### Sandbox limits (fine for testing, not for launch)
- Everyone, including the friends receiving recs, must join with the code, and rejoin every 3 days.
- Vouch can only start conversations inside WhatsApp's 24-hour window. Check-ins after 3 days need approved templates. See BRIEF.md → "WhatsApp rules".

## Developing
```
pip install -r requirements.txt
pytest -q                       # full-flow tests with fake services
uvicorn app.main:app --reload
```
