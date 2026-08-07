"""Test dictionary discovery (recursive dicts/ scan, dedup, hidden)."""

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


class TestDiscovery(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='discover_')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make(self, rel, entries=None):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_mdx(path, entries or [('a', '<div>a</div>')])
        return path

    def test_recursive_dicts_scan(self):
        self._make('dicts/DictA/a.mdx')
        self._make('dicts/DictB/sub/b.mdx')
        self._make('dicts/nested/deep/c.mdx')
        found = app.find_dictionaries(self.tmp)
        self.assertEqual(len(found), 3)

    def test_dedup_and_no_dist(self):
        """A copy inside build/dist folders must not create duplicates."""
        self._make('dicts/DictA/a.mdx')
        self._make('dist/MdxDict/dicts/DictA/a.mdx')  # build artifact copy
        self._make('build/x/a.mdx')
        found = app.find_dictionaries(self.tmp)
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].endswith(os.path.join('dicts', 'DictA', 'a.mdx')))

    def test_flat_dev_layout(self):
        """An .mdx directly next to the app folder still works."""
        self._make('legacy.mdx')
        found = app.find_dictionaries(self.tmp)
        self.assertEqual(len(found), 1)


if __name__ == '__main__':
    unittest.main(verbosity=1)
