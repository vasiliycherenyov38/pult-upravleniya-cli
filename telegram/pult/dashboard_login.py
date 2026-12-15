"""Private approval broker. Never exposes the bot token or the browser proof."""
import hashlib
import json
import pwd
import re
import secrets
import socket
import struct
import threading
import time

ADDRESS = '\0dashboard-owner-approval-v1'
DATA = re.compile(r'dashboard:(yes|no):([a-f0-9]{32})')


def allowed(q, owner):
    chat = (q.get('message') or {}).get('chat') or {}
    return (chat.get('type') == 'private' and str(chat.get('id')) == owner
            and str((q.get('from') or {}).get('id')) == owner
            and DATA.fullmatch(q.get('data') or '') is not None)


class Broker:
    def __init__(self, owner, api):
        self.owner, self.api = owner, api
        self.lock = threading.Lock()
        self.requests = {}
        self.starts = []

    def request(self, digest, now):
        with self.lock:
            self.requests = {k:v for k,v in self.requests.items() if v['until'] > now}
            self.starts = [t for t in self.starts if now-t < 300]
            if len(self.starts) >= 5 or (self.starts and now-self.starts[-1] < 15):
                return 'limit'
            self.starts.append(now)
            nonce = secrets.token_hex(16)
            code = f'{secrets.randbelow(1000000):06d}'
            row = dict(nonce=nonce, until=now+120, state='waiting', code=code)
            self.requests[digest] = row
        keyboard = [[{'text': label, 'callback_data': 'dashboard:'+op+':'+nonce}
                     for label,op in [('Разрешить','yes'),('Отклонить','no')]]]
        try:
            msg = self.api('sendMessage', chat_id=self.owner, protect_content='true', api_timeout=6,
                text=f'[Панель] Вход в браузере · {code}\nСверь номер на экране. Если ты не запрашивал вход или номер другой, отклони запрос. Действует 2 минуты.',
                reply_markup=json.dumps({'inline_keyboard':keyboard}))
            with self.lock:
                row['message'] = msg['message_id']
            return code
        except Exception:
            with self.lock:
                self.requests.pop(digest, None)
            return 'offline'

    def poll(self, digest, now):
        with self.lock:
            row = self.requests.get(digest)
            if not row or now >= row['until']:
                return 'expired'
            if row['state'] != 'waiting':
                del self.requests[digest]
            return row['state']

    def callback(self, q):
        if not allowed(q, self.owner):
            return
        op, nonce = DATA.fullmatch(q['data']).groups()
        mid = q['message'].get('message_id')
        result = 'Запрос истёк или уже обработан'
        changed = False
        with self.lock:
            for row in self.requests.values():
                if (mid and row.get('message') == mid and row['nonce'] == nonce
                        and row['until'] > time.monotonic() and row['state'] == 'waiting'):
                    row['state'] = 'approved' if op == 'yes' else 'denied'
                    result = 'Вход разрешён' if op == 'yes' else 'Вход отклонён'
                    changed = True
                    break
        try:
            self.api('answerCallbackQuery', callback_query_id=q['id'], text=result, api_timeout=3)
            if changed:
                self.api('editMessageText', chat_id=self.owner, message_id=mid,
                         text=f"[Панель] {row['code']} · {result}", api_timeout=3)
        except RuntimeError:
            pass

    def serve(self):
        uid = pwd.getpwnam('dashboard').pw_uid
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(ADDRESS)
            server.listen(16)
            while True:
                conn, _ = server.accept()
                with conn:
                    try:
                        conn.settimeout(2)
                        if struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1] != uid:
                            continue
                        data = conn.recv(65, socket.MSG_WAITALL)
                        if not re.fullmatch(b'[SP][0-9a-f]{64}',data):
                            continue
                        fn = self.request if data[:1] == b'S' else self.poll
                        conn.sendall(fn(data[1:].decode(),time.monotonic()).encode())
                    except OSError:
                        continue
