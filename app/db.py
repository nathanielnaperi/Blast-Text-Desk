"""SQLite storage for contacts, lists, campaigns, and local settings."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .sms import normalize_phone, parse_people_blob, personalize

ROOT = Path(__file__).resolve().parent.parent


def _db_path() -> Path:
    chosen = os.environ.get("HAIL_DB")
    if chosen:
        return Path(chosen)
    # Vercel’s project files are read-only. /tmp is the writable disk, and it
    # is wiped when the function goes idle.
    if os.environ.get("VERCEL"):
        return Path("/tmp/hail.db")
    return ROOT / "data" / "hail.db"


DB_PATH = _db_path()
MAX_RECIPIENTS = 5000

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


class DbError(Exception):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL UNIQUE,
  notes TEXT NOT NULL DEFAULT '',
  opted_out INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS list_members (
  list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
  contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
  PRIMARY KEY (list_id, contact_id)
);
CREATE TABLE IF NOT EXISTS campaigns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  body TEXT NOT NULL,
  audience TEXT NOT NULL,
  list_id INTEGER,
  list_name TEXT NOT NULL DEFAULT '',
  paste TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  cancel INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  sent INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  cancelled INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
  phone TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT NOT NULL DEFAULT '',
  provider_id TEXT NOT NULL DEFAULT '',
  sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_campaign ON messages(campaign_id);
CREATE INDEX IF NOT EXISTS idx_messages_status ON messages(campaign_id, status);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contact_tags (
  contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
  tag TEXT NOT NULL,
  PRIMARY KEY (contact_id, tag)
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def init() -> None:
    def run(c: sqlite3.Connection) -> None:
        c.executescript(SCHEMA)
        c.execute("DELETE FROM settings WHERE key IN ('twilio_sid', 'twilio_token', 'twilio_from')")
        for key, value in (
            ("mode", "demo"),
            ("bulksms_username", ""),
            ("bulksms_password", ""),
            ("bulksms_sender", ""),
        ):
            c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value))
        count = c.execute("SELECT COUNT(*) AS n FROM contacts").fetchone()["n"]
        if count == 0:
            _seed(c)

    _tx(run)


def _connect() -> sqlite3.Connection:
    global _conn, DB_PATH
    if _conn is None:
        try:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            DB_PATH = Path("/tmp/hail.db")
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
        _conn.execute("PRAGMA journal_mode = WAL")
    return _conn


def _tx(fn):
    with _lock:
        connection = _connect()
        try:
            result = fn(connection)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise


def _seed(c: sqlite3.Connection) -> None:
    now = utcnow()
    c.execute("INSERT INTO lists(name, created_at) VALUES (?, ?)", ("Weekend regulars", now))
    regulars = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    c.execute("INSERT INTO lists(name, created_at) VALUES (?, ?)", ("New signups", now))
    signups = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    people = [
        ("Ava Morales", "+15555550101", "", 0, [regulars]),
        ("Jonah Ellis", "+15555550102", "", 0, [regulars]),
        ("Priya Shah", "+15555550103", "Prefers afternoon messages.", 0, [regulars]),
        ("Chris Dalton", "+15555550104", "", 0, [signups]),
        ("Lena Ortiz", "+15555550105", "", 0, [signups]),
        ("Malik Brooks", "+15555550106", "", 0, [signups, regulars]),
        ("June Park", "+15555550107", "Asked to stop.", 1, [regulars]),
        ("Samir Haddad", "+15555550108", "", 0, [signups]),
    ]
    for name, phone, notes, opted_out, lists in people:
        c.execute(
            "INSERT INTO contacts(name, phone, notes, opted_out, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, phone, notes, opted_out, now),
        )
        contact_id = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        for list_id in lists:
            c.execute(
                "INSERT INTO list_members(list_id, contact_id) VALUES (?, ?)",
                (list_id, contact_id),
            )


def _contact_lists(c: sqlite3.Connection, contact_ids: list[int]) -> dict[int, list[dict]]:
    grouped: dict[int, list[dict]] = {contact_id: [] for contact_id in contact_ids}
    if not contact_ids:
        return grouped
    marks = ",".join("?" for _ in contact_ids)
    rows = c.execute(
        f"""
        SELECT lm.contact_id, l.id, l.name
        FROM list_members lm
        JOIN lists l ON l.id = lm.list_id
        WHERE lm.contact_id IN ({marks})
        ORDER BY l.name COLLATE NOCASE
        """,
        contact_ids,
    ).fetchall()
    for row in rows:
        grouped[row["contact_id"]].append({"id": row["id"], "name": row["name"]})
    return grouped


def _contact_dict(row: sqlite3.Row, lists: list[dict], tags: list[str]) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "phone": row["phone"],
        "notes": row["notes"],
        "opted_out": bool(row["opted_out"]),
        "created_at": row["created_at"],
        "lists": lists,
        "tags": tags,
    }


def _clean_tags(values) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        text = " ".join(str(raw).split())
        if not text:
            continue
        text = text[:32]
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
        if len(cleaned) == 12:
            break
    return cleaned


def _contact_tags(c: sqlite3.Connection, contact_ids: list[int]) -> dict[int, list[str]]:
    grouped: dict[int, list[str]] = {contact_id: [] for contact_id in contact_ids}
    if not contact_ids:
        return grouped
    marks = ",".join("?" for _ in contact_ids)
    rows = c.execute(
        f"""
        SELECT contact_id, tag FROM contact_tags
        WHERE contact_id IN ({marks})
        ORDER BY tag COLLATE NOCASE
        """,
        contact_ids,
    ).fetchall()
    for row in rows:
        grouped[row["contact_id"]].append(row["tag"])
    return grouped


def _replace_tags(c: sqlite3.Connection, contact_id: int, tags) -> None:
    c.execute("DELETE FROM contact_tags WHERE contact_id = ?", (contact_id,))
    for tag in _clean_tags(tags):
        c.execute("INSERT INTO contact_tags(contact_id, tag) VALUES (?, ?)", (contact_id, tag))


def list_contacts() -> list[dict]:
    def run(c: sqlite3.Connection) -> list[dict]:
        rows = c.execute(
            "SELECT * FROM contacts ORDER BY name COLLATE NOCASE, phone"
        ).fetchall()
        ids = [row["id"] for row in rows]
        grouped = _contact_lists(c, ids)
        tagged = _contact_tags(c, ids)
        return [_contact_dict(row, grouped[row["id"]], tagged[row["id"]]) for row in rows]

    return _tx(run)


def get_contact(contact_id: int) -> dict | None:
    def run(c: sqlite3.Connection) -> dict | None:
        row = c.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        if row is None:
            return None
        lists = _contact_lists(c, [contact_id])[contact_id]
        tags = _contact_tags(c, [contact_id])[contact_id]
        return _contact_dict(row, lists, tags)

    return _tx(run)


def create_contact(name: str, phone: str, notes: str, list_ids: list[int], opted_out: bool = False, tags: list[str] | None = None) -> dict:
    normalized = normalize_phone(phone)
    if not normalized:
        raise DbError("Enter a Philippine mobile like 09171234567, or a full number starting with +.")

    def run(c: sqlite3.Connection) -> int:
        if c.execute("SELECT 1 FROM contacts WHERE phone = ?", (normalized,)).fetchone():
            raise DbError("That number is already in your people.")
        _ensure_lists(c, list_ids)
        c.execute(
            "INSERT INTO contacts(name, phone, notes, opted_out, created_at) VALUES (?, ?, ?, ?, ?)",
            (name.strip(), normalized, notes.strip(), int(opted_out), utcnow()),
        )
        contact_id = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        for list_id in list_ids:
            c.execute(
                "INSERT OR IGNORE INTO list_members(list_id, contact_id) VALUES (?, ?)",
                (list_id, contact_id),
            )
        _replace_tags(c, contact_id, tags or [])
        return contact_id

    return get_contact(_tx(run))


def update_contact(contact_id: int, fields: dict) -> dict:
    current = get_contact(contact_id)
    if current is None:
        raise DbError("That person is no longer here.")
    name = current["name"] if fields.get("name") is None else str(fields["name"]).strip()
    notes = current["notes"] if fields.get("notes") is None else str(fields["notes"]).strip()
    opted_out = current["opted_out"] if fields.get("opted_out") is None else bool(fields["opted_out"])
    phone = current["phone"]
    if fields.get("phone") is not None:
        phone = normalize_phone(str(fields["phone"]))
        if not phone:
            raise DbError("Enter a Philippine mobile like 09171234567, or a full number starting with +.")
    list_ids = fields.get("list_ids")
    tags = fields.get("tags")

    def run(c: sqlite3.Connection) -> None:
        clash = c.execute(
            "SELECT id FROM contacts WHERE phone = ? AND id != ?",
            (phone, contact_id),
        ).fetchone()
        if clash:
            raise DbError("That number is already in your people.")
        c.execute(
            "UPDATE contacts SET name = ?, phone = ?, notes = ?, opted_out = ? WHERE id = ?",
            (name, phone, notes, int(opted_out), contact_id),
        )
        if list_ids is not None:
            _ensure_lists(c, list_ids)
            c.execute("DELETE FROM list_members WHERE contact_id = ?", (contact_id,))
            for list_id in list_ids:
                c.execute(
                    "INSERT OR IGNORE INTO list_members(list_id, contact_id) VALUES (?, ?)",
                    (list_id, contact_id),
                )
        if tags is not None:
            _replace_tags(c, contact_id, tags)

    _tx(run)
    return get_contact(contact_id)


def delete_contact(contact_id: int) -> None:
    def run(c: sqlite3.Connection) -> None:
        deleted = c.execute("DELETE FROM contacts WHERE id = ?", (contact_id,)).rowcount
        if not deleted:
            raise DbError("That person is no longer here.")

    _tx(run)


def import_contacts(text: str, list_id: int | None) -> dict:
    def run(c: sqlite3.Connection) -> dict:
        if list_id is not None:
            _ensure_lists(c, [list_id])
        created = 0
        updated = 0
        invalid: list[dict] = []
        rows = _parse_table(text)
        if not rows:
            raise DbError("That file has no people in it.")
        for index, row in enumerate(rows, start=1):
            phone = normalize_phone(row.get("phone", ""))
            if not phone:
                invalid.append({"line": index, "value": row.get("phone", "")})
                continue
            name = row.get("name", "").strip()
            notes = row.get("notes", "").strip()
            existing = c.execute("SELECT id, name, notes FROM contacts WHERE phone = ?", (phone,)).fetchone()
            if existing:
                next_name = name or existing["name"]
                next_notes = notes or existing["notes"]
                c.execute(
                    "UPDATE contacts SET name = ?, notes = ? WHERE id = ?",
                    (next_name, next_notes, existing["id"]),
                )
                contact_id = existing["id"]
                updated += 1
            else:
                c.execute(
                    "INSERT INTO contacts(name, phone, notes, opted_out, created_at) VALUES (?, ?, ?, 0, ?)",
                    (name, phone, notes, utcnow()),
                )
                contact_id = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                created += 1
            if list_id is not None:
                c.execute(
                    "INSERT OR IGNORE INTO list_members(list_id, contact_id) VALUES (?, ?)",
                    (list_id, contact_id),
                )
            for tag in _clean_tags(re.split(r"[,;|]", row.get("tags", ""))):
                c.execute(
                    "INSERT OR IGNORE INTO contact_tags(contact_id, tag) VALUES (?, ?)",
                    (contact_id, tag),
                )
        if created == 0 and updated == 0:
            raise DbError("No phone numbers found. Use a column named phone, or one number per line.")
        return {"created": created, "updated": updated, "invalid": invalid[:8], "invalid_count": len(invalid)}

    return _tx(run)


def _parse_table(text: str) -> list[dict]:
    import csv
    from io import StringIO

    sample = text.strip()
    if not sample:
        return []
    reader = csv.reader(StringIO(sample))
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        return []
    header = [_header_name(cell) for cell in rows[0]]
    if any(header):
        parsed = []
        for row in rows[1:]:
            item = {"name": "", "phone": "", "notes": "", "tags": ""}
            for key, value in zip(header, row):
                if not key:
                    continue
                if key == "first":
                    item["name"] = (value.strip() + " " + item["name"]).strip()
                elif key == "last":
                    item["name"] = (item["name"] + " " + value.strip()).strip()
                else:
                    item[key] = value.strip()
            parsed.append(item)
        return parsed
    people, _invalid = parse_people_blob(sample)
    return [{"name": person["name"], "phone": person["phone"], "notes": "", "tags": ""} for person in people]


def _header_name(cell: str) -> str:
    key = " ".join(cell.strip().lower().replace("_", " ").split())
    if key in {"phone", "mobile", "number", "cell", "phone number", "mobile number", "cell phone"}:
        return "phone"
    if key in {"name", "full name", "contact"}:
        return "name"
    if key in {"first", "first name", "firstname"}:
        return "first"
    if key in {"last", "last name", "lastname"}:
        return "last"
    if key in {"notes", "note"}:
        return "notes"
    if key in {"tags", "tag"}:
        return "tags"
    return ""


def list_lists() -> list[dict]:
    def run(c: sqlite3.Connection) -> list[dict]:
        rows = c.execute(
            """
            SELECT l.id, l.name, l.created_at,
              COUNT(m.contact_id) AS total,
              COALESCE(SUM(CASE WHEN c.opted_out = 0 THEN 1 ELSE 0 END), 0) AS reachable
            FROM lists l
            LEFT JOIN list_members m ON m.list_id = l.id
            LEFT JOIN contacts c ON c.id = m.contact_id
            GROUP BY l.id
            ORDER BY l.name COLLATE NOCASE
            """
        ).fetchall()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "created_at": row["created_at"],
                "total": row["total"],
                "reachable": row["reachable"],
            }
            for row in rows
        ]

    return _tx(run)


def create_list(name: str) -> dict:
    clean = " ".join(name.split())
    if not clean:
        raise DbError("Give the list a name.")

    def run(c: sqlite3.Connection) -> int:
        c.execute("INSERT INTO lists(name, created_at) VALUES (?, ?)", (clean, utcnow()))
        return c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

    list_id = _tx(run)
    return next(item for item in list_lists() if item["id"] == list_id)


def delete_list(list_id: int) -> None:
    def run(c: sqlite3.Connection) -> None:
        deleted = c.execute("DELETE FROM lists WHERE id = ?", (list_id,)).rowcount
        if not deleted:
            raise DbError("That list is already gone.")

    _tx(run)


def add_members(list_id: int, contact_ids: list[int]) -> None:
    def run(c: sqlite3.Connection) -> None:
        _ensure_lists(c, [list_id])
        for contact_id in contact_ids:
            if c.execute("SELECT 1 FROM contacts WHERE id = ?", (contact_id,)).fetchone():
                c.execute(
                    "INSERT OR IGNORE INTO list_members(list_id, contact_id) VALUES (?, ?)",
                    (list_id, contact_id),
                )

    _tx(run)


def remove_member(list_id: int, contact_id: int) -> None:
    def run(c: sqlite3.Connection) -> None:
        c.execute(
            "DELETE FROM list_members WHERE list_id = ? AND contact_id = ?",
            (list_id, contact_id),
        )

    _tx(run)


def _ensure_lists(c: sqlite3.Connection, list_ids: list[int]) -> None:
    if not list_ids:
        return
    marks = ",".join("?" for _ in list_ids)
    found = c.execute(f"SELECT COUNT(*) AS n FROM lists WHERE id IN ({marks})", list_ids).fetchone()["n"]
    if found != len(set(list_ids)):
        raise DbError("One of those lists no longer exists.")


def stats() -> dict:
    def run(c: sqlite3.Connection) -> dict:
        contacts = c.execute(
            """
            SELECT COUNT(*) AS total,
              COALESCE(SUM(opted_out = 0), 0) AS reachable,
              COALESCE(SUM(opted_out = 1), 0) AS opted_out
            FROM contacts
            """
        ).fetchone()
        sent = c.execute("SELECT COUNT(*) AS n FROM messages WHERE status = 'sent'").fetchone()["n"]
        campaigns = c.execute("SELECT COUNT(*) AS n FROM campaigns").fetchone()["n"]
        sending = c.execute("SELECT COUNT(*) AS n FROM campaigns WHERE status = 'sending'").fetchone()["n"]
        drafts = c.execute("SELECT COUNT(*) AS n FROM campaigns WHERE status = 'draft'").fetchone()["n"]
        lists = c.execute("SELECT COUNT(*) AS n FROM lists").fetchone()["n"]
        return {
            "contacts": contacts["total"],
            "reachable": contacts["reachable"],
            "opted_out": contacts["opted_out"],
            "lists": lists,
            "campaigns": campaigns,
            "sending": sending,
            "drafts": drafts,
            "sent": sent,
        }

    return _tx(run)


def get_settings() -> dict:
    def run(c: sqlite3.Connection) -> dict:
        return _settings(c)

    raw = _tx(run)
    password = raw.get("bulksms_password", "")
    return {
        "mode": raw.get("mode") if raw.get("mode") in {"demo", "live"} else "demo",
        "username": raw.get("bulksms_username", ""),
        "sender": raw.get("bulksms_sender", ""),
        "has_password": bool(password),
        "password_hint": f"••••{password[-4:]}" if len(password) >= 4 else ("saved" if password else ""),
        "ready": bool(raw.get("bulksms_username") and password),
        "provider": "bulksms",
    }


def _settings(c: sqlite3.Connection) -> dict:
    rows = c.execute("SELECT key, value FROM settings").fetchall()
    return {row["key"]: row["value"] for row in rows}


def save_settings(mode: str, username: str, password: str, sender: str, clear_password: bool) -> dict:
    if mode not in {"demo", "live"}:
        raise DbError("Choose demo or live sending.")
    clean_sender = sender.strip()
    if clean_sender and not re.fullmatch(r"[A-Za-z0-9]{1,11}", clean_sender):
        raise DbError("Sender ID can be up to 11 letters or numbers, with no spaces.")

    def run(c: sqlite3.Connection) -> None:
        current = _settings(c)
        next_password = "" if clear_password else (password.strip() or current.get("bulksms_password", ""))
        pairs = {
            "mode": mode,
            "bulksms_username": username.strip(),
            "bulksms_password": next_password,
            "bulksms_sender": clean_sender,
        }
        for key, value in pairs.items():
            c.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    _tx(run)
    return get_settings()


def settings_for_send() -> dict:
    def run(c: sqlite3.Connection) -> dict:
        return _settings(c)

    raw = _tx(run)
    return {
        "mode": raw.get("mode", "demo"),
        "username": raw.get("bulksms_username", ""),
        "password": raw.get("bulksms_password", ""),
        "sender": raw.get("bulksms_sender", ""),
    }


def preview(audience: str, list_id: int | None, paste: str, body: str) -> dict:
    people, meta = _tx(lambda c: _resolve(c, audience, list_id, paste, create=False))
    from .sms import segments

    sample = next((person for person in people if not person["opted_out"]), None)
    rendered = personalize(body, sample["name"], sample["phone"]) if sample else ""
    reachable = sum(1 for person in people if not person["opted_out"])
    skipped = len(people) - reachable
    hint = meta["hint"]
    if not hint and meta["invalid"]:
        hint = f"{meta['invalid']} line{'s' if meta['invalid'] != 1 else ''} will be ignored because they are not phone numbers."
    if not hint and people and reachable == 0:
        hint = "Everyone in this audience has opted out."
    if not hint and not people:
        hint = meta["empty_hint"]
    return {
        "recipients": reachable,
        "skipped": skipped,
        "invalid": meta["invalid"],
        "hint": hint,
        "sample": (
            {"name": sample["name"] or "there", "phone": sample["phone"], "body": rendered}
            if sample
            else None
        ),
        "segments": segments(rendered) if rendered else {"encoding": "GSM-7", "units": 0, "segments": 0, "limit": 1600},
        "audience_key": _audience_key(audience, list_id, paste),
    }


def create_campaign(name: str, body: str, audience: str, list_id: int | None, paste: str, consent: bool, send: bool) -> tuple[dict, bool]:
    clean_body = body.replace("\r\n", "\n").strip()
    if send and not clean_body:
        raise DbError("Write a message first.")
    if send and not consent:
        raise DbError("Confirm these people asked to receive this.")

    def run(c: sqlite3.Connection) -> tuple[int, bool, str]:
        people, meta = _resolve(c, audience, list_id, paste, create=True)
        reachable = [person for person in people if not person["opted_out"]]
        if send and not reachable:
            raise DbError(meta["hint"] or meta["empty_hint"] or "Nobody to message. Opted-out people are skipped.")
        if len(people) > MAX_RECIPIENTS:
            raise DbError(f"A single blast can include up to {MAX_RECIPIENTS} people. Split this one up.")
        if send:
            _require_live_ready(c)
        label = name.strip() or "Blast " + datetime.now().strftime("%b %d, %H:%M")
        now = utcnow()
        status = "sending" if send else "draft"
        c.execute(
            """
            INSERT INTO campaigns(
              name, body, audience, list_id, list_name, paste, status, created_at, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                label,
                clean_body,
                audience,
                list_id if audience == "list" else None,
                meta["list_name"],
                paste.strip() if audience == "paste" else "",
                status,
                now,
                now if send else None,
            ),
        )
        campaign_id = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        if send:
            _queue_messages(c, campaign_id, clean_body, people)
            _refresh_counts(c, campaign_id)
        hint = ""
        if meta["invalid"]:
            hint = f"{meta['invalid']} line{'s' if meta['invalid'] != 1 else ''} were ignored because they are not phone numbers."
        return campaign_id, send, hint

    campaign_id, should_launch, hint = _tx(run)
    campaign = get_campaign(campaign_id)
    campaign["hint"] = hint
    return campaign, should_launch


