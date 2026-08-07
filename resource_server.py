"""Local HTTP server for the dictionary app.

Serves the app shell, the dictionary entry pages (rendered exactly as the
dictionary defines them, with the dictionary's own CSS/JS/media), and the
JSON API (suggestions, history, favorites, export).

Everything runs on 127.0.0.1 on a random port, so the shell and the
entry pages are same-origin and dictionary scripts behave normally.
"""

import hashlib
import html as html_mod
import json
import mimetypes
import os
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from detect_resources import detect, DetectionResult
from help_page import render as render_help

UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ui')

# max headwords rendered in the full-results view (search results are
# ranked, so the most relevant matches always come first)
SEARCH_VIEW_LIMIT = 2000

_MIME = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.mjs': 'application/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.svg': 'image/svg+xml',
    '.webp': 'image/webp',
    '.bmp': 'image/bmp',
    '.tif': 'image/tiff',
    '.tiff': 'image/tiff',
    '.ico': 'image/x-icon',
    '.mp3': 'audio/mpeg',
    '.wav': 'audio/wav',
    '.ogg': 'audio/ogg',
    '.oga': 'audio/ogg',
    '.spx': 'audio/ogg',
    '.flac': 'audio/flac',
    '.m4a': 'audio/mp4',
    '.aac': 'audio/aac',
    '.mp4': 'video/mp4',
    '.webm': 'video/webm',
    '.woff': 'font/woff',
    '.woff2': 'font/woff2',
    '.ttf': 'font/ttf',
    '.otf': 'font/otf',
    '.eot': 'application/vnd.ms-fontobject',
    '.txt': 'text/plain; charset=utf-8',
    '.pdf': 'application/pdf',
    '.swf': 'application/x-shockwave-flash',
}

_SOUND_HREF_RE = re.compile(r'(href|src)=["\']sound://([^"\']+)["\']', re.IGNORECASE)
_SOUND_TAG_RE = re.compile(r'\[sound:([^\]]+)\]', re.IGNORECASE)
# Some dictionaries reference images as file://x_apple.jpg; the web
# engine blocks file:// from http pages, so they are rewritten to our
# own /base/ route (which resolves them from disk or the MDD)
_FILE_URL_RE = re.compile(r'file:///?([^\s"\'<>]+)', re.IGNORECASE)


def _path_key(path):
    return os.path.normcase(os.path.realpath(path))


def _md5_file(path):
    """Content hash of a file (chunked, memory friendly)."""
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


# Dictionaries may use internal headwords for thesaurus/category pages
# (e.g. Cambridge CALD's ``&000_...``).  They are only transit stations,
# so they are excluded from history and favorites.
_INTERNAL_WORD_RE = re.compile(r'^[&@]\d+_')


def _is_internal_word(word):
    return bool(_INTERNAL_WORD_RE.match(word))


class Dictionary:
    """One dictionary.

    *mdx*/*mdd* may be ``None``: a dictionary is then a lightweight
    "stub" (header-only metadata) used to list it in the dict menu;
    the full key index is loaded on demand when it is activated.
    """

    def __init__(self, mdx_path, mdx, mdd, dict_dir, detection,
                 title=None, entries=0):
        self.mdx_path = mdx_path
        self.id = os.path.splitext(os.path.basename(mdx_path))[0]
        self.mdx = mdx
        self.mdd = mdd
        self.dict_dir = dict_dir
        self.detection = detection
        self._title = title
        self._entries = entries

    @property
    def loaded(self):
        return self.mdx is not None

    @property
    def entry_count(self):
        if self.mdx is not None:
            return self.mdx.entry_count
        return self._entries or 0

    @property
    def title(self):
        title = self._title
        if self.mdx is not None:
            title = self.mdx.title
        if title in ('Title (No HTML code allowed)', None, ''):
            title = self.id
        return title

    def close(self):
        """Release the readers (idempotent, safe on stubs)."""
        for attr in ('mdx', 'mdd'):
            reader = getattr(self, attr, None)
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass
                setattr(self, attr, None)


