"""One private Telegram status message doubles as the idempotent result target."""
import base64
import hashlib
import json
from pathlib import Path
import re
import runpy
import socket
import time

shared = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'pult-shared/de_telegram_cards.py'))
policy = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/telegram_policy.py'))
policy['owner_text'] = runpy.run_path(str(Path(__file__).with_name('telegram_text.py')))['owner_text']
CANCEL = re.compile(r'/(?:cancel|отмена)(?:@example_pult_bot)?\s+#?([1-9]\d{0,17})',re.I)
RESULT = re.compile(r'/result\s+#?([1-9]\d{0,17})(?:\s+([1-9]\d{0,2}))?',re.I)
labels = dict(shared['LABELS'],stopping='Останавливаю',cancelled='Отменено',
              failed='Ошибка',limit='Лимит исчерпан',sending='Доставляю итог')


def rpc(req):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(8)
        conn.connect('/run/pult.sock')
        conn.sendall(json.dumps({'background':req},ensure_ascii=False).encode()+b'\n')
        with conn.makefile('rb') as stream:
            frame = stream.readline(262144)
        if not frame.endswith(b'\n'):
            raise OSError('incomplete job frame')
        result = json.loads(frame)
        if not isinstance(result,dict) or 'state' not in result:
            raise OSError('invalid job frame')
        return result


