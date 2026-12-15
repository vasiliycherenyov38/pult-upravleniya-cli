"""One-way owner notifications, using the current bridge transport and feed."""
from contextlib import closing
from hashlib import sha256
import re
import sqlite3

KEY = re.compile(r"[a-z0-9][a-z0-9._:-]{0,95}", re.ASCII)


class OpsNotice:
    def __init__(self, path, owner, transport, feed, owner_text):
        self.path = path
        self.owner = owner
        self.transport = transport
        self.feed = feed
        self.owner_text = owner_text
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS ops_notices (
                    key TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    message_id INTEGER
                )
            """)

    def send(self, packet):
        if not isinstance(packet, dict) or set(packet) != {"key", "text"}:
            return {"state": "invalid"}
        key, text = packet["key"], packet["text"]
        if not isinstance(key, str) or not KEY.fullmatch(key):
            return {"state": "invalid"}
        if not isinstance(text, str) or not text.strip() or len(text) > 1200:
            return {"state": "invalid"}
        if any(not char.isprintable() and char not in "\n\t" for char in text):
            return {"state": "invalid"}
        if re.fullmatch(r"sched:epics-report:[0-9]{8}t[0-9]{4}z", key) and text.startswith("[Панель]"):
            body = self.owner_text(text.strip()).strip()
        else:
            body = self.owner_text(f"Сигнал тимлиду [{key}]\n{text.strip()}").strip()
        fingerprint = sha256(f"{self.owner}\0{body}".encode()).hexdigest()

        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            # Commit the attempt before any external side effect. A NULL
            # receipt is ambiguous even after a process restart.
            with db:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO ops_notices VALUES (?, ?, NULL)",
                    (key, fingerprint),
                ).rowcount
            if inserted:
                receipt = self.deliver(body)
                if receipt is None:
                    return {"state": "uncertain", "key": key}
                with db:
                    db.execute("UPDATE ops_notices SET message_id=? WHERE key=?", (receipt, key))
            else:
                saved, receipt = db.execute(
                    "SELECT fingerprint, message_id FROM ops_notices WHERE key=?", (key,)
                ).fetchone()
                if saved != fingerprint:
                    return {"state": "conflict", "key": key}
                if receipt is None:
                    return {"state": "uncertain", "key": key}

        # Once the Telegram receipt is committed, a repeated call can repair
        # only the feed. It cannot emit another Telegram message.
        event_key = f"output:{receipt}"
        if not self.feed.contains(event_key):
            self.feed.store(event_key, "Telegram", body, receipt)
        return {
            "state": "delivered",
            "key": key,
            "message_id": receipt,
            "feed_synced": self.feed.contains(event_key),
        }

    def deliver(self, body):
        try:
            result = self.transport(
                "sendMessage", chat_id=self.owner, text=body,
                protect_content="true", api_timeout=5,
            )
        except (OSError, RuntimeError, ValueError):
            return None
        if not isinstance(result, dict):
            return None
        chat = result.get("chat")
        receipt = result.get("message_id")
        if (
            not isinstance(chat, dict) or str(chat.get("id")) != self.owner
            or chat.get("type") != "private" or type(receipt) is not int or receipt <= 0
            or result.get("text") != body
        ):
            return None
        return receipt
