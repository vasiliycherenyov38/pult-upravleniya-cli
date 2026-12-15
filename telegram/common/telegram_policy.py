"""Keep local filesystem locations out of text sent to Telegram."""

import json
import os
import re
import runpy
import stat
import subprocess

LOCAL = r'(?:file://[^\s]+|/(?:home|tmp|var|usr|opt|etc|run|mnt|srv|root|workspace|dev|proc|data)(?:/[^\s`<>"\[\]()]*)?|[A-Za-z]:[\\/][^\s`<>"\[\]()]*)'
LINK = re.compile(r'\[([^\]\n]+)\]\(<?(' + LOCAL + r')(?:[^)\n]*)>?\)')
PATH = re.compile(r'(?<![\w/.:])`?' + LOCAL + r'`?')
UPLOAD = re.compile(r'(?<![\w/.:])`?(?:upload-[\w-]+|outbox)/[^\s`<>"\[\]()]+`?')


def owner_text(text, replacement="[локальный путь скрыт]"):
    text = LINK.sub(r'\g<1>', text)
    text = PATH.sub(lambda _: replacement, text)
    return UPLOAD.sub(lambda _: replacement, text)

def chunks(text, limit=3800):
    start = size = 0
    for index, character in enumerate(text):
        width = 2 if ord(character) > 0xFFFF else 1
        if size + width > limit:
            yield text[start:index]
            start, size = index, 0
        size += width
    if start < len(text):
        yield text[start:]

LIMIT = 20 * 1024 * 1024
NAME = re.compile(r'[\w-][\w .()-]{0,135}\.[a-zA-Z0-9]{1,12}')


def read_export(name):
    if not NAME.fullmatch(name) or len(name.encode()) > 240:
        raise ValueError('bad export name')
    directory = os.open('outbox', os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError('unsafe outbox permissions')
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError('invalid export')
        if not 0 < info.st_size <= LIMIT:
            raise ValueError('bad size')
        data = file.read(info.st_size + 1)
        if len(data) != info.st_size or os.fstat(fd).st_mtime_ns != info.st_mtime_ns:
            raise ValueError('file changed')
        return data



def format_html(text):
    cards = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'pult-shared/de_telegram_cards.py'))
    return cards['telegram_html'](text)


def attachment_size(path):
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
        raise ValueError('файл должен быть обычным, непустым и не больше 20 МиБ')
    return info.st_size

def is_forwarded(message):
    return any(message.get(key) for key in ('forward_origin', 'forward_date', 'forward_from', 'forward_sender_name', 'forward_from_chat', 'is_automatic_forward'))



PHOTO_LIMIT = 10 * 1024 * 1024
PHOTO_FORMATS = {'.png': 'png_pipe', '.jpg': 'jpeg_pipe', '.jpeg': 'jpeg_pipe'}


def photo_format(name):
    return PHOTO_FORMATS.get(os.path.splitext(name)[1].lower())


def attachment_route(name, size, source):
    """Choose one Bot API method before sending. Source is bytes or an open file."""
    photo = photo_format(name)
    if photo is None:
        return 'sendDocument', 'document'
    if not 0 < size <= PHOTO_LIMIT:
        raise ValueError('Уменьши скриншот до 10 МиБ перед отправкой.')
    command = [
        '/usr/bin/ffprobe', '-v', 'error', '-f', photo, '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height', '-of', 'json', '-i', 'pipe:0',
    ]
    feed = {'input': source} if isinstance(source, bytes) else {'stdin': source}
    try:
        probed = subprocess.run(command, capture_output=True, timeout=8, check=True, **feed)
        stream = json.loads(probed.stdout)['streams'][0]
        width, height = stream['width'], stream['height']
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError('Отправь скриншот в формате PNG или JPEG.') from None
    if not (type(width) is int and type(height) is int
            and min(width, height) > 0 and width + height <= 10000
            and max(width, height) <= 20 * min(width, height)):
        raise ValueError('Уменьши размеры скриншота или раздели его на несколько изображений.')
    return 'sendPhoto', 'photo'


def attachment_id(result, chat, field, name, size, *, private=False):
    """A photo receipt contains renditions, while a document retains its file metadata."""
    if not isinstance(result, dict):
        return None
    message_chat = result.get('chat')
    if not isinstance(message_chat, dict):
        return None
    ident = result.get('message_id')
    if (str(message_chat.get('id')) != str(chat)
            or (private and message_chat.get('type') != 'private')
            or type(ident) is not int or ident <= 0):
        return None
    if field == 'photo':
        images = result.get('photo')
        if not isinstance(images, list) or not any(
            isinstance(image, dict) and isinstance(image.get('file_id'), str) and image['file_id']
            and type(image.get('width')) is int and image['width'] > 0
            and type(image.get('height')) is int and image['height'] > 0
            for image in images
        ):
            return None
    elif field == 'document':
        document = result.get('document')
        if not isinstance(document, dict) or document.get('file_name') != name or document.get('file_size') != size:
            return None
    else:
        return None
    return ident
