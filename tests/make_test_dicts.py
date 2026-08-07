"""Build synthetic .mdx/.mdd files for testing the reader.

Generates every format variant the reader must support:
  * MdxBuilder 1.x / 2.x
  * UTF-16 / UTF-8 / GB18030 encodings
  * none / zlib / LZO block compression
  * encryption flag 0 / 2
  * @@LINK= redirects, style-sheet markers, case sensitivity
"""

import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mdx_reader import ripemd128  # noqa: E402


# --------------------------------------------------------------------------
# LZO1X compressor (for test fixtures only)
# --------------------------------------------------------------------------

def lzo1x_compress(data):
    """A simple greedy LZO1X compressor used to build test dictionaries."""
    n = len(data)
    out = bytearray()
    dict_pos = {}
    lit = 0
    first = True

    def flush_literals(start, end):
        nonlocal first
        t = end - start
        if t <= 0:
            return
        if first:
            first = False
            if t <= 238:
                out.append(17 + t)
            else:
                out.append(0)
                tt = t - 18
                while tt > 255:
                    out.append(0)
                    tt -= 255
                out.append(tt)
        else:
            if t <= 3:
                out[-2] |= t
            elif t <= 18:
                out.append(t - 3)
            else:
                out.append(0)
                tt = t - 18
                while tt > 255:
                    out.append(0)
                    tt -= 255
                out.append(tt)
        out.extend(data[start:end])

    def emit_match(dist, length):
        if 3 <= length <= 8 and dist <= 0x800:
            out.append(((length - 1) << 5) | (((dist - 1) & 7) << 2))
            out.append((dist - 1) >> 3)
        elif dist <= 0x4000:
            if length <= 33:
                out.append(32 | (length - 2))
            else:
                out.append(32)
                l = length - 33
                while l > 255:
                    out.append(0)
                    l -= 255
                out.append(l)
            out.append(((dist - 1) << 2) & 0xFF)
            out.append((dist - 1) >> 6)
        else:
            d = dist - 0x4000
            if length <= 9:
                out.append(16 | ((d >> 11) & 8) | (length - 2))
            else:
                out.append(16 | ((d >> 11) & 8))
                l = length - 9
                while l > 255:
                    out.append(0)
                    l -= 255
                out.append(l)
            out.append((d << 2) & 0xFF)
            out.append(d >> 6)

    i = 0
    while i + 4 <= n:
        k4 = data[i:i + 4]
        m = dict_pos.get(k4)
        dict_pos[k4] = i
        match = None
        if m is not None and m >= lit:
            d = i - m
            if d <= 0xBFFF:
                k = 4
                while i + k < n and data[m + k] == data[i + k]:
                    k += 1
                if k >= 3:
                    match = (d, k)
        if match is None:
            i += 1
            continue
        dist, length = match
        flush_literals(lit, i)
        emit_match(dist, length)
        i += length
        lit = i
    flush_literals(lit, n)
    out += b'\x11\x00\x00'
    return bytes(out)


# --------------------------------------------------------------------------
# common helpers
# --------------------------------------------------------------------------

def _key_encode(key, enc):
    if enc == 'utf-16-le':
        return key.encode('utf-16-le') + b'\x00\x00'
    return key.encode(enc) + b'\x00'


def _key_head(key, enc):
    """Key text without the terminator."""
    b = _key_encode(key, enc)
    return b[:-2] if enc == 'utf-16-le' else b[:-1]


def _decompress_mode(compression):
    if compression == 'none':
        return b'\x00\x00\x00\x00'
    if compression == 'lzo':
        return b'\x01\x00\x00\x00'
    return b'\x02\x00\x00\x00'


def _compress(payload, compression):
    if compression == 'none':
        return payload
    if compression == 'lzo':
        return lzo1x_compress(payload)
    return zlib.compress(payload)


def _adler(payload):
    return struct.pack('>I', zlib.adler32(payload) & 0xffffffff)


def _mdx_encrypt(block):
    """Encryption side of the MDict key-info cipher (flag 0x02)."""
    key = ripemd128(block[4:8] + struct.pack('<L', 0x3695))
    p = block[8:]
    key = bytearray(key)
    c = bytearray(len(p))
    prev = 0x36
    for i in range(len(p)):
        t = (p[i] ^ prev ^ (i & 0xFF) ^ key[i % len(key)]) & 0xFF
        c[i] = ((t >> 4) | (t << 4)) & 0xFF
        prev = c[i]
    return block[:8] + bytes(c)


