"""Dedicated terminal. Both the question and reply are mirrored to the owner."""
import json
import socket
import sys
import threading
import uuid

ENDPOINT = '/run/pult-cli.sock'


def exchange(packet, endpoint, timeout):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(endpoint)
        conn.sendall((json.dumps(packet,ensure_ascii=False)+'\n').encode())
        with conn.makefile('rb') as stream:
            frame = stream.readline(262144)
    if not frame.endswith(b'\n'):
        raise ValueError('incomplete bridge response')
    return json.loads(frame)


def request(text, endpoint=ENDPOINT, key=None):
    if not text.strip() or len(text)>1800:
        raise ValueError('Ожидается от 1 до 1800 символов')
    packet = {'text':text, 'id':key or str(uuid.uuid4())}
    return exchange(packet, endpoint, 1440)


def follow(stop, endpoint=ENDPOINT):
    after = 0
    offline = False
    warned = False
    while not stop.is_set():
        try:
            batch = exchange({'events_after': after}, endpoint, 5)
            events = batch['events']
            if batch.get('degraded') and not warned:
                print('\nЧасть обновлений не сохранилась в ленте. Сверь события в Telegram.',
                      file=sys.stderr, flush=True)
                warned = True
            for event in events:
                print(f"\n[{event['source']}] {event['body']}", flush=True)
                after = event['seq']
        except (OSError, ValueError, TypeError, KeyError):
            if not offline:
                print('\nЛента недоступна. Проверяю подключение.', file=sys.stderr, flush=True)
            offline = True
            stop.wait(2)
        else:
            offline = False
            if not events:
                stop.wait(0.5)


def interact():
    print('Терминал тимлида. Общая лента с Telegram. Не вводите секреты. Ctrl-D для выхода.')
    stop = threading.Event()
    threading.Thread(target=follow, args=(stop,), daemon=True).start()
    while True:
        try:
            question = input('Тимлид> ')
        except (KeyboardInterrupt,EOFError):
            stop.set()
            break
        if not question.strip() or len(question)>1800:
            print('Ожидается от 1 до 1800 символов.')
            continue
        try:
            result = request(question)
            if result.get('state') == 'busy':
                print('Терминал ещё обрабатывает запрос. Сообщение не принято.')
            elif result.get('state') != 'done':
                print('Результат не подтверждён. Перед повтором проверьте чат.')
            elif result.get('feed_synced') is False:
                answer = ''.join(c for c in result['answer'] if c.isprintable() or c in '\n\t')
                print('Ответ доставлен в Telegram, лента могла пропустить его.\n' + answer)
        except (OSError,ValueError):
            print('Связь прервана. Перед повтором проверьте чат.', file=sys.stderr)


if __name__=='__main__':
    interact()
