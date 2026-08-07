"""Pure-Python reader for MDict dictionary files (.mdx / .mdd).

Supports the formats produced by MdxBuilder 1.x and 2.x:
  * file encodings: UTF-16 (LE), UTF-8, GB18030 (auto-detected)
  * key/record block compression: none, LZO (pure Python), zlib
  * encryption flag 0/2 (RIPEMD-128 based key-info decryption);
    flag 1/3 (passcode-protected) is detected and reported clearly
  * ``@@LINK=`` redirect entries and ``` `N` ``` style-sheet markers
  * case-insensitive lookups and prefix suggestions

Only the standard library is required.
"""

import bisect
import os
import re
import struct
import threading
import zlib
from collections import deque

from ripemd128 import ripemd128
from lzo import lzo1x_decompress, LzoError


class MdictError(Exception):
    pass


# --------------------------------------------------------------------------
# MDict decryption helpers (part of the .mdx/.mdd format)
# --------------------------------------------------------------------------

def _fast_decrypt(data, key):
    """Self-inverse XOR stream used by MdxBuilder (flag 0x02)."""
    b = bytearray(data)
    key = bytearray(key)
    klen = len(key)
    prev = 0x36
    for i in range(len(b)):
        t = ((b[i] >> 4) | (b[i] << 4)) & 0xFF
        t ^= prev ^ (i & 0xFF) ^ key[i % klen]
        prev = b[i]
        b[i] = t
    return bytes(b)


def _mdx_decrypt(block):
    """Decrypt an encrypted key-info block (flag 0x02)."""
    key = ripemd128(block[4:8] + struct.pack('<L', 0x3695))
    return block[:8] + _fast_decrypt(block[8:], key)


def _unescape_entities(text):
    for a, b in (('&lt;', '<'), ('&gt;', '>'), ('&quot;', '"'),
                 ('&apos;', "'"), ('&amp;', '&')):
        text = text.replace(a, b)
    return text


_ATTR_RE = re.compile(r'(\w+)="(.*?)"', re.DOTALL)

# redirect entries: ``@@@LINK=target`` (MdxBuilder 2.x) or ``@@LINK=target``
# (some other tools); accept any number of leading @, case-insensitive
_LINK_RE = re.compile(rb'^@+LINK=([^\r\n]*)', re.IGNORECASE)


def _detect_encoding(raw):
    """Detect the text encoding of an MDX/MDD header."""
    if raw.startswith(b'\xef\xbb\xbf'):
        return 'utf-8'
    if raw.startswith(b'\xff\xfe'):
        return 'utf-16-le'

    def printable_ratio(text):
        if not text:
            return 0.0
        good = sum(1 for ch in text if ch.isprintable() or ch in '\r\n\t')
        return good / len(text)

    # A UTF-8 header is nearly all printable ASCII/CJK; try it first.
    try:
        txt = raw.decode('utf-8')
        if printable_ratio(txt) >= 0.8:
            return 'utf-8'
    except UnicodeDecodeError:
        pass
    # Genuine UTF-16LE text interleaves every ASCII character with a NUL
    # high byte (about half the raw bytes are zero); UTF-8 and GB18030
    # headers contain virtually no NUL bytes.
    if len(raw) % 2 == 0 and raw.count(0) > len(raw) * 0.15:
        return 'utf-16-le'
    return 'gb18030'


def _normalize_encoding(name):
    name = (name or '').upper().strip()
    if name in ('GBK', 'GB2312', 'GB18030'):
        return 'gb18030'
    if name.startswith('UTF-16') or name.startswith('UCS'):
        return 'utf-16-le'
    if name in ('UTF-8', 'UTF8'):
        return 'utf-8'
    return (name or 'utf-8').lower()


def _norm_path(p):
    p = p.replace('\\', '/').lstrip('/')
    return p.lower()


# --------------------------------------------------------------------------
# Shared parser
# --------------------------------------------------------------------------

