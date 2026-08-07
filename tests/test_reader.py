"""Full regression tests for the MDX/MDD reader across the format matrix."""

import io
import os
import random
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mdx_reader import MdxReader, MddReader, MdictError  # noqa: E402
from mdx_reader import _fast_decrypt, _mdx_decrypt  # noqa: E402
from lzo import lzo1x_decompress, LzoError  # noqa: E402
from ripemd128 import ripemd128  # noqa: E402
from make_test_dicts import write_mdx, write_mdd, lzo1x_compress, _mdx_encrypt  # noqa: E402

EN_ENTRIES = [
    ('a', '<div class="entry">the letter a</div>'),
    ('apple', '<div class="entry">a fruit</div>'),
    ('apple pie', '<div class="entry">a dish</div>'),
    ('banana', '<div class="entry">a yellow fruit</div>'),
    ('book', '<div class="entry">something to read</div>'),
    ('cat', '<div class="entry">an animal</div>'),
    ('colour', '<div class="entry">color</div>'),
    ('dog', '<div class="entry">an animal</div>'),
    ('e.g.', '<div class="entry">abbreviation</div>'),
    ('run', '<div class="entry">to move fast</div>'),
    ('running', '<div class="entry">moving fast</div>'),
    ('runner', '<div class="entry">one who runs</div>'),
    ('runway', '<div class="entry">a strip for planes</div>'),
    ('词', '<div class="entry">词语</div>'),
    ('词典', '<div class="entry">dictionary</div>'),
    ('苹果', '<div class="entry">apple in Chinese</div>'),
]
for i in range(40):
    EN_ENTRIES.append(('word%03d' % i, '<div>entry %d</div>' % i))


def tmpdir():
    d = tempfile.mkdtemp(prefix='mdx_test_')
    self_cleanup = d
    return d


class TmpDir:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix='mdx_test_')

    def path(self, name):
        return os.path.join(self.dir, name)

    def cleanup(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)


class TestRipemd128(unittest.TestCase):
    def test_vectors(self):
        from ripemd128 import test_vectors
        test_vectors()

    def test_decrypt_roundtrip(self):
        key = ripemd128(b'\x00\x00\x00\x00' + struct.pack('<L', 0x3695))
        payload = os.urandom(5000)
        block = b'\x02\x00\x00\x00' + struct.pack('>I', 1234) + payload
        enc = _mdx_encrypt(block)
        self.assertEqual(_mdx_decrypt(enc), block)


class TestLzo(unittest.TestCase):
    def test_roundtrip(self):
        rng = random.Random(42)
        cases = [b'', b'a', b'abc' * 100, b'a' * 10000]
        for _ in range(30):
            n = rng.randrange(0, 5000)
            if rng.random() < 0.5:
                cases.append(bytes(rng.randrange(256) for _ in range(n)))
            else:
                chunks = [bytes([rng.randrange(256)]) * rng.randrange(1, 40)
                          for _ in range(rng.randrange(1, 60))]
                cases.append(b''.join(chunks))
        for data in cases:
            comp = lzo1x_compress(data)
            out = lzo1x_decompress(comp, max(len(data), 1) + 4096)
            self.assertEqual(out, data)

    def test_handcrafted(self):
        def check(stream, expect):
            out = lzo1x_decompress(stream, max(len(expect), 1) + 4096)
            self.assertEqual(out, expect)

        # empty input -> EOF marker directly
        check(b'\x11\x00\x00', b'')
        # pure literal run
        check(bytes([17 + 5]) + b'Hello' + b'\x11\x00\x00', b'Hello')
        # initial run of 1..3 literals then M1 match (dist 2)
        check(bytes([19]) + b'ab' + bytes([4]) + b'\x00' + b'\x11\x00\x00', b'abab')
        # M2 match len 4 dist 2 with 2 trailing literals folded
        check(bytes([21]) + b'abab' + bytes([102]) + b'\x00' + b'ab'
              + b'\x11\x00\x00', b'ababababab')
        # M3 match len 33 dist 1
        check(bytes([21]) + b'aaaa' + bytes([63]) + b'\x00\x00'
              + b'\x11\x00\x00', b'a' * 37)
        # M3 extended match len 100
        check(bytes([21]) + b'aaaa' + bytes([32, 67, 0, 0]) + b'\x11\x00\x00',
              b'a' * 104)
        # M4 match dist 16385 len 5 after 17000 literals
        lit = b'\x00' + b'\x00' * 66 + bytes([152]) + b'a' * 17000
        check(lit + bytes([19, 4, 0]) + b'\x11\x00\x00', b'a' * 17005)
        # M4 extended match len 100 dist 16385
        check(lit + bytes([16, 91, 4, 0]) + b'\x11\x00\x00', b'a' * 17100)
        # mid-stream literal run token 1..15 (follows a match)
        check(bytes([21]) + b'aaaa' + bytes([64, 0]) + bytes([4]) + b'x' * 7
              + b'\x11\x00\x00', b'a' * 7 + b'x' * 7)
        # extended mid-stream literal run
        check(bytes([21]) + b'aaaa' + bytes([64, 0]) + b'\x00' + b'\x00' * 66
              + bytes([152]) + b'x' * 17000 + b'\x11\x00\x00',
              b'a' * 7 + b'x' * 17000)
        # M2-long match (dist 2049..3072, len 3) after literal run
        check(b'\x00' + b'\x00' * 8 + bytes([42]) + b'a' * 2100 + bytes([4, 0])
              + b'\x11\x00\x00', b'a' * 2103)

    def test_errors(self):
        with self.assertRaises(LzoError):
            lzo1x_decompress(b'', 100)
        with self.assertRaises(LzoError):
            lzo1x_decompress(b'\x12' + b'ab', 100)  # truncated
        with self.assertRaises(LzoError):
            lzo1x_decompress(bytes([21]) + b'abcd' + bytes([16, 0, 0, 0, 0]),
                             100)  # bad M4 lookbehind


