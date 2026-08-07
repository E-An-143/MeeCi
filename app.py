"""MdxDict - MDict (.mdx/.mdd) dictionary viewer.

PySide6 + QtWebEngine front end with a pure-Python MDX/MDD parser.
"""

import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse

from PySide6.QtCore import QSize, QThread, QTimer, QUrl, QUrlQuery, Qt, Signal
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QLabel,
                               QMainWindow, QProgressBar, QVBoxLayout)
from PySide6.QtWebEngineCore import QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView

from detect_resources import detect, DetectionResult
from history_store import HistoryStore
from mdx_reader import MdxReader, MddReader, MdictError, scan_mdx
from resource_server import Dictionary, ResourceServer


def app_base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _path_key(path):
    return os.path.normcase(os.path.realpath(path))


def find_dictionaries(base):
    """Locate .mdx files.

    * ``base/dicts`` is scanned recursively (one folder per dictionary),
    * the app's own folder is scanned non-recursively (legacy/dev layout),
    * the same physical file found through several folders is deduped.
    """
    found = []
    seen = set()

    def add(path):
        key = _path_key(path)
        if key in seen:
            return
        seen.add(key)
        found.append(path)

    dicts_dir = os.path.join(base, 'dicts')
    if os.path.isdir(dicts_dir):
        for root, _dirs, names in os.walk(dicts_dir):
            for name in sorted(names):
                if name.lower().endswith('.mdx'):
                    add(os.path.join(root, name))
    if os.path.isdir(base):
        try:
            for name in sorted(os.listdir(base)):
                if name.lower().endswith('.mdx'):
                    add(os.path.join(base, name))
        except OSError:
            pass
    return found


def _load_icon(path):
    """Build a QIcon from an image file; SVG files are rasterised with
    Qt's SVG renderer (with full transparency)."""
    try:
        if path.lower().endswith('.svg'):
            renderer = QSvgRenderer(path)
            size = renderer.defaultSize()
            if size.isEmpty() or size.width() <= 0 or size.height() <= 0:
                size = QSize(256, 256)
            pix = QPixmap(size)
            pix.fill(Qt.transparent)
            p = QPainter(pix)
            renderer.render(p)
            p.end()
            return QIcon(pix)
        pix = QPixmap(path)
        return QIcon(pix) if not pix.isNull() else None
    except Exception:
        return None


def load_dictionary(mdx_path, log):
    """Open one dictionary (mdx + optional mdd + component detection)."""
    mdx = MdxReader(mdx_path, log=log)
    mdd = None
    mdd_path = os.path.splitext(mdx_path)[0] + '.mdd'
    if os.path.exists(mdd_path):
        try:
            mdd = MddReader(mdd_path, log=log)
        except Exception as e:
            log('MDD 加载失败 %s: %s' % (mdd_path, e))
    detection = detect(mdx, mdd, os.path.dirname(mdx_path), log)
    return Dictionary(mdx_path, mdx, mdd, os.path.dirname(mdx_path), detection)


def _disk_detection(dict_dir):
    """Minimal detection for an unloaded dictionary: the css/js files
    sitting next to the .mdx, so removing it can clean them up too."""
    det = DetectionResult()
    if dict_dir and os.path.isdir(dict_dir):
        try:
            for f in os.listdir(dict_dir):
                low = f.lower()
                if low.endswith('.css'):
                    det.css.append(f)
                elif low.endswith('.js') or low.endswith('.mjs'):
                    det.js.append(f)
        except OSError:
            pass
    det.has_css = bool(det.css)
    det.has_js = bool(det.js)
    return det


def scan_dictionary(mdx_path, log):
    """Build a header-only dictionary "stub" for the dict menu: the full
    key index is loaded on demand when the dictionary is activated."""
    title, entries = scan_mdx(mdx_path, log=log)
    det = _disk_detection(os.path.dirname(mdx_path))
    return Dictionary(mdx_path, None, None, os.path.dirname(mdx_path), det,
                      title=title, entries=entries)


