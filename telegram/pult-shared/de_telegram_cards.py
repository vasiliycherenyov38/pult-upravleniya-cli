import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue
from html import escape

LABELS = {'queued':'В очереди', 'running':'В работе', 'waiting':'Нужен ответ',
          'delegating':'В работе',
          'review':'Проверяю итог', 'done':'Готово', 'uncertain':'Проверить вручную',
          'creating':'В очереди'}


def telegram_html(text):
    return re.sub(r'\*\*([^*\n]+)\*\*', r'<b>\g<1></b>', escape(text, quote=False))


class TaskCards:
    def __init__(self, path, call, ask):
        self.db = sqlite3.connect(path, timeout=15)
        self.call = call
        self.ask = ask
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, source INTEGER NOT NULL,
                card INTEGER, title TEXT NOT NULL, brief TEXT NOT NULL, state TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1, answer TEXT, final INTEGER,
                updated REAL NOT NULL, UNIQUE(chat,source))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS questions (
                chat INTEGER NOT NULL, message INTEGER NOT NULL,
                task INTEGER, clarification TEXT, candidates TEXT,
                PRIMARY KEY(chat,message))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS attachments (
                task INTEGER PRIMARY KEY, message INTEGER NOT NULL, image BLOB NOT NULL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS parts (
                task INTEGER NOT NULL, position INTEGER NOT NULL, brief TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT, PRIMARY KEY(task,position))""")

    def recover(self):
        with self.db:
            self.db.execute("""UPDATE parts SET state='queued',result=NULL
                WHERE state='running' AND task IN (SELECT id FROM cards WHERE state='delegating')""")
            self.db.execute("UPDATE cards SET state='queued' WHERE state='delegating'")
            self.db.execute("UPDATE cards SET state='uncertain' WHERE state IN ('creating','running','sending')")

    def render(self, row):
        task_id, _, _, _, title, _, state, version, *_ = row
        note = f'\nУчтено уточнений: {version - 1}' if version > 1 else ''
        parts = self.db.execute('SELECT position,brief,state FROM parts WHERE task=? ORDER BY position',
                                (task_id,)).fetchall()
        milestones = ''.join(f'\n{position}. {brief[:95]} — {LABELS.get(status, status)}'
                             for position, brief, status in parts)
        return f'#{task_id} {title}\n{LABELS.get(state, state)}{note}{milestones}'

    def with_id(self, task_id):
        return self.db.execute('SELECT * FROM cards WHERE id=?',(task_id,)).fetchone()

    def edit(self, row):
        if row[3] is None:
            return
        try:
            self.call('editMessageText', chat_id=row[1], message_id=row[3], text=self.render(row))
        except RuntimeError:
            print('DE_CARD_EDIT_UNCONFIRMED', flush=True)

    def send(self, chat, source, text, *, formatted=False):
        formatting = {'parse_mode': 'HTML'} if formatted else {}
        if formatted:
            text = telegram_html(text)
        return self.call('sendMessage', chat_id=chat, text=text, **formatting,
                         reply_parameters=json.dumps({'message_id':source,'allow_sending_without_reply':True}))

    def amend(self, row, text, answered=None, attachment=None):
        with self.db:
            changed = self.db.execute("""UPDATE cards SET brief=brief||?,version=version+1,updated=?,
                state=CASE WHEN state IN ('waiting','review') THEN 'queued' ELSE state END,
                answer=NULL WHERE id=? AND state IN ('queued','delegating','running','waiting','review')""",
                ('\nУточнение владельца: '+text[:4000], time.time(), row[0])).rowcount
            if changed and answered is not None:
                self.db.execute('DELETE FROM questions WHERE chat=? AND message=?', (row[1], answered))
            if changed and attachment is not None:
                self.store_attachment(row[0], attachment)
        if changed:
            self.edit(self.with_id(row[0]))
        return bool(changed)

    def store_attachment(self, task_id, attachment):
        source, image = attachment
        self.db.execute("""INSERT INTO attachments VALUES (?,?,?)
            ON CONFLICT(task) DO UPDATE SET message=excluded.message,image=excluded.image""",
            (task_id, source, image))

    def handle(self, message, load_image=None):
        chat, source = message['chat']['id'], message['message_id']
        text = (message.get('text') or message.get('caption') or '').strip()
        reply_message = message.get('reply_to_message') or {}
        reply = reply_message.get('message_id')

        def attachment():
            return (source, load_image()) if load_image is not None else None
        head, _, brief = text.partition(' ')
        command = head.split('@',1)[0].lower()
        if command == '/tasks':
            rows = self.db.execute("""SELECT id,title,state FROM cards WHERE chat=?
                AND state IN ('queued','delegating','running','waiting','review','uncertain')
                ORDER BY id LIMIT 30""",(chat,)).fetchall()
            self.send(chat,source,'\n'.join(f'#{i} {title} · {LABELS[state]}' for i,title,state in rows)
                      or 'Открытых поручений нет.')
            return True
        if not text and load_image is None:
            return False
        text = text or 'Учти приложенное изображение.'
        if command.startswith('/') and command not in ('/task','/фон'):
            return False
        row = None
        if reply is not None and command not in ('/task','/фон'):
            question = self.db.execute(
                'SELECT task,clarification,candidates FROM questions WHERE chat=? AND message=?',
                (chat,reply)).fetchone()
            if question:
                task, clarification, candidates = question
                if task:
                    return self.amend(self.with_id(task), text, reply, attachment())
                options = [self.with_id(i) for i in json.loads(candidates)]
                number = re.search(r'#(\d+)\b', text)
                words = set(re.findall(r'\w+', text.casefold()))
                matches = [r for r in options if r and (
                    r[0] == int(number.group(1)) if number else
                    any(len(word) == 1 and word.isalpha()
                        for word in words.intersection(re.findall(r'\w+', r[4].casefold()))))]
                if len(matches) == 1 and self.amend(matches[0], clarification, reply):
                    return True
                self.send(chat,source,'Ответь на исходный вопрос номером поручения, например #1.')
                return True
            row = self.db.execute("""SELECT * FROM cards WHERE chat=? AND (source=? OR card=?)
                AND state IN ('queued','delegating','running','waiting','review')""",(chat,reply,reply)).fetchone()
            if row is None:
                row = self.db.execute("""SELECT c.* FROM cards c JOIN attachments a ON a.task=c.id
                    WHERE c.chat=? AND a.message=?
                    AND c.state IN ('queued','delegating','running','waiting','review')""",(chat,reply)).fetchone()
        if row:
            return self.amend(row, text, attachment=attachment())
        if command in ('/task','/фон'):
            if not brief.strip():
                self.send(chat, source, 'Формат: /task короткое название и поручение')
                return True
        elif reply is None and re.match(r'^(в итог добавь|добавь|уточнение|поправка|поправь|к задаче)\b', text, re.I):
            rows = self.db.execute("""SELECT * FROM cards WHERE chat=?
                 AND state IN ('queued','delegating','running','waiting','review') ORDER BY id LIMIT 20""",(chat,)).fetchall()
            if len(rows) == 1:
                return self.handle({**message,'reply_to_message':{'message_id':rows[0][2]}}, load_image)
            if rows:
                sent = self.send(chat,source,'К какому поручению относится уточнение? Ответь номером.\n'
                                 +'\n'.join(f'#{r[0]} {r[4]}' for r in rows))
                with self.db:
                    self.db.execute('INSERT INTO questions VALUES (?,?,NULL,?,?)',
                                    (chat,sent['message_id'],text,json.dumps([r[0] for r in rows])))
                return True
            return False
        elif reply is None and re.match(r'^(сверь|подготовь|собери|разбери|исследуй)\b', text, re.I):
            brief = text
        else:
            return False
        image = attachment()
        title = ' '.join(brief.split())[:85]
        with self.db:
            cursor = self.db.execute("""INSERT OR IGNORE INTO cards(chat,source,title,brief,state,updated)
                VALUES(?,?,?,?,'creating',?)""",(chat,source,title,brief,time.time()))
            if cursor.rowcount and image is not None:
                self.store_attachment(cursor.lastrowid, image)
            if cursor.rowcount:
                delegated = re.search(
                    r'\bодному исполнителю поручаю\s+(.+?),\s*другому\s*[—–-]\s*(.+)',
                    brief, re.I | re.S)
                if delegated:
                    self.db.executemany("INSERT INTO parts VALUES (?,?,?,'queued',NULL)",
                                        [(cursor.lastrowid,index,part.strip())
                                         for index,part in enumerate(delegated.groups(),1)])
        if not cursor.rowcount:
            return True
        task_id = cursor.lastrowid
        try:
            sent = self.send(chat,source,self.render(self.with_id(task_id)))
        except RuntimeError:
            with self.db:
                self.db.execute("UPDATE cards SET state='uncertain' WHERE id=?",(task_id,))
            return True
        with self.db:
            self.db.execute("UPDATE cards SET card=?,state='queued',updated=? WHERE id=?",
                            (sent['message_id'],time.time(),task_id))
        return True

    def plan_parts(self, task_id, version, brief):
        if self.db.execute('SELECT 1 FROM parts WHERE task=?', (task_id,)).fetchone():
            return
        prompt = (
            'Спланируй поручение владельца. Выдели ровно две независимые проверки только на чтение, '
            'если обе нужны для принятия решения и их выгодно делать параллельно. '
            'Опиши исполнителю, что проверить и какое доказательство вернуть. '
            'Изменения, внешние действия и зависимые шаги оставь тимлиду. '
            'Для простого поручения верни []. Ответ только JSON: массив из нуля или двух строк.\n\n'
            + brief[-3300:]
        )
        answer = self.ask(prompt, lambda: None, readonly=True)
        try:
            parts = json.loads(answer)
        except (TypeError, ValueError):
            return
        if not isinstance(parts, list) or len(parts) != 2:
            return
        if any(not isinstance(part, str) or not 1 <= len(part.strip()) <= 750 for part in parts):
            return
        parts = [part.strip() for part in parts]
        if parts[0].casefold() == parts[1].casefold():
            return
        with self.db:
            self.db.executemany("""INSERT OR IGNORE INTO parts
                SELECT id,?,?,'queued',NULL FROM cards
                WHERE id=? AND version=? AND state='delegating'""",
                [(position, part, task_id, version) for position, part in enumerate(parts, 1)])

    def run_parts(self, task_id):
        parts = self.db.execute('SELECT position,brief,state,result FROM parts WHERE task=? ORDER BY position',
                                (task_id,)).fetchall()
        results = {position: result for position, _, state, result in parts if state == 'done'}
        pending = [(position, brief) for position, brief, state, _ in parts if state != 'done']
        events = SimpleQueue()

        def execute(position, brief):
            prompt = ('Выполни самостоятельную подзадачу. Верни короткий проверяемый результат.\n'
                      + brief[:3500])
            failed = True
            result = 'Не удалось связаться с исполнителем.'
            try:
                # Read-only work can be retried after a failed model call.
                for _ in range(2):
                    result = self.ask(prompt, lambda: None, readonly=True,
                                      started=lambda: events.put((position, 'running', None)))
                    failed = result.startswith(('Кодекс не сформировал', 'Codex не сформировал',
                                                'Не удалось связаться'))
                    if not failed:
                        break
            finally:
                events.put((position, 'uncertain' if failed else 'done', result))

        if pending:
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(execute, position, brief) for position, brief in pending]
                remaining = len(futures)
                while remaining:
                    position, state, result = events.get()
                    with self.db:
                        self.db.execute('UPDATE parts SET state=?,result=? WHERE task=? AND position=?',
                                        (state, result, task_id, position))
                    if state != 'running':
                        remaining -= 1
                        results[position] = result
                    self.edit(self.with_id(task_id))
                for future in futures:
                    future.result()
        return '\n'.join(f'{position}. {results[position][:450]}' for position in sorted(results))

    def work(self):
        row = self.db.execute("""SELECT * FROM cards WHERE state IN ('review','queued','uncertain')
             AND card IS NOT NULL AND (state!='uncertain' OR updated>0)
             AND updated<? ORDER BY CASE state WHEN 'queued' THEN 1 ELSE 0 END,id LIMIT 1""",
             (time.time()-4,)).fetchone()
        if row is None:
            return False
        task_id, chat, source, _, _, brief, state, version, answer, _, _ = row
        if state == 'uncertain':
            with self.db:
                claimed = self.db.execute("""UPDATE cards SET updated=0
                    WHERE id=? AND state='uncertain' AND updated>0""", (task_id,)).rowcount
            if claimed:
                self.edit(row)
            return True
        if state == 'review':
            with self.db:
                started = self.db.execute("""UPDATE cards SET state='sending' WHERE id=?
                    AND state='review' AND version=?""",(task_id,version)).rowcount
            if started:
                try:
                    final = self.send(chat,source,answer[:3900], formatted=True)['message_id']
                except RuntimeError:
                    with self.db:
                        self.db.execute("UPDATE cards SET state='uncertain' WHERE id=?",(task_id,))
                else:
                    with self.db:
                        self.db.execute("UPDATE cards SET state='done',final=? WHERE id=?",(final,task_id))
                self.edit(self.with_id(task_id))
            return True
        with self.db:
            started = self.db.execute("""UPDATE cards SET state='delegating'
                WHERE id=? AND state='queued' AND version=?""",(task_id,version)).rowcount
        if not started:
            return True
        self.edit(self.with_id(task_id))
        image = self.db.execute('SELECT image FROM attachments WHERE task=?',(task_id,)).fetchone()
        if image is None:
            self.plan_parts(task_id, version, brief)
        results = self.run_parts(task_id)
        with self.db:
            started = self.db.execute("""UPDATE cards SET state='running'
                WHERE id=? AND state='delegating' AND version=?""", (task_id, version)).rowcount
            if not started:
                self.db.execute("""UPDATE cards SET state='queued',updated=?
                    WHERE id=? AND state='delegating'""", (time.time(), task_id))
        if not started:
            self.edit(self.with_id(task_id))
            return True
        prompt = ('Фоновое поручение владельца. Диагностируй по фактам, выбери решение, '
                  'выполни разрешённые действия и проверь результат. '
                  'В Telegram сообщи результат и доказательство; промежуточные рассуждения опусти. '
                  'Если требуется решение владельца, начни с «НУЖЕН ОТВЕТ:».\n'+brief[-2600:])
        if results:
            prompt += '\nФактические ответы исполнителей, проверь их перед итогом:\n' + results
        answer = (self.ask(prompt, lambda: None, image=image[0]) if image else
                  self.ask(prompt, lambda: None))
        current = self.with_id(task_id)
        if current[7] != version:
            with self.db:
                self.db.execute("UPDATE cards SET state='queued',updated=? WHERE id=?",(time.time(),task_id))
            self.edit(self.with_id(task_id))
            return True
        if answer.startswith(('Кодекс не сформировал','Codex не сформировал','Не удалось связаться')):
            next_state = 'uncertain'
        else:
            next_state = 'waiting' if answer.startswith('НУЖЕН ОТВЕТ:') else 'review'
        with self.db:
            committed = self.db.execute("""UPDATE cards SET state=?,answer=?,updated=?
                 WHERE id=? AND version=?""",(next_state,answer,time.time(),task_id,version)).rowcount
            if not committed:
                self.db.execute("UPDATE cards SET state='queued',updated=? WHERE id=?",(time.time(),task_id))
        current = self.with_id(task_id)
        self.edit(current)
        if committed and current[6] == 'waiting':
            try:
                sent = self.send(chat,current[3],answer[:1900], formatted=True)
                with self.db:
                    self.db.execute('INSERT INTO questions VALUES (?,?,?,NULL,NULL)',
                                    (chat,sent['message_id'],task_id))
            except RuntimeError:
                print('DE_CARD_QUESTION_UNCONFIRMED',flush=True)
        return True
