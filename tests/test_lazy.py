"""Lazy-loading tests: header-only dictionary stubs and on-demand
activation via the server API."""

import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, 'tests'))

from app import _disk_detection, load_dictionary, scan_dictionary  # noqa: E402
from history_store import HistoryStore  # noqa: E402
from make_test_dicts import write_mdx, write_mdd  # noqa: E402
from mdx_reader import MdxReader, MdictError, scan_mdx  # noqa: E402
from resource_server import Dictionary, ResourceServer  # noqa: E402


class TmpDir:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix='mdx_lazy_')

    def path(self, name):
        return os.path.join(self.dir, name)

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def make_dict(t, name='mydict', title='My Dict', entries=None, with_mdd=False):
    """Create a synthetic dictionary folder with css/js/mdd companions."""
    dict_dir = t.path(name)
    os.makedirs(dict_dir, exist_ok=True)
    mdx_path = os.path.join(dict_dir, name + '.mdx')
    write_mdx(mdx_path, entries or [('apple', '<div>fruit</div>')] * 5,
              title=title)
    with open(os.path.join(dict_dir, name + '.css'), 'w') as f:
        f.write('body{}')
    with open(os.path.join(dict_dir, name + '.js'), 'w') as f:
        f.write('var x=1;')
    if with_mdd:
        write_mdd(os.path.join(dict_dir, name + '.mdd'),
                  [('\\a.png', b'PNG')])
    return dict_dir, mdx_path


class TestScanMdx(unittest.TestCase):

    def test_metadata(self):
        t = TmpDir()
        try:
            _, mdx_path = make_dict(t, entries=[('apple', '<div>f</div>')] * 3)
            title, count = scan_mdx(mdx_path)
            self.assertEqual(title, 'My Dict')
            self.assertEqual(count, 3)
            r = MdxReader(mdx_path)
            self.assertEqual(r.entry_count, 3)
            self.assertEqual(r.title, 'My Dict')
            r.close()
        finally:
            t.cleanup()

    def test_light_reader_guards_queries(self):
        t = TmpDir()
        try:
            _, mdx_path = make_dict(t)
            r = MdxReader(mdx_path, light=True)
            self.assertEqual(r.entry_count, 5)
            with self.assertRaises(MdictError):
                r.get('apple')
            with self.assertRaises(MdictError):
                r.has('apple')
            with self.assertRaises(MdictError):
                r.suggest('a')
            r.close()
        finally:
            t.cleanup()

    def test_encrypted_rejected(self):
        t = TmpDir()
        try:
            path = t.path('e.mdx')
            write_mdx(path, [('a', '<div>a</div>')], encrypted=1)
            with self.assertRaises(MdictError):
                scan_mdx(path)
        finally:
            t.cleanup()


class TestStub(unittest.TestCase):

    def test_stub_metadata(self):
        t = TmpDir()
        try:
            _, mdx_path = make_dict(t, title='The Real Name')
            stub = scan_dictionary(mdx_path, log=lambda m: None)
            self.assertFalse(stub.loaded)
            self.assertIsNone(stub.mdx)
            self.assertEqual(stub.title, 'The Real Name')
            self.assertEqual(stub.entry_count, 5)
            self.assertEqual([c for c in stub.detection.css if c.endswith('.css')],
                             ['mydict.css'])
            self.assertIn('mydict.js', stub.detection.js)
            stub.close()  # idempotent, safe
            stub.close()
        finally:
            t.cleanup()

    def test_stub_title_fallback(self):
        t = TmpDir()
        try:
            _, mdx_path = make_dict(t, title='Title (No HTML code allowed)')
            stub = scan_dictionary(mdx_path, log=lambda m: None)
            self.assertEqual(stub.title, 'mydict')
        finally:
            t.cleanup()

    def test_upgrade_replaces_stub(self):
        t = TmpDir()
        try:
            _, mdx_path = make_dict(t)
            full = load_dictionary(mdx_path, log=lambda m: None)
            self.assertTrue(full.loaded)
            self.assertEqual(full.title, 'My Dict')
            self.assertEqual(full.entry_count, 5)
            full.close()
            self.assertFalse(full.loaded)
        finally:
            t.cleanup()