class TestMdxMatrix(unittest.TestCase):

    def test_full_matrix(self):
        t = TmpDir()
        try:
            for version in (1.2, 2.0):
                for file_enc in ('utf-8', 'utf-16', 'gb18030'):
                    for comp in ('none', 'zlib', 'lzo'):
                        for encrypted in (0, 2):
                            for rec_enc in (('UTF-8' if file_enc != 'gb18030'
                                              else 'GB18030'), 'UTF-16'):
                                path = t.path('d.mdx')
                                write_mdx(
                                    path, list(EN_ENTRIES), version=version,
                                    file_encoding=file_enc,
                                    record_encoding=rec_enc,
                                    compression=comp, encrypted=encrypted)
                                r = MdxReader(path)
                                self.assertEqual(r.entry_count, len(EN_ENTRIES))
                                for key, html in EN_ENTRIES:
                                    self.assertEqual(r.get(key), html, msg='%s %s %s %s %s'
                                                     % (version, file_enc, comp, encrypted, key))
                                self.assertIsNone(r.get('not-a-word'))
                                self.assertIn('apple', r.suggest('app', 20))
                                self.assertIn('runway', r.suggest('run', 20))
                                self.assertEqual(r.suggest('zzz'), [])
                                r.close()
        finally:
            t.cleanup()

    def test_case_insensitive(self):
        t = TmpDir()
        try:
            path = t.path('d.mdx')
            write_mdx(path, [('Apple', '<div>A</div>'), ('Banana', '<div>B</div>')],
                      key_case=False)
            r = MdxReader(path)
            self.assertEqual(r.get('APPLE'), '<div>A</div>')
            self.assertEqual(r.get('baNaNa'), '<div>B</div>')
            self.assertIn('Apple', r.suggest('app'))
            r.close()
            write_mdx(path, [('Apple', '<div>A</div>'), ('Banana', '<div>B</div>')],
                      key_case=True)
            r = MdxReader(path)
            self.assertEqual(r.get('Apple'), '<div>A</div>')
            self.assertIsNone(r.get('APPLE'))
            self.assertEqual(r.suggest('app'), [])
            r.close()
        finally:
            t.cleanup()

    def test_link_redirect(self):
        t = TmpDir()
        try:
            entries = [('fruit', '@@LINK=apple'), ('apple', '<div>fruit</div>')]
            write_mdx(t.path('d.mdx'), entries)
            r = MdxReader(t.path('d.mdx'))
            self.assertEqual(r.get('fruit'), '<div>fruit</div>')
            r.close()
            # MdxBuilder 2.x format uses three @
            entries = [('fruit', '@@@LINK=apple\r\n\x00'),
                       ('apple', '<div>fruit</div>')]
            write_mdx(t.path('d.mdx'), entries)
            r = MdxReader(t.path('d.mdx'))
            self.assertEqual(r.get('fruit'), '<div>fruit</div>')
            r.close()
        finally:
            t.cleanup()

    def test_stylesheet(self):
        t = TmpDir()
        try:
            ss = '1\n<b>\n</b>\n2\n<i>\n</i>\n'
            entries = [('word', '<div>`1`bold`1` and `2`italic`2`</div>')]
            write_mdx(t.path('d.mdx'), entries, stylesheet=ss)
            r = MdxReader(t.path('d.mdx'))
            self.assertEqual(r.get('word'),
                             '<div><b>bold</b> and <i>italic</i></div>')
            r.close()
        finally:
            t.cleanup()

    def test_plain_text_format(self):
        t = TmpDir()
        try:
            entries = [('word', 'plain text entry')]
            write_mdx(t.path('d.mdx'), entries, fmt='PlainText')
            r = MdxReader(t.path('d.mdx'))
            self.assertEqual(r.get('word'), 'plain text entry')
            r.close()
        finally:
            t.cleanup()

    def test_encrypted1_rejected(self):
        t = TmpDir()
        try:
            path = t.path('d.mdx')
            write_mdx(path, [('a', '<div>a</div>')], encrypted=1)
            with self.assertRaises(MdictError):
                MdxReader(path)
        finally:
            t.cleanup()


