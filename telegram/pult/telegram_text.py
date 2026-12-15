"""Owner-only CLI bridge. Preserve copyable commands, redact incidental paths."""
import re
import runpy

_policy = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/telegram_policy.py'))
_plain = _policy['owner_text']
_block = re.compile(r'(?ms)^```[^\n`]*\n.*?^```(?=\s*$)|`[^`\n]+`|<pre(?: [^>]*)?>.*?</pre>|<code>.*?</code>')
_command = re.compile(r'''(?ix)^\s*(?:(?:\$|PS\s+[^>\n]{1,120}>)\s+)?
    (?:sudo|doas|bash|sh|zsh|cd|ls|cat|stat|less|head|tail|find|cp|mv|mkdir|chmod|chown|
    install|systemctl|journalctl|python[0-9.]*|node|git|ssh|scp|rsync|curl|docker|icacls|
    powershell(?:\.exe)?|pwsh|cmd(?:\.exe)?|(?:Get|Set|Test|New|Start|Stop|Copy|Move|Join|Remove|Invoke|Resolve)-[a-z]+|
    \$[\w:]+\s*=|/(?:usr/)?(?:local/)?s?bin/[\w.-]+)(?=\s|$)''')
_private = re.compile(r'-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)', re.S)
_secret = re.compile(r'(?i)(?<![\w-])(?:sk-(?:proj-|svcacct-)?[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9_]{20,}|github_pat_[a-z0-9_]{20,}|\d{7,12}:[a-z0-9_-]{32,})')
_assign = re.compile(r"""(?ix)(?<![\w-])((?:[\w-]+[_-])?(?:api[_-]?key|token|password|passwd|secret|пароль)["']?\s*[:=]\s*|--(?:password|token|api-key|secret)(?:=|\s+)|\bBearer\s+)(?!"?\$)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;`<>"']+)""")
_sensitive_path = re.compile(r'(?i)(?:^|[/\\])(?:\.ssh|\.gnupg|\.aws|\.env(?:\.\w+)?|credentials?|auth\.json|[^/\\\s]+\.(?:pem|key|cred|pfx))(?=$|[/\\\s"`\x27])')
def _clean(text):
    text = _private.sub('[секрет скрыт]', text)
    text = _secret.sub('[секрет скрыт]', text)
    return _assign.sub(lambda m: m[1]+'REDACTED', text)

def _commands(text, replacement):
    text = _policy['LINK'].sub(r'\g<1>',text)
    text = _policy['UPLOAD'].sub(lambda _: replacement,text)
    return _policy['PATH'].sub(lambda m: replacement if m[0].lstrip('`').startswith('file://') or _sensitive_path.search(m[0]) else m[0],text)

def owner_text(text, replacement='[локальный путь скрыт]'):
    text = _clean(text)
    def ordinary(s):
        return ''.join((_commands if _command.match(line) else _plain)(line,replacement)
                       for line in s.splitlines(keepends=True))
    out=[];pos=0
    for m in _block.finditer(text):
        out.extend((ordinary(text[pos:m.start()]),_commands(m[0],replacement)))
        pos=m.end()
    out.append(ordinary(text[pos:]))
    return ''.join(out)