class ResourceServer:
    def __init__(self, dicts, store, ui_dir=UI_DIR, log=None):
        self.dicts = dicts  # list of Dictionary
        self._dicts_lock = threading.RLock()
        self._active = dicts[0] if dicts else None
        self.store = store
        self.ui_dir = ui_dir
        self.log = log or (lambda msg: None)
        self.commands = []  # (kind, payload) consumed by the Qt thread
        self._cmd_lock = threading.Lock()
        self._hashes = {}   # dict_id -> md5 of the mdx file (lazy cache)
        self._httpd = ThreadingHTTPServer(('127.0.0.1', 0), self._handler())
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                         daemon=True)
        self._thread.start()

    def _handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                pass

            def _send(self, code, body, ctype, headers=None):
                if isinstance(body, str):
                    body = body.encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, obj, code=200):
                self._send(code, json.dumps(obj, ensure_ascii=False),
                           'application/json; charset=utf-8')

            def _error(self, code, msg):
                body = ('<html><body style="font-family:sans-serif;margin:40px">'
                        '<h2>%d</h2><p>%s</p></body></html>' % (code, html_mod.escape(msg)))
                self._send(code, body, 'text/html; charset=utf-8')

            def do_GET(self):
                try:
                    self._body = b''
                    self._route()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    server.log('request error %s: %r' % (self.path, e))
                    try:
                        self._error(500, str(e))
                    except Exception:
                        pass

            def do_POST(self):
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    self._body = self.rfile.read(length) if length else b''
                    self._route()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    server.log('request error %s: %r' % (self.path, e))
                    try:
                        self._error(500, str(e))
                    except Exception:
                        pass

            def _route(self):
                path = urllib.parse.urlsplit(self.path).path
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if path in ('/', '/index.html'):
                    return self._shell()
                if path == '/shell.css':
                    return self._ui_file('shell.css')
                if path == '/shell.js':
                    return self._ui_file('shell.js')
                if path == '/dictshell.js':
                    return self._ui_file('dictshell.js')
                if path == '/help':
                    return self._send(200, render_help(),
                                      'text/html; charset=utf-8')
                if path.startswith('/api/'):
                    return self._api(path, query)
                if path.startswith('/entry/'):
                    return self._entry(path)
                if path.startswith('/base/'):
                    return self._resource(path[6:], query)
                if path.startswith('/res/sound/'):
                    return self._resource('sound/' + path[11:], query, audio=True)
                # catch-all: entries may reference resources by absolute
                # paths (e.g. /media/english/...); resolve from disk or MDD
                return self._resource(path.lstrip('/'), query)

            # -- pages ---------------------------------------------------

            def _shell(self):
                shell = os.path.join(server.ui_dir, 'shell.html')
                try:
                    with open(shell, 'rb') as f:
                        body = f.read()
                except OSError:
                    return self._error(500, 'shell.html missing')
                self._send(200, body, 'text/html; charset=utf-8')

            def _ui_file(self, name):
                path = os.path.join(server.ui_dir, name)
                try:
                    with open(path, 'rb') as f:
                        body = f.read()
                except OSError:
                    return self._error(404, name)
                ctype = _MIME.get(os.path.splitext(name)[1].lower(),
                                  'application/octet-stream')
                self._send(200, body, ctype)

            def _active_dict(self):
                with server._dicts_lock:
                    return server._active

            def _entry(self, path):
                word = urllib.parse.unquote(path[len('/entry/'):])
                d = self._active_dict()
                if d is None:
                    return self._error(404, '请先导入词典再查询')
                entry = d.mdx.get(word)
                if entry is None:
                    return self._error(
                        404,
                        '词典中没有「%s」，请检查拼写，或切换到其他词典查询'
                        % html_mod.escape(word))
                if not _is_internal_word(word):
                    server.store.add(d.id, word)
                page = server.build_entry_page(d, word, entry)
                self._send(200, page, 'text/html; charset=utf-8')

            def _resource(self, name, query, audio=False):
                d = self._active_dict()
                if d is None:
                    return self._error(404, '请先导入词典再查询')
                name = urllib.parse.unquote(name)
                data, ctype = server.resolve_resource(d, name, audio)
                if data is None:
                    return self._error(404, 'resource not found: ' + name)
                ctype = ctype or _MIME.get(
                    os.path.splitext(name)[1].lower(), 'application/octet-stream')
                headers = None
                rng = self.headers.get('Range')
                if rng:
                    m = re.match(r'bytes=(\d*)-(\d*)', rng)
                    if m:
                        start_s, end_s = m.group(1), m.group(2)
                        total = len(data)
                        start = int(start_s) if start_s else 0
                        end = int(end_s) if end_s else total - 1
                        end = min(end, total - 1)
                        if start <= end:
                            headers = {
                                'Content-Range': 'bytes %d-%d/%d'
                                                 % (start, end, total),
                                'Accept-Ranges': 'bytes',
                            }
                            self.send_response(206)
                            self.send_header('Content-Type', ctype)
                            self.send_header('Content-Length', str(end - start + 1))
                            for k, v in (headers or {}).items():
                                self.send_header(k, v)
                            self.end_headers()
                            try:
                                self.wfile.write(data[start:end + 1])
                            except (BrokenPipeError, ConnectionResetError):
                                pass
                            return
                self._send(200, data, ctype, headers)

            # -- api -----------------------------------------------------

            def _api(self, path, query):
                if path == '/api/dicts':
                    return self._api_dicts()
                if path == '/api/dicts/switch':
                    return self._api_switch(query)
                if path == '/api/suggest':
                    q = query.get('q', [''])[0]
                    d = self._active_dict()
                    items = d.mdx.suggest(q, 50) if d else []
                    return self._json({'items': items})
                if path == '/api/search':
                    # full-results view: every match (substring/wildcard),
                    # ranked, with the true total so the UI can say how
                    # many matches there are beyond the rendered cap
                    q = query.get('q', [''])[0]
                    d = self._active_dict()
                    if not d:
                        return self._json({'items': [], 'total': 0})
                    items = d.mdx.suggest(q, None)
                    return self._json({'items': items[:SEARCH_VIEW_LIMIT],
                                       'total': len(items)})
                if path == '/api/check':
                    word = query.get('word', [''])[0]
                    d = self._active_dict()
                    return self._json({'found': bool(d and d.mdx.has(word))})
                if path == '/api/zoom':
                    try:
                        d = int(query.get('d', ['0'])[0])
                    except ValueError:
                        d = 0
                    with server._cmd_lock:
                        server.commands.append(('zoom', d))
                    return self._json({'ok': True})
                if path == '/api/play':
                    f = query.get('f', [''])[0]
                    if f:
                        with server._cmd_lock:
                            server.commands.append(('play_sound', f))
                    return self._json({'ok': True})
                if path == '/api/history':
                    return self._json({'items': server.store.history()})
                if path == '/api/history/remove':
                    word = query.get('word', [''])[0]
                    dict_id = query.get('dict', [''])[0]
                    if not dict_id:
                        d = self._active_dict()
                        dict_id = d.id if d else ''
                    if dict_id:
                        server.store.remove(dict_id, word)
                    return self._json({'ok': True})
                if path == '/api/history/clear':
                    server.store.clear_history()
                    return self._json({'ok': True})
                if path == '/api/remove-batch':
                    kind = query.get('kind', ['history'])[0]
                    try:
                        data = json.loads(self._body.decode('utf-8') or '{}')
                    except (ValueError, UnicodeDecodeError):
                        data = {}
                    for it in data.get('items', []):
                        dict_id = it.get('dict', '')
                        word = it.get('word', '')
                        if not dict_id or not word:
                            continue
                        if kind == 'fav':
                            server.store.unfavorite(dict_id, word)
                        else:
                            server.store.remove(dict_id, word)
                    return self._json({'ok': True})
                if path == '/api/fav':
                    return self._json({'items': server.store.favorites()})
                if path == '/api/fav/add':
                    word = query.get('word', [''])[0]
                    d = self._active_dict()
                    if d and not _is_internal_word(word):
                        server.store.favorite(d.id, word)
                    return self._json({'ok': True})
                if path == '/api/fav/remove':
                    word = query.get('word', [''])[0]
                    dict_id = query.get('dict', [''])[0]
                    if not dict_id:
                        d = self._active_dict()
                        dict_id = d.id if d else ''
                    if dict_id:
                        server.store.unfavorite(dict_id, word)
                    return self._json({'ok': True})
                if path == '/api/fav/clear':
                    server.store.clear_favorites()
                    return self._json({'ok': True})
                if path == '/api/export':
                    kind = query.get('kind', ['history'])[0]
                    data = server.store.export_csv(kind)
                    self._send(200, data, 'text/csv; charset=utf-8')
                    return
                if path == '/api/export-selected':
                    kind = query.get('kind', ['history'])[0]
                    try:
                        items = json.loads(query.get('items', ['[]'])[0])
                    except (ValueError, UnicodeDecodeError):
                        items = []
                    pairs = [(it.get('dict', ''), it.get('word', ''))
                             for it in items if isinstance(it, dict)]
                    data = server.store.export_csv_selected(kind, pairs)
                    self._send(200, data, 'text/csv; charset=utf-8')
                    return
                if path == '/api/dicts/pick':
                    with server._cmd_lock:
                        server.commands.append(('pick_dictionary', None))
                    return self._json({'ok': True})
                if path == '/api/dicts/remove':
                    name = query.get('name', [''])[0]
                    try:
                        ok = server.remove_dictionary(name)
                    except OSError as e:
                        return self._error(500, '删除文件失败：%s' % e)
                    if not ok:
                        return self._error(404, 'dictionary not found')
                    return self._json({'ok': True})
                if path == '/api/status':
                    return self._json(server.status())
                self._error(404, 'unknown api')

            def _api_dicts(self):
                with server._dicts_lock:
                    items = []
                    for d in server.dicts:
                        items.append({
                            'id': d.id,
                            'title': d.title,
                            'entries': d.entry_count,
                            'resources': d.mdd.file_count if d.mdd else 0,
                            'active': d is server._active,
                        })
                    return self._json({'items': items})

            def _api_switch(self, query):
                name = query.get('name', [''])[0]
                with server._dicts_lock:
                    target = None
                    for d in server.dicts:
                        if d.id == name:
                            target = d
                            break
                    if target is None:
                        return self._error(404, 'dictionary not found')
                    if target.loaded:
                        server._active = target
                        return self._json({'ok': True, 'id': target.id})
                # not loaded yet: the Qt thread loads it in the
                # background (with a progress popup) and then activates it
                with server._cmd_lock:
                    server.commands.append(('switch_dict', name))
                return self._json({'ok': True, 'async': True})

        return Handler

    # -- helpers ----------------------------------------------------------

    def remove_dictionary(self, dict_id):
        """Remove a dictionary from the app and permanently delete the
        app's copy of its files.  History/favorites entries are kept:
        they are not strongly tied to a dictionary.

        Returns True on success, False if the dictionary is unknown.
        """
        with self._dicts_lock:
            target = None
            for d in self.dicts:
                if d.id == dict_id:
                    target = d
                    break
            if target is None:
                return False
            self.dicts.remove(target)
            self._hashes.pop(dict_id, None)
            if self._active is target:
                self._active = None
                if self.dicts:
                    # reactivate the first remaining dictionary; the Qt
                    # thread loads it (with a popup) if it is a stub
                    with self._cmd_lock:
                        self.commands.append(('switch_dict', self.dicts[0].id))
            target.close()
            self._delete_dict_files(target)
        return True

    @staticmethod
    def _delete_dict_files(d):
        """Permanently delete the app's copy of the dictionary's files.
        Only files that belong to the dictionary are removed; a dedicated
        folder is removed only if it becomes empty, so unrelated files
        are never touched."""
        files = []
        for path in (d.mdx_path,
                     os.path.splitext(d.mdx_path)[0] + '.mdd'):
            if os.path.isfile(path):
                files.append(path)
        if d.dict_dir:
            names = []
            for name in list(d.detection.css) + list(d.detection.js):
                p = os.path.join(d.dict_dir, name)
                if os.path.isfile(p):
                    names.append(p)
            files.extend(names)
        for p in files:
            os.remove(p)
        if d.dict_dir:
            try:
                if os.path.isdir(d.dict_dir) and not os.listdir(d.dict_dir):
                    os.rmdir(d.dict_dir)
            except OSError:
                pass
        return files

    def status(self):
        d = self._active
        return {
            'dicts': len(self.dicts),
            'active': d.id if d else None,
            'entries': d.entry_count if d else 0,
        }

    def find_duplicate(self, src_path):
        """Check whether *src_path* is already imported, by content.

        Two dictionaries count as the same when their mdx files are
        byte-identical (md5).  Existing dictionaries are hashed lazily
        and cached in ``self._hashes``; file hashing happens outside
        the lock so API requests are not blocked.

        Returns the id of the existing dictionary, or None.
        """
        src_key = _path_key(src_path)
        with self._dicts_lock:
            for d in self.dicts:
                if _path_key(d.mdx_path) == src_key:
                    return d.id
        try:
            src_md5 = _md5_file(src_path)
        except OSError:
            return None
        with self._dicts_lock:
            snapshot = [(d.id, d.mdx_path) for d in self.dicts]
        for dict_id, path in snapshot:
            with self._dicts_lock:
                if dict_id in self._hashes:
                    continue
            try:
                h = _md5_file(path)
            except OSError:
                continue
            with self._dicts_lock:
                self._hashes[dict_id] = h
            if h == src_md5:
                return dict_id
        with self._dicts_lock:
            for dict_id, h in self._hashes.items():
                if h == src_md5:
                    return dict_id
        return None

    def resolve_resource(self, d, name, audio=False):
        """Find *name* for dictionary *d*: disk first, then the MDD.
        ``sound/`` prefixed names also try without the prefix (both
        ``\\sound\\uk\\x.mp3`` and ``\\uk\\x.mp3`` conventions)."""
        candidates = [name]
        if name.lower().startswith('sound/'):
            candidates.append(name[len('sound/'):])
        for cand in candidates:
            if d.dict_dir:
                cand_path = os.path.join(d.dict_dir, cand)
                if os.path.isfile(cand_path):
                    try:
                        with open(cand_path, 'rb') as f:
                            return f.read(), _MIME.get(
                                os.path.splitext(cand)[1].lower())
                    except OSError:
                        pass
            if d.mdd is not None:
                data = d.mdd.get(cand)
                if data is not None:
                    return data, _MIME.get(os.path.splitext(cand)[1].lower())
        return None, None

    def build_entry_page(self, d, word, entry):
        """Wrap the raw dictionary HTML into a full page, adding the
        dictionary's own CSS/JS (auto-detected) and nothing else."""
        det = d.detection
        base = 'http://127.0.0.1:%d/base/' % self.port
        css_links = ''.join(
            '<link rel="stylesheet" type="text/css" href="%s">'
            % urllib.parse.quote(n) for n in det.css)
        js_tags = ''.join(
            '<script src="%s"></script>' % urllib.parse.quote(n)
            for n in det.js)
        # sound:// links -> playable http urls
        entry = _SOUND_HREF_RE.sub(r'\1="/res/sound/\2"', entry)
        # file:// images -> served through our /base/ route (the web
        # engine blocks file:// from http pages)
        entry = _FILE_URL_RE.sub(
            lambda m: '/base/' + urllib.parse.quote(m.group(1)), entry)
        if d.mdx.format == 'PlainText':
            entry = html_mod.escape(entry).replace('\n', '<br>')
        entry = _SOUND_TAG_RE.sub(
            lambda m: '<span class="mdx-sound" data-src="/res/sound/%s">\u25b6</span>'
                      % urllib.parse.quote(m.group(1)), entry)
        page = (
            '<!DOCTYPE html><html><head>\n'
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<base href="%s">\n%s</head>\n'
            '<body class="mdx-entry">\n%s\n%s'
            '<script src="http://127.0.0.1:%d/dictshell.js"></script>\n'
            '</body></html>'
            % (base, css_links, entry, js_tags, self.port)
        )
        return page

    def pop_commands(self):
        with self._cmd_lock:
            out = list(self.commands)
            self.commands.clear()
            return out

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