def send_campaign(campaign_id: int, consent: bool) -> tuple[dict, bool]:
    if not consent:
        raise DbError("Confirm these people asked to receive this.")

    def run(c: sqlite3.Connection) -> None:
        campaign = c.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if campaign is None:
            raise DbError("That blast is gone.")
        if campaign["status"] == "sending":
            raise DbError("That blast is already sending.")
        if campaign["status"] != "draft":
            raise DbError("That blast was already sent. Start a new one to message people again.")
        if not campaign["body"].strip():
            raise DbError("Write a message first.")
        people, meta = _resolve(
            c,
            campaign["audience"],
            campaign["list_id"],
            campaign["paste"],
            create=True,
        )
        reachable = [person for person in people if not person["opted_out"]]
        if not reachable:
            raise DbError(meta["hint"] or "Nobody to message. Opted-out people are skipped.")
        if len(people) > MAX_RECIPIENTS:
            raise DbError(f"A single blast can include up to {MAX_RECIPIENTS} people. Split this one up.")
        _require_live_ready(c)
        _queue_messages(c, campaign_id, campaign["body"], people)
        _refresh_counts(c, campaign_id)
        c.execute(
            "UPDATE campaigns SET status = 'sending', started_at = ?, cancel = 0, error = '' WHERE id = ?",
            (utcnow(), campaign_id),
        )

    _tx(run)
    return get_campaign(campaign_id), True


