"""Ubuntu. One long poller, durable intake, independent uploads and status."""
import json
import os
import runpy
import sqlite3
import threading
import time
from pathlib import Path

Inbox = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'pult-shared/telegram_inbox.py'))['Inbox']
_policy = runpy.run_path(str(Path(__file__).with_name('telegram_policy.py')))
is_forwarded = _policy['is_forwarded']


def lane(update):
    message = update.get('message', {})
    if update.get('callback_query'):
        return 'control'
    if message.get('text', '').strip() in ('/status', '/result') and not is_forwarded(message):
        return 'control'
    document = message.get('document')
    if document and (document.get('mime_type') not in ('image/png', 'image/jpeg')
                     or document.get('file_size', 0) > 2 * 1024 * 1024):
        return 'upload'
    return 'model'


class Worker(Inbox):
    """Only the main startup connection may recover interrupted work."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=10)
        self.db.create_function('lane', 1, lambda raw: lane(json.loads(raw)) if raw else None)
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS undelivered_replies (
                    update_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL, answer TEXT NOT NULL, expires INTEGER NOT NULL
                )
            """)

    def remember_reply(self, update_id, message_id, chat_id, text):
        now = int(time.time())
        with self.db:
            self.db.execute("DELETE FROM undelivered_replies WHERE expires <= ?", (now,))
            self.db.execute("""
                INSERT INTO undelivered_replies(update_id,message_id,chat_id,answer,expires)
                SELECT id, ?, ?, ?, ? FROM updates WHERE id=? AND state='running'
            """, (message_id, chat_id, text, now + 7 * 86400, update_id))

    def finish(self, update_id):
        # One commit: successful delivery cannot leave a recoverable answer.
        with self.db:
            changed = self.db.execute("UPDATE updates SET state='done', payload=NULL WHERE id=? AND state='running'",
                                      (update_id,)).rowcount
            if changed != 1:
                raise ValueError('Telegram update was not claimed')
            self.db.execute("DELETE FROM undelivered_replies WHERE update_id=?", (update_id,))

    def saved_reply(self, chat_id, message_id):
        row = self.db.execute("""
            SELECT reply.answer FROM undelivered_replies AS reply
            JOIN updates AS update_row ON update_row.id=reply.update_id
            WHERE reply.chat_id=? AND reply.message_id=? AND reply.expires>? AND update_row.state='uncertain'
            ORDER BY reply.update_id DESC LIMIT 1
        """, (chat_id, message_id, int(time.time()))).fetchone()
        return row[0] if row is not None else None

    def take(self, kind):
        with self.db:
            # Keep captioned uploads ahead of later model instructions.
            row = self.db.execute("""
                UPDATE updates SET state='running'
                WHERE state='pending' AND lane(payload)=:kind AND id=(
                    SELECT min(id) FROM updates
                    WHERE (state='pending' AND lane(payload)=:kind)
                       OR (:kind='model' AND state IN ('pending','running') AND lane(payload)='upload')
                )
                RETURNING id,payload
            """, {'kind': kind}).fetchone()
        if row:
            return row[0], json.loads(row[1])

    def prepare_caption(self, ident, update, saved):
        message = update['message']
        message.pop('document')
        update['saved_document'] = saved
        with self.db:
            changed = self.db.execute("""
                UPDATE updates SET state='pending',payload=? WHERE id=? AND state='running'
            """, (json.dumps(update), ident))
            if changed.rowcount != 1:
                raise RuntimeError('lost upload claim')

    def status(self):
        counts = dict(self.db.execute("SELECT state,count(*) FROM updates WHERE state!='done' GROUP BY state"))
        return (f"{self.label} на связи. В очереди {counts.get('pending', 0)}, "
                f"в работе {max(0, counts.get('running', 0)-1)}, "
                f"требуют проверки {counts.get('uncertain', 0)}.")

    def serve_one(self, kind, api, save_document, callback, render_chunks=None):
        claimed = self.take(kind)
        if not claimed:
            return False
        ident, update = claimed
        try:
            if update.get('callback_query'):
                callback(update['callback_query'])
            else:
                message = update['message']
                saved = None
                if kind == 'control' and message.get('text', '').strip() == '/result':
                    original = (message.get('reply_to_message') or {}).get('message_id')
                    reply = self.saved_reply(message['chat']['id'], original)
                    if reply is not None and render_chunks is not None:
                        for part in render_chunks(reply):
                            api('sendMessage', chat_id=message['chat']['id'], text=part, parse_mode='HTML',
                                protect_content='true', reply_parameters=json.dumps({'message_id': message['message_id']}))
                        self.finish(ident)
                        return True
                    reply = 'Ответ для восстановления не найден. Отправь /result ответом на исходный запрос.'
                elif kind == 'control':
                    reply = self.status()
                elif message['document'].get('file_size', 0) > 20 * 1024 * 1024:
                    reply = 'Файл превышает лимит 20 МБ.'
                else:
                    try:
                        saved = save_document(message['document'])
                        reply = 'Файл получен.'
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                        reply = 'Не удалось подтвердить сохранение файла. Проверь загрузку.'
                api('sendMessage', chat_id=message['chat']['id'], text=reply,
                    reply_parameters=json.dumps({'message_id': message['message_id'],
                                                 'allow_sending_without_reply': True}))
                if saved and message.get('caption', '').strip() and not is_forwarded(message):
                    self.prepare_caption(ident, update, saved)
                    return True
            self.finish(ident)
        except Exception:
            self.mark_uncertain(ident)
            print('DE_INTAKE_UNCERTAIN', flush=True)
        return True


def start(path, api, accepts, save_document, callback, render_chunks, before_receive=None):
    stop = threading.Event()

    def collect(worker):
        while not stop.is_set():
            try:
                batch = api('getUpdates', offset=worker.offset, timeout=15, limit=10,
                            allowed_updates='["message","callback_query"]')
                offset = worker.offset
                handled = before_receive(batch, offset) if before_receive is not None else set()
                worker.receive(batch, lambda update: update['update_id'] not in handled and accepts(update))
            except (RuntimeError, OSError):
                stop.wait(5)

    def serve(worker, kind):
        while not stop.is_set():
            if not worker.serve_one(kind, api, save_document, callback, render_chunks):
                stop.wait(0.25)

    def watch(fn, *args):
        try:
            fn(Worker(path), *args)
        finally:
            if not stop.is_set():
                os._exit(1)

    for args in [(collect,), (serve, 'control'), (serve, 'upload')]:
        threading.Thread(target=watch, args=args, daemon=True).start()
    return stop
