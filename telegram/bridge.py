"""Portable text mode. The bot token stays in the parent process."""
import argparse
import getpass
import json
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
import urllib.request

core = runpy.run_path(str(Path(__file__).parent / 'pult/poller.py'))


def render(answer):
    for part in core['chunks'](core['owner_text'](answer)):
        data = dict(text=core['telegram_html'](part), parse_mode='HTML')
        core['format_commands'](data)
        core['format_links'](data)
        yield data


def allowed(msg, owner):
    chat = msg.get('chat', {})
    return (chat.get('type') == 'private' and chat.get('id') == owner
            and msg.get('from', {}).get('id') == owner
            and not any(k in msg for k in ('forward_origin', 'forward_date', 'via_bot')))


def respond(text, project):
    if text in ('/start', '/help'):
        return 'Введите вопрос о проекте. /ping проверяет связь без вызова модели.'
    if text == '/ping':
        return 'На связи.'
    if text.startswith('/'):
        return 'Неизвестная команда. /help'
    if not project:
        return 'Демонстрация. Получено сообщение, Codex отключён.'
    try:
        job = subprocess.run(
            ['codex', 'exec', '--ephemeral', '--sandbox', 'read-only', '-'],
            cwd=project, input=text, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return 'Codex недоступен или истекли 5 минут ожидания.'
    return job.stdout.strip() if not job.returncode and job.stdout.strip() else (
        'Нет ответа. Проверьте запуск codex exec в каталоге проекта.')


def handle(update, owner, project, api):
    msg = update.get('message', {})
    if not allowed(msg, owner):
        return
    text = msg.get('text', '').strip()
    answer = respond(text, project) if text else 'Поддерживаются только текстовые сообщения.'
    for data in render(answer):
        api('sendMessage', chat_id=owner, **data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--owner', type=int)
    mode.add_argument('--identify', action='store_true')
    parser.add_argument('--project', type=Path)
    args = parser.parse_args()
    if (not args.identify and args.owner <= 0) or not sys.stdin.isatty():
        parser.error('Укажите положительный ID и запустите в терминале.')
    if args.project and (not shutil.which('codex') or not args.project.is_dir()):
        parser.error('Проверьте каталог проекта и наличие codex в PATH.')
    token = getpass.getpass('Токен Telegram-бота (ввод скрыт): ').strip()
    if not token or '/' in token:
        parser.error('Неверный формат токена.')

    def api(method, **params):
        req = urllib.request.Request('https://api.telegram.org/bot' + token + '/' + method,
                                     data=json.dumps(params).encode(),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=40) as response:
            result = json.load(response)
        if not result.get('ok'):
            raise RuntimeError()
        return result['result']

    try:
        bot = api('getMe')
        if api('getWebhookInfo').get('url'):
            sys.exit('У бота уже настроен webhook. Используйте отдельного бота.')
        # Discard old messages so a restart never replays an old request.
        old = api('getUpdates', offset=-1, timeout=0, allowed_updates=['message'])
        offset = old[-1]['update_id'] + 1 if old else 0
        code = secrets.token_hex(8) if args.identify else None
        print('@' + bot['username'], 'Пришлите боту в личку ' + code if code else
              ('Codex' if args.project else 'Демо'), flush=True)
        while True:
            batch = api('getUpdates', offset=offset, timeout=25, allowed_updates=['message'])
            for update in batch:
                offset = update['update_id'] + 1
                if code:
                    msg = update.get('message', {})
                    uid = msg.get('from', {}).get('id')
                    if uid and allowed(msg, uid) and msg.get('text') == code:
                        print('Ваш ID:', uid)
                        return
                else:
                    handle(update, args.owner, args.project, api)
    except (OSError, ValueError, RuntimeError, KeyError):
        sys.exit('Ошибка Telegram. Проверьте сеть, токен и отсутствие второго обработчика.')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
