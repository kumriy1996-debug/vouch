"""SQLite storage. One file, no ORM: easy to read, easy to change."""

import os
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

DATA_DIR = os.environ.get("DATA_DIR", "./data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "vouch.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    phone TEXT PRIMARY KEY,          -- E.164, e.g. +16175550100
    name TEXT,                       -- WhatsApp profile name
    token TEXT UNIQUE,               -- secret slug for their web page
    created_at TEXT,
    last_inbound_at TEXT,            -- for WhatsApp's 24-hour reply window
    share_token TEXT,                -- public slug for "Share this list" (never the secret one above)
    agreed_at TEXT,                  -- when they acted under the consent line
    email TEXT                       -- optional, for reminders and getting back in
);
CREATE TABLE IF NOT EXISTS contacts (     -- each user's own "address book" of people they vouch to
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT, name TEXT, phone TEXT, created_at TEXT,
    UNIQUE(owner, phone)
);
CREATE TABLE IF NOT EXISTS recs (
    id TEXT PRIMARY KEY,
    sender TEXT, recipient TEXT, recipient_name TEXT,
    business TEXT, category TEXT, city TEXT, area TEXT, address TEXT,
    maps_url TEXT, place_id TEXT, photo_name TEXT,
    note TEXT,
    created_at TEXT,
    opened_at TEXT,
    checkin_due TEXT, checkin_sent_at TEXT, checkin_count INTEGER DEFAULT 0,
    answer TEXT,                     -- loved | fine | not_yet
    answered_at TEXT,
    plan TEXT, plan_at TEXT          -- yes | week | month | someday (saved for later)
);
CREATE TABLE IF NOT EXISTS pending (      -- a question Vouch is waiting on (which Alexandra? share her contact?)
    phone TEXT PRIMARY KEY, kind TEXT, data TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (     -- direction: in | out | found (rec ids Vouch answered a question with)
    id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, direction TEXT, text TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rec_id TEXT, kind TEXT, user_agent TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS saved_places (  -- My Lists: places people bring from their own lists. Saved is not vouched.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT, city TEXT, name TEXT, note TEXT,
    lists TEXT,                      -- JSON: the lists it's on, e.g. ["Dinner", "Date night"]. None yet: []
    batch TEXT,                      -- which paste it came with, to undo that paste
    rec_id TEXT,                     -- the rec made from it, if they vouched for it from here
    been_at TEXT,                    -- when they said they've been
    source TEXT,                     -- the friend whose list it came from, if any
    kind TEXT,                       -- one of services.KINDS, '' if Claude isn't sure. NULL: saved before Dec 28, not sorted yet
    town TEXT,                       -- where it really is, when it's a day trip on a list that's all one city (Reims, on a Paris list)
    cid TEXT,                        -- Google's number for that exact place, from a Google Maps list, so its link opens the right branch
    street TEXT,                     -- only when a list has several branches of it, to tell them apart
    post TEXT,                       -- the TikTok or Instagram post it came from
    created_at TEXT, removed_at TEXT
);
CREATE TABLE IF NOT EXISTS shared_lists (  -- what friends may see in My Lists. Nothing here: only the owner sees it.
    owner TEXT, city TEXT,
    list TEXT,                       -- '' is the whole city
    PRIMARY KEY (owner, city, list)
);
CREATE TABLE IF NOT EXISTS my_lists (  -- the order of a list, and the lists that would be lost without their places. Which places: saved_places.lists.
    owner TEXT, city TEXT, list TEXT,
    places TEXT,                     -- JSON: [place id, when it was added to this list], in order
    made_at TEXT,                    -- when they made it by hand
    PRIMARY KEY (owner, city, list)
);
CREATE INDEX IF NOT EXISTS saved_owner ON saved_places(owner, city);
CREATE INDEX IF NOT EXISTS recs_sender ON recs(sender, created_at);
CREATE INDEX IF NOT EXISTS recs_recipient ON recs(recipient, created_at);
CREATE INDEX IF NOT EXISTS events_rec ON events(rec_id, kind);
CREATE INDEX IF NOT EXISTS messages_phone ON messages(phone);
"""


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).isoformat(timespec="seconds")


def conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init():
    with closing(conn()) as c, c:
        c.executescript(SCHEMA)
        for table, cols in (("users", ("share_token", "agreed_at", "email")), ("recs", ("plan", "plan_at")), ("saved_places", ("been_at", "source", "kind", "town", "cid", "street", "post"))):
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for col in cols:  # databases made before these columns existed
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
        if c.execute("PRAGMA user_version").fetchone()[0] < 1:  # Dec 28: half the kinds were left empty, so those are sorted once more
            c.execute("UPDATE saved_places SET kind=NULL WHERE kind=''")
            c.execute("PRAGMA user_version=1")
        for r in c.execute("SELECT phone FROM users WHERE share_token IS NULL").fetchall():
            c.execute("UPDATE users SET share_token=? WHERE phone=?", (secrets.token_urlsafe(9), r["phone"]))


def backup(path):
    """A complete, consistent copy of the database, safe to take while Vouch is running."""
    with closing(conn()) as c, closing(sqlite3.connect(path)) as out:
        c.backup(out)


def daily_backup(keep=14):
    """One copy a day in DATA_DIR/backups. Download one from /admin to keep it somewhere else too."""
    folder = os.path.join(DATA_DIR, "backups")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"vouch-{now():%Y-%m-%d}.db")
    if os.path.exists(path):
        return
    backup(path + ".tmp")
    os.replace(path + ".tmp", path)
    for old in sorted(f for f in os.listdir(folder) if f.endswith(".db"))[:-keep]:
        os.remove(os.path.join(folder, old))


def q(sql, args=()):
    with closing(conn()) as c:
        return c.execute(sql, args).fetchall()


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def x(sql, args=()):
    with closing(conn()) as c, c:
        return c.execute(sql, args).lastrowid


def many(sql, rows):
    """The same change for each of these, all or none."""
    with closing(conn()) as c, c:
        c.executemany(sql, rows)


# ---------------------------------------------------------------- users

def touch_user(phone, name=None):
    u = q1("SELECT * FROM users WHERE phone=?", (phone,))
    if u:
        x("UPDATE users SET last_inbound_at=?, name=COALESCE(NULLIF(?, ''), name) WHERE phone=?", (iso(), name or "", phone))
    else:
        x("INSERT INTO users (phone, name, token, created_at, last_inbound_at, share_token) VALUES (?,?,?,?,?,?)",
          (phone, name or "", secrets.token_urlsafe(9), iso(), iso(), secrets.token_urlsafe(9)))
    return q1("SELECT * FROM users WHERE phone=?", (phone,))


def user(phone):
    return q1("SELECT * FROM users WHERE phone=?", (phone,))


def user_by_token(token):
    return q1("SELECT * FROM users WHERE token=?", (token,))


def user_by_share_token(token):
    return q1("SELECT * FROM users WHERE share_token=?", (token,))


def new_token(phone):
    """A fresh private link for someone who lost theirs. The old one stops working."""
    token = secrets.token_urlsafe(9)
    x("UPDATE users SET token=? WHERE phone=?", (token, phone))
    return token


def in_reply_window(phone):
    if phone.startswith("tg:"):  # Telegram has no 24-hour rule
        return True
    u = user(phone)
    if not u or not u["last_inbound_at"]:
        return False
    return now() - datetime.fromisoformat(u["last_inbound_at"]) < timedelta(hours=23, minutes=30)


# ---------------------------------------------------------------- contacts

def add_contact(owner, name, phone):
    x("INSERT OR IGNORE INTO contacts (owner, name, phone, created_at) VALUES (?,?,?,?)", (owner, name, phone, iso()))
    x("UPDATE contacts SET name=? WHERE owner=? AND phone=? AND (name IS NULL OR name='' OR length(?) > length(name))",
      (name, owner, phone, name))


def find_contacts(owner, name):
    """Match 'Alexandra' or 'Alexandra Zaoui' against the owner's contacts, then the wider network."""
    name = (name or "").strip().lower()
    if not name:
        return []
    first = name.split()[0]

    def matches(n):
        n = (n or "").strip().lower()
        return n == name or (" " not in name and n.split()[:1] == [first]) or n.startswith(name)

    mine = [dict(r) for r in q("SELECT name, phone FROM contacts WHERE owner=?", (owner,)) if matches(r["name"])]
    if mine:
        return mine
    # Network effect: someone on Vouch whose full profile name matches exactly.
    if " " in name:
        return [{"name": r["name"], "phone": r["phone"]} for r in q("SELECT name, phone FROM users") if (r["name"] or "").strip().lower() == name and r["phone"] != owner]
    return []


# ---------------------------------------------------------------- pending questions

def set_pending(phone, kind, data):
    x("INSERT OR REPLACE INTO pending VALUES (?,?,?,?)", (phone, kind, data, iso()))


def get_pending(phone):
    return q1("SELECT * FROM pending WHERE phone=?", (phone,))


def clear_pending(phone):
    x("DELETE FROM pending WHERE phone=?", (phone,))


# ---------------------------------------------------------------- recs

def new_rec(**f):
    rec_id = secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")
    cols = ["id", "sender", "recipient", "recipient_name", "business", "category", "city", "area", "address",
            "maps_url", "place_id", "photo_name", "note", "created_at", "checkin_due"]
    vals = [rec_id] + [f.get(c, "") for c in cols[1:13]] + [iso(), f.get("checkin_due", "")]
    x(f"INSERT INTO recs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
    return rec_id


# A card made in the app is only a draft until it's shared (or the friend opens it). Use in WHERE clauses on recs.
SENT = ("(recs.sender NOT LIKE 'app:%' OR COALESCE(recs.opened_at, '') != '' "
        "OR EXISTS (SELECT 1 FROM events WHERE events.rec_id=recs.id AND events.kind='shared'))")


WENT = ("loved", "fine")  # answers that mean the friend really went


def rec(rec_id):
    return q1("SELECT * FROM recs WHERE id=?", (rec_id,))


def verified_count(sender):
    return q1(f"SELECT COUNT(*) n FROM recs WHERE sender=? AND answer IN {WENT}", (sender,))["n"]


def log_event(rec_id, kind, ua=""):
    x("INSERT INTO events (rec_id, kind, user_agent, created_at) VALUES (?,?,?,?)", (rec_id, kind, (ua or "")[:300], iso()))


def log_message(phone, direction, text):
    return x("INSERT INTO messages (phone, direction, text, created_at) VALUES (?,?,?,?)", (phone, direction, text, iso()))