def list_campaigns() -> list[dict]:
    def run(c: sqlite3.Connection) -> list[dict]:
        rows = c.execute("SELECT * FROM campaigns ORDER BY id DESC").fetchall()
        return [_campaign_dict(row) for row in rows]

    return _tx(run)


def get_campaign(campaign_id: int) -> dict | None:
    def run(c: sqlite3.Connection) -> dict | None:
        row = c.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            return None
        messages = c.execute(
            "SELECT * FROM messages WHERE campaign_id = ? ORDER BY id",
            (campaign_id,),
        ).fetchall()
        campaign = _campaign_dict(row)
        campaign["messages"] = [_message_dict(message) for message in messages]
        return campaign

    return _tx(run)


def delete_campaign(campaign_id: int) -> None:
    def run(c: sqlite3.Connection) -> None:
        row = c.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise DbError("That blast is already gone.")
        if row["status"] == "sending":
            raise DbError("Cancel the blast before deleting it.")
        c.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))

    _tx(run)


def request_cancel(campaign_id: int) -> dict:
    def run(c: sqlite3.Connection) -> None:
        row = c.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise DbError("That blast is gone.")
        if row["status"] != "sending":
            raise DbError("That blast is not sending.")
        c.execute("UPDATE campaigns SET cancel = 1 WHERE id = ?", (campaign_id,))

    _tx(run)
    campaign = get_campaign(campaign_id)
    return campaign


