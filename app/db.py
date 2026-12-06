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
    last_inbound_at TEXT             -- for WhatsApp's 24-hour reply window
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
    answered_at TEXT
);
CREATE TABLE IF NOT EXISTS pending (      -- a question Vouch is waiting on (which Alexandra? share her contact?)
    phone TEXT PRIMARY KEY, kind TEXT, data TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, direction TEXT, text TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rec_id TEXT, kind TEXT, user_agent TEXT, created_at TEXT
);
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


def q(sql, args=()):
    with closing(conn()) as c:
        return c.execute(sql, args).fetchall()


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def x(sql, args=()):
    with closing(conn()) as c, c:
        c.execute(sql, args)


# ---------------------------------------------------------------- users

def touch_user(phone, name=None):
    u = q1("SELECT * FROM users WHERE phone=?", (phone,))
    if u:
        x("UPDATE users SET last_inbound_at=?, name=COALESCE(NULLIF(?, ''), name) WHERE phone=?", (iso(), name or "", phone))
    else:
        x("INSERT INTO users VALUES (?,?,?,?,?)", (phone, name or "", secrets.token_urlsafe(9), iso(), iso()))
    return q1("SELECT * FROM users WHERE phone=?", (phone,))


def user(phone):
    return q1("SELECT * FROM users WHERE phone=?", (phone,))


def user_by_token(token):
    return q1("SELECT * FROM users WHERE token=?", (token,))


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


def rec(rec_id):
    return q1("SELECT * FROM recs WHERE id=?", (rec_id,))


def verified_count(sender):
    return q1("SELECT COUNT(*) n FROM recs WHERE sender=? AND answer IN ('loved','fine')", (sender,))["n"]


def log_event(rec_id, kind, ua=""):
    x("INSERT INTO events (rec_id, kind, user_agent, created_at) VALUES (?,?,?,?)", (rec_id, kind, (ua or "")[:300], iso()))


def log_message(phone, direction, text):
    x("INSERT INTO messages (phone, direction, text, created_at) VALUES (?,?,?,?)", (phone, direction, text, iso()))
