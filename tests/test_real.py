"""Smoke tests against whichever real dictionary is present."""

import io
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mdx_reader import MdxReader, MddReader, MdictError  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_dict():
    for p in (os.path.join(BASE, 'dicts'), BASE):
        if not os.path.isdir(p):
            continue
        for root, _dirs, names in os.walk(p):
            for f in sorted(names):
                if f.lower().endswith('.mdx'):
                    return os.path.join(root, f)
    return None


@unittest.skipUnless(find_dict(), 'no dictionary files present')
class TestRealDict(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        t0 = time.time()
        cls.mdx_path = find_dict()
        cls.mdd_path = cls.mdx_path[:-3] + 'mdd'
        cls.mdx = MdxReader(cls.mdx_path)
        cls.load_time = time.time() - t0
        cls.first_key = cls.mdx._key_list[0][1]
        if os.path.exists(cls.mdd_path):
            cls.mdd = MddReader(cls.mdd_path)
        else:
            cls.mdd = None

    @classmethod
    def tearDownClass(cls):
        cls.mdx.close()
        if cls.mdd:
            cls.mdd.close()

    def test_header(self):
        print('\n[real] loaded %s in %.2fs, %d entries'
              % (os.path.basename(self.mdx_path), self.load_time,
                 self.mdx.entry_count))
        self.assertGreater(self.mdx.entry_count, 100)
        self.assertIn('Encoding', self.mdx.attrs)

    def test_first_entry(self):
        entry = self.mdx.get(self.first_key)
        self.assertIsNotNone(entry)
        self.assertGreater(len(entry), 0)
        print('[real] first key %r, entry len %d' % (self.first_key, len(entry)))

    def test_suggest(self):
        prefix = self.first_key[:1]
        sug = self.mdx.suggest(prefix, 30)
        self.assertGreaterEqual(len(sug), 1)
        self.assertIn(self.first_key, sug)
        print('[real] suggest(%r): %d items' % (prefix, len(sug)))

    def test_case_insensitive(self):
        self.assertEqual(self.mdx.get(self.first_key.upper()),
                         self.mdx.get(self.first_key))

    def test_keys_sorted(self):
        keys = [k for _, k in self.mdx._key_list]
        self.assertEqual(len(keys), self.mdx.entry_count)
        self.assertEqual(keys[0], self.first_key)

    def test_mdd(self):
        if self.mdd is None:
            self.skipTest('no mdd')
        self.assertGreater(self.mdd.file_count, 0)
        first = self.mdd._key_list[0][1]
        data = self.mdd.get(first)
        self.assertIsNotNone(data)
        print('[real] mdd %d files, sample %r (%d bytes)'
              % (self.mdd.file_count, first, len(data)))

    def test_missing(self):
        self.assertIsNone(self.mdx.get('zzzzzzzz-not-a-word'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