class _MdictBase:
    """Parses the common header / key-block / record-block layout."""

    def __init__(self, path, log=None, light=False):
        self.path = path
        self._log = log or (lambda msg: None)
        self.attrs = {}
        self._encrypt = 0
        self._version = 2.0
        self._number_width = 8
        self._number_format = '>Q'
        self._record_encoding = 'utf-8'
        self._key_encoding = 'utf-8'
        self._key_enc_utf16 = False
        self._stylesheet = {}
        self._num_entries = 0
        self._light = light
        self._fh = open(path, 'rb')
        self._lock = threading.RLock()
        self._block_cache = {}
        self._block_order = deque()
        self._cache_size = 16
        try:
            self._read_header()
            if light:
                self._read_index_numbers()
            else:
                try:
                    self._read_index()
                except MdictError:
                    raise
                except Exception:
                    self._log('key index parse failed, trying fallback scan')
                    self._read_index_brutal()
        except Exception:
            self._fh.close()
            raise

    def _read_index_numbers(self):
        """Light mode: read only the index numbers (entry count etc.)
        without decoding the key block.  Used to list dictionaries
        without loading them."""
        fh = self._fh
        v2 = self._version >= 2.0
        nw = self._number_width
        expected = nw * (5 if v2 else 4)
        raw = fh.read(expected)
        if len(raw) < expected:
            raise MdictError('索引数字区不完整')
        nums = struct.unpack('>' + ('Q' * 5 if v2 else 'I' * 4), raw)
        self._num_entries = nums[1]

    # -- header ------------------------------------------------------------

    def _default_key_encoding(self):
        """Subclasses decide the encoding of the key text."""
        return self._file_encoding

    def _read_header(self):
        fh = self._fh
        size = fh.read(4)
        if len(size) != 4:
            raise MdictError('不是有效的 MDict 文件（缺少头部）')
        hsize = struct.unpack('>I', size)[0]
        if hsize <= 0 or hsize > 10 * 1024 * 1024:
            raise MdictError('无效的头部大小 %d' % hsize)
        header_raw = fh.read(hsize)
        if len(header_raw) < hsize:
            raise MdictError('文件头不完整')
        try:
            ad = struct.unpack('<I', fh.read(4))[0]
            if ad != (zlib.adler32(header_raw) & 0xffffffff):
                self._log('warning: header adler32 mismatch')
        except (struct.error, EOFError):
            pass
        enc = _detect_encoding(header_raw)
        text = header_raw.decode(enc, errors='replace')
        attrs = {}
        for k, v in _ATTR_RE.findall(text):
            attrs[k] = _unescape_entities(v)
        self.attrs = attrs
        self._file_encoding = enc
        self._version = float(attrs.get('GeneratedByEngineVersion', '1.0'))
        if self._version >= 2.0:
            self._number_width = 8
            self._number_format = '>Q'
        else:
            self._number_width = 4
            self._number_format = '>I'
        enc_attr = attrs.get('Encoding', '')
        if not enc_attr and 'Library_Data' in text:
            enc_attr = 'UTF-16'
        self._record_encoding = _normalize_encoding(enc_attr)
        enc_flag = attrs.get('Encrypted', 'No')
        if enc_flag in ('No', '0', '', 'None'):
            self._encrypt = 0
        elif enc_flag in ('Yes', '1'):
            self._encrypt = 1
        else:
            try:
                self._encrypt = int(enc_flag)
            except ValueError:
                self._encrypt = 0
        if self._encrypt & 1:
            raise MdictError(
                '该词典启用了注册码加密，需要密码才能读取，暂不支持')
        ss = attrs.get('StyleSheet', '')
        if ss:
            lines = ss.splitlines()
            for i in range(0, len(lines) - 2, 3):
                self._stylesheet[lines[i].strip()] = (lines[i + 1], lines[i + 2])
        self._key_encoding = _normalize_encoding(self._default_key_encoding())
        self._key_enc_utf16 = self._key_encoding == 'utf-16-le'
        self._key_block_offset = fh.tell()

    # -- index -------------------------------------------------------------

    def _read_index(self):
        fh = self._fh
        v2 = self._version >= 2.0
        nw = self._number_width
        fmt = self._number_format
        expected = nw * (5 if v2 else 4)
        raw = fh.read(expected)
        if len(raw) < expected:
            raise MdictError('索引数字区不完整')
        nums = struct.unpack('>' + ('Q' * 5 if v2 else 'I' * 4), raw)
        if v2:
            nkb, nentries, kb_info_dsize, kb_info_size, kb_size = nums
            ad = fh.read(4)
            if len(ad) == 4 and struct.unpack('>I', ad)[0] != (zlib.adler32(raw) & 0xffffffff):
                self._log('warning: key index adler32 mismatch')
        else:
            nkb, nentries, kb_info_size, kb_size = nums
            kb_info_dsize = 0
        self._num_entries = nentries
        kb_info_raw = fh.read(kb_info_size)
        if len(kb_info_raw) < kb_info_size:
            raise MdictError('键块信息不完整')
        kb_info_list = self._decode_key_block_info(kb_info_raw, kb_info_dsize)
        kb_raw = fh.read(kb_size)
        if len(kb_raw) < kb_size:
            raise MdictError('键块不完整')
        self._key_list = self._decode_key_block(kb_raw, kb_info_list)
        self._record_block_offset = fh.tell()
        if len(self._key_list) != self._num_entries:
            self._log('warning: key count %d != %d'
                      % (len(self._key_list), self._num_entries))
            self._num_entries = len(self._key_list)

    def _read_index_brutal(self):
        """Fallback: scan for the key block when the numbers are garbled."""
        fh = self._fh
        v2 = self._version >= 2.0
        fh.seek(self._key_block_offset)
        nw = self._number_width
        fh.read(nw * 5 + 4 if v2 else nw * 4)
        head = fh.read(8)
        if v2:
            if head[:4] != b'\x02\x00\x00\x00':
                raise MdictError('无法定位键块信息')
            info = bytearray(head)
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                idx = chunk.find(b'\x02\x00\x00\x00')
                if idx != -1:
                    info += chunk[:idx]
                    fh.seek(fh.tell() - len(chunk) + idx)
                    break
                info += chunk
            kb_info_list = self._decode_key_block_info(bytes(info), 0)
        else:
            info = head + fh.read(65536)
            kb_info_list = self._decode_key_block_info(info, 0)
        total = sum(c for c, _ in kb_info_list)
        kb_raw = fh.read(total)
        self._key_list = self._decode_key_block(kb_raw, kb_info_list)
        self._record_block_offset = fh.tell()
        self._num_entries = len(self._key_list)

    def _decode_key_block_info(self, raw, dsize):
        v2 = self._version >= 2.0
        if v2:
            if raw[:4] != b'\x02\x00\x00\x00':
                raise MdictError('不支持的键块信息类型 %r' % raw[:4])
            comp = raw
            if self._encrypt & 2:
                comp = _mdx_decrypt(comp)
            info = zlib.decompress(comp[8:])
        else:
            info = raw
        out = []
        i = 0
        nw = self._number_width
        fmt = self._number_format
        utf16 = self._key_enc_utf16
        try:
            while i + nw <= len(info):
                i += nw  # number of entries in this key block
                if v2:
                    hs = struct.unpack('>H', info[i:i + 2])[0]
                    i += 2
                    i += (hs + 1) * 2 if utf16 else hs + 1
                    ts = struct.unpack('>H', info[i:i + 2])[0]
                    i += 2
                    i += (ts + 1) * 2 if utf16 else ts + 1
                else:
                    i += 1 + info[i]  # text head size (1 byte) + head text
                    i += 1 + info[i]  # text tail size (1 byte) + tail text
                cs = struct.unpack(fmt, info[i:i + nw])[0]
                i += nw
                ds = struct.unpack(fmt, info[i:i + nw])[0]
                i += nw
                out.append((cs, ds))
        except (struct.error, IndexError) as e:
            if not out:
                raise MdictError('键块信息损坏: %s' % e)
        return out

    def _decode_key_block(self, raw, kb_info_list):
        keys = []
        i = 0
        nw = self._number_width
        fmt = self._number_format
        utf16 = self._key_enc_utf16
        delim = b'\x00\x00' if utf16 else b'\x00'
        w = 2 if utf16 else 1
        for comp_size, decomp_size in kb_info_list:
            chunk = raw[i:i + comp_size]
            if len(chunk) < comp_size:
                raise MdictError('键块不完整')
            btype = chunk[:4]
            payload = chunk[8:]
            if btype == b'\x00\x00\x00\x00':
                blk = payload
            elif btype == b'\x01\x00\x00\x00':
                blk = lzo1x_decompress(payload, decomp_size)
            elif btype == b'\x02\x00\x00\x00':
                blk = zlib.decompress(payload)
            else:
                raise MdictError('不支持的键块压缩类型 %r' % btype)
            if len(blk) != decomp_size:
                self._log('warning: key block size %d != %d'
                          % (len(blk), decomp_size))
            s = 0
            while s + nw <= len(blk):
                rid = struct.unpack(fmt, blk[s:s + nw])[0]
                e = s + nw
                while e < len(blk) and blk[e:e + w] != delim:
                    e += w
                if e >= len(blk):
                    break
                text = blk[s + nw:e].decode(self._key_encoding, errors='replace')
                keys.append((rid, text))
                s = e + w
            i += comp_size
        return keys

    # -- record blocks -----------------------------------------------------

    def _load_record_info(self):
        fh = self._fh
        v2 = self._version >= 2.0
        nw = self._number_width
        fmt = self._number_format
        raw = fh.read(nw * 4)
        if len(raw) < nw * 4:
            raise MdictError('记录区信息不完整')
        rn, nentries, info_size, total = struct.unpack('>' + ('Q' * 4 if v2 else 'I' * 4), raw)
        infos = []
        data = fh.read(info_size)
        for k in range(rn):
            cs = struct.unpack(fmt, data[k * nw * 2:k * nw * 2 + nw])[0]
            ds = struct.unpack(fmt, data[k * nw * 2 + nw:(k + 1) * nw * 2])[0]
            infos.append((cs, ds))
        self._record_blocks = infos
        cum = []
        acc = 0
        for _, ds in infos:
            cum.append(acc)
            acc += ds
        self._record_cum = cum
        self._record_total = acc
        dacc = 0
        dcum = []
        for cs, _ in infos:
            dcum.append(dacc)
            dacc += cs
        self._record_data_cum = dcum
        self._record_data_offset = fh.tell()

    def _decompress_block(self, idx):
        cached = self._block_cache.get(idx)
        if cached is not None:
            return cached
        if idx < 0 or idx >= len(self._record_blocks):
            raise MdictError('记录块索引越界')
        cs, ds = self._record_blocks[idx]
        with self._lock:
            cached = self._block_cache.get(idx)
            if cached is not None:
                return cached
            fh = self._fh
            fh.seek(self._record_data_offset + self._record_data_cum[idx])
            chunk = fh.read(cs)
            btype = chunk[:4]
            payload = chunk[8:]
            if btype == b'\x00\x00\x00\x00':
                blk = payload
            elif btype == b'\x01\x00\x00\x00':
                blk = lzo1x_decompress(payload, ds)
            elif btype == b'\x02\x00\x00\x00':
                blk = zlib.decompress(payload)
            else:
                raise MdictError('不支持的记录块压缩类型 %r' % btype)
            self._block_cache[idx] = blk
            self._block_order.append(idx)
            while len(self._block_order) > self._cache_size:
                old = self._block_order.popleft()
                self._block_cache.pop(old, None)
            return blk

    def _read_record(self, rid, next_rid):
        """Return raw record bytes [rid, next_rid) from the record stream."""
        with self._lock:
            cum = self._record_cum
            b = bisect.bisect_right(cum, rid) - 1
            if b < 0:
                raise MdictError('记录偏移越界')
            size = next_rid - rid
            if size <= 0:
                return b''
            start = rid - cum[b]
            # determine the last block that contains part of this record
            b2 = bisect.bisect_right(cum, next_rid - 1) - 1
            if b2 > b:
                parts = [self._decompress_block(k) for k in range(b, b2 + 1)]
                data = b''.join(parts)
                return data[start:start + size]
            blk = self._decompress_block(b)
            return blk[start:next_rid - cum[b]]

    def close(self):
        with self._lock:
            self._fh.close()


