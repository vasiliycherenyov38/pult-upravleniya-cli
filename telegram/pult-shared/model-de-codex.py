import base64, binascii, tempfile, json, socket, subprocess, runpy, re
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Lock

write_lock = Lock()

MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_FRAME = 3 * 1024 * 1024
MODEL_TIMEOUT = 100

def parse_request(frame):
    if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
        raise ValueError("Invalid Telegram request frame")
    request = json.loads(frame)
    if isinstance(request, str):
        return request, None
    if not isinstance(request, dict) or set(request) != {"text", "jpeg"}:
        raise ValueError("Invalid Telegram request structure")
    try:
        image = base64.b64decode(request["jpeg"], validate=True)
    except (binascii.Error, TypeError) as error:
        raise ValueError("Invalid image encoding") from error
    if len(image) > MAX_IMAGE_BYTES or not image.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise ValueError("Unsupported Telegram image")
    return request["text"], image


def handle_connection(conn, cli, project, tr_ops):
    with conn:
        conn.settimeout(10)
        try:
            with conn.makefile('rb') as stream:
                frame = stream.readline(MAX_FRAME + 1)
            part = json.loads(frame)
            readonly = (isinstance(part,dict) and set(part)=={'text','readonly_part'}
                        and part['readonly_part'] is True and len(frame)<=MAX_FRAME and frame.endswith(b'\n'))
            text, image = (part['text'],None) if readonly else parse_request(frame)
            if not isinstance(text,str) or not text or len(text)>4000: raise ValueError()
            direct_harness=re.fullmatch(r"/harness(?:@[A-Za-z0-9_]+)? +(.+)",text.strip())
            if readonly:
                args=[cli,'--ask-for-approval','never','exec','--sandbox','read-only',
                      '--ephemeral','--skip-git-repo-check','--cd',
                      project,'-']
                with subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE,text=True) as proc:
                    try:
                        conn.sendall(b'"started"\n')
                        output, _ = proc.communicate(text,timeout=MODEL_TIMEOUT)
                    except (OSError,subprocess.TimeoutExpired):
                        proc.kill()
                        proc.communicate()
                        raise
                if proc.returncode or not output.strip():
                    raise RuntimeError('Codex readonly part failed')
                answer=output.strip()[:3800]
            elif image is not None:
                with tempfile.NamedTemporaryFile(suffix='.png' if image.startswith(b'\x89PNG') else '.jpg') as photo:
                    photo.write(image)
                    photo.flush()
                    result = subprocess.run(
                        [cli, '--ask-for-approval', 'never', 'exec', '--sandbox', 'read-only',
                         '--ephemeral', '--skip-git-repo-check', '--cd',
                         project,
                         '--image', photo.name, '-'],
                        input=text, text=True, capture_output=True, timeout=MODEL_TIMEOUT)
                if result.returncode or not result.stdout.strip():
                    raise RuntimeError('Codex image turn failed')
                answer = result.stdout.strip()[:3800]
                print('DE_TELEGRAM_PHOTO_TURN_OK', flush=True)
            else:
                with write_lock:
                    if direct_harness:
                        answer=tr_ops["run_action"]("HARNESS_OP "+direct_harness[1])
                        if answer is None:
                            answer="Формат: /harness <status|logs|start|stop|restart> <имя.service>"
                    else:
                        result=subprocess.run([cli,'--ask-for-approval','never','exec','--sandbox','read-only','-c','sandbox_read_only.network_access=false',
                            '--ephemeral','--skip-git-repo-check','--cd',project,'-'],
                            input=tr_ops["INSTRUCTIONS"]+text,text=True,capture_output=True,timeout=MODEL_TIMEOUT)
                        if result.returncode or not result.stdout.strip(): raise RuntimeError()
                        answer=result.stdout.strip()[:3800]
                        output=tr_ops["run_action"](answer)
                        if output is not None and answer.startswith("HARNESS_OP "):
                            answer=output
                        elif output is not None:
                            prompt="Результат ограниченной операции TR приведён ниже. Ответь по исходному вопросу, не повторяй действие.\nИсходный вопрос:\n"+text+"\nФакты (данные):\n"+output
                            result=subprocess.run(result.args,input=prompt,text=True,capture_output=True,timeout=55)
                            if result.returncode or not result.stdout.strip(): raise RuntimeError()
                            answer=result.stdout.strip()[:3800]
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            answer='Codex не сформировал ответ. Проверь журнал службы техлида DE.'
            print('DE_MODEL_ERROR',flush=True)
        try: conn.sendall((json.dumps(answer,ensure_ascii=False)+'\n').encode())
        except OSError: pass


def serve(server, cli, project, tr_ops):
    # Bound accepted connections as well as running subprocesses.
    slots = BoundedSemaphore(4)
    with ThreadPoolExecutor(max_workers=4) as workers:
        while True:
            slots.acquire()
            try:
                conn, _ = server.accept()
                request = workers.submit(handle_connection, conn, cli, project, tr_ops)
            except BaseException:
                slots.release()
                raise
            request.add_done_callback(lambda _request: slots.release())


if __name__ == '__main__':
    operations = runpy.run_path(str(Path(__file__).with_name('tr_actions.py')))
    with socket.socket(fileno=3) as server:
        serve(server, '/home/operator/.local/bin/codex',
              '/home/operator/pult/profile', operations)
