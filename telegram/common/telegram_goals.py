"""Owner goal commands for the existing Telegram transport and model socket."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import secrets
import select
import socket
import sqlite3
import subprocess
import time
from uuid import UUID


STATES = {
    'active': 'активна', 'paused': 'на паузе', 'blocked': 'заблокирована',
    'budgetLimited': 'лимит токенов исчерпан', 'usageLimited': 'ограничение аккаунта',
    'complete': 'завершена',
}
BOUND = re.compile(r'^([0-9][0-9 \u00a0\u202f]{0,20})([kк])?(?:\s*токен(?:ов|а)?)?$', re.I)
NATURAL = (
    (r'(?:создай|поставь|запусти) (?:новую )?цель\s*[:—-]?\s*(.*)', 'create'),
    (r'(?:обнови|измени|уточни) (?:текст |описание )?цели\s*[:—-]?\s*(.*)', 'update'),
    (r'(?:обнови|измени) цель\s*[:—-]?\s*(.*)', 'update'),
    (r'(?:поставь|установи|измени|подними|увеличь|снизь|повысь) (?:общий )?(?:бюджет|лимит)(?: токенов)? (?:текущей )?цели\s*(?:(?:на|до|в) )?[:—-]?\s*(.*)', 'budget'),
    (r'(?:покажи|проверь|прочитай) (?:текущий )?(?:статус|бюджет|лимит) (?:текущей )?цели', 'status'),
    (r'(?:покажи|проверь) (?:текущую )?цель', 'status'),
    (r'(?:останови|приостанови|поставь на паузу) (?:текущую )?цель', 'pause'),
    (r'(?:возобнови|продолжи) (?:текущую )?цель', 'resume'),
    (r'(?:очисти|удали|сними) (?:текущую )?цель', 'clear'),
    (r'подтверждаю очистку цели\s+([0-9a-f]{12})', 'confirm'),
)
ACTIONS = {'status', 'create', 'update', 'budget', 'pause', 'resume', 'clear', 'confirm'}


class GoalError(Exception):
    pass


def parse(text):
    text = text.strip()
    match = re.fullmatch(r'/goal(?:@(?:example_cli_bot|example_pult_bot))?(?:\s+([a-z]+)(?:\s+(.*))?)?',
                         text, re.I | re.S)
    if match:
        action = (match[1] or 'status').lower()
        action = {'stop': 'pause', 'edit': 'update', 'set': 'update'}.get(action, action)
        return action, (match[2] or '').strip()
    if re.match(r'^/goal\b', text, re.I):
        return '', ''
    for pattern, action in NATURAL:
        match = re.fullmatch(pattern, text.rstrip('.?!').strip(), re.I | re.S)
        if match:
            return action, match[1].strip() if match.lastindex else ''
    return None


def budget(argument):
    match = BOUND.fullmatch(argument)
    if not match:
        raise GoalError('Укажи новый общий лимит числом, например «Установи бюджет цели 150000».')
    value = int(''.join(match[1].split())) * (1000 if match[2] else 1)
    if not 0 < value <= (1 << 63) - 1:
        raise GoalError('Бюджет должен быть положительным целым числом.')
    return value


class AppServer:
    def __init__(self, cli):
        self.cli = cli
        self.sequence = 0

    def __enter__(self):
        self.process = subprocess.Popen(
            [self.cli, 'app-server', '--listen', 'stdio://', '--enable', 'goals'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.pending = b''
        self.deadline = time.monotonic() + 16
        try:
            self.request('initialize', {
                'clientInfo': {'name': 'de-telegram-goals', 'version': '1'},
                'capabilities': {'experimentalApi': True},
            })
            self.send({'method': 'initialized'})
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()

    def send(self, packet):
        self.process.stdin.write((json.dumps(packet, ensure_ascii=False) + '\n').encode())

    def request(self, method, params):
        self.sequence += 1
        self.send({'id': self.sequence, 'method': method, 'params': params})
        while True:
            if b'\n' not in self.pending:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise TimeoutError('Codex app-server не ответил вовремя')
                data = self.process.stdout.read(65536)
                if not data:
                    raise OSError('Codex app-server закрыл соединение')
                self.pending += data
                if len(self.pending) > 2**20:
                    raise OSError('Слишком большой ответ Codex app-server')
                continue
            line, self.pending = self.pending.split(b'\n', 1)
            reply = json.loads(line)
            if reply.get('id') != self.sequence or 'method' in reply:
                continue
            if 'error' in reply:
                message = str(reply['error'].get('message', 'операция отклонена'))
                if re.fullmatch(r'goal token budget \d+ exceeds the maximum allowed goal token budget of \d+', message):
                    limit = message.rsplit(' ', 1)[-1]
                    raise GoalError(f'Codex отклонил бюджет. Максимум в текущем профиле: {limit} токенов.')
                if 'budget' in message.lower() and re.fullmatch(r'[a-zA-Z0-9 .,()_:;-]{1,240}', message):
                    raise GoalError('Codex отклонил бюджет. ' + message)
                raise GoalError(f'Codex отклонил {method}, код {reply["error"].get("code")}. Сверь статус цели.')
            return reply['result']


def fingerprint(thread, goal):
    state = [thread, *[goal.get(key) for key in ('createdAt', 'objective', 'status', 'tokenBudget')]]
    return hashlib.sha256(json.dumps(state, ensure_ascii=False).encode()).hexdigest()


def describe(goal):
    used = goal['tokensUsed']
    limit = goal['tokenBudget']
    return (f'Цель {STATES.get(goal["status"], goal["status"])}. '
            f'Расход {used} из {limit} токенов.\n{goal["objective"]}'
            if limit is not None else
            f'Цель {STATES.get(goal["status"], goal["status"])}. '
            f'Расход {used} токенов. Общий бюджет не задан.\n{goal["objective"]}')


def control(api, thread, action, argument):
    scope = {'threadId': thread}
    goal = api.request('thread/goal/get', scope)['goal']
    if action == 'status':
        return {'text': describe(goal) if goal else 'В этом диалоге цели нет.'}
    if action == 'create' and goal:
        raise GoalError('В диалоге уже есть цель. Используй «Обнови цель» или сначала очисти текущую.')
    if action != 'create' and not goal:
        raise GoalError('В этом диалоге цели нет. Её можно создать командой «Создай цель: …».')
    if action == 'inspect_clear':
        return {'fingerprint': fingerprint(thread, goal), 'text': describe(goal)}
    if action == 'confirmed_clear':
        if fingerprint(thread, goal) != argument:
            raise GoalError('Цель изменилась после запроса. Запроси очистку заново.')
        result = api.request('thread/goal/clear', {**scope, 'origin': 'user'})
        if not result['cleared'] or api.request('thread/goal/get', scope)['goal'] is not None:
            raise GoalError('Очистка не подтверждена. Сверь статус перед повтором.')
        return {'text': 'Цель очищена. История диалога сохранена.'}
    patch = {}
    if action in ('create', 'update'):
        patch = {'objective': argument}
    elif action == 'budget':
        patch = {'tokenBudget': argument}
    elif action == 'pause':
        if goal['status'] != 'active':
            return {'text': describe(goal)}
        patch = {'status': 'paused'}
    elif action == 'resume':
        if goal['status'] == 'active':
            return {'text': describe(goal)}
        if goal['status'] in {'complete', 'usageLimited'}:
            raise GoalError('Codex не возобновляет завершённую цель или цель под ограничением аккаунта.')
        if goal['status'] == 'budgetLimited' and goal['tokenBudget'] is not None and goal['tokensUsed'] >= goal['tokenBudget']:
            raise GoalError('Бюджет исчерпан. Сначала установи общий бюджет выше фактического расхода.')
        patch = {'status': 'active'}
    else:
        raise GoalError('Операция цели не поддерживается.')
    api.request('thread/goal/set', {**scope, **patch, 'origin': 'user'})
    observed = api.request('thread/goal/get', scope)['goal']
    if not observed or any(observed.get(key) != value for key, value in patch.items()):
        raise GoalError('Состояние Codex отличается от запрошенного. Сверь статус перед повтором.')
    return {'text': describe(observed)}


def model_response(packet, session, cli, lock):
    try:
        if not isinstance(packet, dict) or set(packet) != {'action', 'argument'}:
            raise GoalError('Некорректный запрос управления целью.')
        action, argument = packet['action'], packet['argument']
        if action in {'create', 'update'} and (not isinstance(argument, str) or not 1 <= len(argument) <= 3400):
            raise GoalError('Укажи описание цели после команды, до 3400 символов.')
        if action == 'budget' and (type(argument) is not int or not 0 < argument <= (1 << 63) - 1):
            raise GoalError('Бюджет должен быть положительным целым числом.')
        if not lock.acquire(blocking=False):
            raise GoalError('Codex уже выполняет ход в этом диалоге. Повтори действие после его завершения.')
        try:
            if not session.is_file():
                raise GoalError('У Telegram-диалога ещё нет сессии Codex. Сначала отправь обычное сообщение.')
            thread = str(UUID(session.read_text().strip()))
            with AppServer(cli) as api:
                return control(api, thread, action, argument)
        finally:
            lock.release()
    except GoalError as error:
        return {'text': str(error), 'denied': True}
    except (OSError, ValueError, KeyError, TypeError):
        return {'text': 'Codex не подтвердил операцию. Проверь статус цели перед повтором.', 'denied': True}


def forward(endpoint, action, argument):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(23)
        client.connect(endpoint)
        client.sendall((json.dumps({'telegram_goal': {'action': action, 'argument': argument}},
                                   ensure_ascii=False) + '\n').encode())
        with client.makefile('rb') as stream:
            return json.loads(stream.readline(65537))


def route(path, endpoint, message, text, owner_direct):
    request = parse(text)
    if request is None:
        return None
    if not owner_direct or any(message.get(field) for field in ('quote', 'external_reply', 'via_bot', 'sender_chat')):
        return 'Управление целью доступно только по прямому сообщению владельца.'
    action, argument = request
    if action not in ACTIONS or (argument and action in {'status', 'pause', 'resume', 'clear'}):
        return 'Доступно: /goal, /goal create, /goal update, /goal budget, /goal pause, /goal resume, /goal clear.'
    try:
        if action in {'create', 'update'} and not argument:
            raise GoalError('Добавь описание цели после команды.')
        if action == 'budget':
            argument = budget(argument)
    except GoalError as error:
        return str(error)
    mid = message['message_id']
    with closing(sqlite3.connect(path, timeout=5)) as db:
        with db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS operations (
                    mid INTEGER PRIMARY KEY, action TEXT NOT NULL, state TEXT NOT NULL,
                    reply TEXT, ts INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS confirmations (
                    code TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, expires INTEGER NOT NULL);
            """)
            prior = db.execute('SELECT state,reply FROM operations WHERE mid=?', (mid,)).fetchone()
            if prior:
                return prior[1] or 'Исход предыдущего запроса ещё не подтверждён. Проверь статус цели.'
            db.execute("INSERT INTO operations VALUES (?,?,'running',NULL,?)", (mid, action, int(time.time())))
        try:
            if action == 'clear':
                result = forward(endpoint, 'inspect_clear', '')
                reply = result['text']
                if 'fingerprint' in result:
                    code = secrets.token_hex(6)
                    with db:
                        db.execute('DELETE FROM confirmations')
                        db.execute('INSERT INTO confirmations VALUES (?,?,?)',
                                   (code, result['fingerprint'], int(time.time()) + 600))
                    reply = f'{reply}\nДля очистки в течение 10 минут отправь «Подтверждаю очистку цели {code}».'
            elif action == 'confirm':
                with db:
                    confirmation = db.execute('DELETE FROM confirmations WHERE code=? AND expires>? RETURNING fingerprint',
                                              (argument.lower(), int(time.time()))).fetchone()
                if not confirmation:
                    raise GoalError('Код очистки недействителен или просрочен. Запроси очистку заново.')
                result = forward(endpoint, 'confirmed_clear', confirmation[0])
                reply = result['text']
            else:
                result = forward(endpoint, action, argument)
                reply = result['text']
            state = 'denied' if result.get('denied') else 'verified'
        except GoalError as error:
            reply, state = str(error), 'denied'
        except (OSError, ValueError, KeyError, TypeError):
            reply, state = 'Исход операции не подтверждён. Проверь статус цели перед повтором.', 'uncertain'
        with db:
            db.execute('UPDATE operations SET state=?,reply=? WHERE mid=?', (state, reply, mid))
        return reply
