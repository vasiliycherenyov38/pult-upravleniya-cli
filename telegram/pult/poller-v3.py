"""Linux bridge 0.6.1. The original poller owns the only Telegram transport."""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import runpy
import socket
import sqlite3
import struct
import threading
import time
import uuid

STATE = Path('/var/lib/pult-bot')
BASE = str(Path(__file__).with_name('poller.py'))
sync = runpy.run_path(str(Path(__file__).with_name('dialog_feed.py')))


class WriterBusy(Exception):
    pass


def terminal_turn(db, packet, owner, api, ask, chunks, feed, owner_text, telegram_html):
    request = str(uuid.UUID(packet['id']))
    text = packet['text']
    if not isinstance(text, str) or not text.strip() or len(text) > 1800:
        raise ValueError('bad input')
    with db:
        inserted = db.execute("INSERT OR IGNORE INTO terminal VALUES (?, 'running')", (request,))
        if not inserted.rowcount:
            state = db.execute('SELECT state FROM terminal WHERE id=?', (request,)).fetchone()[0]
            return {'state': state}
    try:
        visible_question = 'Терминал тимлида\n' + owner_text(text)
        question = api('sendMessage', chat_id=owner, text=visible_question,
                       protect_content='true')
        def started():
            try:
                api('editMessageText', chat_id=owner, message_id=question['message_id'],
                    text=visible_question + '\n\nРабота началась.', api_timeout=3)
            except RuntimeError:
                print('DE_TERMINAL_STATUS_FAILED', flush=True)

        while True:
            try:
                answer = ask(text, lambda: None, owner_turn=True, started=started)
                break
            except WriterBusy:
                time.sleep(2)
        if not answer or not answer.strip():
            raise ValueError('empty result')
        outputs = []
        for part in chunks(answer):
            output = api('sendMessage', chat_id=owner, text=telegram_html(owner_text(part)),
                         parse_mode='HTML', protect_content='true',
                         reply_parameters=json.dumps({'message_id':question['message_id']}))
            outputs.append(output['message_id'])
    except Exception:
        with db:
            db.execute("UPDATE terminal SET state='uncertain' WHERE id=?", (request,))
        return {'state':'uncertain'}
    with db:
        db.execute("UPDATE terminal SET state='done' WHERE id=?", (request,))
    return {'state':'done','answer':answer,
            'feed_synced': all(feed.contains(f'output:{message_id}') for message_id in outputs)}


def terminal_connection(conn, uid, path, feed, turn, owner, api, ask, chunks, owner_text, telegram_html, notice):
    with conn:
        try:
            conn.settimeout(8)
            peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack('3i', peer)[1] != uid:
                return
            with conn.makefile('rb') as stream:
                data = stream.readline(16385)
            if not data.endswith(b'\n') or len(data) > 16384:
                return
            packet = json.loads(data)
            if not isinstance(packet, dict):
                return
            if set(packet) == {'events_after'}:
                result = {'events': feed.read(packet['events_after']), 'degraded': feed.degraded.is_set()}
            elif set(packet) == {'ops_notice'}:
                result = notice.send(packet['ops_notice'])
            elif set(packet) == {'id', 'text'}:
                if turn.acquire(blocking=False):
                    try:
                        with closing(sqlite3.connect(path)) as db:
                            result = terminal_turn(db, packet, owner, api, ask, chunks, feed, owner_text, telegram_html)
                    finally:
                        turn.release()
                else:
                    result = {'state': 'busy'}
            else:
                return
            conn.sendall((json.dumps(result, ensure_ascii=False) + '\n').encode())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            return


def terminal_loop(server, owner, api, ask, chunks, feed, owner_text, telegram_html, notice):
    uid = pwd.getpwnam('vasil').pw_uid
    path = STATE/'terminal-v3.sqlite3'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS terminal(id TEXT PRIMARY KEY, state TEXT NOT NULL)')
        db.execute("UPDATE terminal SET state='uncertain' WHERE state='running'")
    turn = threading.Lock()
    slots = threading.BoundedSemaphore(8)
    with ThreadPoolExecutor(max_workers=8) as pool:
        while True:
            slots.acquire()
            conn, _ = server.accept()
            job = pool.submit(terminal_connection, conn, uid, path, feed, turn, owner, api,
                              ask, chunks, owner_text, telegram_html, notice)
            job.add_done_callback(lambda future: slots.release())


def watch(fn, *args):
    def run():
        try:
            fn(*args)
        finally:
            os._exit(1)
    threading.Thread(target=run, daemon=True).start()


def start_workers(ns, owner, api, server, feed, notice):
    path = STATE/'cards.sqlite3'
    cards = ns['TaskCards'](path, api, ns['ask'])
    cards.recover()
    cards.db.close()
    stop = threading.Event()
    watch(ns['process_cards'], path, stop)
    watch(terminal_loop, server, owner, api, ns['ask'], ns['chunks'], feed,
          ns['owner_text'], ns['telegram_html'], notice)


def start(ns, server, access):
    ns['WriterBusy'] = WriterBusy
    lock = (STATE/'poller-v3.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if len(access['users']) != 1 or not str(access['users'][0]).isdigit():
        raise SystemExit('INVALID_OWNER')
    ns['ROOT_OWNER'] = str(access['users'][0])
    if {str(u) for u in access['users']} != {ns['ROOT_OWNER']} or access.get('chats'):
        raise SystemExit('DE_ALLOWLIST_INVALID')
    original = ns['call']
    ready = False
    feed = sync['DialogFeed'](STATE/'dialog-feed.sqlite3')
    notices = runpy.run_path(str(Path(__file__).with_name('ops_notice.py')))
    notice = notices['OpsNotice'](STATE/'ops-notices.sqlite3', ns['ROOT_OWNER'],
                                  original, feed, ns['owner_text'])
    observed_api = sync['observe_api'](original, feed, ns['ROOT_OWNER'], ns['accepts'])
    deliver = ns['deliver']

    def observed_document(stream, packet, token, owner):
        def confirmed(name, message_id):
            feed.store(f'document:{message_id}', 'Telegram', f'[Файл] {name}', message_id)

        return deliver(stream, packet, token, owner, on_confirm=confirmed)

    ns['deliver'] = observed_document

    def checked(method, **params):
        nonlocal ready
        result = observed_api(method, **params)
        if method=='getMe' and result.get('username','').lower()!='example_pult_bot':
            raise SystemExit('DE_WRONG_BOT')
        if method=='getWebhookInfo' and not result.get('url') and not ready:
            start_workers(ns,ns['ROOT_OWNER'],observed_api,server,feed,notice)
            ready = True
        return result

    ns['call'] = checked
    ns['main']()


if __name__=='__main__':
    os.umask(0o077)
    if os.getenv('LISTEN_PID')!=str(os.getpid()) or os.getenv('LISTEN_FDS')!='1':
        raise SystemExit('DE_EXPECT_CLI_SOCKET')
    access = json.loads((Path(os.environ['CREDENTIALS_DIRECTORY'])/'access').read_text())
    start(runpy.run_path(BASE)['main'].__globals__,socket.socket(fileno=3),access)
