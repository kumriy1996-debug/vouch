# Vouch: MVP brief

Riya Kumar and Alexandra Zaoui · HBS Founder's Launch · December 2026

## The idea in one line
Word of mouth is the most trusted way people find places, and nobody can measure it. Vouch lets you send a friend a recommendation in one voice note, then confirms whether they went. Every rec becomes a **verified rec**.

## What the MVP has to prove
1. **People will vouch through Vouch** instead of just texting the name: do pilot users send a second and third rec?
2. **Friends act on it**: what share of recs get opened, and what share turn into a visit?
3. **The check-in works**: do friends answer "Did you make it?" (this is our verified-rec data).

Pilot: about 20 HBS friends in Boston and New York, for 2–3 weeks in January. Numbers to watch: recs per sender per week, open rate, answer rate, verified rate. All of these are on `/admin`.

---

## The flow (this is the product)

**1. Riya vouches by voice note or text, in her Vouch chat on WhatsApp**
> 🎙 "Vouch V&O on Newbury to Alexandra Zaoui. Tell her to ask for Bona, she's my favorite."

**2. Vouch sends it straight to Alexandra and confirms to Riya**
To Alexandra (with the place's photo):
> **Riya vouched for V&O Salon**
> Hair salon · Back Bay
>
> "Ask for Bona. She's my favorite."
>
> Open in Google Maps: vouch.to/r/abc123

To Riya:
> Sent to Alexandra Zaoui ✓
> V&O Salon · "Ask for Bona. She's my favorite."

**3. Alexandra taps the link.** It opens the place in Google Maps (not our app). On the way through, we record the open, and Riya gets:
> Alexandra opened your rec · V&O Salon

**4. A few days later (default 72h), Vouch checks in with Alexandra**
> Did you make it to V&O Salon?
> [Yes, loved it] [Yes, it was fine] [Not yet]

"Not yet" means we ask again later (at most twice).

**5. Alexandra answers. Riya hears her rec worked**
To Alexandra: "Love that. I'll let Riya know."
To Riya:
> **Good call.**
> Alexandra went to V&O Salon and loved it.
> Verified recs: 4

**6. Riya's page.** She can text "my recs" any time to get a private link to her web page:
- **Vouched**: every place she's recommended. Search by place, friend or city. Filter by city (tap the big title) and category (chips, plus a filter button for more). On the right of a row: nothing until someone goes, a tick once one friend has, then their initials in small overlapping circles, three at most and "+2" for the rest. **Share this list** gives a public, read-only link like "Riya's New York restaurants".
- **Received**: every rec friends sent her. Same filters, plus a filter by friend (top recommenders, then everyone). A tick means "you went" and a dot means "new".

### When Vouch needs one more thing
- **Doesn't know who "Sam" is** → "Which Sam? Share their contact once and I'll remember." Riya shares the contact card (or types the number). From then on, "Sam" just works.
- **Two Alexes** → "Which Alex? 1 · Alex Chen  2 · Alex Park". Reply 1 or 2.
- **The person is already on Vouch** (the network): a full-name match ("Alexandra Zaoui") is found even if Riya never shared the contact.
- **Missing a place or a person** → one short question ("Who's it for?").

---

## Design principles (apply to every word and pixel)
1. **The chat is the product.** Vouch lives in WhatsApp. Web pages exist only when a list or a photo needs more room than a chat bubble, and they open from a link with nothing to install.
2. **One idea per screen, one main action.** One black primary button at most; everything else is quiet grey text.
3. **People's words, not ours.** The recommender's own words ("Ask for Bona. She's my favorite.") are the hero. Vouch's voice is short, calm and confident: "Sent to Alexandra." "Good call." No exclamation marks, no "I found…", no "Great choice!"
4. **"Vouched" is the brand.** "Riya vouched for…" leads every rec. The check-mark seal is the only logo.
5. **Real things, not decoration.** Real photos, real names, real neighborhoods. Never invent facts; leave a blank instead. In a list, a place without a photo shows its first letter.
6. **Black, white and grey.** Ink #111111, secondary grey #6E6E73, hairlines #E5E5EA, background #F5F5F7. In dark mode: black, #1C1C1E cards, #E5E5EA ink. No accent color, no gradients, no shadows beyond a hairline.
7. **Typography does the work.** Inter (standing in for Apple's San Francisco), tight letter spacing on headlines, big sizes for what matters, 13–15px grey for everything else.
8. **No AI tropes.** No sparkles, emoji, purple, glowing cards, mascots, "AI-powered" labels, or summary sentences like "6 restaurants · 9 friends went". The AI is invisible.
9. **Fast by default, safe on request.** Act first ("Sent"), confirm quietly, fix by replying. No "Are you sure?"
10. **Every rec closes the loop.** Sent → Opened → Went. Vouch asks, so tracking happens without anyone logging anything.

Design reference: the Design canvas "Vouch: sending a rec" (screens 1–6) and the 46-second demo video. Stills are in `docs/design-reference/`.

---

## Vouch's persona
**The friend who remembers.** Everyone has one: they know who told you about that salon, they pass it on, and they ask how it went. They have taste but never push it on you. Vouch is a voice, not a character: no face, no backstory, no nickname, and it never pretends to be a person.

Three words: **warm, dry, discreet.**
- **Warm.** Talks like a text from someone who likes you. "Want me to hold on to it?" Says "I".
- **Dry.** One light touch, then out of the way. "Riya will love that." Never a joke that makes you stop.
- **Discreet.** Gives the credit to the person who sent the rec. Never says who thought a place was only fine.

How it talks:
- One thought at a time. One sentence, two at most.
- Asks like a person would. "Did you make it?", not "Please confirm your visit."
- Never has its own opinion of a place. It only passes on what people said.
- Never flatters, thanks itself, or explains how it works. No exclamation marks, no emoji.
- The mood changes, the voice doesn't. Quiet when it's waiting ("It’s with Alexandra."), proud for a second when it worked ("Good call."), plain when something broke ("That one got away from me. Send it again?") or when it's about privacy.
- Buttons and settings stay plain: "Save", "Edit", "Open in Google Maps".

Why this and not a joker: warm chatbots do a little better than blunt ones, but jokes and sass wear thin, and Vouch speaks to friends of friends who didn't ask for it.

---

## Scope

**In the MVP**
- WhatsApp chat: text and voice notes; photos are read too (e.g. a screenshot of a place)
- Understanding the request with Claude (who, where, the tip)
- Real place details from Google Places (name, neighborhood, Maps link, photo)
- Sending to the friend, confirmation to the sender
- Open tracking through the rec link → Google Maps
- Check-ins with three answers; "Good call" and the verified count
- Contacts memory, "which one?", network match on full name
- Web pages: Vouched, Received, shareable list
- `/admin` pilot dashboard

**Not yet**
- Group-chat workflow (someone asks in a group; Vouch hands you something to forward)
- Rewards and anything for businesses (the business dashboard comes after the pilot)
- Native app, iMessage
- Undo (WhatsApp lets people delete their own message; we don't act on that yet)
- Accounts and passwords. The web page is a secret link.

---

## WhatsApp rules that shape the build (important)
- **The 24-hour window.** Vouch can send free-form messages to someone only within 24h of their last message to Vouch. Anything Vouch *starts* after that needs a **pre-approved template**. That covers: the rec to a friend who hasn't messaged Vouch recently, the check-in days later, and "opened / Good call" updates to the sender.
- **Sandbox (free, for testing now):** everyone joins by texting a code, sessions expire after 3 days (they rejoin), and only Twilio's pre-made templates exist. That's fine for a small pilot where friends message Vouch regularly, but check-ins after 72h will fail for anyone who has gone quiet.
- **Production:** register a WhatsApp Business sender in Twilio (Meta business verification), then create three templates in Twilio's Content Template Builder and put their SIDs in the env vars:
  - `TWILIO_TEMPLATE_REC`: "{{1}} vouched for {{2}}. "{{3}}" " + a URL button to `/r/{{4}}` (+ the place photo as header if supported)
  - `TWILIO_TEMPLATE_CHECKIN`: "Did you make it to {{1}}?" + quick replies *Yes, loved it* / *Yes, it was fine* / *Not yet*
  - `TWILIO_TEMPLATE_UPDATE`: "{{1}}" (utility category; for opened / Good call)
  - The code already switches to templates automatically outside the 24h window once these are set. **Confirm the exact variable layout once the templates are approved**: Meta may reword or reject some of them.
- Quick-reply taps arrive as `ButtonText` / `ButtonPayload`; the code reads both, and typed answers ("1", "loved it", "not yet") work too.

---

## The Vouch app (Home Screen web app, no WhatsApp needed)
How Vouch runs in the pilot, on any phone, with no WhatsApp and no sign-up. **Nobody is asked for anything before they've got something out of Vouch.**

**Everything happens in one chat with Vouch**, like texting a personal assistant (reference: instinct.com). The recs page and My Lists are the only other screens.

**Sender**
1. Opens `<PUBLIC_BASE_URL>/app`. One line says what Vouch is: "Send a friend somewhere you love. I’ll tell you when they love it." They type or say "V&O on Newbury for Alexandra, ask for Bona".
2. Vouch answers with the card, and **Send to Alexandra** on it. The first time only, there's a line for their name.
3. The button opens the phone's share sheet, so the rec arrives as a normal text from them, with a link (`/r/<id>`) and a preview ("Riya vouched for V&O Salon").
4. The card becomes "Sent to Alexandra Zaoui", with **Edit** on it until the friend has been. Big news gets its own message: "Alexandra went to V&O Salon and loved it." The Home Screen hint waits until the second rec, or comes with the first one a friend sent them.

**Friend** (no account, no name, nothing to install), also a chat
1. Taps the link: the card from Riya, **Open in Google Maps**, and one reply: "Save". Nobody is asked if or when they'll go (riya, Dec 27: "I don't like the do you think you'll try it thing").
2. Save: one tap, and it's in their own Vouch, in the chat and in Received. Then, for someone new, a small profile (riya, Dec 27): "I’ve got it. And you are?" First name (filled in from what the sender called them), Email, **Done**, "Not now". The place is kept either way, there's no password, and people already on Vouch never see it. Then their chat, with the Home Screen hint. Email can't sign anyone back in until a domain and an email service are set up, so nothing on screen promises it.
   If someone else saves the same link, say in a group chat, they get their own copy, and the sender sees them too.
3. Someone who already uses Vouch has nothing to tap: "I’ve got it. It’s in your Vouch." iPhones open links in Safari, never in a Home Screen app, so the rec is also waiting in their chat there.
4. When they come back a day or more later, or through the sender's nudge: "Did you make it?" [Loved it] [It was fine] [Not yet]. The three look the same on purpose, so the answers stay honest.
5. **Vouch for a place** makes them a sender.

**Ask Vouch.** "Dinner in Nolita on Friday?" Vouch answers with up to three cards that fit the place and the kind: what friends sent you first, then your own recs. Only ever places people vouched for, never its own pick. Nothing fits: "None of your friends have sent you one yet." In the app only, not on WhatsApp or Telegram.

**Voice notes.** Tap the microphone, talk, tap the arrow. While you talk, the text box turns into: an X to drop the note, a wave that moves with your voice, the time, and the arrow to send. Two minutes at most.
- Two speech-to-text models listen to every note, and Claude works out what was said from both, helped by the names and places this person has used before. Your message shows "•••" for a moment, then the words you said with the names put right, never "Voice note" or a time.
- Vouch expects English (`VOICE_LANGUAGE`, default `en`).

**When Vouch isn't sure, it asks, before any card.** Getting the place right never depends on Edit (riya, Dec 27). Typed or spoken:
- One place it can be: the card, straight away. That means one place with that name, or one where they said it is, or the one they've sent before.
- More than one: "Which Potenza?" with up to three to tap, each with its neighborhood and city, then [Somewhere else]. Near the places they've sent recs in come first. They can also type where it is. A city, region or street is never a match.
- After Somewhere else: "Where is it?" Nothing with that name: "Where is Potenza?"
- Another name, somewhere else than they said, or a voice note that's a real guess: "Did you mean Ganesh Emporium in Udaipur, for Simone?" [Yes] [No]. After No: "Tell me again, or type it."

**Copy and forward.** Press and hold anything in the chat (right-click on a computer) for a small menu: Copy, Forward. Nothing shows until then. A message is copied or shared as its words. Copying a rec gives the place, your words and its Google Maps link, never the friend's own link. Forwarding a rec asks "Who’s V&O Salon for?", with up to three friends to tap, and makes a new card for them, so you hear back from the right person. A friend's words aren't passed on as yours.

**Recs page.** Made for thousands of recs. Two tabs with counts, **Vouched** and **Received**, then the city, one search field ("Place, friend or city", it finds as you type and the tabs count what's in each) and the kinds of place (only when there's a choice to make). A row is a photo, a name and who went. The area shows only when two places share a name; Received also says "from Simone". The icon opens the filters: City, Neighborhood, Type, and Sent to (or From), where you type the friend's name. A picked friend is a chip you tap to remove. Rows load 40 at a time as you scroll. No match: "Nothing by that name." **Share this list** shares what's showing. It opens on all places (or the city, if they're all in one), so the list matches the count. Only kinds, neighborhoods and friends found there are offered, and with a friend picked, only their kinds, and the rows don't repeat "from Simone", and a filter that would leave the page empty is dropped: an empty page looks like lost recs. Recs a browser opened before its owner started their own Vouch are in Received from the start.

**My Lists** (riya, Dec 28). The places people already keep in Notes or got from an AI chat, brought in by pasting them, or from photos and files. A third tab next to Vouched and Received, in the app only, never on a shared list. **Saved is not vouched**: nothing here counts as a rec until they vouch for it.
- Imported as it is, with no Google lookup. Their own headings come first: a city is a city, anything else ("Dinner", "Date night") is a list, except a plain kind ("Coffee"). Claude says what kind each place is: Restaurants, Cafes, Bars, Bakeries, Vintage, Shops, Hotels or Sights. It goes by the list's name too, and gives the likeliest kind, since it's only a filter. It can be changed from the place's "…". If it isn't sure, the place is just in the city, under All. A name or note Claude didn't find in their text is never used; a line it missed is kept as written.
- Every city, the most places first, with a row for each list in it (riya, Dec 28: "I want to see all the lists separately"; four, then "3 more"). A city opens all its places, a list only its own. A list has its own name on top, also when it's the only one in its city (riya, Dec 28). Inside a city it's A to Z ("The Hawthorne" is under H). The filters are Want to try, Been and the kinds, when there's a choice, and the search looks at names only.
- **A list works like a Spotify playlist** (riya, Dec 28: "mimic the exact UX so it's intuitive"), in Vouch's own look.
  - A list has a cover (its first letter; the letters of its first four places when they made it), its name, who it's from if it's a friend's, the count, and **Add**, **Sort**, **Edit**. A place can be on several lists.
  - "…" on every place, or press and hold: Add to list, Remove from this list, I’ve been, Vouch for it, Open in Google Maps. "Add to list" has New list on top, then their lists in that city with ticks, then Done.
  - "…" on a list: Add places, Add to another list (this is how lists merge), Edit list, Who sees it, Delete list. + on the main page: New list, Add a list, Merge lists. Merging copies: the old lists stay, and a place on two of them comes once.
  - Add picks from their places in that city and what friends let them see. Each tap is saved at once.
  - Edit: the name, a red minus, and a handle to drag. Nothing is saved until Done. Sort by Custom order, Recently added, Name or Kind, remembered on that phone. A list opens in its custom order (the order places were added until they drag them). Over 40 places it opens A to Z, with the alphabet.
  - A new list is private, belongs to one city, and stays when it's empty. A place taken off its only list goes, except when it's unticked in "Add to list": then it stays in the city. Every change has Undo.
- A tap on a place opens it: its name, kind and lists, their note, who vouched for it, **Google Maps**, and "I’ve been", which turns into "Vouch for it". The kind and city are changed from its "…".
- A Google Maps list that's at least 90% one city stays in that city (riya, Dec 28), so a day trip doesn't become a city of its own. The place still says where it really is: "Reims".
- Swipe a list left to delete it (riya, Dec 28), with Undo. A city works the same way and takes everything in it. The trash is red, the only color in Vouch, and goes darker under your finger; then the row slides away (riya: "I click and wonder if something is gonna happen"). A place that's also on another list stays on that one. From 40 places on, the alphabet is down the side: tap or slide.
- Places with no city wait at the top until they say which one. Real cities come up as they type (riya, Dec 28), from a list that ships with the app (`app/cities.txt.gz`, GeoNames), so there's nothing to pay for. A smaller city with the same name keeps its state or country: "Portland, Maine". What they typed is offered only when there's no such city. A place's city can be changed from its "…".
- **More than Notes** (riya, Dec 28: "there is no difference between this list vs. just having in my notes app… it should be doing a lot more"). Three things Notes can't do:
  - Been or want to try: "I’ve been" on every place, and "Been" with a tick under its name. "Want to try" and "Been" filter by it. Been is still not vouched. A place they vouched for counts as been.
  - Friends: a place a friend vouched for shows the friend's initial, and "Simone vouched for it" when it's open.
  - Ask: the search answers questions too ("date night with a patio"), and so does the chat. Plain words work: "find me all the cafes in Paris", "from my list", "from Sofia’s list" (riya, Dec 28). It answers by itself once nothing matches by name, or on Enter. Asked for all of something, it gives all of it; asked where to go, the best six. Claude picks only from places on these lists, friends' vouched ones first, and says nothing of its own about them. In the chat, recs from friends come before places from their lists. If they have lists in several cities and don't say where: "Which city?"
- Photos, screenshots, PDF, Word, Excel, CSV and text files work too (riya, Dec 28): up to 20 at a time, picked, pasted or dropped. Claude copies out what a photo or PDF says, then it's sorted like any pasted list. The names of a CSV and of a sheet in Excel count as headings. The files aren't kept.
- A Google Maps list shared with a link (riya, Dec 28): copy it in Google Maps, paste it here. The list's name is the heading, and each place keeps its exact name and only the person's own note. Google Maps then opens that exact place, not a search (riya, Dec 28), because Vouch keeps Google's number for it. Branches of the same place stay apart, each with its street. The address isn't kept otherwise; it only tells Claude the city. Google has no official way to read a list, so Vouch asks the way the Maps website does, once per list someone brings. Google could change it or object: ask the lawyer before a wide launch. On Android, Vouch is in the share sheet itself. iPhones don't offer that to web apps.
- **TikTok and Instagram** (riya, Dec 28: "instead of saving on insta or TikTok we can share to vouch"). Share a post to Vouch and the places it names are saved in their city, with "See the TikTok" or "See it on Instagram" on each.
  - On iPhone it's an Apple Shortcut called Vouch, set up once from + on My Lists ("Save from TikTok and Instagram"), until there's an iPhone app. It sends the link to `/app/u/<token>/share` and shows the answer, so they never leave TikTok: "Added Lucali, New York. Simone vouched for it." An iPhone app can use the same address. Android has Vouch in its share sheet. Pasting the link in the chat or in My Lists works too. The same Shortcut takes Google Maps lists.
  - The setup page: "See a place, share it to Vouch.", "Set up once. The button copies your Vouch link. Paste it when you’re asked.", **Get the shortcut**. It's offered once the Shortcut's iCloud link is in `app/posts.py`. That link must never hold anyone's own Vouch link.
  - Vouch reads the caption, and on TikTok the words written on the video and the tagged place. It doesn't watch or listen to the video. Only a place named there is saved, never a guess. The city comes from the caption, or from Google if there's one place by that name. Otherwise: "Added Potenza. Tell me the city in My Lists."
  - No place named: "That one doesn’t say the name of the place. If you know it, add it in My Lists." Private, or the app won't show it: "Instagram won’t show me that one. Send me a screenshot in My Lists." An old link: "I don’t know that link. Open Vouch and set up sharing again."
  - Neither app has an official way to read a caption, so Vouch opens the public page once per post someone shares, and says it's Vouch. They could change it or object: ask the lawyer before a wide launch.
- Pasting the same list again adds only what's new. A paste and a removal can be undone.
- "Vouch for it" asks who for, with their own note ready to edit, and goes on in the chat with the usual card. Once it's sent, the place has a check.
- **Friends' lists** (riya, Dec 28). Private until they say otherwise: "Who sees it", in the "…" of a city or a list, opens "Who sees Boston?". Friends are people on Vouch they've sent a rec to, or had one from. Friends see the places, never the notes. Under their own cities is "Friends’ lists": each friend's lists, and the places that friend vouched for to them. A friend is a row with their initial, name and cities, so people don't look like cities (riya, Dec 28). A tap on + saves a place, or "Save all"; it keeps "From Sofia".
- + is on every page. A list can have a name (riya, Dec 28: it has to show up). It has its own row under the city on My Lists, next to their own headings. For a Google Maps list it's used instead of Google's name. Inside a city, places with no city are taken to be there.
- The whole Google Maps export (a zip), and lists on friends' profiles, come later.
- Always black, whatever the phone is set to. City names and titles are in a serif (Source Serif 4), the rest in the phone's own font (Geist where it isn't Apple's). No pictures or maps.

**When Vouch asks "Did you make it?"** The kind of place sets the timing. If they use Vouch, it asks them in their own chat. It can't text the others, so it gives the sender a ready-made text: "Has Alexandra been to V&O Salon?" **Ask Alexandra**.
- 7 days for restaurants, coffee and bars, 30 for the rest, saved or not. After "Not yet", the same wait again. At most two nudges from the sender per rec.
- If a friend who saved it leaves an email, Vouch reminds them once, after 30 days.
- The sender is never told "It was fine", only that the friend went.
- A friend who left an email is asked by Vouch, by email, instead of by the sender.

**Taste happens behind the scenes.** Every rec, plan, visit, rating and question to Vouch is stored with the place and its category. That's the raw material for a taste profile; it is never a screen.

**Email is optional and off by default.** It needs a resend.com account and a domain verified there: set `RESEND_API_KEY` and `EMAIL_FROM` (e.g. `Vouch <hello@yourdomain.com>`). Until then no page asks for an email. With it on, people also get their private link by email, and "Been here before" on the first page sends it again.

`APP_DAY_HOURS` (default 24) is the length of a "day" for all of this; `0.001` makes a week pass in about 25 seconds. `CHECKIN_DELAY_HOURS` only affects WhatsApp and Telegram.

**How the screens look.** The first mockups (`docs/design-reference`) are the reference. riya tried a barer version, all-white with one-line recs, and preferred this one, so don't restyle it.
- The chat is one light grey surface (#F5F5F7), header and text box included, with white cards on it and no outlines or boxes inside boxes. Your words are in black bubbles. riya asked for "more crisp, clean" (Dec 27), with Instinct as the inspiration.
- A rec is a real card: photo, who vouched, the name in 22 bold, kind of place and address, then their own words. Once sent it becomes "Sent to Alexandra Zaoui" with the place inside. "Good call." is a card with the verified count.
- What a friend did is a small line in the middle: "**Alexandra opened your rec** · V&O Salon". One per rec, always the latest.
- Quick replies are white, full width and equal. The only black button is the main one on the card.
- **Light or black, whichever the phone is set to** (riya, Dec 27), except My Lists, which is always black. Same layout, only the colors change. In black, only the main button is light: bubbles, seals and the mic are dark grey, because riya found white bubbles too bold. Every color is a variable in `THEME` in `app/pages.py`; never write one straight into a rule.
- Inter everywhere but My Lists. 15 to read, 13 for small print, 22 for a place, 34 for the city on the recs page.
- In the chat, a rec without a photo simply has none. Recs made before the Google key was set are looked up once, and only a sure match is used.

App copy:
- First screen, and an empty chat: the check mark and "Send a friend somewhere you love. I’ll tell you when they love it.", centered and alone. It leaves with the first message. Text box: "A place, and who it’s for", then "Message" once they've sent two. Quiet link, only with email on: "Been here before"
- On a card to send: "Who’s it from?", **Send to Alexandra**, "By continuing, you accept the privacy policy." (`/privacy`, a draft for a lawyer to read before the pilot), "Edit"
- For a sent rec: "Sent to Alexandra Zaoui", then "Alexandra opened your rec" / "Alexandra saved it"
- News: "Has Alexandra been to V&O Salon?" **Ask Alexandra** / "Alexandra went to V&O Salon." / "Good call. Alexandra went to V&O Salon and loved it.", both with "Verified recs. Friends who went because of you" and the count
- After the first send, only with email on: "Want me to write when Alexandra goes?"
- Friend: "Save" → "I’ve got it. And you are?" First name, Email, **Done**, "Not now" / already on Vouch: "I’ve got it. It’s in your Vouch." / "Did you make it?" → "Riya will love that." or "Good to know.", then "Where do you send everyone?" / after "Not yet": "No rush."
- Edit, until the friend has been: "What did I get wrong?" Place, For, In your words, **Save**, "Back", "Take it back". Changing who it's for turns it back into a card to send. A deleted rec's link says "This one’s gone."
- Trouble: "Give me a place and a person. I’ll take it from there." / "I can’t hear voice notes yet. Type it for now." / "That one got away from me. Send it again?"
- Voice: "That was quick. Tap the mic, talk, then tap the arrow." / "I didn’t hear anything. Try again, a little closer." / "I can’t hear you yet. Allow the microphone for this page, or type it." / "This browser can’t record. Type it instead."
- Empty lists: "Nothing here yet. I’m listening." / "Nothing yet. Good friends are on it."
- My Lists, empty: "Bring the lists you already have." "Your friends don’t see them unless you say so." **Add a list** / the box: "Name, if you like", "Paste it here, or a Google Maps list’s link." **Add**, "Choose a photo or file", "Reading it" with a small spinner, "A long list takes a few seconds." after four seconds, then "Added 62 places" Undo, or "Already in My Lists"
- My Lists, a place: "Simone vouched for it", **Google Maps**, "I’ve been" → "Vouch for it" / "Add to list", "Remove from this list" or "Remove from My Lists", "Been", "Open in Google Maps", "Change the kind", "Change the city" / "Who’s Oleana for?" "In your words", "Their name" / "Where are these?" "City" / "What is Oleana?" / "Added to Boston", "Removed" Undo
- My Lists, a list: "Add", "Sort", "Edit" / "Add to this list", "Search your places", "Paste a list" "Or a photo, or a Google Maps link", "Done" / "New list", "My Paris", **Create**, "You have a list by that name." / "Merge lists", **Merge into a new list** / "Add places", "Add to another list", "Edit list", "Who sees it", "Delete list" / "Sort by" "Custom order", "Recently added", "Name", "Kind" / "Search this list, or ask" / "Nothing yet. Tap Add to pick places." / "Added to Date night", "Added to 2 lists", "Removed from Date night", "Lists changed", "Added 12 places", "Saved", "List deleted", each with Undo; "Already there"
- My Lists, the + : "New list" "Pick places from the lists you have" / "Add a list" "From Notes, an AI chat, a photo or a Google Maps link" / "Merge lists" "Put two or more into a new one"
- My Lists, asking: "Search or ask", "Nothing by that name.", "Thinking", "Nothing on the lists for that." / in the chat, over a place: "From your lists"
- My Lists, friends: "Only you" / "Friends see it" / "Who sees Boston?" "Friends are people you’ve sent a rec to, or had one from. They never see your notes." / "Friends’ lists" (riya, Dec 28) / "Save all", "Add to list" / **Save to My Lists**, "In My Lists", "Saved to My Lists" Undo / "From Sofia’s lists"
- My Lists, been: "Want to try", "Been", "Nowhere you’ve been yet.", "You’ve been to all of them."
- My Lists, trouble: "I don’t see any places in that." / "That’s a lot, even for me. Paste it in two halves." (over 1,000 lines) / "I can’t open that one. Try a photo, PDF, Word, Excel or text file." / "That’s a lot, even for me. Try fewer at a time." / "I can’t open that list. In Google Maps, share it with a link, or send me screenshots." / "That one got away from me. Try again?"
- Home Screen hint (iPhone, in Safari only): "Keep me close: Share, then Add to Home Screen."
- Emails: "Your Vouch link", "Did you make it to V&O Salon?", "Still want to try V&O Salon?", "Alexandra went to V&O Salon". Each ends with a "Stop emails" link.

Rules worth knowing:
- A card counts as sent (in My recs, shared lists and `/admin`) only once it's shared or the friend opens it.
- "Share this list" uses its own public code (`/l/<share_token>`), never the private one in `/app/u/<token>`.
- Lost link: `/admin` → People → **New private link**, and text it to them. The old link stops working.
- Backups: one copy a day in `DATA_DIR/backups` (14 kept), plus **Download a backup** on `/admin`. The daily copies sit on the same volume, so download one now and then.

## Testing without WhatsApp: `/try`
`/try?key=<ADMIN_KEY>` is a private page with three pretend phones (Riya, Alexandra, Sam) side by side. What you type runs through the real backend (Claude, Google Places, open tracking, check-ins, "Good call"), and Vouch's replies appear in the right column instead of going over WhatsApp. "Start over" wipes only the pretend phones' data. Voice notes and contact cards can't be tested here; type a phone number when Vouch asks for a contact.

## Meta WhatsApp Cloud API (alternative to Twilio)
Set `META_ACCESS_TOKEN` and `META_PHONE_NUMBER_ID` and Vouch sends through Meta instead of Twilio. In the Meta app's WhatsApp → Configuration, set the callback URL to `<PUBLIC_BASE_URL>/whatsapp`, the verify token to `META_VERIFY_TOKEN`, and subscribe to the **messages** field. Set `META_APP_SECRET` so Vouch can check that webhooks really come from Meta. Meta's free test number can only message up to 5 phone numbers you add in the app, and the test access token expires after about a day (make a permanent one with a System User for the pilot). Templates: put the approved template names in `META_TEMPLATE_REC` / `_CHECKIN` / `_UPDATE`; their body variables are filled in the same order as the Twilio ones above.

## How the code is organised
```
app/main.py      web server: /whatsapp webhook, /r/<id> (open → Google Maps), /photo/<id>,
                 /me/<token> pages, /l/<token> shared list, /admin, check-in timer
app/bot.py       the conversation: understand → find person → send → opens → check-ins → answers
app/services.py  outside world: Claude (understanding), Google Places, Twilio, speech-to-text
app/tryout.py    the /try test chat page
app/webapp.py    the Vouch app (/app): Home Screen web app, sends through your own share sheet
app/lists.py     My Lists: reads a pasted list, and its pages
app/pages.py     the web pages (plain server-rendered HTML + CSS, design principles applied)
app/db.py        SQLite tables: users, contacts, recs, pending, messages, events
tests/           full-flow tests with fake services (pytest -q)
```
Stack: Python, FastAPI, SQLite on a Railway volume, Anthropic API (Claude), Google Places API (New), Twilio WhatsApp, OpenAI speech-to-text for voice notes.

## Next steps for the build (in order)
1. Deploy (README.md), connect the sandbox, and run the whole flow with two real phones (Riya + Alexandra). Set `CHECKIN_DELAY_HOURS=0.02` to see check-ins within about a minute.
2. Check Google Places results on 15–20 real places from the pilot group. In particular, is the neighborhood ("Back Bay") right? Adjust `find_place` if not.
3. Make the WhatsApp link preview for `/r/<id>` look like a Vouch card (serve a tiny page with Open Graph tags and an instant redirect for people), so the friend sees the photo and "Riya vouched for…" even before tapping.
4. Apply for the WhatsApp Business sender and templates (start immediately; approval can take days).
5. Pilot polish: a welcome message on first contact, "stop" to opt out, a weekly "your recs this week" note to senders.
6. Known edge case: if someone has both an open check-in and a "which Alex? 1/2" question, a reply of "1" answers the check-in first.