class TestLazyServer(unittest.TestCase):
    """Server behaviour with stub dictionaries."""

    def _server(self, dicts, store_dir):
        return ResourceServer(dicts, HistoryStore(store_dir), log=lambda m: None)

    def _get(self, server, path):
        with urllib.request.urlopen(
                'http://127.0.0.1:%d%s' % (server.port, path),
                timeout=10) as r:
            return r.status, json.loads(r.read().decode('utf-8'))

    def _post(self, server, path):
        req = urllib.request.Request(
            'http://127.0.0.1:%d%s' % (server.port, path), method='POST')
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode('utf-8'))

    def test_dict_list_with_stubs(self):
        t = TmpDir()
        try:
            _, m1 = make_dict(t, 'first', 'First Dict')
            _, m2 = make_dict(t, 'second', 'Second Dict')
            stub1 = scan_dictionary(m1, log=lambda m: None)
            stub2 = scan_dictionary(m2, log=lambda m: None)
            server = self._server([stub1, stub2], t.path('store'))
            try:
                st, data = self._get(server, '/api/dicts')
                self.assertEqual(st, 200)
                items = {i['id']: i for i in data['items']}
                self.assertEqual(items['first']['entries'], 5)
                self.assertEqual(items['first']['resources'], 0)
                self.assertEqual(items['first']['title'], 'First Dict')
                self.assertTrue(items['first']['active'])  # first is active
            finally:
                server.close()
        finally:
            t.cleanup()

    def test_switch_stub_queues_command(self):
        t = TmpDir()
        try:
            _, m1 = make_dict(t, 'first')
            _, m2 = make_dict(t, 'second')
            stub1 = scan_dictionary(m1, log=lambda m: None)
            stub2 = scan_dictionary(m2, log=lambda m: None)
            server = self._server([stub1, stub2], t.path('store'))
            try:
                st, data = self._post(server, '/api/dicts/switch?name=second')
                self.assertEqual(st, 200)
                self.assertTrue(data['async'])
                self.assertEqual(server.pop_commands(),
                                 [('switch_dict', 'second')])
                self.assertIs(server._active, stub1)  # not switched yet
            finally:
                server.close()
        finally:
            t.cleanup()

    def test_switch_loaded_is_sync(self):
        t = TmpDir()
        try:
            _, m1 = make_dict(t, 'first')
            _, m2 = make_dict(t, 'second')
            full1 = load_dictionary(m1, log=lambda m: None)
            stub2 = scan_dictionary(m2, log=lambda m: None)
            server = self._server([full1, stub2], t.path('store'))
            try:
                st, data = self._post(server, '/api/dicts/switch?name=first')
                self.assertEqual(st, 200)
                self.assertEqual(data, {'ok': True, 'id': 'first'})
                self.assertEqual(server.pop_commands(), [])
                self.assertIs(server._active, full1)
            finally:
                server.close()
        finally:
            t.cleanup()

    def test_remove_stub_keeps_unrelated_files(self):
        t = TmpDir()
        try:
            dict_dir, mdx_path = make_dict(t)
            keep = os.path.join(dict_dir, 'keep.txt')
            with open(keep, 'w') as f:
                f.write('keep me')
            stub = scan_dictionary(mdx_path, log=lambda m: None)
            server = self._server([stub], t.path('store'))
            try:
                st, data = self._post(server, '/api/dicts/remove?name=mydict')
                self.assertEqual(st, 200)
                self.assertTrue(data['ok'])
                self.assertFalse(os.path.exists(mdx_path))
                self.assertFalse(os.path.exists(os.path.join(dict_dir, 'mydict.css')))
                self.assertFalse(os.path.exists(os.path.join(dict_dir, 'mydict.js')))
                self.assertTrue(os.path.exists(keep))  # untouched
            finally:
                server.close()
        finally:
            t.cleanup()

    def test_remove_active_loaded_queues_switch(self):
        t = TmpDir()
        try:
            _, m1 = make_dict(t, 'first')
            _, m2 = make_dict(t, 'second')
            full1 = load_dictionary(m1, log=lambda m: None)
            stub2 = scan_dictionary(m2, log=lambda m: None)
            server = self._server([full1, stub2], t.path('store'))
            try:
                ok = server.remove_dictionary('first')
                self.assertTrue(ok)
                self.assertIsNone(server._active)
                self.assertEqual(server.pop_commands(),
                                 [('switch_dict', 'second')])
            finally:
                server.close()
        finally:
            t.cleanup()

    def test_remove_stub_with_mdd(self):
        t = TmpDir()
        try:
            dict_dir, mdx_path = make_dict(t, with_mdd=True)
            mdd_path = os.path.join(dict_dir, 'mydict.mdd')
            stub = scan_dictionary(mdx_path, log=lambda m: None)
            server = self._server([stub], t.path('store'))
            try:
                self._post(server, '/api/dicts/remove?name=mydict')
                self.assertFalse(os.path.exists(mdx_path))
                self.assertFalse(os.path.exists(mdd_path))
            finally:
                server.close()
        finally:
            t.cleanup()