def cancelled(campaign_id: int) -> bool:
    def run(c: sqlite3.Connection) -> bool:
        row = c.execute("SELECT cancel FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        return bool(row and row["cancel"])

    return _tx(run)


def queued_messages(campaign_id: int) -> list[dict]:
    def run(c: sqlite3.Connection) -> list[dict]:
        rows = c.execute(
            "SELECT * FROM messages WHERE campaign_id = ? AND status = 'queued' ORDER BY id",
            (campaign_id,),
        ).fetchall()
        return [_message_dict(row) for row in rows]

    return _tx(run)


def contact_opted_out(contact_id: int | None) -> bool:
    if not contact_id:
        return False

    def run(c: sqlite3.Connection) -> bool:
        row = c.execute("SELECT opted_out FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        return bool(row and row["opted_out"])

    return _tx(run)


def mark_message(message_id: int, status: str, error: str = "", provider_id: str = "") -> None:
    def run(c: sqlite3.Connection) -> None:
        c.execute(
            """
            UPDATE messages
            SET status = ?, error = ?, provider_id = CASE WHEN ? != '' THEN ? ELSE provider_id END, sent_at = ?
            WHERE id = ?
            """,
            (status, error[:500], provider_id, provider_id, utcnow(), message_id),
        )
        row = c.execute("SELECT campaign_id FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row:
            _refresh_counts(c, row["campaign_id"])

    _tx(run)


def cancel_remaining(campaign_id: int) -> None:
    def run(c: sqlite3.Connection) -> None:
        c.execute(
            """
            UPDATE messages
            SET status = 'cancelled', error = 'Cancelled', sent_at = ?
            WHERE campaign_id = ? AND status = 'queued'
            """,
            (utcnow(), campaign_id),
        )
        _refresh_counts(c, campaign_id)

    _tx(run)


def finish_campaign(campaign_id: int) -> None:
    def run(c: sqlite3.Connection) -> None:
        row = c.execute("SELECT status, cancel FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None or row["status"] != "sending":
            return
        _refresh_counts(c, campaign_id)
        counts = c.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if counts["cancel"] and counts["cancelled"]:
            status = "cancelled"
        elif counts["sent"] and counts["failed"]:
            status = "partial"
        elif counts["failed"] and not counts["sent"]:
            status = "failed"
        else:
            status = "sent"
        c.execute(
            "UPDATE campaigns SET status = ?, finished_at = ? WHERE id = ?",
            (status, utcnow(), campaign_id),
        )

    _tx(run)


def fail_campaign(campaign_id: int, error: str) -> None:
    def run(c: sqlite3.Connection) -> None:
        c.execute(
            """
            UPDATE messages
            SET status = 'failed', error = ?, sent_at = ?
            WHERE campaign_id = ? AND status = 'queued'
            """,
            (error[:500], utcnow(), campaign_id),
        )
        _refresh_counts(c, campaign_id)
        c.execute(
            """
            UPDATE campaigns
            SET status = 'failed', error = ?, finished_at = ?
            WHERE id = ? AND status = 'sending'
            """,
            (error[:500], utcnow(), campaign_id),
        )

    _tx(run)


def _require_live_ready(c: sqlite3.Connection) -> None:
    settings = _settings(c)
    if settings.get("mode") != "live":
        return
    if not (settings.get("bulksms_username") and settings.get("bulksms_password")):
        raise DbError("Add your BulkSMS username and password in Settings before a live blast.")


def _queue_messages(c: sqlite3.Connection, campaign_id: int, body: str, people: list[dict]) -> None:
    for person in people:
        rendered = personalize(body, person["name"], person["phone"])
        if person["opted_out"]:
            status, error = "skipped", "Opted out"
        elif len(rendered) > 1600:
            status, error = "failed", "Message is over the 1,600 character limit once the name is filled in."
        else:
            status, error = "queued", ""
        c.execute(
            """
            INSERT INTO messages(campaign_id, contact_id, phone, name, body, status, error)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (campaign_id, person["contact_id"], person["phone"], person["name"], rendered, status, error),
        )


def _refresh_counts(c: sqlite3.Connection, campaign_id: int) -> None:
    row = c.execute(
        """
        SELECT
          COUNT(*) AS total,
          COALESCE(SUM(status = 'sent'), 0) AS sent,
          COALESCE(SUM(status = 'failed'), 0) AS failed,
          COALESCE(SUM(status = 'skipped'), 0) AS skipped,
          COALESCE(SUM(status = 'cancelled'), 0) AS cancelled
        FROM messages
        WHERE campaign_id = ?
        """,
        (campaign_id,),
    ).fetchone()
    c.execute(
        """
        UPDATE campaigns
        SET total = ?, sent = ?, failed = ?, skipped = ?, cancelled = ?
        WHERE id = ?
        """,
        (row["total"], row["sent"], row["failed"], row["skipped"], row["cancelled"], campaign_id),
    )


def _resolve(c: sqlite3.Connection, audience: str, list_id: int | None, paste: str, create: bool) -> tuple[list[dict], dict]:
    if audience not in {"all", "list", "paste"}:
        raise DbError("Choose who should receive this.")
    meta = {"hint": "", "empty_hint": "Nobody to message yet.", "invalid": 0, "list_name": ""}
    people: list[dict] = []
    if audience == "all":
        rows = c.execute("SELECT * FROM contacts ORDER BY name COLLATE NOCASE").fetchall()
        people = [_person_from_row(row) for row in rows]
        meta["empty_hint"] = "Add people before sending a blast to everyone."
        meta["list_name"] = "Everyone"
    elif audience == "list":
        if not list_id:
            meta["hint"] = "Choose a list."
            return [], meta
        listed = c.execute("SELECT name FROM lists WHERE id = ?", (list_id,)).fetchone()
        if listed is None:
            raise DbError("That list is gone.")
        meta["list_name"] = listed["name"]
        rows = c.execute(
            """
            SELECT c.* FROM contacts c
            JOIN list_members m ON m.contact_id = c.id
            WHERE m.list_id = ?
            ORDER BY c.name COLLATE NOCASE
            """,
            (list_id,),
        ).fetchall()
        people = [_person_from_row(row) for row in rows]
        meta["empty_hint"] = "That list has nobody in it yet."
    else:
        parsed, invalid = parse_people_blob(paste)
        meta["invalid"] = invalid
        meta["list_name"] = "Pasted numbers"
        meta["empty_hint"] = "Paste at least one phone number."
        if invalid and not parsed:
            meta["hint"] = "Those lines are not phone numbers."
        for item in parsed:
            existing = c.execute("SELECT * FROM contacts WHERE phone = ?", (item["phone"],)).fetchone()
            if existing:
                name = existing["name"] or item["name"]
                if create and item["name"] and not existing["name"]:
                    c.execute("UPDATE contacts SET name = ? WHERE id = ?", (item["name"], existing["id"]))
                    name = item["name"]
                person = _person_from_row(existing)
                person["name"] = name
                people.append(person)
            elif create:
                c.execute(
                    "INSERT INTO contacts(name, phone, notes, opted_out, created_at) VALUES (?, ?, '', 0, ?)",
                    (item["name"], item["phone"], utcnow()),
                )
                contact_id = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                people.append(
                    {"contact_id": contact_id, "name": item["name"], "phone": item["phone"], "opted_out": False}
                )
            else:
                people.append(
                    {"contact_id": None, "name": item["name"], "phone": item["phone"], "opted_out": False}
                )
    deduped: list[dict] = []
    seen: set[str] = set()
    for person in people:
        if person["phone"] in seen:
            continue
        seen.add(person["phone"])
        deduped.append(person)
    return deduped, meta


def _person_from_row(row: sqlite3.Row) -> dict:
    return {
        "contact_id": row["id"],
        "name": row["name"],
        "phone": row["phone"],
        "opted_out": bool(row["opted_out"]),
    }


def _audience_key(audience: str, list_id: int | None, paste: str) -> str:
    return "|".join([audience, str(list_id or ""), paste.strip()])


def _campaign_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "body": row["body"],
        "audience": row["audience"],
        "list_id": row["list_id"],
        "list_name": row["list_name"],
        "paste": row["paste"],
        "status": row["status"],
        "cancel": bool(row["cancel"]),
        "total": row["total"],
        "sent": row["sent"],
        "failed": row["failed"],
        "skipped": row["skipped"],
        "cancelled": row["cancelled"],
        "error": row["error"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def _message_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "contact_id": row["contact_id"],
        "phone": row["phone"],
        "name": row["name"],
        "body": row["body"],
        "status": row["status"],
        "error": row["error"],
        "provider_id": row["provider_id"],
        "sent_at": row["sent_at"],
    }
