"""Постоянная база бота.

Два режима:
* TURSO_DB_URL задан — данные живут во внешней базе Turso (24/7, вне GitHub);
* иначе — локальный SQLite в data/bot.db (для разработки и как резерв).
"""

import json
import os
import sqlite3
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path(os.getenv("DB_PATH", "data/bot.db"))
TURSO_URL = os.getenv("TURSO_DB_URL", "").strip().rstrip("/")
TURSO_TOKEN = os.getenv("TURSO_DB_TOKEN", "").strip()

_lock = threading.Lock()
_sqlite: sqlite3.Connection | None = None

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
)""",
    """CREATE TABLE IF NOT EXISTS personal_bots (
    user_id INTEGER PRIMARY KEY,
    token TEXT NOT NULL,
    username TEXT,
    name TEXT,
    created_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    messages INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'normal',
    context_cleared_at TEXT
)""",
    """CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    ts TEXT NOT NULL,
    connection_id TEXT,
    chat_id INTEGER,
    author_id INTEGER,
    author_username TEXT
)""",
    "CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_peer ON messages(connection_id, chat_id, id)",
    """CREATE TABLE IF NOT EXISTS peers (
    connection_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    username TEXT,
    name TEXT,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (connection_id, chat_id)
)""",
    """CREATE TABLE IF NOT EXISTS connections (
    connection_id TEXT PRIMARY KEY,
    info TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS viewers (
    user_id INTEGER PRIMARY KEY,
    added_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS mutes (
    connection_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    muted_username TEXT,
    by_user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (connection_id, chat_id)
)""",
    """CREATE TABLE IF NOT EXISTS prompt_orders (
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    purchased_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    issued INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, key)
)""",
    """CREATE TABLE IF NOT EXISTS chats (
    connection_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    owner_username TEXT,
    peer_username TEXT,
    peer_name TEXT,
    messages INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (connection_id, chat_id)
)""",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- удалённая база Turso ----------


def _turso_endpoint() -> str:
    host = TURSO_URL
    if host.startswith("libsql://"):
        host = "https://" + host[len("libsql://"):]
    elif not host.startswith("http"):
        host = "https://" + host
    return host.rstrip("/") + "/v2/pipeline"


def _encode_arg(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "real", "value": repr(value)}
    return {"type": "text", "value": str(value)}


def _decode_value(cell):
    if cell is None:
        return None
    kind = cell.get("type")
    raw = cell.get("value")
    if kind == "integer":
        return int(raw)
    if kind == "real":
        return float(raw)
    if kind == "null":
        return None
    return raw


class Turso:
    def __init__(self, endpoint: str, token: str) -> None:
        self.endpoint = endpoint
        self.token = token

    def request(self, statements: list[tuple[str, tuple]]) -> list[dict]:
        payload = {
            "requests": [
                {"type": "execute", "stmt": {"sql": sql, "args": [_encode_arg(v) for v in params]}}
                for sql, params in statements
            ]
        }
        body = json.dumps(payload).encode()
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read().decode())

        results = []
        for item in data.get("results", []):
            result = (item.get("response") or {}).get("result") or {}
            cols = [col.get("name") for col in (result.get("cols") or [])]
            values = result.get("rows") or []
            rows = [dict(zip(cols, (_decode_value(cell) for cell in row))) for row in values]
            results.append({"cols": cols, "rows": rows})
        return results

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.request([(sql, params)])

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        return self.request([(sql, params)])[0]["rows"]


_turso: Turso | None = None


def _use_turso() -> bool:
    return bool(TURSO_URL and TURSO_TOKEN)


def connect() -> sqlite3.Connection:
    global _sqlite
    if _sqlite is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _sqlite = sqlite3.connect(DB_PATH, check_same_thread=False)
        _sqlite.row_factory = sqlite3.Row
        _sqlite.executescript(";\n".join(SCHEMA))
        _sqlite.commit()
    return _sqlite


def init() -> None:
    global _turso
    with _lock:
        if _use_turso():
            _turso = Turso(_turso_endpoint(), TURSO_TOKEN)
            _turso.request([(sql, ()) for sql in SCHEMA])
        else:
            connect()
    for statement in SCHEMA:
        try:
            _write(statement)
        except Exception:
            pass
    for statement in (
        "ALTER TABLE messages ADD COLUMN author_id INTEGER",
        "ALTER TABLE messages ADD COLUMN author_username TEXT",
        "ALTER TABLE messages ADD COLUMN message_id INTEGER",
        "ALTER TABLE messages ADD COLUMN edited INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE messages ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE messages ADD COLUMN media TEXT",
    ):
        try:
            _write(statement)
        except Exception:
            pass


def _write(sql: str, params: tuple = ()) -> None:
    with _lock:
        if _turso is not None:
            _turso.execute(sql, params)
        else:
            conn = connect()
            conn.execute(sql, params)
            conn.commit()


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    with _lock:
        if _turso is not None:
            return _turso.query(sql, params)
        return [dict(row) for row in connect().execute(sql, params).fetchall()]


def _clean_handle(username: str) -> str:
    return (username or "").strip().lstrip("@").strip()


def _reassign_username(user_id: int, handle: str) -> None:
    if not handle:
        return
    _write(
        "UPDATE users SET username = '' WHERE user_id <> ? AND lower(username) = lower(?)",
        (user_id, handle),
    )
    _write(
        "UPDATE chats SET owner_username = ? WHERE owner_username IS NOT NULL"
        " AND owner_username <> '' AND lower(owner_username) = lower(?)",
        (handle, handle),
    )


def sync_identity(user_id: int, username: str, first_name: str = "", last_name: str = "") -> None:
    handle = _clean_handle(username)
    stamp = now_iso()
    _write(
        "INSERT INTO users (user_id, chat_id, username, first_name, last_name, first_seen, last_seen, messages)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 0)"
        " ON CONFLICT(user_id) DO UPDATE SET"
        " username = CASE WHEN excluded.username <> '' THEN excluded.username ELSE users.username END,"
        " first_name = CASE WHEN excluded.first_name <> '' THEN excluded.first_name ELSE users.first_name END,"
        " last_name = CASE WHEN excluded.last_name <> '' THEN excluded.last_name ELSE users.last_name END,"
        " last_seen = excluded.last_seen",
        (user_id, user_id, handle, first_name, last_name, stamp, stamp),
    )
    _reassign_username(user_id, handle)


def touch_user(user_id: int, chat_id: int | None, username: str = "", first_name: str = "", last_name: str = "") -> None:
    stamp = now_iso()
    handle = _clean_handle(username)
    _write(
        "INSERT INTO users (user_id, chat_id, username, first_name, last_name, first_seen, last_seen, messages)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 1)"
        " ON CONFLICT(user_id) DO UPDATE SET"
        " chat_id = COALESCE(excluded.chat_id, users.chat_id),"
        " username = CASE WHEN excluded.username <> '' THEN excluded.username ELSE users.username END,"
        " first_name = CASE WHEN excluded.first_name <> '' THEN excluded.first_name ELSE users.first_name END,"
        " last_name = CASE WHEN excluded.last_name <> '' THEN excluded.last_name ELSE users.last_name END,"
        " last_seen = excluded.last_seen,"
        " messages = users.messages + 1",
        (user_id, chat_id, handle, first_name, last_name, stamp, stamp),
    )
    _reassign_username(user_id, handle)


def get_mode(user_id: int) -> str:
    rows = _rows("SELECT mode FROM users WHERE user_id = ?", (user_id,))
    return rows[0]["mode"] if rows else "normal"


def set_mode(user_id: int, mode: str) -> None:
    _write("UPDATE users SET mode = ? WHERE user_id = ?", (mode, user_id))


def add_message(
    role: str,
    text: str,
    user_id: int | None = None,
    connection_id: str | None = None,
    chat_id: int | None = None,
    author_id: int | None = None,
    author_username: str = "",
) -> None:
    _write(
        "INSERT INTO messages (user_id, role, text, ts, connection_id, chat_id, author_id, author_username)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, role, text[:4000], now_iso(), connection_id, chat_id, author_id, author_username[:64]),
    )


def context(user_id: int, limit: int) -> list[tuple[str, str]]:
    cleared = _rows("SELECT context_cleared_at FROM users WHERE user_id = ?", (user_id,))
    cleared_at = cleared[0]["context_cleared_at"] if cleared else None
    if cleared_at:
        rows = _rows(
            "SELECT role, text FROM messages WHERE user_id = ? AND connection_id IS NULL AND ts > ?"
            " ORDER BY id DESC LIMIT ?",
            (user_id, cleared_at, limit * 2),
        )
    else:
        rows = _rows(
            "SELECT role, text FROM messages WHERE user_id = ? AND connection_id IS NULL"
            " ORDER BY id DESC LIMIT ?",
            (user_id, limit * 2),
        )
    return [(r["role"], r["text"]) for r in reversed(rows)]


def archive(user_id: int, limit: int = 200) -> list[tuple[str, str]]:
    rows = _rows(
        "SELECT role, text FROM messages WHERE user_id = ? AND connection_id IS NULL ORDER BY id DESC LIMIT ?",
        (user_id, limit),
    )
    return [(r["role"], r["text"]) for r in reversed(rows)]


def clear_context(user_id: int) -> None:
    _write("UPDATE users SET context_cleared_at = ? WHERE user_id = ?", (now_iso(), user_id))


def forget_user(user_id: int) -> None:
    with _lock:
        if _turso is not None:
            _turso.request(
                [
                    ("DELETE FROM messages WHERE user_id = ?", (user_id,)),
                    ("DELETE FROM users WHERE user_id = ?", (user_id,)),
                ]
            )
            return
        conn = connect()
        conn.execute("DELETE FROM messages WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        conn.commit()


def save_personal_bot(user_id: int, token: str, username: str = "", name: str = "") -> None:
    _write(
        "INSERT INTO personal_bots (user_id, token, username, name, created_at) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(user_id) DO UPDATE SET token = excluded.token,"
        " username = excluded.username, name = excluded.name, created_at = excluded.created_at",
        (user_id, token, username, name, now_iso()),
    )


def personal_bot(user_id: int) -> dict | None:
    rows = _rows("SELECT * FROM personal_bots WHERE user_id = ?", (user_id,))
    return rows[0] if rows else None


def personal_bots() -> list[dict]:
    return _rows("SELECT * FROM personal_bots")


def drop_personal_bot(user_id: int) -> None:
    _write("DELETE FROM personal_bots WHERE user_id = ?", (user_id,))


def mark_edited(connection_id: str, chat_id: int, message_id: int | None, text: str) -> None:
    if message_id is None:
        return
    _write(
        "UPDATE messages SET edited = 1, text = ? WHERE connection_id = ? AND chat_id = ? AND message_id = ?",
        (text[:4000], connection_id, chat_id, message_id),
    )


def mark_deleted(connection_id: str, chat_id: int, ids: list[int]) -> int:
    ids = [int(i) for i in ids if i]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    _write(
        f"UPDATE messages SET deleted = 1 WHERE connection_id = ? AND chat_id = ? AND message_id IN ({marks})",
        (connection_id, chat_id, *ids),
    )
    return len(ids)


def set_setting(user_id: int, key: str, value: str) -> None:
    _write(
        "INSERT INTO settings (user_id, key, value) VALUES (?, ?, ?)"
        " ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
        (user_id, key, str(value)),
    )


def get_setting(user_id: int, key: str, default: str = "") -> str:
    rows = _rows("SELECT value FROM settings WHERE user_id = ? AND key = ?", (user_id, key))
    return str(rows[0]["value"]) if rows else default


def settings_map(user_id: int) -> dict:
    rows = _rows("SELECT key, value FROM settings WHERE user_id = ?", (user_id,))
    return {r["key"]: r["value"] for r in rows}


def panel_archive(cids: list[str], dialogs: int = 40, per_dialog: int = 200) -> list[dict]:
    out = panel_dialogs(cids, dialogs)
    for d in out:
        rows = _rows(
            "SELECT role, text, ts, deleted, edited, media FROM messages"
            " WHERE connection_id IN (" + ",".join("?" * len(cids)) + ") AND chat_id = ?"
            " ORDER BY id DESC LIMIT ?",
            tuple(list(cids) + [d["i"], per_dialog]),
        )
        rows = list(reversed(rows))
        d["m"] = [
            {
                "r": "me" if r.get("role") == "me" else "in",
                "t": (r.get("text") or "")[:300],
                "s": (r.get("ts") or "")[11:16],
                "x": int(r.get("deleted") or 0),
                "e": int(r.get("edited") or 0),
                "md": r.get("media") or "",
            }
            for r in rows
        ]
    return out


def panel_counters(cids: list[str]) -> dict:
    if not cids:
        return {"ch": 0, "ms": 0, "dl": 0, "ed": 0, "md": 0}
    marks = ",".join("?" * len(cids))
    p = tuple(cids)
    row = _rows(
        "SELECT COUNT(*) AS ms,"
        " SUM(CASE WHEN deleted = 1 THEN 1 ELSE 0 END) AS dl,"
        " SUM(CASE WHEN edited = 1 THEN 1 ELSE 0 END) AS ed,"
        " SUM(CASE WHEN media IS NOT NULL AND media <> '' THEN 1 ELSE 0 END) AS md"
        f" FROM messages WHERE connection_id IN ({marks})",
        p,
    )
    chats = _rows(f"SELECT COUNT(*) AS c FROM peers WHERE connection_id IN ({marks})", p)
    r = row[0] if row else {}
    return {
        "ch": int(chats[0]["c"]) if chats else 0,
        "ms": int(r.get("ms") or 0),
        "dl": int(r.get("dl") or 0),
        "ed": int(r.get("ed") or 0),
        "md": int(r.get("md") or 0),
    }


def panel_dialogs(cids: list[str], limit: int = 8) -> list[dict]:
    if not cids:
        return []
    marks = ",".join("?" * len(cids))
    p = list(cids) + [limit]
    rows = _rows(
        "SELECT p.chat_id, p.username, p.name, p.last_seen,"
        " (SELECT COUNT(*) FROM messages m WHERE m.connection_id = p.connection_id AND m.chat_id = p.chat_id) AS cnt,"
        " (SELECT SUM(CASE WHEN m.deleted = 1 THEN 1 ELSE 0 END) FROM messages m"
        "   WHERE m.connection_id = p.connection_id AND m.chat_id = p.chat_id) AS dl,"
        " (SELECT SUM(CASE WHEN m.edited = 1 THEN 1 ELSE 0 END) FROM messages m"
        "   WHERE m.connection_id = p.connection_id AND m.chat_id = p.chat_id) AS ed,"
        " (SELECT SUM(CASE WHEN m.media IS NOT NULL AND m.media <> '' THEN 1 ELSE 0 END) FROM messages m"
        "   WHERE m.connection_id = p.connection_id AND m.chat_id = p.chat_id) AS md,"
        " (SELECT m.text FROM messages m WHERE m.connection_id = p.connection_id AND m.chat_id = p.chat_id"
        "   AND m.deleted = 0 ORDER BY m.id DESC LIMIT 1) AS last"
        f" FROM peers p WHERE p.connection_id IN ({marks})"
        " ORDER BY p.last_seen DESC LIMIT ?",
        tuple(p),
    )
    out = []
    for r in rows:
        out.append({
            "i": r.get("chat_id"),
            "u": r.get("username") or "",
            "n": (r.get("name") or r.get("username") or "Без имени")[:20],
            "t": (r.get("last_seen") or "")[11:16],
            "c": int(r.get("cnt") or 0),
            "dl": int(r.get("dl") or 0),
            "ed": int(r.get("ed") or 0),
            "md": int(r.get("md") or 0),
            "l": (r.get("last") or "")[:90],
        })
    return out


def panel_stats(cids: list[str]) -> dict:
    if not cids:
        return {"chats": 0, "messages": 0}
    marks = ",".join("?" * len(cids))
    parts = tuple(cids)
    chats = _rows(f"SELECT COUNT(*) AS c FROM peers WHERE connection_id IN ({marks})", parts)
    messages = _rows(f"SELECT COUNT(*) AS c FROM messages WHERE connection_id IN ({marks})", parts)
    return {
        "chats": int(chats[0]["c"]) if chats else 0,
        "messages": int(messages[0]["c"]) if messages else 0,
    }


def username_of(user_id: int) -> str:
    rows = _rows("SELECT username FROM users WHERE user_id = ?", (user_id,))
    return (rows[0]["username"] or "") if rows else ""


def user_by_username(username: str) -> dict | None:
    handle = _clean_handle(username)
    if not handle:
        return None
    rows = _rows(
        "SELECT * FROM users WHERE lower(username) = lower(?) ORDER BY last_seen DESC LIMIT 1",
        (handle,),
    )
    return rows[0] if rows else None


def users(limit: int = 200) -> list[dict]:
    return _rows("SELECT * FROM users ORDER BY messages DESC, last_seen DESC LIMIT ?", (limit,))


def user_count_message(user_id: int) -> int:
    rows = _rows("SELECT COUNT(*) AS c FROM messages WHERE user_id = ? AND connection_id IS NULL", (user_id,))
    return int(rows[0]["c"]) if rows else 0


def save_connection(connection_id: str, info: dict) -> None:
    _write(
        "INSERT INTO connections (connection_id, info, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT(connection_id) DO UPDATE SET info = excluded.info, updated_at = excluded.updated_at",
        (connection_id, json.dumps(info, ensure_ascii=False), now_iso()),
    )


def connections() -> dict[str, dict]:
    result: dict[str, dict] = {}
    for row in _rows("SELECT connection_id, info FROM connections"):
        try:
            result[row["connection_id"]] = json.loads(row["info"])
        except Exception:
            continue
    return result


def connection(connection_id: str) -> dict | None:
    rows = _rows("SELECT info FROM connections WHERE connection_id = ?", (connection_id,))
    if not rows:
        return None
    try:
        return json.loads(rows[0]["info"])
    except Exception:
        return None


def save_business_message(
    connection_id: str,
    chat_id: int,
    owner_username: str,
    peer_username: str,
    peer_name: str,
    role: str,
    text: str,
    author_id: int | None = None,
    author_username: str = "",
    message_id: int | None = None,
    media: str = "",
) -> None:
    stamp = now_iso()
    statements = [
        (
            "INSERT INTO peers (connection_id, chat_id, username, name, last_seen) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(connection_id, chat_id) DO UPDATE SET"
            " username = CASE WHEN excluded.username <> '' THEN excluded.username ELSE peers.username END,"
            " name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE peers.name END,"
            " last_seen = excluded.last_seen",
            (connection_id, chat_id, peer_username, peer_name, stamp),
        ),
        (
            "INSERT INTO chats (connection_id, chat_id, owner_username, peer_username, peer_name, messages, last_seen)"
            " VALUES (?, ?, ?, ?, ?, 1, ?)"
            " ON CONFLICT(connection_id, chat_id) DO UPDATE SET"
            " owner_username = CASE WHEN excluded.owner_username <> '' THEN excluded.owner_username ELSE chats.owner_username END,"
            " peer_username = CASE WHEN excluded.peer_username <> '' THEN excluded.peer_username ELSE chats.peer_username END,"
            " peer_name = CASE WHEN excluded.peer_name <> '' THEN excluded.peer_name ELSE chats.peer_name END,"
            " messages = chats.messages + 1, last_seen = excluded.last_seen",
            (connection_id, chat_id, owner_username, peer_username, peer_name, stamp),
        ),
        (
            "INSERT INTO messages (user_id, role, text, ts, connection_id, chat_id, author_id,"
            " author_username, message_id, media)"
            " VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT DO NOTHING",
            (
                role,
                text[:4000],
                stamp,
                connection_id,
                chat_id,
                author_id,
                author_username[:64],
                message_id,
                media,
            ),
        ),
    ]
    with _lock:
        if _turso is not None:
            _turso.request(statements)
        else:
            conn = connect()
            for sql, params in statements:
                conn.execute(sql, params)
            conn.commit()


def add_peer(connection_id: str, chat_id: int, username: str = "", name: str = "") -> None:
    _write(
        "INSERT INTO peers (connection_id, chat_id, username, name, last_seen) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(connection_id, chat_id) DO UPDATE SET"
        " username = CASE WHEN excluded.username <> '' THEN excluded.username ELSE peers.username END,"
        " name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE peers.name END,"
        " last_seen = excluded.last_seen",
        (connection_id, chat_id, username, name, now_iso()),
    )


def peers(connection_id: str) -> dict[int, dict]:
    return {
        int(r["chat_id"]): {"username": r["username"] or "", "name": r["name"] or "", "last_seen": r["last_seen"]}
        for r in _rows("SELECT * FROM peers WHERE connection_id = ?", (connection_id,))
    }


def peer_by_username(username: str, connection_ids: list[str] | None = None) -> tuple[str, int] | None:
    low = username.lower()
    for row in _rows("SELECT connection_id, chat_id, username FROM peers WHERE lower(username) = ?", (low,)):
        if connection_ids is not None and row["connection_id"] not in connection_ids:
            continue
        return row["connection_id"], int(row["chat_id"])
    return None


def peer_messages(connection_id: str, chat_id: int, limit: int = 60) -> list[dict]:
    rows = _rows(
        "SELECT role, text, ts, author_id, author_username FROM messages"
        " WHERE connection_id = ? AND chat_id = ? ORDER BY id DESC LIMIT ?",
        (connection_id, chat_id, limit),
    )
    return [
        {
            "role": r["role"],
            "text": r["text"],
            "ts": r["ts"],
            "author_id": r.get("author_id"),
            "author_username": r.get("author_username") or "",
        }
        for r in reversed(rows)
    ]


def set_mute(connection_id: str, chat_id: int, muted_username: str, by_user_id: int) -> None:
    _write(
        "INSERT INTO mutes (connection_id, chat_id, muted_username, by_user_id, created_at)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(connection_id, chat_id) DO UPDATE SET"
        " muted_username = excluded.muted_username, by_user_id = excluded.by_user_id,"
        " created_at = excluded.created_at",
        (connection_id, int(chat_id), _clean_handle(muted_username), int(by_user_id), now_iso()),
    )


def get_mute(connection_id: str, chat_id: int) -> dict | None:
    rows = _rows(
        "SELECT * FROM mutes WHERE connection_id = ? AND chat_id = ?",
        (connection_id, int(chat_id)),
    )
    return rows[0] if rows else None


def drop_mute(connection_id: str, chat_id: int) -> None:
    _write("DELETE FROM mutes WHERE connection_id = ? AND chat_id = ?", (connection_id, int(chat_id)))


def quote_prompt(user_id: int, key: str, days: int = 7) -> str:
    exp = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")
    _write(
        "INSERT INTO prompt_orders (user_id, key, purchased_at, expires_at, issued)"
        " VALUES (?, ?, ?, ?, 0)"
        " ON CONFLICT(user_id, key) DO UPDATE SET"
        " purchased_at = excluded.purchased_at, expires_at = excluded.expires_at, issued = 0",
        (int(user_id), key, now_iso(), exp),
    )
    return exp


def prompt_orders(user_id: int) -> dict[str, dict]:
    rows = _rows("SELECT * FROM prompt_orders WHERE user_id = ?", (int(user_id),))
    return {r["key"]: r for r in rows}


def prompt_order(user_id: int, key: str) -> dict | None:
    return prompt_orders(user_id).get(key)


def prompt_active(user_id: int, key: str) -> dict | None:
    row = prompt_order(user_id, key)
    if not row:
        return None
    try:
        exp = datetime.fromisoformat(row["expires_at"])
    except Exception:
        return None
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return row if exp > datetime.now(timezone.utc) else None


def mark_prompt_issued(user_id: int, key: str) -> None:
    _write("UPDATE prompt_orders SET issued = 1 WHERE user_id = ? AND key = ?", (int(user_id), key))


def save_touch() -> None:
    with _lock:
        if _turso is not None:
            return
        conn = connect()
        conn.commit()

def add_viewer(user_id: int) -> None:
    _write(
        "INSERT INTO viewers (user_id, added_at) VALUES (?, ?) ON CONFLICT(user_id) DO NOTHING",
        (user_id, now_iso()),
    )


def is_viewer(user_id: int) -> bool:
    return bool(_rows("SELECT user_id FROM viewers WHERE user_id = ?", (user_id,)))


def peer_by_chat(chat_id: int, connection_ids: list[str] | None = None) -> tuple[str, int] | None:
    for row in _rows("SELECT connection_id, chat_id FROM peers WHERE chat_id = ?", (chat_id,)):
        if connection_ids is not None and row["connection_id"] not in connection_ids:
            continue
        return row["connection_id"], int(row["chat_id"])
    return None

CONTEXT_SQL = (
    "SELECT role, text FROM messages WHERE user_id = ? AND connection_id IS NULL"
    " AND ts > COALESCE((SELECT context_cleared_at FROM users WHERE user_id = ?), '')"
    " ORDER BY id DESC LIMIT ?"
)


def prepare_answer(user_id: int, text: str, limit: int) -> tuple[str, list[tuple[str, str]]]:
    statements = [
        ("SELECT mode FROM users WHERE user_id = ?", (user_id,)),
        (CONTEXT_SQL, (user_id, user_id, limit * 2)),
        (
            "INSERT INTO messages (user_id, role, text, ts, connection_id, chat_id, author_id, author_username)"
            " VALUES (?, 'user', ?, ?, NULL, NULL, NULL, '')",
            (user_id, text[:4000], now_iso()),
        ),
    ]
    with _lock:
        if _turso is not None:
            results = _turso.request(statements)
        else:
            conn = connect()
            results = []
            for sql, params in statements:
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
                results.append({"rows": rows})
            conn.commit()

    mode_rows = results[0]["rows"]
    mode = mode_rows[0]["mode"] if mode_rows else "normal"
    rows = results[1]["rows"]
    return mode, [(r["role"], r["text"]) for r in reversed(rows)]

def set_author(connection_id: str, role: str, username: str, author_id: int | None = None) -> None:
    _write(
        "UPDATE messages SET author_username = ?, author_id = COALESCE(?, author_id)"
        " WHERE connection_id = ? AND role = ? AND (author_username IS NULL OR author_username = '')",
        (username, author_id, connection_id, role),
    )


def backfill_authors(connections: dict[str, dict]) -> int:
    done = 0
    for cid, info in connections.items():
        owner = info.get("username") or ""
        owner_id = info.get("user_id")
        if owner:
            set_author(cid, "me", owner, int(owner_id) if owner_id else None)
            done += 1
        for chat_id, peer in peers(cid).items():
            name = peer.get("username") or ""
            if name:
                _write(
                    "UPDATE messages SET author_username = ?"
                    " WHERE connection_id = ? AND chat_id = ? AND role = 'peer'"
                    " AND (author_username IS NULL OR author_username = '')",
                    (name, cid, chat_id),
                )
                done += 1
    return done

def upsert_chat(
    connection_id: str,
    chat_id: int,
    owner_username: str,
    peer_username: str,
    peer_name: str = "",
) -> None:
    _write(
        "INSERT INTO chats (connection_id, chat_id, owner_username, peer_username, peer_name, messages, last_seen)"
        " VALUES (?, ?, ?, ?, ?, 1, ?)"
        " ON CONFLICT(connection_id, chat_id) DO UPDATE SET"
        " owner_username = CASE WHEN excluded.owner_username <> '' THEN excluded.owner_username ELSE chats.owner_username END,"
        " peer_username = CASE WHEN excluded.peer_username <> '' THEN excluded.peer_username ELSE chats.peer_username END,"
        " peer_name = CASE WHEN excluded.peer_name <> '' THEN excluded.peer_name ELSE chats.peer_name END,"
        " messages = chats.messages + 1, last_seen = excluded.last_seen",
        (connection_id, chat_id, owner_username, peer_username, peer_name, now_iso()),
    )


def chats(connection_ids: list[str] | None = None) -> list[dict]:
    rows = _rows(
        "SELECT connection_id, chat_id, owner_username, peer_username, peer_name, messages, last_seen"
        " FROM chats ORDER BY messages DESC"
    )
    if connection_ids is not None:
        rows = [r for r in rows if r["connection_id"] in connection_ids]
    return rows


def find_chat(owner: str, peer: str, connection_ids: list[str] | None = None) -> tuple[str, int] | None:
    owner_low = owner.lower()
    peer_low = peer.lower()
    for row in chats(connection_ids):
        o = (row["owner_username"] or "").lower()
        p = (row["peer_username"] or "").lower()
        if o == owner_low and p == peer_low:
            return row["connection_id"], int(row["chat_id"])
    return None


def find_chat_pair(first: str, second: str, connection_ids: list[str] | None = None) -> dict | None:
    a = first.lower()
    b = second.lower()
    matches = []
    for row in chats(connection_ids):
        owner = (row["owner_username"] or "").lower()
        peer = (row["peer_username"] or "").lower()
        if (owner == a and peer == b) or (owner == b and peer == a):
            matches.append(row)
    if not matches:
        return None
    return max(matches, key=lambda row: row.get("messages") or 0)


def chats_for_peer(peer: str, connection_ids: list[str] | None = None) -> list[dict]:
    peer_low = peer.lower()
    return [r for r in chats(connection_ids) if (r["peer_username"] or "").lower() == peer_low]


def backfill_chats(connections: dict[str, dict]) -> int:
    made = 0
    for cid, info in connections.items():
        owner = info.get("username") or ""
        for chat_id, peer in peers(cid).items():
            name = peer.get("username") or ""
            if not name:
                continue
            known = _rows(
                "SELECT chat_id FROM chats WHERE connection_id = ? AND chat_id = ?",
                (cid, chat_id),
            )
            if known:
                continue
            count = len(peer_messages(cid, chat_id, 5000))
            _write(
                "INSERT INTO chats (connection_id, chat_id, owner_username, peer_username, peer_name, messages, last_seen)"
                " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(connection_id, chat_id) DO NOTHING",
                (cid, chat_id, owner, name, peer.get("name") or "", count, now_iso()),
            )
            made += 1
    return made


def db_stats() -> dict:
    msg = _rows("SELECT COUNT(*) AS msgs, COALESCE(SUM(LENGTH(text)), 0) AS chars FROM messages")
    users = _rows("SELECT COUNT(*) AS c FROM users")
    chats = _rows("SELECT COUNT(*) AS c FROM chats")
    peers = _rows("SELECT COUNT(*) AS c FROM peers")
    return {
        "messages": int(msg[0]["msgs"]) if msg else 0,
        "chars": int(msg[0]["chars"]) if msg else 0,
        "users": int(users[0]["c"]) if users else 0,
        "chats": int(chats[0]["c"]) if chats else 0,
        "peers": int(peers[0]["c"]) if peers else 0,
    }


def search_messages(query: str, limit: int = 20) -> list[dict]:
    q = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return _rows(
        "SELECT user_id, role, text, ts, author_username, connection_id, chat_id"
        " FROM messages WHERE text LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT ?",
        (f"%{q}%", limit),
    )


def top_chats(limit: int = 7) -> list[dict]:
    return _rows(
        "SELECT owner_username, peer_username, messages FROM chats ORDER BY messages DESC LIMIT ?",
        (limit,),
    )


def integrity() -> dict:
    no_author = _rows(
        "SELECT COUNT(*) AS c FROM messages WHERE connection_id IS NOT NULL"
        " AND (author_username IS NULL OR author_username = '')"
    )
    empty = _rows("SELECT COUNT(*) AS c FROM chats WHERE messages <= 0")
    orphan = _rows(
        "SELECT COUNT(*) AS c FROM peers p WHERE NOT EXISTS ("
        "SELECT 1 FROM chats c WHERE c.connection_id = p.connection_id AND c.chat_id = p.chat_id)"
    )
    last = _rows("SELECT MAX(ts) AS ts FROM messages")
    return {
        "connections": len(connections()),
        "no_author": int(no_author[0]["c"]) if no_author else 0,
        "empty_chats": int(empty[0]["c"]) if empty else 0,
        "orphan_peers": int(orphan[0]["c"]) if orphan else 0,
        "last_ts": (last[0]["ts"] if last and last[0]["ts"] else ""),
    }