class LoadingDialog(QDialog):
    """Frameless 'loading…' popup with a busy spinner, shown while
    dictionaries are loaded in the background.  Closed automatically
    by the loader when loading finishes."""

    def __init__(self, text='正在加载词典…', parent=None):
        super().__init__(parent)
        self.setWindowTitle('MEECI 觅词')
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(12)
        self.label = QLabel(text)
        bar = QProgressBar(self)
        bar.setRange(0, 0)  # busy indicator
        bar.setFixedSize(260, 6)
        bar.setTextVisible(False)
        layout.addWidget(self.label)
        layout.addWidget(bar)
        self.adjustSize()
        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            self.move(geo.center() - self.rect().center())
        self.show()

    def set_message(self, text):
        self.label.setText(text)


class _DictLoader(QThread):
    """Loads dictionaries off the UI thread so the loading popup stays
    responsive even for very large dictionaries.

    With *copy* set, dictionaries are imported like the "导入词典"
    button does (copied into ``dicts/`` first), not just opened.
    *precheck*, when given, is called with each path before loading;
    if it returns a truthy value, ``duplicate`` is emitted instead of
    loading the dictionary (used to reject re-imports of the same
    dictionary).
    """

    message = Signal(str)
    loaded = Signal(object)      # Dictionary
    skipped = Signal(str, str)   # path, error
    duplicate = Signal(str)      # id of the existing dictionary

    def __init__(self, paths, log, copy=False, precheck=None):
        super().__init__()
        self.paths = list(paths)
        self._log = log
        self._copy = copy
        self._precheck = precheck

    def run(self):
        n = len(self.paths)
        for idx, path in enumerate(self.paths, 1):
            self.message.emit('正在加载词典（%d/%d）：%s…'
                              % (idx, n, os.path.basename(path)))
            if self._precheck is not None:
                dup = None
                try:
                    dup = self._precheck(path)
                except Exception as e:
                    self._log('duplicate check failed %s: %s' % (path, e))
                if dup:
                    self._log('duplicate import rejected: %s' % dup)
                    self.duplicate.emit(dup)
                    continue
            try:
                if self._copy:
                    d, _final = import_dictionary(path, app_base_dir(),
                                                  self._log)
                else:
                    d = load_dictionary(path, self._log)
                self.loaded.emit(d)
            except MdictError as e:
                self._log('skip %s: %s' % (path, e))
                self.skipped.emit(path, str(e))
            except Exception as e:
                self._log('error %s: %r' % (path, e))
                self.skipped.emit(path, repr(e))


