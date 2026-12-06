"""/try: a private test page that looks like three WhatsApp chats with Vouch.

Each column is a pretend person with a pretend phone number (+1 555 010 xxxx). What you type goes
through the real bot (Claude, Google Places, check-ins), and Vouch's replies appear in the right
column instead of being sent over WhatsApp. Open with /try?key=ADMIN_KEY.
"""

import html

from . import db, services

PEOPLE = {
    "riya": {"name": "Riya Kumar", "phone": services.TEST_PREFIX + "0001"},
    "alexandra": {"name": "Alexandra Zaoui", "phone": services.TEST_PREFIX + "0002"},
    "sam": {"name": "Sam Lee", "phone": services.TEST_PREFIX + "0003"},
}


def person(who):
    return PEOPLE.get(who, PEOPLE["riya"])


def messages(phone):
    return [{"id": r["id"], "dir": r["direction"], "text": r["text"]}
            for r in db.q("SELECT id, direction, text FROM messages WHERE phone=? ORDER BY id", (phone,))]


def reset():
    like = services.TEST_PREFIX + "%"
    db.x("DELETE FROM messages WHERE phone LIKE ?", (like,))
    db.x("DELETE FROM pending WHERE phone LIKE ?", (like,))
    db.x("DELETE FROM contacts WHERE owner LIKE ? OR phone LIKE ?", (like, like))
    db.x("DELETE FROM recs WHERE sender LIKE ? OR recipient LIKE ?", (like, like))
    db.x("DELETE FROM users WHERE phone LIKE ?", (like,))


def page(key):
    cols = "".join(f"""<section class="phone" data-who="{w}">
  <header><div class="av">{p['name'][0]}</div><div><b>{html.escape(p['name'])}</b><small>chat with Vouch</small></div></header>
  <div class="log"></div>
  <form><input placeholder="Message" autocomplete="off"><button>Send</button></form>
</section>""" for w, p in PEOPLE.items())
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Vouch test chat</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&display=swap" rel="stylesheet">
<style>
*{{box-sizing:border-box}} body{{margin:0;background:#F5F5F7;font-family:Inter,-apple-system,sans-serif;color:#111}}
.top{{display:flex;justify-content:space-between;align-items:center;padding:16px 20px}}
.top h1{{font-size:20px;letter-spacing:-.02em;margin:0}} .top p{{margin:2px 0 0;color:#6E6E73;font-size:13px}}
.top button{{background:none;border:0;color:#6E6E73;font:inherit;font-size:13px;cursor:pointer}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;padding:0 20px 20px}}
.phone{{background:#fff;border:1px solid #E5E5EA;border-radius:20px;display:flex;flex-direction:column;height:calc(100vh - 110px);min-height:420px}}
header{{display:flex;gap:10px;align-items:center;padding:14px 16px;border-bottom:1px solid #E5E5EA}}
header small{{display:block;color:#6E6E73;font-size:12px}}
.av{{width:32px;height:32px;border-radius:16px;background:#E5E5EA;display:flex;align-items:center;justify-content:center;font-weight:600}}
.log{{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:6px}}
.m{{max-width:85%;padding:8px 12px;border-radius:14px;font-size:14px;line-height:1.4;white-space:pre-wrap;word-wrap:break-word}}
.in{{align-self:flex-end;background:#111;color:#fff}} .out{{align-self:flex-start;background:#F5F5F7}}
.m a{{color:inherit}} .qr{{display:flex;gap:6px;flex-wrap:wrap}}
.qr button{{border:1px solid #E5E5EA;background:#fff;border-radius:14px;padding:6px 10px;font:inherit;font-size:13px;cursor:pointer}}
form{{display:flex;gap:8px;padding:12px;border-top:1px solid #E5E5EA}}
input{{flex:1;border:1px solid #E5E5EA;border-radius:18px;padding:9px 14px;font:inherit;font-size:14px}}
form button{{background:#111;color:#fff;border:0;border-radius:18px;padding:0 16px;font:inherit;font-size:14px;cursor:pointer}}
</style></head><body>
<div class="top"><div><h1>Vouch test chat</h1><p>Each column is a pretend phone. Replies come from the real Vouch backend.</p></div>
<button id="reset">Start over</button></div>
<div class="grid">{cols}</div>
<script>
const KEY = {key!r};
const q = (p) => p + (p.includes('?') ? '&' : '?') + 'key=' + encodeURIComponent(KEY);
function esc(s) {{ return s.replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c])); }}
function fmt(t) {{
  return esc(t).replace(/\\*(.+?)\\*/g, '<b>$1</b>').replace(/(https?:\\/\\/\\S+)/g, '<a href="$1" target="_blank">$1</a>');
}}
async function send(who, text, button) {{
  await fetch(q('/try/send'), {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{who, text, button: button || ''}})}});
  setTimeout(refresh, 400);
}}
const seen = {{}};
async function refresh() {{
  for (const sec of document.querySelectorAll('.phone')) {{
    const who = sec.dataset.who, log = sec.querySelector('.log');
    const msgs = await (await fetch(q('/try/messages?who=' + who))).json();
    const sig = msgs.length ? msgs[msgs.length - 1].id + ':' + msgs.length : '0';
    if (seen[who] === sig) continue;
    seen[who] = sig;
    log.innerHTML = msgs.map(m => '<div class="m ' + m.dir + '">' + fmt(m.text) + '</div>').join('');
    const last = msgs[msgs.length - 1];
    if (last && last.dir === 'out' && last.text.startsWith('Did you make it')) {{
      const qr = document.createElement('div'); qr.className = 'qr';
      for (const b of ['Yes, loved it', 'Yes, it was fine', 'Not yet']) {{
        const btn = document.createElement('button'); btn.textContent = b; btn.onclick = () => send(who, b, b); qr.appendChild(btn);
      }}
      log.appendChild(qr);
    }}
    log.scrollTop = log.scrollHeight;
  }}
}}
for (const sec of document.querySelectorAll('.phone')) {{
  sec.querySelector('form').onsubmit = (e) => {{
    e.preventDefault(); const i = sec.querySelector('input'); const t = i.value.trim(); if (!t) return;
    i.value = ''; send(sec.dataset.who, t);
  }};
}}
document.getElementById('reset').onclick = async () => {{
  await fetch(q('/try/reset'), {{method:'POST'}}); for (const k in seen) delete seen[k]; refresh();
}};
refresh(); setInterval(refresh, 2000);
</script></body></html>"""
