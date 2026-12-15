from pathlib import Path
import runpy,sys,html,urllib.parse,unittest.mock as mock
base = Path(__file__).resolve().parent
root = base / "pult"
ns=runpy.run_path(str(root/'poller.py'))
f=ns['owner_text'];g=ns['telegram_html']
def render(text):
 a={'text':f(g(f(text))),'parse_mode':'HTML'}
 ns['format_commands'](a)
 return html.unescape(a['text'])
for cmd in ['sudo -n /usr/local/sbin/example-tool',r'icacls "C:\Users\User\Desktop\Example" /grant "TEST-PC\operator:(RX)"',r'icacls "C:\ProgramData\Example" /grant "TEST-PC\operator:(RX)"','python3 /opt/tool.py --input /tmp/example','sudo -n /usr/local/bin/sample && cat /var/log/example']:
 assert render(cmd)==cmd, render(cmd)
 for lang in ('bash','powershell',''):
  s='[DE] Проверка\n\n```'+lang+'\n'+cmd+'\n```\n\nГотово'
  assert render(s)=='[DE] Проверка\n\n<pre>'+cmd+'</pre>\n\nГотово',repr(render(s))
  assert runpy.run_path(str(root/'job_cards.py'))['policy']['owner_text'](s)==s
 assert render('Выполни `'+cmd+'`')=='Выполни `'+cmd+'`'
for raw in ['Подробности /home/secret/data',r'Журнал C:\Users\User\hidden','outbox/data.txt','file:///home/abc','```bash\ncat /home/test/.ssh/id_rsa\n```','`cat /etc/test.key`']:
 assert '[локальный путь скрыт]' in render(raw),render(raw)
for x in ['OPENAI_API_KEY=sk-'+'x'*38,'--password abcdef','Bearer abcdef',"PASSWORD='abcdef xyz'",'-----BEGIN PRIVATE KEY-----\nabcdef\n-----END PRIVATE KEY-----']:
 result=render('```bash\nsudo -n /usr/local/sbin/example-tool '+x+'\n```')
 assert 'abcdef' not in result and 'x'*15 not in result and '/usr/local/sbin/example-tool' in result,result
assert render('[документ](/home/user/private)')=='документ'
print('ok',root)
import io
cmd='sudo -n /usr/local/sbin/example-tool'
call=ns['call'];call.__globals__['token']='dummy'
with mock.patch('urllib.request.urlopen',return_value=io.BytesIO(b'{"ok":true,"result":{}}')) as send:
 call('sendMessage',chat_id=1,text=g(f('[DE]\n```bash\n'+cmd+'\n```')),parse_mode='HTML')
 body=urllib.parse.parse_qs(send.call_args.args[0].data.decode())
 assert body['text']==['[DE]\n<pre>'+cmd+'</pre>'],body['text']
 print('mock Telegram payload OK')
url='https://platform.openai.com/settings/organization/billing/overview'
original='Также пришли скриншот [Billing OpenAI]('+url+') с остатком кредитов и сроком действия без платёжных реквизитов.'
def outbound(s,method='sendMessage',mode=True):
 with mock.patch('urllib.request.urlopen',return_value=io.BytesIO(b'{"ok":true,"result":{}}')) as send:
  call(method,chat_id=1,text=g(f(s)) if mode else s,**({'parse_mode':'HTML'} if mode else {}))
  return {k:v[0] for k,v in urllib.parse.parse_qs(send.call_args.args[0].data.decode()).items()}
for method,mode in [('sendMessage',True),('sendMessage',False),('editMessageText',False)]:
 r=outbound(original,method,mode)
 assert r['parse_mode']=='HTML' and r['text']==original.replace('[Billing OpenAI]('+url+')','<a href="'+url+'">Billing OpenAI</a>'),r
assert outbound('[А & Б](https://example.org/a_(b)?x=1&y=2) и [В](https://example.org/)')['text']=='<a href="https://example.org/a_(b)?x=1&amp;y=2">А &amp; Б</a> и <a href="https://example.org/">В</a>'
for bad in ('javascript:alert(1)','data:text/html,x','https://a@b.test/x','https://a.test/"bad','https://a.test/&quot;bad','file:///tmp/file','https:///path'):
 assert '<a href=' not in outbound('[test]('+bad+')')['text'],bad
for wrap in ('`%s`','```bash\n%s\n```'):
 r=outbound((wrap%original)+'\n'+original)['text'];assert r.count('<a href=')==1 and original in r,r
assert outbound('a <b> & '+original,mode=False)['text'].startswith('a &lt;b&gt; &amp; ')
print('Billing, edits, mixed text, escaped URLs, code, rejected protocols OK')

bridge = runpy.run_path(str(base / 'bridge.py'))
message = {'chat': {'id': 42, 'type': 'private'}, 'from': {'id': 42}, 'text': '/ping'}
api = mock.Mock()
with mock.patch('subprocess.run') as cli:
    for override in ({'from': {'id': 99}}, {'chat': {'id': 42, 'type': 'group'}},
                     {'forward_origin': {}}, {'via_bot': {}}):
        bridge['handle']({'message': message | override}, 42, base, api)
    api.assert_not_called()
    bridge['handle']({'message': message}, 42, base, api)
    assert api.call_args.kwargs['text'] == 'На связи.'
    cli.assert_not_called()
    cli.return_value.returncode = 0
    cli.return_value.stdout = original
    bridge['handle']({'message': message | {'text': 'Вопрос'}}, 42, base, api)
    assert cli.call_args.kwargs['input'] == 'Вопрос'
    assert 'read-only' in cli.call_args.args[0]
    assert '<a href=' in api.call_args.kwargs['text']
print('Owner, group, forwarding, ping, CLI and link rendering OK')

# Exercise the actual polling loop without a bot or a model.
def fake_result(value):
    return io.BytesIO(json.dumps(dict(ok=True, result=value)).encode())


import json
updates = [{'update_id': 7, 'message': message}]
responses = [fake_result({'username': 'example_bot'}), fake_result({'url': ''}),
             fake_result([]), fake_result(updates), fake_result({}), KeyboardInterrupt()]
with mock.patch.object(sys, 'argv', ['bridge.py', '--owner', '42']), \
     mock.patch.object(sys.stdin, 'isatty', return_value=True), \
     mock.patch('getpass.getpass', return_value='dummy'), \
     mock.patch('urllib.request.urlopen', side_effect=responses) as http:
    try:
        bridge['main']()
    except KeyboardInterrupt:
        pass
    assert json.loads(http.call_args_list[4].args[0].data)['text'] == 'На связи.'
    assert json.loads(http.call_args_list[5].args[0].data)['offset'] == 8
print('Polling and offset OK')
