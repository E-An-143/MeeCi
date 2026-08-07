"""MdxDict - MDict (.mdx/.mdd) dictionary viewer.

PySide6 + QtWebEngine front end with a pure-Python MDX/MDD parser.
"""

import hashlib
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import wave

from PySide6.QtCore import (QProcess, QSize, QThread, QTimer, QUrl, QUrlQuery,
                            Qt, Signal)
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
        self._player_media = None
        self._audio_out = None
        self._ffmpeg_process = None
        self._sound_processes = set()
        self._sound_request_id = 0
        self._pending_media = None
        self._started_media_request_id = 0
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

    def _ffmpeg_path(self):
        """Locate the bundled FFmpeg in development and packaged builds."""
        candidates = [
            os.path.join(app_base_dir(), 'bin', 'ffmpeg.exe'),
            os.path.join(app_base_dir(), '_internal', 'bin', 'ffmpeg.exe'),
        ]
        bundle_dir = getattr(sys, '_MEIPASS', None)
        if bundle_dir:
            candidates.append(os.path.join(bundle_dir, 'bin', 'ffmpeg.exe'))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return shutil.which('ffmpeg.exe') or shutil.which('ffmpeg')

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
        """Play a dictionary sound.

        Uncompressed PCM WAV is played directly.  Every other format is
        converted by the bundled FFmpeg to a stable mono PCM WAV.  Both
        paths use a content-addressed cache: cached pronunciations start
        immediately and no file being played is ever overwritten.
        """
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
            os.makedirs(self._snd_dir, exist_ok=True)

            self._sound_request_id += 1
            request_id = self._sound_request_id
            self._cancel_pending_conversion()
            self._stop_media_playback()

            cache_key = hashlib.sha256(data).hexdigest()
            wav_path = os.path.join(self._snd_dir, cache_key + '.wav')
            if self._valid_wav(wav_path):
                self._touch_cache_file(wav_path)
                self._play_wav(wav_path, request_id)
                return

            if self._is_pcm_wav(data):
                self._write_cache_file(wav_path, data)
                self._play_wav(wav_path, request_id)
                return

            ext = os.path.splitext(name.replace('\\', '/').split('/')[-1])[1]
            if not re.fullmatch(r'\.[A-Za-z0-9]{1,8}', ext or ''):
                ext = '.audio'
            # Keep the compressed/original input separate from the converted
            # WAV.  A large number of MDDs store compressed Speex data under a
            # .wav name; using the same path for input and output made a failed
            # conversion look like a playable cached WAV on the next click.
            source_path = os.path.join(
                self._snd_dir, cache_key + '.source' + ext.lower())
            if not os.path.isfile(source_path):
                self._write_cache_file(source_path, data)
            else:
                self._touch_cache_file(source_path)
            self._convert_with_ffmpeg(source_path, wav_path, name, request_id)
        except Exception as e:
            self.log('sound play failed: %s' % e)

    @staticmethod
    def _is_pcm_wav(data):
        """Return True only for ordinary PCM RIFF/WAVE data."""
        if len(data) < 36 or data[:4] != b'RIFF' or data[8:12] != b'WAVE':
            return False
        pos = 12
        while pos + 8 <= len(data):
            chunk_id = data[pos:pos + 4]
            chunk_size = int.from_bytes(data[pos + 4:pos + 8], 'little')
            start = pos + 8
            if chunk_id == b'fmt ' and chunk_size >= 16:
                return int.from_bytes(data[start:start + 2], 'little') == 1
            pos = start + chunk_size + (chunk_size & 1)
        return False

    @staticmethod
    def _valid_wav(path):
        """Accept only complete, uncompressed WAV files with audio frames.

        Looking at just RIFF/WAVE bytes is not enough: compressed Speex/ADPCM
        files also have that header and were previously mistaken for completed
        FFmpeg cache entries.
        """
        try:
            if os.path.getsize(path) <= 44:
                return False
            with wave.open(path, 'rb') as wav:
                return (wav.getcomptype() == 'NONE' and
                        wav.getnchannels() > 0 and
                        wav.getsampwidth() > 0 and
                        wav.getframerate() > 0 and
                        wav.getnframes() > 0)
        except (OSError, EOFError, wave.Error):
            return False

    @staticmethod
    def _write_cache_file(path, data):
        """Atomically publish cache data so the player never sees a
        partially written file."""
        temp_path = path + '.part'
        with open(temp_path, 'wb') as f:
            f.write(data)
        os.replace(temp_path, path)

    @staticmethod
    def _touch_cache_file(path):
        try:
            os.utime(path, None)
        except OSError:
            # Cache aging is optional; failure must never block playback.
            pass

    def _convert_with_ffmpeg(self, source_path, wav_path, name, request_id):
        """Convert one sound asynchronously, keeping the Qt UI responsive."""
        ffmpeg = self._ffmpeg_path()
        if not ffmpeg:
            self.log('ffmpeg not found; using Qt decoder for: %s' % name)
            self._play_wav(source_path, request_id)
            return
        temp_path = wav_path + '.%d.part.wav' % request_id
        try:
            os.remove(temp_path)
        except OSError:
            pass

        process = QProcess(self)
        process.setProgram(ffmpeg)
        process.setArguments([
            '-nostdin', '-y', '-hide_banner', '-loglevel', 'error',
            '-i', source_path, '-map', '0:a:0', '-vn', '-sn', '-dn',
            '-ac', '1', '-ar', '44100', '-c:a', 'pcm_s16le',
            '-f', 'wav', temp_path,
        ])
        self._ffmpeg_process = process
        self._sound_processes.add(process)
        process.finished.connect(
            lambda code, status, p=process, t=temp_path, w=wav_path,
            s=source_path, n=name, r=request_id: self._finish_ffmpeg(
                p, code, t, w, s, n, r))
        process.errorOccurred.connect(
            lambda error, p=process, t=temp_path, w=wav_path,
            s=source_path, n=name, r=request_id: self._ffmpeg_start_error(
                p, error, t, w, s, n, r))
        process.start()

    def _cancel_pending_conversion(self):
        process = self._ffmpeg_process
        self._ffmpeg_process = None
        if (process is not None and
                process.state() != QProcess.ProcessState.NotRunning):
            process.kill()

    def _ffmpeg_start_error(self, process, error, temp_path, wav_path,
                            source_path, name, request_id):
        if error == QProcess.ProcessError.FailedToStart:
            self._finish_ffmpeg(process, -1, temp_path, wav_path, source_path,
                                name, request_id)

    def _finish_ffmpeg(self, process, exit_code, temp_path, wav_path,
                       source_path, name, request_id):
        if getattr(process, '_sound_handled', False):
            return
        process._sound_handled = True
        self._sound_processes.discard(process)
        if self._ffmpeg_process is process:
            self._ffmpeg_process = None

        error_text = bytes(process.readAllStandardError()).decode(
            'utf-8', errors='replace').strip()
        converted = exit_code == 0 and self._valid_wav(temp_path)
        if converted:
            try:
                os.replace(temp_path, wav_path)
                self._touch_cache_file(wav_path)
            except OSError as e:
                converted = False
                error_text = str(e)
        if not converted:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            # A killed superseded request is expected and needs no warning.
            if request_id == self._sound_request_id:
                detail = (': ' + error_text) if error_text else ''
                self.log('ffmpeg conversion failed for %s%s; trying Qt' % (
                    name, detail))
                # Qt may support a platform codec that is absent from a
                # particular bundled FFmpeg build, so conversion failure must
                # not turn into total silence.
                self._play_wav(source_path, request_id)
        elif request_id == self._sound_request_id:
            self._play_wav(wav_path, request_id)
        process.deleteLater()

    def _ensure_media_player(self):
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
        if self._player_media is None:
            self._audio_out = QAudioOutput(self)
            self._audio_out.setVolume(0.8)
            self._player_media = QMediaPlayer(self)
            self._player_media.setAudioOutput(self._audio_out)
            self._player_media.errorOccurred.connect(
                lambda e, m: self.log('media error %s: %s' % (e, m)))
            self._player_media.mediaStatusChanged.connect(
                self._on_media_status_changed)
        return self._player_media

    def _stop_media_playback(self):
        self._pending_media = None
        self._started_media_request_id = 0
        if self._player_media is not None:
            self._player_media.stop()
            self._player_media.setSource(QUrl())

    def _play_wav(self, wav_path, request_id):
        """Load a WAV and play it only after Qt reports it is ready.

        QMediaPlayer loads local files asynchronously on Windows.  Calling
        play() in the same event-loop turn as setSource() is racy and is often
        ignored, which was the reason converted sounds appeared to be silent.
        """
        try:
            if request_id != self._sound_request_id:
                return
            player = self._ensure_media_player()
            player.stop()
            player.setSource(QUrl())
            self._pending_media = (os.path.abspath(wav_path), request_id)
            self._started_media_request_id = 0
            # Give the multimedia backend one event-loop turn to release the
            # old file before loading the new one.  The request id prevents an
            # older delayed callback from winning after a rapid second click.
            QTimer.singleShot(
                0, lambda p=wav_path, r=request_id:
                self._load_wav_source(p, r))
        except Exception as e:
            self.log('wav play failed: %s' % e)

    def _load_wav_source(self, wav_path, request_id):
        if (request_id != self._sound_request_id or
                self._pending_media != (os.path.abspath(wav_path), request_id)):
            return
        try:
            player = self._ensure_media_player()
            player.setSource(QUrl.fromLocalFile(os.path.abspath(wav_path)))
            # Some backends complete synchronously and therefore emit the
            # status signal before control returns to us.
            self._on_media_status_changed(player.mediaStatus())
            # A few Windows multimedia backends do not reliably emit
            # LoadedMedia for very short local clips.  This guarded delayed
            # start is a fallback; the status signal normally starts playback
            # sooner.
            QTimer.singleShot(
                60, lambda r=request_id: self._start_loaded_media(r))
        except Exception as e:
            self._pending_media = None
            self.log('wav load failed: %s' % e)

    def _start_loaded_media(self, request_id, media_ready=False):
        if (self._pending_media is None or
                request_id != self._sound_request_id or
                self._pending_media[1] != request_id or
                self._started_media_request_id == request_id or
                self._player_media is None):
            return
        # A timer start issued while the backend is still loading is only a
        # hint; keep waiting for LoadedMedia so we can retry once readiness is
        # confirmed.  This avoids both silence and double-starting.
        if media_ready:
            self._started_media_request_id = request_id
        self._player_media.setPosition(0)
        self._player_media.play()

    def _on_media_status_changed(self, status):
        if self._pending_media is None or self._player_media is None:
            return
        _wav_path, request_id = self._pending_media
        if request_id != self._sound_request_id:
            self._pending_media = None
            return

        from PySide6.QtMultimedia import QMediaPlayer
        ready = (QMediaPlayer.MediaStatus.LoadedMedia,
                 QMediaPlayer.MediaStatus.BufferedMedia)
        if status in ready:
            self._start_loaded_media(request_id, media_ready=True)
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            wav_path, _ = self._pending_media
            self._pending_media = None
            detail = self._player_media.errorString()
            self.log('cannot play wav %s%s' % (
                os.path.basename(wav_path), (': ' + detail) if detail else ''))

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
    # TEMP: capture startup crashes in the packaged (windowed) build
    def _crash_hook(t, v, tb):
        import traceback
        try:
            with open(os.path.join(tempfile.gettempdir(),
                                   'mdxdict_crash.log'), 'a',
                      encoding='utf-8') as f:
                traceback.print_exception(t, v, tb, file=f)
        except Exception:
            pass
    sys.excepthook = _crash_hook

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