class _DropView(QWebEngineView):
    """QWebEngineView that accepts .mdx files dropped onto the window."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.on_drop = None
        self.setAcceptDrops(True)

    def _dropped_mdx(self, event):
        files = []
        for u in event.mimeData().urls():
            f = u.toLocalFile()
            if f and f.lower().endswith('.mdx'):
                files.append(f)
        return files

    def dragEnterEvent(self, event):
        if self._dropped_mdx(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        files = self._dropped_mdx(event)
        if files and self.on_drop:
            event.acceptProposedAction()
            for f in files:
                self.on_drop(f)
        else:
            event.ignore()


class MainWindow(QMainWindow):

    # cached ffmpeg WAV conversions in %TEMP%\mdxdict_sound older than
    # this are deleted at startup, keeping the folder bounded
    SOUND_CACHE_MAX_AGE = 3 * 24 * 3600

    def __init__(self, server, log):
        super().__init__()
        self.server = server
        self.log = log
        self.setWindowTitle('MEECI 觅词')
        self.resize(1280, 820)
        self.setMinimumSize(960, 600)

        self.view = _DropView(self)
        self.view.on_drop = self._import_dropped
        self._player = None
        self._player_media = None
        self._audio_out = None
        self._snd_dir = os.path.join(tempfile.gettempdir(), 'mdxdict_sound')
        self._cleanup_sound_dir()
        self._loaders = []  # keep background import threads alive
        settings = self.view.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.ErrorPageEnabled, False)
        self.setCentralWidget(self.view)

        icon_path = self._find_icon()
        if icon_path:
            self.setWindowIcon(_load_icon(icon_path))

        self.view.page().profile().downloadRequested.connect(
            self._on_download_requested)

        self.view.load(QUrl('http://127.0.0.1:%d/' % server.port))

    def _import_dropped(self, mdx_path):
        """A .mdx file was dropped onto the window: import it exactly like
        the "导入词典" button does (copy into dicts/, detect css/js, load)."""
        self._import_with_loading(mdx_path)

    def _import_with_loading(self, mdx_path, warn=False):
        """Import one .mdx in the background with a loading popup, so
        large dictionaries don't freeze the UI.  *warn* shows an error
        box when the file cannot be loaded."""
        loading = LoadingDialog('正在加载词典…')

        def on_loaded(d):
            with self.server._dicts_lock:
                self.server.dicts.append(d)
                self.server._active = d
            self.log('imported dictionary: %s' % d.title)
            self.view.page().runJavaScript(
                'loadDicts().then(function(){ refreshList(); });')

        def on_skipped(path, err):
            self.log('import failed %s: %s' % (path, err))
            if warn:
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.warning(self, '无法加载词典', err)

        def on_duplicate(existing_id):
            loading.close()
            title = ''
            with self.server._dicts_lock:
                for d in self.server.dicts:
                    if d.id == existing_id:
                        title = d.title
                        break
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.information(
                self, '词典已存在',
                '「%s」与已经导入的词典内容相同，未重复导入。' % title)

        def precheck(src):
            return self.server.find_duplicate(src)

        loader = _DictLoader([mdx_path], self.log, copy=True, precheck=precheck)

        def done():
            loading.close()
            if loader in self._loaders:
                self._loaders.remove(loader)

        self._loaders.append(loader)
        loader.loaded.connect(on_loaded)
        loader.skipped.connect(on_skipped)
        loader.duplicate.connect(on_duplicate)
        loader.finished.connect(done)
        loader.start()

    def _on_download_requested(self, download):
        """Show a native "save as" dialog for CSV exports."""
        url = download.url()
        if url.path() not in ('/api/export', '/api/export-selected'):
            download.accept()
            return
        kind = QUrlQuery(url).queryItemValue('kind')
        if url.path() == '/api/export-selected':
            default_name = '导出所选.csv'
        elif kind == 'favorites':
            default_name = '收藏.csv'
        else:
            default_name = '查询历史.csv'
        downloads = os.path.join(os.path.expanduser('~'), 'Downloads')
        suggested = os.path.join(downloads, default_name)
        path, _ = QFileDialog.getSaveFileName(
            self, '导出词典记录', suggested, 'CSV 文件 (*.csv)')
        if not path:
            download.cancel()
            return
        if not path.lower().endswith('.csv'):
            path += '.csv'
        directory, name = os.path.split(path)
        download.setDownloadDirectory(directory)
        download.setDownloadFileName(name)
        download.accept()
        self.log('export saved to %s' % path)

    def _find_icon(self):
        base = app_base_dir()
        # prefer the vector logo (meeci-icon-transparent.svg), then any
        # explicit logo image next to the app
        for name in ('meeci-icon-transparent.svg', 'logo.svg',
                     'logo.png', 'logo.jpg', 'logo.jpeg', 'logo.ico'):
            cand = os.path.join(base, name)
            if os.path.isfile(cand):
                return cand
        return None

    def handle_commands(self):
        """Process requests from the web UI (must run in the Qt thread)."""
        for kind, payload in self.server.pop_commands():
            if kind == 'pick_dictionary':
                self._pick_dictionary()
            elif kind == 'switch_dict':
                self._switch_with_loading(payload)
            elif kind == 'zoom':
                self.apply_zoom(payload)
            elif kind == 'play_sound':
                self.play_sound(payload)

    def _switch_with_loading(self, dict_id):
        """Activate a dictionary; stub (unloaded) dictionaries are
        loaded in the background with a progress popup.  The previously
        active dictionary is closed to free its memory."""
        with self.server._dicts_lock:
            target = None
            for d in self.server.dicts:
                if d.id == dict_id:
                    target = d
                    break
        if target is None:
            return
        if target.loaded:
            with self.server._dicts_lock:
                self.server._active = target
            self.view.page().runJavaScript(
                'loadDicts().then(function(){ refreshList(); });')
            return

        loading = LoadingDialog('正在加载词典…')
        loader = _DictLoader([target.mdx_path], self.log)

        def on_loaded(d):
            old = None
            with self.server._dicts_lock:
                try:
                    idx = self.server.dicts.index(target)
                except ValueError:
                    idx = None
                if idx is not None:
                    self.server.dicts[idx] = d
                    old = self.server._active
                    self.server._active = d
            if idx is None:
                # the dictionary was removed while loading
                d.close()
                return
            if old is not None and old is not d:
                try:
                    old.close()
                except Exception:
                    pass
            self.log('switched to: %s' % d.title)
            self.view.page().runJavaScript(
                'loadDicts().then(function(){ refreshList(); });')

        def on_skipped(path, err):
            self.log('switch failed %s: %s' % (path, err))
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(self, '无法加载词典', err)
            self.view.page().runJavaScript(
                'loadDicts().then(function(){ refreshList(); });')

        def done():
            loading.close()
            if loader in self._loaders:
                self._loaders.remove(loader)

        self._loaders.append(loader)
        loader.loaded.connect(on_loaded)
        loader.skipped.connect(on_skipped)
        loader.finished.connect(done)
        loader.start()

    def _ensure_player(self):
        """Lazy QAudioDecoder used to decode dictionary sounds (handles
        Speex and other codecs) into PCM for direct playback."""
        if self._player is None:
            from PySide6.QtMultimedia import QAudioDecoder
            self._decoded_format = None
            self._pending_buffers = []
            self._player = QAudioDecoder()
            self._player.bufferReady.connect(self._on_audio_buffer)
            self._player.finished.connect(self._on_audio_finished)
            self._player.error.connect(
                lambda e: self.log('audio decode error: %s' % e))
        return self._player

    def _ffmpeg_path(self):
        if getattr(sys, 'frozen', False):
            cand = os.path.join(os.path.dirname(sys.executable),
                                '_internal', 'bin', 'ffmpeg.exe')
        else:
            cand = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'bin', 'ffmpeg.exe')
        return cand if os.path.isfile(cand) else None

    def _cleanup_sound_dir(self):
        """Delete cached sound files not used for a while so the temp
        folder stays bounded; recent files are kept as a play cache."""
        try:
            if not os.path.isdir(self._snd_dir):
                return
            now = time.time()
            for name in os.listdir(self._snd_dir):
                path = os.path.join(self._snd_dir, name)
                try:
                    if now - os.path.getmtime(path) > self.SOUND_CACHE_MAX_AGE:
                        os.remove(path)
                except OSError:
                    pass
        except OSError:
            pass

    def play_sound(self, name):
        """Play a dictionary sound.  FFmpeg decodes and resamples the
        source (Speex or anything else) to 44.1 kHz mono WAV; the WAV is
        then played with QMediaPlayer (correct clock).  Qt's own decoder
        mis-handles some Speex files (doubles the duration), so FFmpeg is
        used for conversion whenever it is available."""
        try:
            d = self.server._active
            if d is None:
                return
            data, _ = self.server.resolve_resource(d, 'sound/' + name)
            if not data:
                data, _ = self.server.resolve_resource(d, name)
            if not data:
                self.log('sound not found: %s' % name)
                return
            try:
                os.makedirs(self._snd_dir, exist_ok=True)
            except OSError:
                pass
            safe = re.sub(r'[^\w.\-]', '_', name)
            in_path = os.path.join(self._snd_dir, safe)
            with open(in_path, 'wb') as f:
                f.write(data)
            ffmpeg = self._ffmpeg_path()
            if ffmpeg:
                cache_key = hashlib.md5(data).hexdigest()[:16]
                wav_path = os.path.join(self._snd_dir, cache_key + '.wav')
                if not os.path.exists(wav_path):
                    import subprocess
                    subprocess.run(
                        [ffmpeg, '-y', '-hide_banner', '-loglevel', 'error',
                         '-i', in_path, '-ar', '44100', '-ac', '1',
                         '-f', 'wav', wav_path],
                        timeout=30)
                if os.path.exists(wav_path):
                    self._play_wav(wav_path)
                    return
                self.log('ffmpeg conversion failed, using decoder fallback')
            else:
                self.log('ffmpeg not bundled, using decoder fallback')
            self._decode_fallback(in_path)
        except Exception as e:
            self.log('sound play failed: %s' % e)

    def _play_wav(self, wav_path):
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            if self._player_media is None:
                self._audio_out = QAudioOutput()
                self._audio_out.setVolume(0.8)
                self._player_media = QMediaPlayer()
                self._player_media.setAudioOutput(self._audio_out)
                self._player_media.errorOccurred.connect(
                    lambda e, m: self.log('media error %s: %s' % (e, m)))
            # clear the source first: re-playing the *same* file must start
            # from the beginning, otherwise QMediaPlayer resumes from the
            # last position and only the tail of the word is heard
            self._player_media.stop()
            self._player_media.setSource(QUrl())
            self._player_media.setSource(QUrl.fromLocalFile(wav_path))
            self._player_media.play()
        except Exception as e:
            self.log('wav play failed: %s' % e)

    def _decode_fallback(self, path):
        """Fallback when FFmpeg is unavailable: Qt's own decoder (may
        mis-handle some Speex files by doubling their duration)."""
        self._decoded_format = None
        self._pending_buffers = []
        decoder = self._ensure_player()
        decoder.stop()
        decoder.setSource(QUrl.fromLocalFile(path))
        decoder.start()

    def _on_audio_buffer(self):
        buf = self._player.read()
        if buf is None:
            return
        if self._decoded_format is None:
            f = buf.format()
            self._decoded_format = (f.sampleRate(), f.channelCount(),
                                    f.sampleFormat())
        self._pending_buffers.append(bytes(buf.constData()))

    def _on_audio_finished(self):
        self._play_pcm()

    def _play_pcm(self):
        raw = b''.join(self._pending_buffers)
        if not raw:
            return
        rate, channels, fmt = self._decoded_format or (16000, 1, None)
        pcm = self._pcm_to_wav(raw, rate, channels, fmt)
        try:
            import struct
            wav_path = os.path.join(self._snd_dir, 'play.wav')
            header = struct.pack(
                '<4sI4s4sIHHIIHH4sI',
                b'RIFF', 36 + len(pcm), b'WAVE',
                b'fmt ', 16, 1, 1, 44100, 44100 * 2, 2, 16,
                b'data', len(pcm))
            with open(wav_path, 'wb') as f:
                f.write(header)
                f.write(pcm)
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            if self._player_media is None:
                self._audio_out = QAudioOutput()
                self._audio_out.setVolume(0.8)
                self._player_media = QMediaPlayer()
                self._player_media.setAudioOutput(self._audio_out)
                self._player_media.errorOccurred.connect(
                    lambda e, m: self.log('media error %s: %s' % (e, m)))
            self._player_media.stop()
            self._player_media.setSource(QUrl.fromLocalFile(wav_path))
            self._player_media.play()
        except Exception as e:
            self.log('wav play failed: %s' % e)

    def _stop_sink(self):
        pass

    @staticmethod
    def _pcm_to_wav(raw, rate, channels, fmt):
        """Convert decoded PCM to 44100 Hz / mono / int16 samples."""
        import array
        from PySide6.QtMultimedia import QAudioFormat

        def to_floats():
            if fmt == QAudioFormat.Float:
                return array.array('f', raw).tolist()
            if fmt == QAudioFormat.Int16:
                return [v / 32768.0 for v in array.array('h', raw)]
            if fmt == QAudioFormat.Int32:
                return [v / 2147483648.0 for v in array.array('i', raw)]
            if fmt == QAudioFormat.UInt8:
                return [(b - 128) / 128.0 for b in raw]
            # unknown: assume int16 little endian
            return [v / 32768.0 for v in array.array('h', raw)]

        samples = to_floats()
        if channels > 1:
            n = len(samples) // channels
            samples = [sum(samples[i * channels:(i + 1) * channels]) / channels
                       for i in range(n)]
        rate = rate or 16000
        if rate != 44100:
            step = rate / 44100.0
            n_out = int(len(samples) / step)
            out = []
            for i in range(n_out):
                pos = i * step
                i0 = int(pos)
                i1 = i0 + 1 if i0 + 1 < len(samples) else i0
                frac = pos - i0
                out.append(samples[i0] * (1 - frac) + samples[i1] * frac)
            samples = out
        pcm = array.array('h')
        for v in samples:
            v = max(-1.0, min(1.0, v))
            pcm.append(int(v * 32767))
        return pcm.tobytes()

    ZOOM_MIN = 0.9
    ZOOM_MAX = 1.2

    def apply_zoom(self, d):
        """Zoom the whole page by one step (d = +1/-1), clamped to
        [ZOOM_MIN, ZOOM_MAX].  The zoom factor is persisted."""
        if not d:
            return
        z = self.view.zoomFactor()
        step = 0.05 if d > 0 else -0.05
        z = max(self.ZOOM_MIN, min(self.ZOOM_MAX, round(z + step, 2)))
        self.view.setZoomFactor(z)
        if self.server.store:
            self.server.store.kv_set('zoom', '%.2f' % z)
        self.log('zoom -> %.0f%%' % (z * 100))

    def _pick_dictionary(self):
        path, _ = QFileDialog.getOpenFileName(
            self, '选择词典文件 (.mdx)', '', 'MDict 词典 (*.mdx);;所有文件 (*)')
        if not path:
            return
        self._import_with_loading(path, warn=True)


def import_dictionary(src, base, log):
    """Add a dictionary from *src* to the app.

    Dictionaries that live inside the app's own ``dicts`` folder are used
    directly.  Anything else is **copied** into ``base/dicts/<name>/`` so
    the user's original files are never touched (removing a dictionary
    then only ever deletes the app's copy).

    Returns ``(Dictionary, final_mdx_path)``.
    """
    src = os.path.realpath(src)
    dicts_dir = os.path.join(base, 'dicts')
    managed = os.path.realpath(dicts_dir)
    if os.path.normcase(src).startswith(os.path.normcase(managed)):
        return load_dictionary(src, log), src

    stem = os.path.splitext(os.path.basename(src))[0]
    target_dir = os.path.join(dicts_dir, stem)
    os.makedirs(target_dir, exist_ok=True)
    target_mdx = os.path.join(target_dir, os.path.basename(src))

    d = load_dictionary(src, log)
    try:
        d.mdx.close()
        if d.mdd:
            d.mdd.close()
    except Exception:
        pass

    def find_on_disk(name):
        low = name.lower()
        try:
            for f in os.listdir(src_dir):
                if f.lower() == low:
                    return os.path.join(src_dir, f)
        except OSError:
            pass
        p = os.path.join(src_dir, name)
        return p if os.path.isfile(p) else None

    # copy the dictionary's own files (mdx, mdd, detected css/js)
    src_dir = os.path.dirname(src)
    files = [src]
    mdd = os.path.splitext(src)[0] + '.mdd'
    if os.path.isfile(mdd):
        files.append(mdd)
    for name in list(d.detection.css) + list(d.detection.js):
        p = find_on_disk(name)
        if p:
            files.append(p)
    for f in files:
        shutil.copy2(f, os.path.join(target_dir, os.path.basename(f)))
        log('copied %s -> %s' % (f, target_dir))
    return load_dictionary(target_mdx, log), target_mdx


def main():
    log = lambda msg: None
    if os.environ.get('MDXDICT_DEBUG'):
        log = lambda msg: print('[app]', msg, flush=True)

    if not getattr(sys, 'frozen', False):
        # dev mode (python app.py): hide the console window
        try:
            import ctypes
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)
        except Exception:
            pass

    base = app_base_dir()
    store = HistoryStore(base)

    app = QApplication(sys.argv)
    app.setApplicationName('MEECI 觅词')
    app.setOrganizationName('MEECI')

    # Load only the first dictionary fully (with a progress popup);
    # the others are header-only stubs and are loaded on demand when
    # the user switches to them, keeping memory independent of the
    # number of dictionaries.
    paths = find_dictionaries(base)
    dicts = []
    if paths:
        loading = LoadingDialog()
        loader = _DictLoader(paths[:1], log)
        loader.message.connect(loading.set_message)
        loader.loaded.connect(dicts.append)
        loader.finished.connect(loading.close)
        loader.start()
        loading.exec()
        loader.wait()
        for path in paths[1:]:
            try:
                dicts.append(scan_dictionary(path, log))
            except MdictError as e:
                log('skip %s: %s' % (path, e))
        log('%d dictionary(ies): %d loaded, %d stubs'
            % (len(dicts), len([d for d in dicts if d.loaded]),
               len([d for d in dicts if not d.loaded])))

    server = ResourceServer(dicts, store, log=log)

    win = MainWindow(server, log)
    win.show()

    try:
        zoom = float(store.kv_get('zoom', '1.0'))
    except (TypeError, ValueError):
        zoom = 1.0
    win.view.setZoomFactor(max(MainWindow.ZOOM_MIN, min(MainWindow.ZOOM_MAX, zoom)))

    timer = QTimer()
    timer.timeout.connect(win.handle_commands)
    timer.start(60)

    if os.environ.get('MDXDICT_SELFTEST'):
        _run_selftest(win)

    try:
        sys.exit(app.exec())
    finally:
        server.close()
        for d in dicts:
            d.close()
        store.close()


def _run_selftest(win):
    from PySide6.QtCore import QTimer

    # watchdog: never let the selftest hang forever
    QTimer.singleShot(90000, lambda: (print('[selftest] WATCHDOG timeout',
                                            flush=True),
                                      QApplication.quit()))

    if not win.server.dicts:
        # no dictionaries loaded: verify the "no dictionary" UI state
        def check_empty():
            def cb(verdict):
                print('[selftest] no-dict UI:', verdict, flush=True)
                print('[selftest] DONE', flush=True)
                QApplication.quit()
            win.view.page().runJavaScript(
                "document.getElementById('dictTitle').textContent"
                " + '|' + document.getElementById('dictList').innerHTML.length", cb)
        win.view.loadFinished.connect(
            lambda ok: QTimer.singleShot(2500, check_empty))
        return

    def step2():
        def cb(ok):
            print('[selftest] iframe content length:', ok, flush=True)
        win.view.page().runJavaScript(
            "document.getElementById('searchInput').value='apple';"
            "lookup('apple');'ok'", cb)

    def step1():
        def cb(title):
            print('[selftest] shell title:', title, flush=True)
        win.view.page().runJavaScript("document.title", cb)
        QTimer.singleShot(4000, step2)

    def check():
        def cb(length):
            print('[selftest] entry content length:', length, flush=True)
        win.view.page().runJavaScript(
            "var v=document.getElementById('view');"
            "v && v.contentDocument ? v.contentDocument.body.innerHTML.length : -1", cb)
        QTimer.singleShot(1500, check_js)

    def check_js():
        def cb(verdict):
            print('[selftest] dictionary JS (simplized btn):', verdict, flush=True)
            QTimer.singleShot(500, check_remove)
        win.view.page().runJavaScript(
            "(function(){var v=document.getElementById('view');"
            "var b=v&&v.contentDocument&&v.contentDocument.querySelector('.simplized-btn');"
            "if(!b)return 'no button';"
            "var c1=b.className;b.click();var c2=b.className;b.click();var c3=b.className;"
            "return c1+' -> '+c2+' -> '+c3;})()", cb)

    def check_remove():
        """Remove the only dictionary via the API and verify the UI shows
        'no dictionary', then restore everything."""
        removed = [win.server._active]
        with win.server._dicts_lock:
            win.server.dicts.remove(removed[0])
            win.server._active = None

        def read():
            def cb(verdict):
                print('[selftest] no-dict UI:', verdict, flush=True)
                with win.server._dicts_lock:
                    win.server.dicts.append(removed[0])
                    win.server._active = removed[0]
                win.view.page().runJavaScript(
                    "loadDicts();'restored'", lambda x: None)
                QTimer.singleShot(1200, lambda: (print('[selftest] DONE',
                                                       flush=True),
                                                 QApplication.quit()))
            win.view.page().runJavaScript(
                "document.getElementById('dictTitle').textContent"
                " + '|' + document.getElementById('dictList').innerHTML.length", cb)

        win.view.page().runJavaScript(
            "window.__t='';loadDicts().then(function(){"
            "window.__t=document.getElementById('dictTitle').textContent"
            "+'|'+document.getElementById('dictList').innerHTML.length;});'go'",
            lambda _x: QTimer.singleShot(1200, read))

    win.view.loadFinished.connect(step1)
    QTimer.singleShot(9000, check)


if __name__ == '__main__':
    main()
