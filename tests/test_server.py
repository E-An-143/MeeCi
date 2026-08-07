"""Headless integration test for the resource server + readers."""

import glob
import io
import os
import sys
import urllib.request
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from history_store import HistoryStore
from mdx_reader import MdxReader, MddReader
from resource_server import ResourceServer, Dictionary
from detect_resources import detect

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_mdx():
    for p in (os.path.join(BASE, 'dicts'), BASE):
        if not os.path.isdir(p):
            continue
        for f in os.listdir(p):
            if f.lower().endswith('.mdx'):
                return os.path.join(p, f)
    return None


def main():
    out = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    sys.stdout = out

    mdx_path = find_mdx()
    if not mdx_path:
        print('no dictionary found')
        return 1
    log = lambda m: print('[log]', m)

    store = HistoryStore(os.path.join(os.environ['TEMP'], 'mdxdict_test'))

    mdx = MdxReader(mdx_path, log=log)
    mdd = None
    mdd_path = os.path.splitext(mdx_path)[0] + '.mdd'
    if os.path.exists(mdd_path):
        mdd = MddReader(mdd_path, log=log)
    det = detect(mdx, mdd, os.path.dirname(mdx_path), log)
    print('detection components:', det.components, 'css:', det.css, 'js:', det.js)

    d = Dictionary(mdx_path, mdx, mdd, os.path.dirname(mdx_path), det)
    server = ResourceServer([d], store, log=log)
    base_url = 'http://127.0.0.1:%d' % server.port
    print('server on', base_url)

    def get(path):
        with urllib.request.urlopen(base_url + path, timeout=20) as r:
            return r.status, r.read(), r.headers.get('Content-Type')

    def post(path):
        req = urllib.request.Request(base_url + path, method='POST')
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()

    # shell
    st, body, ct = get('/')
    print('shell:', st, ct, len(body))
    assert st == 200 and b'MdxDict' in body

    # dicts api
    st, body, ct = get('/api/dicts')
    data = json.loads(body)
    print('dicts:', [(x['id'], x['entries'], x['resources']) for x in data['items']])
    assert data['items'][0]['entries'] == 41978

    # suggest
    st, body, _ = get('/api/suggest?q=app')
    sug = json.loads(body)['items']
    print('suggest app:', sug[:6])
    assert sug and sug[0] == 'app'

    # entry page
    st, body, ct = get('/entry/apple')
    print('entry apple:', st, ct, len(body))
    assert st == 200
    page = body.decode('utf-8')
    assert 'OALD8C.css' in page and 'simplized-btn' in page
    # sound links rewritten
    assert 'sound://' not in page and '/res/sound/' in page
    # dictshell injected
    assert 'dictshell.js' in page

    # css from disk
    st, body, ct = get('/base/OALD8C.css')
    print('css:', st, ct, len(body))
    assert st == 200 and b'word-wrap' in body

    # image from mdd
    st, body, ct = get('/base/pic/accordion.jpg')
    print('mdd img:', st, ct, len(body))
    assert st == 200 and body[:2] == b'\xff\xd8'

    # absolute-path references (e.g. /media/...) resolve via the catch-all
    st, body, ct = get('/pic/accordion.jpg')
    assert st == 200 and body[:2] == b'\xff\xd8'

    # missing resource -> 404
    try:
        get('/base/nope.png')
        assert False, 'expected 404'
    except urllib.error.HTTPError as e:
        assert e.code == 404

    # missing word -> 404
    try:
        get('/entry/zzzzzzzz')
        assert False, 'expected 404'
    except urllib.error.HTTPError as e:
        assert e.code == 404

    # history recorded
    st, body, _ = get('/api/history')
    hist = json.loads(body)['items']
    print('history:', [(h['dict'], h['word']) for h in hist[:4]])
    assert hist and hist[0]['word'] == 'apple'

    # favorite
    post('/api/fav/add?word=run')
    st, body, _ = get('/api/fav')
    favs = json.loads(body)['items']
    assert any(f['word'] == 'run' for f in favs)

    # dicts api has no component badges
    st, body, _ = get('/api/dicts')
    item = json.loads(body)['items'][0]
    assert 'components' not in item and 'hasCss' not in item

    # export
    st, body, ct = get('/api/export?kind=history')
    print('export:', st, ct, len(body))
    assert b'apple' in body

    # switch dict + status
    st, body, _ = get('/api/status')
    print('status:', json.loads(body))

    # zoom: the request is queued for the Qt host, clamped there
    post('/api/zoom?d=1')
    post('/api/zoom?d=-1')
    cmds = server.pop_commands()
    assert ('zoom', 1) in cmds and ('zoom', -1) in cmds

    # sound playback command
    post('/api/play?f=uka____009.spx')
    cmds = server.pop_commands()
    assert ('play_sound', 'uka____009.spx') in cmds

    # kv persistence used by zoom
    store.kv_set('zoom', '1.25')
    assert store.kv_get('zoom') == '1.25'

    # removing an item with its explicit dict id works regardless of the
    # currently active dictionary
    st, body, _ = post('/api/history/remove?word=apple&dict=%s'
                       % urllib.parse.quote(d.id))
    assert json.loads(body)['ok']
    st, body, _ = get('/api/history')
    hist = json.loads(body)['items']
    assert not any(h['word'] == 'apple' for h in hist)

    # batch remove (multi-select) for favorites
    post('/api/fav/add?word=run')
    post('/api/fav/add?word=book')

    # export selected favourites only
    st, body, _ = get('/api/export-selected?kind=favorites&items=%s'
                      % urllib.parse.quote(json.dumps([
                          {'dict': d.id, 'word': 'run'}])))
    csv = body.decode('utf-8')
    assert 'run' in csv and 'book' not in csv

    req = urllib.request.Request(
        base_url + '/api/remove-batch?kind=fav', method='POST',
        data=json.dumps({'items': [
            {'dict': d.id, 'word': 'run'},
            {'dict': d.id, 'word': 'book'},
        ]}).encode('utf-8'),
        headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        assert json.loads(r.read())['ok']
    st, body, _ = get('/api/fav')
    favs = json.loads(body)['items']
    assert not any(f['word'] in ('run', 'book') for f in favs)

    # ---- dictionary removal -------------------------------------------
    import shutil
    import tempfile
    from make_test_dicts import write_mdx
    from detect_resources import detect as detect_fn

    tmp = tempfile.mkdtemp(prefix='remove_test_')
    try:
        syn_dir = os.path.join(tmp, 'TestDict')
        os.makedirs(syn_dir)
        syn_path = os.path.join(syn_dir, 'test.mdx')
        write_mdx(syn_path, [('apple', '<div>fruit</div>'),
                             ('&000_TestCat', '<div>category</div>')])
        with open(os.path.join(syn_dir, 'test.css'), 'w') as f:
            f.write('body{}')
        with open(os.path.join(syn_dir, 'test.png'), 'wb') as f:
            f.write(b'\x89PNG')
        syn_mdx = MdxReader(syn_path)
        syn_det = detect_fn(syn_mdx, None, syn_dir)
        syn_dict = Dictionary(syn_path, syn_mdx, None, syn_dir, syn_det)
        with server._dicts_lock:
            server.dicts.append(syn_dict)

        st, body, _ = get('/api/dicts')
        ids = [x['id'] for x in json.loads(body)['items']]
        assert syn_dict.id in ids and len(ids) == 2

        # internal thesaurus/category entries (&000_...) are transit
        # stations: not recorded in history, not favoritable
        st, body, _ = get('/entry/%s' % urllib.parse.quote('&000_TestCat'))
        assert st == 200
        post('/api/fav/add?word=%s' % urllib.parse.quote('&000_TestCat'))
        post('/api/fav/add?word=%s' % urllib.parse.quote('zz-normal-fav'))
        st, body, _ = get('/api/history')
        hist = json.loads(body)['items']
        assert not any(h['word'].startswith('&000_') for h in hist)
        st, body, _ = get('/api/fav')
        favs = json.loads(body)['items']
        assert not any(f['word'] == '&000_TestCat' for f in favs)
        assert any(f['word'] == 'zz-normal-fav' for f in favs)

        # history/favorites are NOT tied to the dictionary: record some
        # entries for it, then remove the dictionary and verify they stay
        store.add(syn_dict.id, 'remember-me')
        store.favorite(syn_dict.id, 'remember-me')

        # remove: the app's copy is permanently deleted
        st, body, _ = post('/api/dicts/remove?name=%s' % urllib.parse.quote(syn_dict.id))
        assert json.loads(body)['ok']
        assert not os.path.exists(syn_path)
        assert not os.path.exists(os.path.join(syn_dir, 'test.css'))
        assert not os.path.exists(syn_dir)  # dedicated folder removed
        st, body, _ = get('/api/dicts')
        ids = [x['id'] for x in json.loads(body)['items']]
        assert syn_dict.id not in ids
        st, body, _ = get('/api/history')
        hist = json.loads(body)['items']
        assert any(h['word'] == 'remember-me' for h in hist)
        st, body, _ = get('/api/fav')
        favs = json.loads(body)['items']
        assert any(f['word'] == 'remember-me' for f in favs)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    server.close()
    store.close()
    print('ALL SERVER TESTS PASSED')
    return 0


if __name__ == '__main__':
    sys.exit(main())
