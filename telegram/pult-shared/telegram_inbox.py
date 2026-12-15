"""Durable intake for the existing single Telegram poller."""

import json
import sqlite3
from contextlib import closing


class Inbox:
    def __init__(self, path, legacy_offset):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS cursor (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    next_offset INTEGER NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS updates (
                    id INTEGER PRIMARY KEY,
                    payload TEXT,
                    state TEXT NOT NULL CHECK (state IN
                        ('pending', 'running', 'uncertain', 'done'))
                )
            """)
            self.db.execute("INSERT OR IGNORE INTO cursor VALUES (1, ?)", (legacy_offset,))
            self.db.execute("UPDATE updates SET state = 'uncertain' WHERE state = 'running'")

    @property
    def offset(self):
        return self.db.execute("SELECT next_offset FROM cursor").fetchone()[0]

    def receive(self, batch, accepts):
        """Store authorized payloads and the acknowledgement cursor in one commit."""
        with self.db:
            offset = self.offset
            for update in batch:
                update_id = update["update_id"]
                if type(update_id) is not int or update_id < 0:
                    raise ValueError("Invalid Telegram update ID")
                if update_id < offset:
                    continue
                if accepts(update):
                    self.db.execute(
                        "INSERT OR IGNORE INTO updates VALUES (?, ?, 'pending')",
                        (update_id, json.dumps(update, ensure_ascii=False)),
                    )
                self.db.execute(
                    "UPDATE cursor SET next_offset = max(next_offset, ?)", (update_id + 1,)
                )

    def claim(self):
        with self.db:
            with closing(self.db.execute("""
                UPDATE updates SET state = 'running'
                WHERE id = (SELECT min(id) FROM updates WHERE state = 'pending')
                RETURNING id, payload
            """)) as claimed:
                row = claimed.fetchone()
        if row:
            return row[0], json.loads(row[1])
        return None

    def finish(self, update_id):
        with self.db:
            result = self.db.execute(
                "UPDATE updates SET state = 'done', payload = NULL WHERE id = ? AND state = 'running'",
                (update_id,),
            )
            if result.rowcount != 1:
                raise ValueError("Telegram update was not claimed")

    def close(self):
        self.db.close()

    def mark_uncertain(self, update_id):
        with self.db:
            self.db.execute(
                "UPDATE updates SET state = 'uncertain' WHERE id = ? AND state = 'running'",
                (update_id,),
            )
