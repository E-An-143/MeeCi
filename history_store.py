"""Persistent history and favorites storage (SQLite, stdlib only)."""

import os
import sqlite3
import threading
import time


class HistoryStore:
    """Stores lookup history and favorites.

    The database lives next to the executable if that folder is writable,
    otherwise in %APPDATA%\\MdxDict.  All methods are thread-safe.
    """

    def __init__(self, base_dir=None):
        if base_dir is None:
            base_dir = os.getcwd()
        self.db_path = None
        candidates = []
        if base_dir and os.path.isdir(base_dir):
            candidates.append(os.path.join(base_dir, 'data.db'))
        appdata = os.environ.get('APPDATA')
        if appdata:
            candidates.append(os.path.join(appdata, 'MdxDict', 'data.db'))
        for cand in candidates:
            try:
                os.makedirs(os.path.dirname(cand), exist_ok=True)
                with open(cand, 'a'):
                    pass
                self.db_path = cand
                break
            except OSError:
                continue
        if self.db_path is None:
            raise RuntimeError('no writable location for data.db')
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.execute(
            'CREATE TABLE IF NOT EXISTS history ('
            'dict_id TEXT NOT NULL, word TEXT NOT NULL, '
            'ts REAL NOT NULL, PRIMARY KEY (dict_id, word))')
        self._conn.execute(
            'CREATE TABLE IF NOT EXISTS favorites ('
            'dict_id TEXT NOT NULL, word TEXT NOT NULL, '
            'ts REAL NOT NULL, PRIMARY KEY (dict_id, word))')
        self._conn.execute(
            'CREATE TABLE IF NOT EXISTS kv ('
            'key TEXT PRIMARY KEY, value TEXT)')
        self._conn.commit()

    # -- helpers ----------------------------------------------------------

    def _exec(self, sql, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur

    # -- history ----------------------------------------------------------

    def add(self, dict_id, word):
        if not word:
            return
        with self._lock:
            self._conn.execute(
                'INSERT OR REPLACE INTO history (dict_id, word, ts) VALUES (?,?,?)',
                (dict_id, word, time.time()))
            self._conn.commit()

    def history(self, limit=None):
        sql = 'SELECT dict_id, word, ts FROM history ORDER BY ts DESC'
        args = ()
        if limit:
            sql += ' LIMIT ?'
            args = (limit,)
        rows = self._exec(sql, args).fetchall()
        return [{'dict': d, 'word': w, 'ts': t} for d, w, t in rows]

    def remove(self, dict_id, word):
        self._exec('DELETE FROM history WHERE dict_id=? AND word=?', (dict_id, word))

    def clear_history(self):
        self._exec('DELETE FROM history')

    # -- favorites --------------------------------------------------------

    def favorite(self, dict_id, word):
        self._exec(
            'INSERT OR REPLACE INTO favorites (dict_id, word, ts) VALUES (?,?,?)',
            (dict_id, word, time.time()))

    def unfavorite(self, dict_id, word):
        self._exec('DELETE FROM favorites WHERE dict_id=? AND word=?', (dict_id, word))

    def is_favorite(self, dict_id, word):
        cur = self._exec(
            'SELECT 1 FROM favorites WHERE dict_id=? AND word=?', (dict_id, word))
        return cur.fetchone() is not None

    def favorites(self, limit=None):
        sql = 'SELECT dict_id, word, ts FROM favorites ORDER BY ts DESC'
        args = ()
        if limit:
            sql += ' LIMIT ?'
            args = (limit,)
        rows = self._exec(sql, args).fetchall()
        return [{'dict': d, 'word': w, 'ts': t} for d, w, t in rows]

    def clear_favorites(self):
        self._exec('DELETE FROM favorites')

    # -- export -----------------------------------------------------------

    @staticmethod
    def _csv_rows(rows):
        lines = ['\ufeff词典,词条']
        for d, w, _t in rows:
            d = d.replace('"', '""')
            w = w.replace('"', '""')
            lines.append('"%s","%s"' % (d, w))
        return '\r\n'.join(lines).encode('utf-8')

    def export_csv(self, kind):
        if kind == 'favorites':
            rows = self._exec(
                'SELECT dict_id, word, ts FROM favorites ORDER BY ts DESC').fetchall()
        else:
            rows = self._exec(
                'SELECT dict_id, word, ts FROM history ORDER BY ts DESC').fetchall()
        return self._csv_rows(rows)

    def export_csv_selected(self, kind, pairs):
        """CSV for the given (dict_id, word) pairs only."""
        table = 'favorites' if kind == 'favorites' else 'history'
        rows = []
        with self._lock:
            for d, w in pairs:
                cur = self._conn.execute(
                    'SELECT dict_id, word, ts FROM %s WHERE dict_id=? AND word=?'
                    % table, (d, w))
                rows.extend(cur.fetchall())
        return self._csv_rows(rows)

    def close(self):
        with self._lock:
            self._conn.close()

    # -- simple key/value settings ---------------------------------------

    def kv_get(self, key, default=None):
        row = self._exec('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def kv_set(self, key, value):
        self._exec('INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)',
                   (key, str(value)))
