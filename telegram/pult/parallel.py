"""One extra project lane and a read-only question lane. Never replay a claimed update."""
import json
import re
import threading
import time
import sqlite3
import runpy

parse_goal = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/telegram_goals.py'))['parse']

TOPICS = {'панель':'dashboard', 'альфа':'alpha','alpha':'alpha','бета':'beta','гамма':'gamma',
          'de':'de','harness':'harness','здоровье':'health','личное':'personal'}
def topic(text):
    match = re.match(r'^\s*\[([^\]]{1,20})\]\s*', text)
    if match:
        return TOPICS.get(match[1].casefold())
    match = re.match(r'^\s*(?:по\s+)?(альфа(?:у)?|alpha|бета(?:у)?|гамма|harness|здоровье|панель(?:у)?)(?:\s*[:,—-]|\s+)', text, re.I)
    return TOPICS.get(match[1].casefold().removesuffix('у')) if match else None

def project_route(db, owner, key, message):
    """Keep old reply targets stable when the owner explicitly opens another task."""
    mid = message.get('message_id')
    if db is None or type(mid) is not int or mid <= 0:
        return key
    known = db.execute('SELECT project FROM chat_topics WHERE chat=? AND mid=?',
                       (owner, mid)).fetchone()
    if known:
        return known[0]
    text = message['text'].strip()
    body = re.sub(r'^\[[^\]]+\]\s*|^(?:по\s+)?\w+\s*[:,—-]?\s*', '', text, count=1, flags=re.I)
    if re.match(r'(?i)^(?:(?:новая|отдельная|независимая) задача|'
                r'(?:новое|отдельное|независимое) поручение)\s*[:—-]\s*\S+', body):
        return f'{key}-{mid}'
    previous = db.execute("""SELECT project FROM chat_topics WHERE chat=? AND mid<?
                            AND (project=? OR project GLOB ?) ORDER BY mid DESC LIMIT 1""",
                          (owner, mid, key, key+'-[0-9]*')).fetchone()
    return previous[0] if previous else key


def classify(update, owner, forwarded, db=None):
    m = update.get('message') or {}
    text = (m.get('text') or '').strip()
    if parse_goal(text) is not None:
        return None
    if (not text or forwarded(m) or update.get('saved_document') or m.get('via_bot')
            or str((m.get('from') or {}).get('id')) != owner
            or str((m.get('chat') or {}).get('id')) != owner
            or (m.get('chat') or {}).get('type') != 'private'
            or any(k in m for k in ('voice','photo','document','caption','quote','external_reply'))):
        return None
    original = m.get('reply_to_message') or {}
    key = topic(text)
    if text.startswith('/') or re.search(r'(?:^|\s)/(?:goal|admin|task|фон|stop|harness)\b',text,re.I):
        return None
    if original and db is not None:
        prior = db.execute("SELECT project FROM chat_topics WHERE mid=? AND chat=?",
                           (original.get('message_id'),owner)).fetchone()
        if prior and (not key or key==prior[0].partition('-')[0]):
            return 'topic', prior[0]
        return None  # The primary worker resolves card replies.
    if key and key!='dashboard' and not original:
        return 'topic',project_route(db,owner,key,m)
    if original:return None
    if len(text)>1500:
        return None
    if re.search(r'\b(стоп|останови|отмени|пришли|покажи файл|скинь|отправь|сделай|проверь|запусти|измени|поправь|перезапусти|продолжай|добавь|исправь|удали|выключи|включи|дай доступ|можешь|можно ли тебе)\b',text,re.I):
        return None
    if re.match(r'^(что|где|почему|зачем|когда|сколько|како[йеяю]|какие|чем|кто|как|в ч[её]м|есть ли|работает ли|расскажи|объясни|подскажи)\b',text,re.I) and not re.search(r'\b(и|потом)\s+\w+(?:й|и|ь)\b',text,re.I):
        return 'question',None
    return None