class TestFileUrlRewrite(unittest.TestCase):
    """file:// image references must be served through /base/."""

    def test_entry_rewrites_file_urls(self):
        t = TmpDir()
        try:
            dict_dir, mdx_path = make_dict(t)
            # patch the entry to reference an image via file://
            write_mdx(mdx_path,
                      [('apple', '<img src=file://x_apple.jpg>')] * 3,
                      title='My Dict')
            write_mdd(os.path.join(dict_dir, 'mydict.mdd'),
                      [('\\x_apple.jpg', b'\xff\xd8\xff\xe0' + b'\x00' * 20)])
            d = load_dictionary(mdx_path, log=lambda m: None)
            server = ResourceServer([d], HistoryStore(t.path('store')),
                                    log=lambda m: None)
            try:
                with urllib.request.urlopen(
                        'http://127.0.0.1:%d/entry/apple' % server.port,
                        timeout=10) as r:
                    page = r.read().decode('utf-8', 'replace')
                self.assertNotIn('file://', page)
                self.assertIn('/base/x_apple.jpg', page)
                with urllib.request.urlopen(
                        'http://127.0.0.1:%d/base/x_apple.jpg' % server.port,
                        timeout=10) as r:
                    self.assertEqual(r.status, 200)
                    self.assertTrue(r.read().startswith(b'\xff\xd8'))
            finally:
                server.close()
                d.close()
        finally:
            t.cleanup()


class TestDuplicateImport(unittest.TestCase):
    """Importing a dictionary that is already present must be rejected."""

    def test_duplicate_by_content(self):
        t = TmpDir()
        try:
            _, mdx1 = make_dict(t, 'one', 'First Dict')
            d = load_dictionary(mdx1, log=lambda m: None)
            server = ResourceServer([d], HistoryStore(t.path('store')),
                                    log=lambda m: None)
            try:
                # same content, different path and filename
                copy = t.path('renamed_copy.mdx')
                shutil.copy(mdx1, copy)
                self.assertEqual(server.find_duplicate(copy), 'one')
                # same path
                self.assertEqual(server.find_duplicate(mdx1), 'one')
                # different content
                _, mdx2 = make_dict(t, 'two', 'Second Dict',
                                    entries=[('banana', '<div>b</div>')] * 7)
                self.assertIsNone(server.find_duplicate(mdx2))
            finally:
                server.close()
                d.close()
        finally:
            t.cleanup()

    def test_duplicate_cache_reused(self):
        t = TmpDir()
        try:
            _, mdx1 = make_dict(t, 'one', 'First Dict')
            d = load_dictionary(mdx1, log=lambda m: None)
            server = ResourceServer([d], HistoryStore(t.path('store')),
                                    log=lambda m: None)
            try:
                copy = t.path('copy.mdx')
                shutil.copy(mdx1, copy)
                self.assertEqual(server.find_duplicate(copy), 'one')
                # cached now: a second identical copy is also caught
                copy2 = t.path('copy2.mdx')
                shutil.copy(mdx1, copy2)
                self.assertEqual(server.find_duplicate(copy2), 'one')
            finally:
                server.close()
                d.close()
        finally:
            t.cleanup()

    def test_duplicate_after_removal_allowed(self):
        t = TmpDir()
        try:
            _, mdx1 = make_dict(t, 'one', 'First Dict')
            d = load_dictionary(mdx1, log=lambda m: None)
            server = ResourceServer([d], HistoryStore(t.path('store')),
                                    log=lambda m: None)
            try:
                server.remove_dictionary('one')
                self.assertIsNone(server.find_duplicate(mdx1))
                self.assertNotIn('one', server._hashes)
            finally:
                server.close()
        finally:
            t.cleanup()


if __name__ == '__main__':
    unittest.main(verbosity=1)
