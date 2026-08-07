"""Requirement 5: component detection with and without companion files."""

import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from make_test_dicts import write_mdx, write_mdd  # noqa: E402
from mdx_reader import MdxReader, MddReader  # noqa: E402
from detect_resources import detect, collect_references  # noqa: E402

APPLE_WITH_CSS = ('<div class="entry"><link rel="stylesheet" href="OALD8C.css">'
                  '<img src="pic/apple.jpg">'
                  '<a href="sound://uk/apple.mp3">s</a></div>')


class TestDetection(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='detect_')

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, name, entries=None, mdd_files=None):
        mdx_path = os.path.join(self.tmp, name)
        write_mdx(mdx_path, entries or [
            ('apple', APPLE_WITH_CSS),
            ('run', '<div class="entry">go</div>'),
        ])
        mdd = None
        if mdd_files:
            mdd_path = os.path.splitext(mdx_path)[0] + '.mdd'
            write_mdd(mdd_path, mdd_files)
            mdd = MddReader(mdd_path)
        mdx = MdxReader(mdx_path)
        return mdx, mdd

    def test_no_components(self):
        """A bare dictionary (no css/js/mdd anywhere) must still work."""
        mdx, mdd = self._load('bare.mdx', entries=[
            ('apple', '<div class="entry">fruit</div>'),
        ])
        res = detect(mdx, mdd, self.tmp)
        self.assertEqual(res.components, ['无附加组件'])
        self.assertFalse(res.has_css)
        self.assertFalse(res.has_js)
        self.assertFalse(res.has_mdd)
        self.assertEqual(mdx.get('apple'), '<div class="entry">fruit</div>')
        mdx.close()

    def test_css_js_on_disk(self):
        """Companion css/js next to the mdx are found when the entries
        reference the css (OALD8C convention)."""
        with open(os.path.join(self.tmp, 'OALD8C.css'), 'w') as f:
            f.write('body{}')
        with open(os.path.join(self.tmp, 'OALD8C.js'), 'w') as f:
            f.write('var x=1;')
        mdx, mdd = self._load('d.mdx')
        res = detect(mdx, mdd, self.tmp)
        self.assertTrue(res.has_css)
        self.assertTrue(res.has_js)
        self.assertEqual([n.lower() for n in res.css], ['oald8c.css'])
        self.assertTrue(any(n.lower() == 'oald8c.js' for n in res.js))
        mdx.close()

    def test_css_js_inside_mdd(self):
        """css/js stored inside the MDD are found by name."""
        mdx, mdd = self._load('d.mdx', entries=[
            ('apple', '<div><link rel="stylesheet" href="style/d.css">'
                      '<script src="style/d.js"></script></div>'),
        ], mdd_files=[
            ('\\style\\d.css', b'body{}'),
            ('\\style\\d.js', b'var y=2;'),
            ('\\pic\\apple.jpg', b'\xff\xd8\xff'),
        ])
        res = detect(mdx, mdd, self.tmp)
        self.assertTrue(res.has_css)
        self.assertTrue(any(n.lower() == 'style/d.css' for n in res.css))
        self.assertTrue(any(n.lower() == 'style/d.js' for n in res.js))
        mdx.close()
        mdd.close()

    def test_missing_media_graceful(self):
        """References to absent media are collected but never fatal."""
        mdx, mdd = self._load('d.mdx', entries=[
            ('apple', APPLE_WITH_CSS),
        ])
        res = detect(mdx, mdd, self.tmp)
        self.assertIn('pic/apple.jpg', res.missing)
        self.assertIn('uk/apple.mp3', res.sounds)
        mdx.close()

    def test_collect_references(self):
        html = ('<img src="a.png"><a href="sound://x/y.mp3">s</a>'
                '<script src="s.js"></script>'
                '<link rel="stylesheet" href="c.css">'
                '<a href="javascript:void(0)">x</a>')
        refs = set(collect_references(html))
        self.assertIn(('file', 'a.png'), refs)
        self.assertIn(('sound', 'x/y.mp3'), refs)
        self.assertIn(('file', 's.js'), refs)
        self.assertIn(('file', 'c.css'), refs)
        self.assertNotIn(('file', 'javascript:void(0)'), refs)


if __name__ == '__main__':
    unittest.main(verbosity=1)