def _mdx_file(path, header_raw, v2, kb_entries, kb_infos, key_payloads,
              rec_stream, compression, encrypted, files_len):
    """Assemble a .mdx/.mdd file from its parts."""
    with open(path, 'wb') as f:
        f.write(struct.pack('>I', len(header_raw)))
        f.write(header_raw)
        f.write(_adler(header_raw))
        nw = 8 if v2 else 4
        fmt = '>Q' if v2 else '>I'
        if v2:
            raw_nums = struct.pack('>5Q', len(key_payloads), files_len, 0,
                                   len(kb_infos), len(kb_entries))
            f.write(raw_nums)
            f.write(_adler(raw_nums))
        else:
            raw_nums = struct.pack('>4I', len(key_payloads), files_len,
                                   len(kb_infos), len(kb_entries))
            f.write(raw_nums)
        f.write(kb_infos)
        f.write(kb_entries)
        rec_blocks = []
        rs = 0
        while rs < len(rec_stream):
            rec_blocks.append(rec_stream[rs:rs + 64])
            rs += 64
        if not rec_blocks:
            rec_blocks = [b'']
        if v2:
            f.write(struct.pack('>4Q', len(rec_blocks), files_len,
                                len(rec_blocks) * 16,
                                sum(8 + len(_compress(c, compression)) for c in rec_blocks)))
        else:
            f.write(struct.pack('>4I', len(rec_blocks), files_len,
                                len(rec_blocks) * 8,
                                sum(8 + len(_compress(c, compression)) for c in rec_blocks)))
        for chunk in rec_blocks:
            comp = _compress(chunk, compression)
            f.write(struct.pack('>QQ' if v2 else '>II', 8 + len(comp), len(chunk)))
        for chunk in rec_blocks:
            comp = _compress(chunk, compression)
            f.write(_decompress_mode(compression) + _adler(chunk) + comp)


def _kb_info_block(v2, key_enc, cnt, head, tail, comp_size, decomp_size):
    hb = _key_head(head, key_enc)
    tb = _key_head(tail, key_enc)
    if v2 and key_enc == 'utf-16-le':
        hs = len(hb) // 2  # v2 utf-16 sizes are in characters
        ts = len(tb) // 2
    else:
        hs, ts = len(hb), len(tb)  # v1 and byte encodings use byte counts
    if v2:
        term = b'\x00\x00' if key_enc == 'utf-16-le' else b'\x00'
        return (struct.pack('>Q', cnt)
                + struct.pack('>H', hs) + hb + term
                + struct.pack('>H', ts) + tb + term
                + struct.pack('>Q', comp_size) + struct.pack('>Q', decomp_size))
    return (struct.pack('>I', cnt)
            + bytes([hs]) + hb
            + bytes([ts]) + tb
            + struct.pack('>I', comp_size) + struct.pack('>I', decomp_size))


# --------------------------------------------------------------------------
# MDX writer
# --------------------------------------------------------------------------

