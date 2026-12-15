"""Recognize direct instructions from the configured owner in Telegram."""

def is_direct(message, owner, forwarded):
    if forwarded or owner is None:
        return False
    chat = message.get('chat') or {}
    sender = message.get('from') or {}
    return (chat.get('type') == 'private' and str(chat.get('id')) == str(owner)
            and str(sender.get('id')) == str(owner))


def owner_prompt(text):
    return "Запрос из личного чата. Только анализ без изменения файлов и повышения прав.\n" + text
