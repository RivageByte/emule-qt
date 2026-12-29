#!/usr/bin/env python3
"""Manual #359 regression on a built emulecored, isolated Linux network namespace only.
Uses synthetic paused .torrent metadata, never downloads any payload. Not run in preparation.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


def require_isolation():
    if os.name != 'posix' or not Path('/proc/net').is_dir():
        raise SystemExit('Run only in an isolated Linux test namespace.')
    if {name for _, name in socket.if_nameindex()} != {'lo'}:
        raise SystemExit('Refusing to run: network namespace must contain only loopback.')
    with socket.socket() as test:
        test.bind(('127.0.0.1', 0))  # require loopback up


def free_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for s in sockets:
            s.bind(('127.0.0.1', 0))
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


def bstr(value):
    return str(len(value)).encode('ascii') + b':' + value


def torrent_bytes(label):
    # Minimal valid v1 info dictionary, keys sorted. Unique synthetic name and digest.
    data = f'local regression fixture {label}\n'.encode('ascii')
    name = f'emuleqt-regression-359-{label}.txt'.encode('ascii')
    info = (b'd6:lengthi' + str(len(data)).encode('ascii') + b'e4:name' + bstr(name)
            + b'12:piece lengthi16384e6:pieces' + bstr(hashlib.sha1(data).digest()) + b'e')
    return b'd4:info' + info + b'e'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--core', type=Path, required=True, help='Exact locally built emulecored executable')
    parser.add_argument('--expect-stale', action='store_true',
                        help='Only for official stock v0.8.31: require exactly the old Incoming path on the new torrent')
    args = parser.parse_args()
    require_isolation()
    core = args.core.resolve(strict=True)
    if not core.is_file() or not os.access(core, os.X_OK):
        raise SystemExit('Core is not an executable.')
    web_port, bt_port = free_ports(2)
    key = secrets.token_hex(32)  # temporary test key; never logged
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    origin = f'http://127.0.0.1:{web_port}/api/v1'
    with tempfile.TemporaryDirectory(prefix='emuleqt-359-') as tmp:
        root = Path(tmp)
        config, home, a, b, c, temp = [root / n for n in ('config','home','incoming-a','incoming-b','bt-override','temp')]
        for p in (config, home, a, b, c, temp):
            p.mkdir(mode=0o700)
        for p in ('xdg-config','xdg-data','xdg-cache','xdg-runtime'):
            (home/p).mkdir(mode=0o700)
        # JSON is a valid YAML 1.2 document; use only known preferences.yml section keys.
        preferences = {
            'general': {'autoConnect': False, 'reconnect': False},
            'directories': {'configDir': str(config), 'incomingDir': str(a), 'tempDirs': [str(temp)], 'sharedDirs': []},
            'kademlia': {'enabled': False},
            'bittorrent': {'enabled': True, 'listenPort': bt_port, 'dht': False, 'lsd': False, 'pex': False},
            'webserver': {'enabled': False, 'restApiEnabled': True, 'mcpEnabled': False,
                          'listenAddress': '127.0.0.1', 'port': web_port, 'apiKey': key, 'httpsEnabled': False, 'upnp': False},
        }
        (config/'preferences.yml').write_text(json.dumps(preferences), encoding='utf-8')
        (config/'preferences.yml').chmod(0o600)
        env = {**os.environ, 'HOME': str(home), 'XDG_CONFIG_HOME': str(home/'xdg-config'),
               'XDG_DATA_HOME': str(home/'xdg-data'), 'XDG_CACHE_HOME': str(home/'xdg-cache'),
               'XDG_RUNTIME_DIR': str(home/'xdg-runtime'), 'QT_QPA_PLATFORM': 'offscreen'}
        with (root/'core.log').open('wb') as log:
            proc = subprocess.Popen([str(core), '--config', str(config)], cwd=root, env=env,
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            def api(method, path, body=None, typ=None):
                if proc.poll() is not None:
                    raise RuntimeError(f'test core exited ({proc.returncode})')
                headers = {'X-Api-Key': key}
                if typ:
                    headers['Content-Type'] = typ
                req = urllib.request.Request(origin+path, data=body, headers=headers, method=method)
                with opener.open(req, timeout=5) as resp:
                    return json.loads(resp.read())
            def wait_get(path, predicate):
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    try:
                        value = api('GET', path)
                        if predicate(value):
                            return value
                    except (OSError, urllib.error.URLError):
                        pass
                    time.sleep(0.1)
                raise RuntimeError(f'timed out waiting for {path}')
            failures = []
            def expect_path(row, expected, label):
                actual = row.get('savePath')
                ok = isinstance(actual, str) and os.path.normpath(actual) == os.path.normpath(str(expected))
                print(f'{label}: {"PASS" if ok else "FAIL"}', flush=True)
                if not ok:
                    # No personal path in this test: all expected directories are temporary.
                    failures.append((label, os.path.normpath(str(expected)),
                                     os.path.normpath(actual) if isinstance(actual, str) else None))
            def add(label, expected):
                result = api('POST','/torrents?paused=true&category=0',torrent_bytes(label),'application/x-bittorrent')
                if result.get('outcome') != 'added' or not result.get('id'):
                    raise RuntimeError('Synthetic torrent was not added')
                path = '/torrents/'+urllib.parse.quote(result['id'], safe='')
                row = wait_get(path, lambda v: 'savePath' in v)
                if row.get('category') != 0:
                    raise RuntimeError('Unexpected category override; test invalid')
                expect_path(row, expected, label)
                return path
            def change(values):
                api('PATCH','/preferences',json.dumps(values).encode(),'application/json')
                wait_get('/preferences', lambda v: all(v.get(k)==val for k,val in values.items()))
                # REST backend emits config signal in a queued callback; observe engine ready again.
                wait_get('/torrents/status',lambda v: v.get('running') is True)
            try:
                wait_get('/torrents/status',lambda v: v.get('running') is True)
                wait_get('/preferences', lambda v: v.get('incomingDir') == str(a) and v.get('btDownloadDir') == '')
                first = add('initial-default', a)
                # This is the actual regression: no other bt setting or restart is touched.
                change({'incomingDir': str(b)})
                add('new-default-after-incoming-change', b)
                expect_path(api('GET',first),a,'existing-torrent-not-moved')
                change({'btDownloadDir': str(c)})
                add('explicit-bt-override',c)
                change({'incomingDir': str(a)})
                add('bt-override-unaffected-by-incoming',c)
                change({'btDownloadDir': ''})
                add('clearing-override-inherits-new-incoming',a)
                if args.expect_stale:
                    expected_failure = [('new-default-after-incoming-change', str(b), str(a))]
                    if failures != expected_failure:
                        raise AssertionError('Baseline did not reproduce exactly the stale directory; '
                                             f'failed cases: {[case[0] for case in failures]}')
                    print('BASELINE EXACT REPRODUCTION: new torrent used old directory A; all controls passed.')
                else:
                    if failures:
                        raise AssertionError(f'Candidate failed cases: {[case[0] for case in failures]}')
                    print('PATCHED REAL DAEMON: all six assertions passed.')
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


if __name__ == '__main__':
    main()