def write_mdx(path, entries, *, version=2.0, file_encoding='utf-8',
              record_encoding='UTF-8', compression='zlib', encrypted=0,
              fmt='Html', stylesheet=None, key_case=False, strip_key=True,
              block_size=7, title='Test Dictionary'):
    """Write a synthetic .mdx file.  *entries*: list of (key, html)."""
    file_enc = 'utf-16-le' if file_encoding == 'utf-16' else file_encoding
    rec_enc = ('utf-16-le' if record_encoding.upper().startswith('UTF-16')
               else ('gb18030' if record_encoding.upper() in ('GBK', 'GB2312')
                     else record_encoding.lower()))
    # v1 and v2 files store keys in the record encoding (v1 files use one
    # encoding for the whole file)
    key_enc = rec_enc
    v2 = version >= 2.0

    entries = sorted(entries, key=lambda e: e[0].lower() if not key_case else e[0])
    if strip_key:
        entries = [(k.strip(), v) for k, v in entries]

    ss_attr = (' StyleSheet="%s"' % stylesheet.replace('"', '&quot;')) if stylesheet else ''
    header = (
        '<Dictionary GeneratedByEngineVersion="%s" RequiredEngineVersion="%s" '
        'Format="%s" KeyCaseSensitive="%s" StripKey="%s" Encrypted="%d" '
        'RegisterBy="EMail" Description="synthetic test dictionary" '
        'Title="%s" Encoding="%s" CreationDate="2026-1-1" Compact="Yes"%s/>\r\n'
        % (version, version, fmt,
           'No' if not key_case else 'Yes',
           'Yes' if strip_key else 'No',
           encrypted, title, record_encoding, ss_attr)
    )
    header_raw = header.encode(file_enc) + b'\x00\x00'

    key_payloads = []
    kb_infos_raw = []
    rec_stream = b''
    for start in range(0, len(entries), block_size):
        chunk = entries[start:start + block_size]
        blk_recs = b''
        block_rids = []
        for key, html in chunk:
            block_rids.append(len(rec_stream) + len(blk_recs))
            blk_recs += html.encode(rec_enc)
        payload = b''
        for (key, _), rid in zip(chunk, block_rids):
            payload += struct.pack('>Q' if v2 else '>I', rid) + _key_encode(key, key_enc)
        comp = _compress(payload, compression)
        key_payloads.append(payload)
        kb_infos_raw.append((len(chunk), chunk[0][0], chunk[-1][0],
                             8 + len(comp), len(payload)))
        rec_stream += blk_recs

    kb_infos = b''
    for cnt, head, tail, cs, ds in kb_infos_raw:
        kb_infos += _kb_info_block(v2, key_enc, cnt, head, tail, cs, ds)
    if v2:
        kb_infos_comp = b'\x02\x00\x00\x00' + _adler(kb_infos) + zlib.compress(kb_infos)
        if encrypted & 2:
            kb_infos_comp = _mdx_encrypt(kb_infos_comp)
    else:
        kb_infos_comp = kb_infos

    kb_entries = b''
    for payload in key_payloads:
        comp = _compress(payload, compression)
        kb_entries += _decompress_mode(compression) + _adler(payload) + comp

    _mdx_file(path, header_raw, v2, kb_entries, kb_infos_comp, key_payloads,
              rec_stream, compression, encrypted, len(entries))


# --------------------------------------------------------------------------
# MDD writer
# --------------------------------------------------------------------------

def write_mdd(path, files, *, version=2.0, file_encoding='utf-16',
              compression='zlib', encrypted=0, block_size=7):
    """Write a synthetic .mdd file.  *files*: list of (name, bytes)."""
    file_enc = 'utf-16-le' if file_encoding == 'utf-16' else file_encoding
    key_enc = file_enc
    v2 = version >= 2.0
    files = sorted(files, key=lambda f: f[0].lower())

    header = (
        '<Library_Data GeneratedByEngineVersion="%s" RequiredEngineVersion="%s" '
        'Format="" KeyCaseSensitive="No" StripKey="No" Encrypted="%d" '
        'RegisterBy="EMail" Description="synthetic resources" '
        'Title="Test Resources" Encoding="%s" CreationDate="2026-1-1" '
        'Compact="Yes"/>' % (version, version, encrypted, 'UTF-16')
    )
    header_raw = header.encode(file_enc) + b'\x00\x00'

    key_payloads = []
    kb_infos_raw = []
    rec_stream = b''
    for start in range(0, len(files), block_size):
        chunk = files[start:start + block_size]
        blk = b''
        rids = []
        for name, content in chunk:
            rids.append(len(rec_stream) + len(blk))
            blk += content
        payload = b''
        for (name, _), rid in zip(chunk, rids):
            payload += struct.pack('>Q' if v2 else '>I', rid) + _key_encode(name, key_enc)
        comp = _compress(payload, compression)
        key_payloads.append(payload)
        kb_infos_raw.append((len(chunk), chunk[0][0], chunk[-1][0],
                             8 + len(comp), len(payload)))
        rec_stream += blk

    kb_infos = b''
    for cnt, head, tail, cs, ds in kb_infos_raw:
        kb_infos += _kb_info_block(v2, key_enc, cnt, head, tail, cs, ds)
    if v2:
        kb_infos_comp = b'\x02\x00\x00\x00' + _adler(kb_infos) + zlib.compress(kb_infos)
        if encrypted & 2:
            kb_infos_comp = _mdx_encrypt(kb_infos_comp)
    else:
        kb_infos_comp = kb_infos

    kb_entries = b''
    for payload in key_payloads:
        comp = _compress(payload, compression)
        kb_entries += _decompress_mode(compression) + _adler(payload) + comp

    _mdx_file(path, header_raw, v2, kb_entries, kb_infos_comp, key_payloads,
              rec_stream, compression, encrypted, len(files))