# --------------------------------------------------------------------------
# MDX (dictionary)
# --------------------------------------------------------------------------

class MdxReader(_MdictBase):

    def _default_key_encoding(self):
        # v2 files store keys in the record encoding; v1 files use one
        # encoding for the whole file (given by the Encoding attribute)
        return self._record_encoding

    def __init__(self, path, log=None, light=False):
        super().__init__(path, log=log, light=light)
        if light:
            return
        cand = [self._record_encoding]
        if self._file_encoding not in cand:
            cand.append(self._file_encoding)
        if 'gb18030' not in cand:
            cand.append('gb18030')
        if 'utf-8' not in cand:
            cand.append('utf-8')
        if not self._validate_keys():
            for enc in cand:
                if enc != self._key_encoding and self._try_key_parse(enc):
                    break
            else:
                raise MdictError('无法识别词条索引编码')
        self._build_lookup()

    def _validate_keys(self):
        """Sanity-check the parsed key list (rid order and count)."""
        keys = self._key_list
        if self._num_entries and len(keys) != self._num_entries:
            return False
        prev = -1
        for rid, _ in keys:
            if rid < prev:
                return False
            prev = rid
        return True

    def _try_key_parse(self, enc):
        """Re-parse the key index with encoding *enc* and validate."""
        self._key_encoding = enc
        self._key_enc_utf16 = enc == 'utf-16-le'
        try:
            keys = self._parse_all_keys()
        except Exception:
            return False
        self._key_list = keys
        if not self._validate_keys():
            return False
        # reject obviously garbled key text (mass replacement characters)
        total = sum(len(t) for _, t in keys)
        bad = sum(t.count('\ufffd') for _, t in keys)
        return not (total and bad / total > 0.05)

    def _parse_all_keys(self):
        fh = self._fh
        fh.seek(self._key_block_offset)
        v2 = self._version >= 2.0
        nw = self._number_width
        raw = fh.read(nw * 5 if v2 else nw * 4)
        nums = struct.unpack('>' + ('Q' * 5 if v2 else 'I' * 4), raw)
        if v2:
            _, nentries, _, kb_info_size, kb_size = nums
            fh.read(4)
        else:
            _, nentries, kb_info_size, kb_size = nums
        kb_info_raw = fh.read(kb_info_size)
        kb_info_list = self._decode_key_block_info(kb_info_raw, 0)
        kb_raw = fh.read(kb_size)
        return self._decode_key_block(kb_raw, kb_info_list)

    def _build_lookup(self):
        insensitive = self.attrs.get('KeyCaseSensitive', 'Yes').lower() != 'yes'
        self._case_insensitive = insensitive
        keys = self._key_list
        norm = (lambda k: k.lower()) if insensitive else (lambda k: k)
        self._sorted_idx = sorted(range(len(keys)), key=lambda i: norm(keys[i][1]))
        self._norm_keys = [norm(keys[i][1]) for i in self._sorted_idx]
        self._load_record_info()

    # -- queries -----------------------------------------------------------

    def _record_for(self, idx):
        key_list = self._key_list
        rid = key_list[idx][0]
        nxt = key_list[idx + 1][0] if idx + 1 < len(key_list) else self._record_total
        return self._read_record(rid, nxt)

    def _find(self, key):
        if self._light:
            raise MdictError('词典尚未加载完整索引')
        key = key.strip()
        if self._case_insensitive:
            key = key.lower()
        i = bisect.bisect_left(self._norm_keys, key)
        if i < len(self._norm_keys) and self._norm_keys[i] == key:
            return self._sorted_idx[i]
        return None

    def get(self, key, depth=0):
        """Look up *key*, follow @@LINK= redirects and return the rendered
        HTML/text (decoded, style markers substituted) or None."""
        if depth > 6:
            return None
        idx = self._find(key)
        if idx is None:
            return None
        raw = self._record_for(idx)
        m = _LINK_RE.match(raw)
        if m:
            target = m.group(1).decode(self._record_encoding,
                                       errors='replace').strip()
            if not target:
                return None
            return self.get(target, depth + 1)
        text = raw.decode(self._record_encoding, errors='replace').strip('\x00')
        if self._stylesheet:
            text = self._substitute_stylesheet(text)
        return text

    def has(self, key):
        return self._find(key) is not None

    def suggest(self, prefix, limit=30):
        """Return headwords matching *prefix*.

        Plain prefixes are resolved by a bisect (fast path).  A query
        containing ``*`` / ``?`` is treated as a wildcard pattern
        (``*`` = any run, ``?`` = any single character, matched against
        the whole headword).  When the fast path finds nothing, a
        case-insensitive substring scan is tried as a fallback.

        *limit* caps the returned headwords; ``None`` returns every
        match (used by the full-results view).
        """
        if self._light:
            raise MdictError('词典尚未加载完整索引')
        prefix = prefix.strip()
        if not prefix:
            return []
        p = prefix.lower() if self._case_insensitive else prefix
        out = []
        if '*' not in prefix and '?' not in prefix:
            i = bisect.bisect_left(self._norm_keys, p)
            n = len(self._norm_keys)
            while i < n and (limit is None or len(out) < limit):
                nk = self._norm_keys[i]
                if not nk.startswith(p):
                    break
                out.append(self._key_list[self._sorted_idx[i]][1])
                i += 1
            if out:
                return out if limit is None else out[:limit]
            # nothing starts with the prefix: fall back to a scan for
            # headwords containing it (substring search), returned in
            # plain alphabetical order
            cand = []
            for j, nk in enumerate(self._norm_keys):
                if p in nk:
                    cand.append(j)
                    if limit is not None and len(cand) >= 5000:
                        break
            out = [self._key_list[self._sorted_idx[j]][1] for j in cand]
            return out if limit is None else out[:limit]
        # wildcard pattern: ^regex$, * = .*, ? = .
        pattern = re.compile(
            '^' + re.escape(prefix).replace(r'\*', '.*').replace(r'\?', '.') + '$',
            re.IGNORECASE if self._case_insensitive else 0)
        for j, nk in enumerate(self._norm_keys):
            if pattern.match(nk):
                out.append(self._key_list[self._sorted_idx[j]][1])
                if limit is not None and len(out) >= limit:
                    break
        # if the literal query is itself a headword (e.g. the '*' entry),
        # surface it first - the user typed it exactly
        exact = self._find(prefix)
        if exact is not None:
            word = self._key_list[exact][1]
            if word not in out:
                out.insert(0, word)
                if limit is not None:
                    del out[limit:]
        return out

    def _substitute_stylesheet(self, txt):
        """Replace ``` `N` ``` style markers with the dictionary's own
        style tags, pairing open/close markers (nested styles supported)."""
        parts = re.split(r'(`\d+`)', txt)
        stack = []
        out = []
        for part in parts:
            if re.fullmatch(r'`\d+`', part):
                num = part[1:-1]
                if stack and stack[-1] == num:
                    style = self._stylesheet.get(num)
                    if style:
                        out.append(style[1])
                    stack.pop()
                else:
                    style = self._stylesheet.get(num)
                    if style:
                        out.append(style[0])
                    stack.append(num)
            else:
                if part:
                    out.append(part)
        for num in reversed(stack):
            style = self._stylesheet.get(num)
            if style:
                out.append(style[1])
        return ''.join(out)

    @property
    def entry_count(self):
        return self._num_entries

    @property
    def title(self):
        return self.attrs.get('Title') or os.path.splitext(os.path.basename(self.path))[0]

    @property
    def description(self):
        return self.attrs.get('Description', '')

    @property
    def format(self):
        return self.attrs.get('Format', 'Html')


