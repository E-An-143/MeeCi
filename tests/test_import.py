"""Test importing: dictionaries get copied into the app's dicts folder."""

import io
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from make_test_dicts import write_mdx  # noqa: E402
import app  # noqa: E402


class TestImport(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='import_')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_source_dict(self, folder):
        os.makedirs(folder, exist_ok=True)
        mdx = os.path.join(folder, 'User Dict.mdx')
        write_mdx(mdx, [('apple', '<div>fruit</div>'),
                        ('book', '<div>read</div>')])
        with open(os.path.join(folder, 'User Dict.mdd'), 'wb') as f:
            f.write(b'fake-mdd')
        with open(os.path.join(folder, 'User Dict.css'), 'w') as f:
            f.write('body{}')
        with open(os.path.join(folder, 'User Dict.js'), 'w') as f:
            f.write('var x=1;')
        with open(os.path.join(folder, 'User Dict.png'), 'wb') as f:
            f.write(b'\x89PNG')
        with open(os.path.join(folder, 'unrelated.txt'), 'w') as f:
            f.write('keep me')
        return mdx

    def test_import_copies_and_keeps_original(self):
        src_dir = os.path.join(self.tmp, 'user_files')
        src_mdx = self._make_source_dict(src_dir)
        app_base = os.path.join(self.tmp, 'app_root')

        d, final = app.import_dictionary(src_mdx, app_base, lambda m: None)

        # loaded from the copy inside the app's dicts folder
        self.assertEqual(os.path.basename(os.path.dirname(final)), 'User Dict')
        self.assertTrue(os.path.normcase(os.path.realpath(final)).startswith(
            os.path.normcase(os.path.realpath(
                os.path.join(app_base, 'dicts')))))
        self.assertEqual(d.mdx.entry_count, 2)
        self.assertEqual(d.mdx.get('apple'), '<div>fruit</div>')

        # the app's copy contains the dictionary's own files
        copied = sorted(os.listdir(os.path.dirname(final)))
        self.assertIn('User Dict.mdx', copied)
        self.assertIn('User Dict.mdd', copied)
        self.assertIn('User Dict.css', copied)
        self.assertIn('User Dict.js', copied)
        self.assertNotIn('User Dict.png', copied)  # covers are not copied

        # the original files are untouched, unrelated files not copied
        self.assertTrue(os.path.exists(src_mdx))
        self.assertTrue(os.path.exists(os.path.join(src_dir, 'unrelated.txt')))
        self.assertNotIn('unrelated.txt', copied)

        # deleting the app's copy must not touch the originals
        import history_store
        from resource_server import ResourceServer
        store = history_store.HistoryStore(app_base)
        server = ResourceServer([d], store, log=lambda m: None)
        server.remove_dictionary(d.id)
        self.assertFalse(os.path.exists(final))
        self.assertTrue(os.path.exists(src_mdx))
        self.assertTrue(os.path.exists(os.path.join(src_dir, 'User Dict.mdd')))
        server.close()
        store.close()

    def test_import_inside_dicts_uses_directly(self):
        app_base = os.path.join(self.tmp, 'app_root')
        managed = os.path.join(app_base, 'dicts', 'Direct')
        src_mdx = self._make_source_dict(managed)
        d, final = app.import_dictionary(src_mdx, app_base, lambda m: None)
        self.assertEqual(os.path.normcase(os.path.realpath(final)),
                         os.path.normcase(os.path.realpath(src_mdx)))
        self.assertEqual(d.mdx.get('book'), '<div>read</div>')


if __name__ == '__main__':
    unittest.main(verbosity=1)