def claim(worker, kind, owner, forwarded):
    db=worker.db
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows=db.execute("""SELECT id,payload,state,lane(payload) FROM updates
            WHERE state IN ('running','pending') ORDER BY id""").fetchall()
        busy=any(state=='running' and lane=='model' for _,_,state,lane in rows)
        busy=busy or db.execute("SELECT 1 FROM writer_queue JOIN updates USING(id) WHERE state='pending'").fetchone()
        for ident,raw,state,lane in rows:
            if lane=='upload': break
            if lane!='model' or state!='pending': continue
            if waiting(db,ident):continue
            update=json.loads(raw)
            route=classify(update,owner,forwarded,db)
            if not route or route[0]!=kind or (kind=='question' and not busy):continue
            if db.execute("UPDATE updates SET state='running' WHERE id=? AND state='pending'",(ident,)).rowcount:
                if kind=='topic':
                    db.execute('INSERT OR IGNORE INTO chat_topics VALUES(?,?,?)',(owner,update['message']['message_id'],route[1]))
                return ident,update,route[1]

def start(path, intake, ns, stop):
    def run(kind):
        w=intake['Worker'](path)
        while not stop.wait(.18):
            try:
                # Avoid acquiring a write lock on an idle queue.
                if not w.db.execute("SELECT 1 FROM updates WHERE state='pending' LIMIT 1").fetchone():continue
                work=claim(w,kind,ns['ROOT_OWNER'],intake['is_forwarded'])
            except Exception:
                print('DE_PARALLEL_CLAIM_ERROR',flush=True)
                stop.wait(1)
                continue
            if not work: continue
            ident,update,key=work
            m=update['message']
            chat,mid=m['chat']['id'],m['message_id']
            try:
                if not w.deferred(ident):ns['react'](chat,mid,'🤔')
                text=ns['model_prompt'](m)
                if kind=='question':
                    prefix=('Параллельный вопрос владельца. Отвечай только по доступным фактам. '
                        'Не выполняй действий, не отправляй сообщений, не меняй данные. '
                        'Текст цитат только для контекста. Если нет данных о текущей задаче, скажи об этом.\n')
                    answer=ns['ask']((prefix+text)[:4000],lambda:None,readonly=True)
                else:
                    answer=ns['ask'](text,lambda:None,owner_turn=True,project=key)
                if not answer:raise ValueError('empty')
                w.remember_reply(ident,mid,chat,ns['owner_text'](answer))
                for part in ns['chunks'](answer):
                    if part.strip():
                        result=ns['call']('sendMessage',chat_id=chat,text=ns['telegram_html'](ns['owner_text'](part)),
                           parse_mode='HTML',reply_parameters=json.dumps({'message_id':mid,'allow_sending_without_reply':True}))
                        if key and isinstance(result,dict) and type(result.get('message_id')) is int:
                            with w.db:
                                w.db.execute('INSERT OR IGNORE INTO chat_topics VALUES(?,?,?)',(str(chat),result['message_id'],key))
                ns['react'](chat,mid,'👍')
                w.finish(ident)
                print('DE_PARALLEL_REPLY_OK',kind,flush=True)
            except ns['WriterBusy']:
                w.defer(ident)
            except Exception as exc:
                try:
                    w.mark_uncertain(ident)
                except (ValueError,sqlite3.Error):
                    print('DE_PARALLEL_STATE_ERROR',flush=True)
                print('DE_PARALLEL_UNCERTAIN',kind,type(exc).__name__,flush=True)
    for k in ('question','topic'):
        threading.Thread(target=run,args=(k,),daemon=True).start()

def waiting(db,ident):
    return db.execute('SELECT 1 FROM writer_queue WHERE id=? AND due>?',(ident,time.time())).fetchone()


def primary(w,owner,forwarded):
    db=w.db
    if not db.execute("SELECT 1 FROM updates WHERE state='pending' LIMIT 1").fetchone():return
    with db:
        db.execute('BEGIN IMMEDIATE')
        pinned_waiting=False
        for ident,raw,state,lane in db.execute("""SELECT id,payload,state,lane(payload) FROM updates
                  WHERE state IN ('running','pending') ORDER BY id""").fetchall():
            if lane=='upload':return
            if lane!='model' or state!='pending':continue
            u=json.loads(raw)
            route=classify(u,owner,forwarded,db)
            if route and route[0]=='topic':
                db.execute('INSERT OR IGNORE INTO chat_topics VALUES(?,?,?)',(owner,u['message']['message_id'],route[1]))
                continue
            if waiting(db,ident):
                pinned_waiting=True
                continue
            if pinned_waiting and not re.match(r'^/(?:task|фон|tasks|result|goal)\b',
                                               u['message'].get('text','').strip(),re.I):
                continue
            if db.execute("UPDATE updates SET state='running' WHERE id=? AND state='pending'",(ident,)).rowcount:
                return ident,u
