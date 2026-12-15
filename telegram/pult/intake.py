"""Private teamlead intake. One writer for the pinned dialogue."""
import json
from pathlib import Path
import time
import queue
import runpy
import threading

_jobs = runpy.run_path(str(Path(__file__).with_name('job_cards.py')))
_shared = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/telegram_intake.py'))
Base = _shared['Worker']
is_forwarded = _shared['is_forwarded']
_receipts = queue.Queue(maxsize=128)
_fast = {'ты тут', 'ты здесь', 'ты на связи', 'ты на месте', 'на связи', 'ты жив'}


def lane(update):
    primary = _shared['lane'](update)
    m = update.get('message') or {}
    if (primary=='model' and not is_forwarded(m) and not m.get('via_bot')
            and not any(k in m for k in ('voice','photo','document','caption'))
            and _jobs['CANCEL'].fullmatch(m.get('text','').strip())):
        return 'cancel'
    if (primary == 'model' and not is_forwarded(m) and not m.get('reply_to_message')
            and not any(k in m for k in ('voice','photo','document','caption'))
            and m.get('text','').strip().casefold().rstrip('?! .') in _fast):
        return 'control'
    return primary


class Worker(Base):
    reaction_locks = [threading.Lock()]
    label = '[HARNESS] Тимлид'

    def __init__(self, path):
        super().__init__(path)
        self.cards_path = Path(path).with_name('cards.sqlite3')
        self.db.execute('CREATE TABLE IF NOT EXISTS chat_topics(chat TEXT,mid INTEGER,project TEXT,PRIMARY KEY(chat,mid))')
        self.db.execute('CREATE TABLE IF NOT EXISTS writer_queue(id INTEGER PRIMARY KEY,due REAL)')
        self.db.create_function('lane', 1, lambda raw: lane(json.loads(raw)) if raw else None)

    def serve_one(self,kind,api,save_document,callback,render_chunks=None):
        # The same allowlisted intake, independent of the pinned foreground turn.
        if kind=='control':
            claimed=self.take('cancel')
            if claimed:
                ident,update=claimed
                try:
                    cards=_jobs['TaskCards'](self.cards_path,api,None)
                    try:
                        cards.handle(update['message'])
                    finally:
                        cards.db.close()
                    self.finish(ident)
                except Exception:
                    self.mark_uncertain(ident)
                    print('DE_CANCEL_UNCERTAIN',flush=True)
                return True
        return super().serve_one(kind,api,save_document,callback,render_chunks)

    def deferred(self,ident):
        return self.db.execute('SELECT 1 FROM writer_queue WHERE id=?',(ident,)).fetchone()

    def defer(self,ident):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO writer_queue VALUES(?,?)',(ident,time.time()+2))
            self.db.execute("UPDATE updates SET state='pending' WHERE id=? AND state='running'",(ident,))

    def finish(self,ident):
        super().finish(ident)
        with self.db:
            self.db.execute('DELETE FROM writer_queue WHERE id=?',(ident,))

    def receive(self, batch, accepts):
        queued = []
        def check(item):
            if not accepts(item):
                return False
            if lane(item) == 'model':
                m = item['message']
                queued.append((item['update_id'], m['chat']['id'], m['message_id']))
            return True
        super().receive(batch, check)
        for entry in queued:
            try:
                _receipts.put_nowait(entry)
            except queue.Full:
                print('DE_RECEIPT_BACKLOG', flush=True)

    def acknowledge(self, entry, api):
        ident, chat, mid = entry
        with self.reaction_locks[mid % len(self.reaction_locks)]:
            self._acknowledge(ident,chat,mid,api)

    def _acknowledge(self,ident,chat,mid,api):
        # The main worker already reacts on claim. Skip messages already started.
        if self.db.execute("SELECT state FROM updates WHERE id=?", (ident,)).fetchone() != ('pending',):
            return
        try:
            api('setMessageReaction', chat_id=chat, message_id=mid,
                reaction=json.dumps([{'type':'emoji','emoji':'🤔'}]))
        except (RuntimeError, OSError):
            print('DE_QUEUE_REACTION_FAILED',flush=True)

    def status(self):
        rows = dict(self.db.execute("SELECT state,count(*) FROM updates WHERE state!='done' GROUP BY state"))
        waiting = self.db.execute("SELECT count(*) FROM writer_queue JOIN updates USING(id) WHERE state='pending'").fetchone()[0]
        note = (f' Ждут освобождения диалога — {waiting}. Если он открыт напрямую в Codex, '
                'закрой его через /exit. Запрос сохранён, повторять не нужно.' if waiting else '')
        return ('[HARNESS] На связи. Параллельный режим включён. Сообщений в обработке — ' + str(max(0,rows.get('running',0)-1))
                + ', в очереди — ' + str(rows.get('pending',0)) + ', требуют сверки — ' +
                str(rows.get('uncertain',0)) + '.' + note)


def start(path, api, *args, **kwargs):
    # The shared collector and control loop use the same local Worker as the model loop.
    shared_start = _shared['start']
    shared_start.__globals__['Worker'] = Worker
    stop = shared_start(path, api, *args, **kwargs)
    def receipts():
        worker = Worker(path)
        try:
            while not stop.is_set():
                try:
                    entry = _receipts.get(timeout=.5)
                except queue.Empty:
                    continue
                worker.acknowledge(entry, api)
        finally:
            worker.close()
    threading.Thread(target=receipts, daemon=True).start()
    return stop