class TestMdd(unittest.TestCase):

    def test_matrix(self):
        t = TmpDir()
        try:
            files = [
                ('\\pic\\apple.jpg', b'\xff\xd8\xff\xe0' + os.urandom(64)),
                ('\\pic\\sub\\deep.png', b'\x89PNG' + os.urandom(32)),
                ('\\audio\\hello.mp3', b'ID3' + os.urandom(100)),
                ('\\style.css', b'body{color:red}'),
                ('\\script.js', b'var x=1;'),
            ]
            for version in (1.2, 2.0):
                for comp in ('none', 'zlib', 'lzo'):
                    for encrypted in (0, 2):
                        path = t.path('r.mdd')
                        write_mdd(path, files, version=version,
                                  compression=comp, encrypted=encrypted)
                        r = MddReader(path)
                        self.assertEqual(r.file_count, len(files))
                        for name, content in files:
                            got = r.get(name)
                            self.assertEqual(got, content,
                                             msg='%s %s %s %s' % (version, comp, encrypted, name))
                        # case + separator insensitive
                        self.assertIsNotNone(r.get('PIC/APPLE.JPG'))
                        self.assertIsNotNone(r.get('pic\\apple.jpg'))
                        self.assertIsNone(r.get('nope.bin'))
                        r.close()
        finally:
            t.cleanup()


class TestSuggest(unittest.TestCase):
    """Wildcard and substring fallback in MdxReader.suggest()."""

    def _open(self, entries=None, key_case=True):
        t = TmpDir()
        path = t.path('d.mdx')
        write_mdx(path, entries or list(EN_ENTRIES), key_case=key_case)
        return t, MdxReader(path)

    def test_substring_fallback(self):
        t, r = self._open()
        try:
            out = r.suggest('pple')
            self.assertIn('apple', out)
            self.assertIn('apple pie', out)
            self.assertNotIn('banana', out)
            self.assertEqual(r.suggest('zzzz'), [])
        finally:
            r.close(); t.cleanup()

    def test_substring_fallback_limit(self):
        t, r = self._open()
        try:
            out = r.suggest('0', 20)
            self.assertEqual(len(out), 20)
            self.assertEqual(out[0], 'word000')
        finally:
            r.close(); t.cleanup()

    def test_wildcard_star(self):
        t, r = self._open()
        try:
            out = r.suggest('ap*le')
            self.assertEqual(out, ['apple'])
            self.assertEqual(r.suggest('r*n'), ['run'])
            self.assertEqual(r.suggest('r*n*g'), ['running'])
        finally:
            r.close(); t.cleanup()

    def test_wildcard_question(self):
        t, r = self._open()
        try:
            out = r.suggest('a?ple')
            self.assertEqual(out, ['apple'])
            self.assertEqual(r.suggest('?un'), ['run'])
            self.assertEqual(r.suggest('?oo?'), ['book'])
            self.assertEqual(r.suggest('q????'), [])
        finally:
            r.close(); t.cleanup()

    def test_wildcard_case_insensitive(self):
        t, r = self._open([('Apple', '<div>A</div>'), ('Banana', '<div>B</div>')],
                          key_case=False)
        try:
            self.assertIn('Apple', r.suggest('AP*E'))
            self.assertIn('Apple', r.suggest('a*e'))
        finally:
            r.close(); t.cleanup()

    def test_wildcard_case_sensitive(self):
        t, r = self._open([('Apple', '<div>A</div>'), ('Banana', '<div>B</div>')],
                          key_case=True)
        try:
            self.assertEqual(r.suggest('AP*E'), [])
            self.assertEqual(r.suggest('A?ple'), ['Apple'])
        finally:
            r.close(); t.cleanup()

    def test_prefix_behavior_unchanged(self):
        t, r = self._open()
        try:
            out = r.suggest('app')
            self.assertEqual(out, ['apple', 'apple pie'])
            # a prefix hit must not be merged with substring results
            self.assertNotIn('banana', out)
            self.assertNotIn('word000', out)
            self.assertEqual(r.suggest(''), [])
        finally:
            r.close(); t.cleanup()

    def test_wildcard_everything_limit(self):
        t, r = self._open()
        try:
            out = r.suggest('*', 5)
            self.assertEqual(len(out), 5)
            self.assertEqual(out[0], 'a')
        finally:
            r.close(); t.cleanup()

    def test_substring_no_limit(self):
        t, r = self._open()
        try:
            out = r.suggest('ple', None)
            # ranking: single words come before multi-word phrases
            self.assertEqual(out, ['apple', 'apple pie'])
        finally:
            r.close(); t.cleanup()

    def test_wildcard_no_limit(self):
        t, r = self._open()
        try:
            self.assertEqual(r.suggest('r*n', None), ['run'])
            out = r.suggest('*g', None)
            self.assertEqual(sorted(out), ['dog', 'running'])
        finally:
            r.close(); t.cleanup()


if __name__ == '__main__':
    unittest.main(verbosity=1)
