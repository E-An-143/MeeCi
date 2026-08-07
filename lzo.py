"""Pure-Python LZO1X decompressor.

A faithful port of the LZO1X decompression algorithm (lzo1x_decompress in
the reference LZO library by Markus F.X.J. Oberhumer).  Used to read older
MDict (.mdx/.mdd) dictionaries that store blocks with LZO compression
(block type 0x01).

The control flow mirrors lzo1x_d.ch exactly: an outer loop handles literal
runs (plus the "M2-long" 3-byte match that may follow them), an inner loop
handles M1/M2/M3/M4 matches and 1..3 trailing literals folded into the
low two bits of the preceding token.
"""

M2_MAX_OFFSET = 0x0800  # 2048


class LzoError(Exception):
    pass


def _copy_match(out, op, m_pos, cnt):
    """Copy *cnt* bytes from *m_pos* to *op*; handles overlapping copies."""
    if m_pos < 0:
        raise LzoError('lookbehind overrun')
    end = op + cnt
    if end > len(out):
        raise LzoError('output overrun')
    if m_pos + cnt <= op:
        out[op:end] = out[m_pos:m_pos + cnt]
    else:
        for i in range(cnt):
            out[op + i] = out[m_pos + i]
    return end


def lzo1x_decompress(data, out_max):
    """Decompress an LZO1X stream.

    *data*    - compressed input (bytes)
    *out_max* - maximum decompressed size (output buffer capacity)

    Returns the decompressed bytes.  Raises LzoError on invalid input.
    """
    n = len(data)
    if n == 0:
        raise LzoError('empty input')
    out = bytearray(out_max)
    ip = 0
    op = 0

    def rdb():
        nonlocal ip
        if ip >= n:
            raise LzoError('input overrun')
        b = data[ip]
        ip += 1
        return b

    def literal_copy(cnt):
        """Copy *cnt* literals straight from the input stream."""
        nonlocal ip, op
        if op + cnt > len(out):
            raise LzoError('output overrun')
        if ip + cnt > n:
            raise LzoError('input overrun')
        out[op:op + cnt] = data[ip:ip + cnt]
        op += cnt
        ip += cnt

    def match_loop(t):
        """Handle matches until match_done signals no trailing literals.
        Returns True if the end-of-stream marker was found."""
        nonlocal ip, op
        while True:
            if t >= 64:
                # M2 match: len 3..4, dist 1..2048
                m_pos = op - 1 - ((t >> 2) & 7) - (rdb() << 3)
                t = (t >> 5) - 1
                op = _copy_match(out, op, m_pos, t + 2)
            elif t >= 32:
                # M3 match: len 3..34 (extended), dist 1..16384
                t &= 31
                if t == 0:
                    while True:
                        b = rdb()
                        if b != 0:
                            break
                        t += 255
                    t += 31 + b
                if ip + 2 > n:
                    raise LzoError('input overrun')
                m_pos = op - 1 - ((data[ip] >> 2) + (data[ip + 1] << 6))
                ip += 2
                op = _copy_match(out, op, m_pos, t + 2)
            elif t >= 16:
                # M4 match: len 3..10 (extended), dist 16384..49152
                m_pos = op - ((t & 8) << 11)
                t &= 7
                if t == 0:
                    while True:
                        b = rdb()
                        if b != 0:
                            break
                        t += 255
                    t += 7 + b
                if ip + 2 > n:
                    raise LzoError('input overrun')
                m_pos -= (data[ip] >> 2) + (data[ip + 1] << 6)
                ip += 2
                if m_pos == op:
                    return True  # end-of-stream marker found
                m_pos -= 0x4000
                op = _copy_match(out, op, m_pos, t + 2)
            else:
                # M1 match: len 2, dist 1..1021
                m_pos = op - 1 - (t >> 2) - (rdb() << 2)
                op = _copy_match(out, op, m_pos, 2)
            # match_done: low two bits of the previous token byte
            # give the number of literals that follow the match
            t = data[ip - 2] & 3
            if t == 0:
                return False  # back to the outer (literal run) loop
            # match_next: copy t literals (1..3), then read the next match token
            if op + t > len(out):
                raise LzoError('output overrun')
            for _ in range(t):
                out[op] = rdb()
                op += 1
            t = rdb()

    def outer_loop(pre_t=None):
        """Literal runs, followed by a match token or an "M2-long" match
        (dist 2049..3072, len 3).  Returns True when EOF is reached."""
        nonlocal ip, op
        while True:
            if pre_t is not None:
                t = pre_t
                pre_t = None
            else:
                t = rdb()
            while True:
                if t >= 16:
                    if match_loop(t):
                        return True
                    break
                # a literal run
                if t == 0:
                    while True:
                        b = rdb()
                        if b != 0:
                            break
                        t += 255
                    t += 15 + b
                literal_copy(t + 3)
                # first_literal_run: next token; >= 16 is a regular match,
                # < 16 is an M2-long match
                t = rdb()
                if t >= 16:
                    if match_loop(t):
                        return True
                    break
                m_pos = op - (1 + M2_MAX_OFFSET) - (t >> 2) - (rdb() << 2)
                op = _copy_match(out, op, m_pos, 3)
                # match_done
                t = data[ip - 2] & 3
                if t == 0:
                    break
                # match_next
                if op + t > len(out):
                    raise LzoError('output overrun')
                for _ in range(t):
                    out[op] = rdb()
                    op += 1
                if match_loop(rdb()):
                    return True
                break

    # ---- first token ----
    t = rdb()
    if t > 17:
        t -= 17
        if t < 4:
            # 1..3 literals, then a match token (t is never 0 here because
            # the first byte must be > 17 for this branch)
            literal_copy(t)
            if not match_loop(rdb()):
                outer_loop()
        else:
            # initial literal run of t bytes
            literal_copy(t)
            t = rdb()
            if t >= 16:
                if not match_loop(t):
                    outer_loop()
            else:
                m_pos = op - (1 + M2_MAX_OFFSET) - (t >> 2) - (rdb() << 2)
                op = _copy_match(out, op, m_pos, 3)
                t = data[ip - 2] & 3
                if t == 0:
                    outer_loop()
                else:
                    if op + t > len(out):
                        raise LzoError('output overrun')
                    for _ in range(t):
                        out[op] = rdb()
                        op += 1
                    if not match_loop(rdb()):
                        outer_loop()
    else:
        # first byte <= 17: the outer loop handles it as a token
        outer_loop(t)
    return bytes(out[:op])
