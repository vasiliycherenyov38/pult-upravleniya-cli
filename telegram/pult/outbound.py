"""One private Telegram attachment per authenticated owner turn."""
import json

import runpy

_policy = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/telegram_policy.py'))
LIMIT = _policy['LIMIT']
NAME = _policy['NAME']
read_export = _policy['read_export']


def prepare(reply, ticket):
    prefix = 'PULT_FILE_' + ticket + ' '
    lines = reply.rstrip().splitlines()
    if not lines or not lines[-1].startswith(prefix):
        return None
    name = lines[-1][len(prefix):].strip()
    data = read_export(name)
    return {'file': name, 'size': len(data), 'text': '\n'.join(lines[:-1]).strip()}, data


def deliver(stream, packet, token, owner, on_confirm=None):
    import requests
    name = packet['file']
    size = packet['size']
    if not NAME.fullmatch(name) or type(size) is not int or not 0 < size <= LIMIT:
        raise ValueError('invalid header')
    data = stream.read(size)
    if len(data) != size:
        raise ValueError('incomplete file')
    if not owner or not str(owner).isdigit():
        raise ValueError('missing owner')
    try:
        method, field = _policy['attachment_route'](name, size, data)
    except ValueError as error:
        return str(error)
    try:
        response = requests.post('https://api.telegram.org/bot' + token + '/' + method,
                                 data={'chat_id': owner, 'protect_content':'true'}, files={field: (name, data)},
                                 allow_redirects=False, timeout=(10, 55)).json()
        if isinstance(response,dict) and response.get('ok') is False and response.get('error_code') == 429:
            import time
            pause = response.get('parameters',{}).get('retry_after')
            if type(pause) is int and 0 < pause <= 60:
                time.sleep(pause)
            return 'Лимит отправки. Перед повтором сверь доставку и срок ожидания.'
        ident = _policy['attachment_id'](response.get('result'), owner, field, name, size, private=True) \
            if response.get('ok') is True else None
    except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError):
        ident = None
    if ident is None:
        print('LEAD_DOCUMENT_UNCERTAIN', flush=True)
        return 'Доставка файла не подтверждена. Перед повтором проверь чат.'
    print('LEAD_DOCUMENT_CONFIRMED', flush=True)
    if on_confirm is not None:
        on_confirm(name, ident)
    return packet['text'] or 'Файл отправлен.'
