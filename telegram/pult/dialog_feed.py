"""Owner-facing Telegram events, kept inside the private bridge state directory."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import threading


def visible_text(text):
    return "".join(char for char in text if char.isprintable() or char in "\n\t")


class DialogFeed:
    def __init__(self, path):
        self.path = path
        self.degraded = threading.Event()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY,
                    event_key TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL,
                    body TEXT NOT NULL,
                    message_id INTEGER NOT NULL
                )
            """)

    def store(self, key, source, body, message_id):
        body = visible_text(body).strip()[:4096]
        if not body or type(message_id) is not int:
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                db.execute(
                    "INSERT OR IGNORE INTO events(event_key, source, body, message_id) VALUES (?, ?, ?, ?)",
                    (key, source, body, message_id),
                )
        except sqlite3.Error:
            # A local feed failure must never replay a successful Telegram API call.
            self.degraded.set()
            print("DE_DIALOG_EVENT_WRITE_FAILED", flush=True)

    def contains(self, key):
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as db:
                exists = db.execute("SELECT 1 FROM events WHERE event_key = ?", (key,)).fetchone()
                return exists is not None
        except sqlite3.Error:
            self.degraded.set()
            return False

    def read(self, after):
        if type(after) is not int or not 0 <= after <= (1 << 63) - 1:
            raise ValueError("invalid event cursor")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT seq, source, body, message_id FROM events WHERE seq > ? ORDER BY seq LIMIT 12",
                (after,),
            )]

    def telegram_input(self, update):
        message = update["message"]
        body = message.get("text") or message.get("caption") or ""
        if message.get("voice"):
            body = ("[Голосовое сообщение] " + body).strip()
        elif message.get("photo"):
            body = ("[Фото] " + body).strip()
        elif message.get("document"):
            body = ("[Файл] " + body).strip()
        self.store(
            f"input:{update['update_id']}", "Владелец · Telegram", body, message["message_id"]
        )

    def telegram_output(self, method, params, result, owner):
        if str(params.get("chat_id")) != owner:
            return
        if method in {"sendMessage", "editMessageText"} and isinstance(result, dict):
            message_id = result.get("message_id")
            body = result.get("text")
            if not isinstance(body, str):
                return
            if method == "sendMessage":
                self.store(f"output:{message_id}", "Telegram", body, message_id)
            else:
                revision = sha256(body.encode()).hexdigest()
                self.store(f"edit:{message_id}:{result.get('edit_date')}:{revision}",
                           "Статус · Telegram", body, message_id)
        elif method == "setMessageReaction" and result is True:
            reactions = json.loads(params.get("reaction", "[]"))
            if len(reactions) != 1:
                return
            emoji = reactions[0].get("emoji")
            status = {"🤔": "Запрос получен", "👍": "Ответ отправлен"}.get(emoji)
            if status:
                message_id = params.get("message_id")
                self.store(f"reaction:{message_id}:{emoji}", "Статус · Telegram", status, message_id)


def observe_api(api, feed, owner, accepts):
    def checked(method, **params):
        result = api(method, **params)
        try:
            if method == "getUpdates":
                for update in result:
                    if accepts(update, {owner}):
                        feed.telegram_input(update)
            else:
                feed.telegram_output(method, params, result, owner)
        except (ValueError, TypeError, KeyError, AttributeError):
            feed.degraded.set()
            print("DE_DIALOG_EVENT_INVALID", flush=True)
        return result

    return checked