def scan_mdx(path, log=None):
    """Lightweight metadata scan: reads only the header and the index
    numbers (title, entry count) without decoding the key block, so a
    dictionary can be listed without loading it.  Returns
    ``(title, entry_count)`` or raises MdictError."""
    r = MdxReader(path, log=log, light=True)
    try:
        return r.title, r.entry_count
    finally:
        r.close()


# --------------------------------------------------------------------------
# MDD (resources)
# --------------------------------------------------------------------------

class MddReader(_MdictBase):

    def _default_key_encoding(self):
        return self._file_encoding

    def __init__(self, path, log=None):
        super().__init__(path, log=log)
        cand = [self._file_encoding]
        if 'gb18030' not in cand:
            cand.append('gb18030')
        if 'utf-8' not in cand:
            cand.append('utf-8')
        if not self._validate_keys():
            for enc in cand:
                if enc != self._key_encoding and self._try_key_parse(enc):
                    break
            else:
                raise MdictError('无法识别资源索引编码')
        self._build_lookup()

    def _validate_keys(self):
        keys = self._key_list
        if self._num_entries and len(keys) != self._num_entries:
            return False
        prev = -1
        for rid, _ in keys:
            if rid < prev:
                return False
            prev = rid
        return True

    def _try_key_parse(self, enc):
        self._key_encoding = enc
        self._key_enc_utf16 = enc == 'utf-16-le'
        try:
            keys = self._parse_all_keys()
        except Exception:
            return False
        self._key_list = keys
        if not self._validate_keys():
            return False
        total = sum(len(t) for _, t in keys)
        bad = sum(t.count('\ufffd') for _, t in keys)
        return not (total and bad / total > 0.05)

    def _build_lookup(self):
        self._map = {}
        keys = self._key_list
        n = len(keys)
        for i, (rid, name) in enumerate(keys):
            nxt = keys[i + 1][0] if i + 1 < n else None
            self._map[_norm_path(name)] = (rid, nxt)
        self._load_record_info()

    def get(self, path):
        """Return the file bytes for *path* (matching is case-insensitive
        and insensitive to '/' vs '\\') or None."""
        info = self._map.get(_norm_path(path))
        if info is None:
            return None
        rid, nxt = info
        if nxt is None:
            nxt = self._record_total
        return self._read_record(rid, nxt)

    def has(self, path):
        return _norm_path(path) in self._map

    def names(self):
        return (name for _, name in self._key_list)

    @property
    def file_count(self):
        return self._num_entries