class TaskCards(shared['TaskCards']):
    def __init__(self,path,call,ask):
        super().__init__(path,call,ask)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS job_receipts(
                task INTEGER, version INTEGER, message INTEGER, digest TEXT, confirmed REAL, evidence TEXT,
                PRIMARY KEY(task,version))""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS job_outbox(
                task INTEGER PRIMARY KEY, version INTEGER, target TEXT, attempts INTEGER DEFAULT 0)""")

    def recover(self):
        # Only the first send has no known destination. Never blindly replay it.
        with self.db:
            self.db.execute("UPDATE cards SET state='uncertain' WHERE state='creating'")
            self.db.execute("UPDATE cards SET state='queued' WHERE state='delegating'")
            self.db.execute("""UPDATE cards SET state='review',updated=0
                             WHERE state='sending' AND card IS NOT NULL AND answer IS NOT NULL""")

    def render(self,row):
        ident,_,_,_,title,_,state,version,answer,*_ = row
        head = f'#{ident} {title}\n{labels.get(state,state)}'
        if version>1:
            head += f' · уточнений {version-1}'
        if state in ('queued','creating','running'):
            head += f' · только чтение · до 60 мин\n/cancel {ident}'
        if answer and state in ('done','waiting','limit','failed'):
            pages = list(policy['chunks'](answer,3400))
            head += '\n\n'+pages[0]
            if len(pages)>1:
                head += f'\n\n1 из {len(pages)} · далее /result {ident} 2'
        return head

    def edit(self,row):
        # The single worker owns edits, including when a clarification races delivery.
        pass

    def handle(self,message,load_image=None):
        text = (message.get('text') or message.get('caption') or '').strip()
        chat,source = message['chat']['id'],message['message_id']
        if message.get('via_bot') or policy['is_forwarded'](message):
            return False
        match = CANCEL.fullmatch(text)
        if match:
            with self.db:
                changed = self.db.execute("""UPDATE cards SET state='stopping',updated=0
                    WHERE id=? AND chat=? AND card IS NOT NULL
                    AND state IN ('queued','running','review','waiting','delegating')""",
                    (int(match[1]),chat)).rowcount
            if not changed:
                self.send(chat,source,'Нет такого активного поручения или итог уже передаётся.')
            return True
        match = RESULT.fullmatch(text)
        if match:
            row = self.with_id(int(match[1]))
            page = int(match[2] or 1)
            pages = list(policy['chunks'](row[8],3400)) if row and row[1]==chat and row[8] else []
            self.send(chat,source,(f'#{match[1]} · {page} из {len(pages)}\n'+pages[page-1])
                      if page<=len(pages) else 'Готового результата или такой страницы нет.')
            return True
        if re.match(r'^/(?:cancel|отмена|result)\b',text,re.I):
            self.send(chat,source,'Укажи номер, например /cancel 1 или /result 1.')
            return True
        if text.lower().split('@')[0]=='/tasks':
            rows = self.db.execute("""SELECT id,title,state FROM cards WHERE chat=?
                AND state NOT IN ('done','cancelled','limit','failed') ORDER BY id LIMIT 15""",(chat,))
            self.send(chat,source,'\n'.join(f'#{i} {t} · {labels.get(s,s)}' for i,t,s in rows)
                      or 'Открытых поручений нет.')
            return True
        return super().handle(message,load_image)

    def amend(self,row,text,answered=None,attachment=None):
        if len(row[5])+len(text)+32>32000:
            self.send(row[1],row[2],'Достигнут предел уточнений для этого поручения.')
            return True
        return super().amend(row,text,answered,attachment)

    def change(self,row,state,answer=None,delay=0,target=None):
        with self.db:
            changed = self.db.execute("""UPDATE cards SET state=?,answer=?,updated=?
                WHERE id=? AND version=? AND state=?""",
                (state,answer,time.time()+delay,row[0],row[7],row[6])).rowcount

            if changed and target:
                self.db.execute("INSERT OR REPLACE INTO job_outbox VALUES(?,?,?,0)",
                                (row[0],row[7],target))
            return changed

    def publish(self,row,state):
        ident,chat,_,mid,_,_,_,version,*_ = row
        body = policy['owner_text'](self.render(row[:6]+(state,)+row[7:]))
        result = self.call('editMessageText',chat_id=chat,message_id=mid,text=body,_job_edit=True)
        if (not isinstance(result,dict) or result.get('message_id')!=mid
                or result.get('chat',{}).get('id')!=chat or result.get('text')!=body):
            raise RuntimeError('invalid card receipt')
        if state=='running':
            return
        with self.db:
            changed = self.db.execute("""UPDATE cards SET state=?,final=?,updated=?
                WHERE id=? AND state='sending' AND version=?""",
                (state,mid if state=='done' else None,time.time(),ident,version)).rowcount
            if changed:
                self.db.execute("DELETE FROM job_outbox WHERE task=?",(ident,))
                self.db.execute("INSERT OR REPLACE INTO job_receipts VALUES(?,?,?,?,?,?)",
                                (ident,version,mid,hashlib.sha256(body.encode()).hexdigest(),time.time(),
                                 'unchanged' if result.get('unchanged') else 'edit'))

    def work(self):
        row = self.db.execute("""SELECT * FROM cards WHERE card IS NOT NULL
            AND state IN ('stopping','queued','running','review','sending') AND updated<=?
            ORDER BY CASE state WHEN 'stopping' THEN 0 WHEN 'sending' THEN 1
              WHEN 'review' THEN 2 WHEN 'running' THEN 3 ELSE 4 END,id LIMIT 1""",(time.time(),)).fetchone()
        if not row:
            return False
        ident,_,source,_,_,brief,state,version,answer,*_ = row
        if state in ('review','sending'):
            if state=='review' and not self.change(row,'sending',answer):
                return True
            row = self.with_id(ident)
            item = self.db.execute("SELECT target,attempts FROM job_outbox WHERE task=? AND version=?",
                                   (ident,version)).fetchone()
            target,attempts = item or ('done',0)
            try:
                self.publish(row,target)
            except (OSError,RuntimeError):
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO job_outbox VALUES(?,?,?,?)",
                                    (ident,version,target,attempts+1))
                    self.db.execute("UPDATE cards SET state=?,updated=? WHERE id=? AND state='sending'",
                                    ('uncertain' if attempts>=5 else 'sending',
                                     time.time()+min(300,10*2**attempts),ident))
                print('DE_JOB_RECEIPT_PENDING',ident,flush=True)
            return True
        req = dict(id=ident,source=source,version=version,
                   op='cancel' if state=='stopping' else 'poll')
        response = rpc(req)
        if response['state']=='submit':
            if len(brief)>32000:
                self.change(row,'review',NOTICES['failed'],target='failed')
                return True
            req.update(op='run',brief=brief)
            image = self.db.execute('SELECT image FROM attachments WHERE task=?',(ident,)).fetchone()
            if image:
                req['image'] = base64.b64encode(image[0]).decode()
            response = rpc(req)
        status = response['state']
        if status in NOTICES:
            self.change(row,'review',NOTICES[status],target=status)
        elif status=='ready':
            answer = policy['owner_text'](response['answer'])
            self.change(row,'review',answer,target='waiting' if answer.startswith('НУЖЕН ОТВЕТ:') else 'done')
        elif status=='running' and state!='running':
            if self.change(row,'running',delay=1):
                self.publish(self.with_id(ident),'running')
        else:
            self.change(row,state,delay=3 if status=='busy' else 1)
        return True


NOTICES = {'limit':'Лимит работы исчерпан. Повторного запуска не будет.',
           'failed':'Не удалось завершить фоновую проверку.',
           'cancelled':'Поручение отменено.'}
