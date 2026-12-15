"""Authenticated local model socket -> isolated Whisper subprocess with shared flock."""
import json,re,socket,tempfile,subprocess
from pathlib import Path
LIMIT=20*1024*1024
def process(stream,size):
    if type(size) is not int or not 0<size<=LIMIT:raise ValueError()
    data=stream.read(size)
    if len(data)!=size or not data.startswith(b'OggS'):raise ValueError()
    with tempfile.TemporaryDirectory() as work:
        source=Path(work)/'voice.ogg';source.write_bytes(data)
        cmd=['/usr/local/libexec/common/transcribe',str(source)]
        r=subprocess.run(cmd,capture_output=True,text=True,timeout=1400)
        if r.returncode or not 0<len(r.stdout.strip())<=3700:raise ValueError()
        return r.stdout.strip()
def telegram_voice(voice,get_info,download):
    size=voice.get('file_size')
    if type(size) is not int or not 0<size<=LIMIT:raise ValueError()
    info=get_info('getFile',file_id=voice['file_id'])
    path=info['file_path']
    if not re.fullmatch(r'voice/[\w-]+\.(?:oga|ogg)',path) or info.get('file_size')!=size:raise ValueError()
    data=download(path,size+1)
    if len(data)!=size or not data.startswith(b'OggS'):raise ValueError()
    return data, size

def transcribe(voice,get_info,download,endpoint):
    data, size = telegram_voice(voice, get_info, download)
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(1430);s.connect(endpoint)
        s.sendall(json.dumps({'voice_bytes':size}).encode()+b'\n')
        s.sendall(data)
        with s.makefile('rb') as f: r=json.loads(f.readline(32768))
    if not isinstance(r,dict) or not r.get('transcript'):raise ValueError()
    return r['transcript']
