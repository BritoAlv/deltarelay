"""Synthetic executable provider for offline supervisor tests."""

import json
from pathlib import Path
import sys

from remote_provider import CAPABILITIES


# Deliberately independent of the runner: the same contract works in any language.
EXTERNAL_PROVIDER = '''import json, os, signal, subprocess, sys, time
request = json.load(sys.stdin)
config = json.load(open(request['config_file']))
method = request['method']
with open(config['log'], 'a') as file: file.write(method + '\\n')
mode = config.get('mode')
if mode == 'hang':
    child = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'])
    with open(config['child_pid'], 'w') as file: file.write(str(child.pid))
    time.sleep(120)
if mode == 'flood':
    while True: sys.stdout.write('x' * 65536); sys.stdout.flush()
if config.get('env_file'):
    with open(config['env_file'], 'w') as file: json.dump(dict(os.environ), file)
response = {'protocol_version': 1, 'id': request['id']}
if config.get('error_method') == method:
    response['error'] = {'code': config['error_code'], 'retryable': config.get('retryable', False)}
else:
    state_file = config['state_file']
    state = open(state_file).read()
    if method == 'describe': result = {'id': 'test_host', 'label': 'Custom VPS', 'capabilities': config.get('capabilities', [])}
    elif method == 'connection': result = config.get('connection', {'relay_url': config['relay_url']})
    elif method == 'status': result = {'host_state': state}
    elif method in ('host.wake', 'host.stop'):
        if method == 'host.stop' and config.get('settings_file'):
            assert json.load(open(config['settings_file'])) == {'auto_reconnect': False, 'auto_wake': False}
        state = 'running' if method == 'host.wake' else 'stopped'
        with open(state_file, 'w') as file: file.write(state)
        result = {'host_state': 'stopping' if config.get('async_stop') and method == 'host.stop' else state}
    else: result = {'state_id': config.get('result_identity', request['params']['expected_state_id'])}
    response['result'] = config.get('result', result)
if mode == 'wrong_id': response['id'] = 'other'
if mode == 'version': response['protocol_version'] = 99
if mode == 'bool_version': response['protocol_version'] = True
if mode == 'extra': response['diagnostic'] = 'private-secret'
if mode == 'both': response['error'] = {'code': 'unreachable', 'retryable': True}
body = json.dumps(response)
if mode == 'duplicate': body = body[:-1] + ', "id": ' + json.dumps(request['id']) + '}'
if mode == 'trailing': body += '{}'
if mode == 'banner': body = 'private-secret\\n' + body
print(body)
'''


def configure_provider(config):
    root = Path(config['profile'])
    script = root / 'fixture-provider.py'
    script.write_text('''import json, sys
request = json.load(sys.stdin)
config = json.load(open(request['config_file']))
method = request['method']
if method == 'describe':
    result = {'id': 'fixture', 'label': 'Test host', 'capabilities': config['capabilities']}
elif method == 'connection':
    result = config['connection']
elif method in ('status', 'host.wake', 'host.stop'):
    result = {'host_state': 'stopped' if method == 'host.stop' else 'running'}
else:
    result = {'state_id': request['params']['expected_state_id']}
print(json.dumps({'protocol_version': 1, 'id': request['id'], 'result': result}))
''')
    path = root / 'fixture-provider.json'
    path.write_text(json.dumps({'capabilities': list(CAPABILITIES), 'connection': {'relay_url': config['relay_url']}}))
    path.chmod(0o600)
    config['remote'] = {'command': [sys.executable, '-B', str(script)], 'config_file': str(path)}
    return path
