"""Component auto-detection for MDX/MDD dictionaries (requirement 5).

When a dictionary is loaded, this module scans:
  * the MDX header (StyleSheet attribute, description)
  * the first few entries' HTML
  * the companion files on disk (same folder, case-insensitive)
  * the MDD index (if present)

and decides which CSS / JS / media files the dictionary needs, so the
entry pages can be rendered exactly as the dictionary author intended.

Resolution order for a referenced file name:
  1. a same-named file next to the .mdx on disk
  2. the same path inside the .mdd (case-insensitive, '/' vs '\\')
  3. gracefully skipped (the dictionary still works, just without it)

JavaScript is injected following the common MDict convention: if the
entries reference ``X.css`` (or the dictionary has companion files) and
a sibling ``X.js`` exists, it is added to every entry page.
"""

import os
import re

_REF_RE = re.compile(
    r'''(?:href|src|data-src|poster)\s*=\s*["']([^"']+)["']''',
    re.IGNORECASE,
)
_SOUND_RE = re.compile(r'(?:sound://|\[sound:)([^"\]]+)', re.IGNORECASE)
_LINK_CSS_RE = re.compile(
    r'<link\b[^>]*rel=["\']stylesheet["\'][^>]*>', re.IGNORECASE)
_SCRIPT_RE = re.compile(r'<script\b[^>]*src=["\'][^"\']+["\']', re.IGNORECASE)
_SKIP_RE = re.compile(
    r'^(javascript:|data:|about:|mailto:|#)', re.IGNORECASE)

_EXTS = {
    '.css': 'css', '.js': 'js', '.mjs': 'js',
    '.png': 'img', '.jpg': 'img', '.jpeg': 'img', '.gif': 'img',
    '.svg': 'img', '.webp': 'img', '.bmp': 'img', '.tif': 'img',
    '.tiff': 'img', '.ico': 'img',
    '.mp3': 'audio', '.wav': 'audio', '.ogg': 'audio', '.oga': 'audio',
    '.spx': 'audio', '.flac': 'audio', '.m4a': 'audio', '.aac': 'audio',
    '.mp4': 'video', '.webm': 'video', '.avi': 'video', '.swf': 'video',
    '.woff': 'font', '.woff2': 'font', '.ttf': 'font', '.otf': 'font',
    '.eot': 'font',
}


def _stem(name):
    base = os.path.basename(name)
    return os.path.splitext(base)[0].lower()


def _norm(p):
    return p.replace('\\', '/').lstrip('/').lower()


class DetectionResult:
    """What the detector found for one dictionary."""

    def __init__(self):
        self.css = []        # css files (from disk or mdd)
        self.js = []         # js files to inject
        self.images = set()  # referenced image names
        self.sounds = set()  # referenced sound names
        self.missing = set() # referenced but unresolvable files
        self.has_mdd = False
        self.has_css = False
        self.has_js = False
        self._css_seen = set()
        self._js_seen = set()

    @property
    def components(self):
        parts = []
        if self.has_css:
            parts.append('样式')
        if self.has_js:
            parts.append('脚本')
        if self.has_mdd:
            parts.append('资源')
        if not parts:
            parts.append('无附加组件')
        return parts

    def __repr__(self):
        return '<DetectionResult css=%r js=%r missing=%d>' % (
            self.css, self.js, len(self.missing))


def collect_references(html):
    """Extract resource names referenced from one entry's HTML."""
    refs = set()
    for m in _REF_RE.finditer(html):
        url = m.group(1).split('?')[0].split('#')[0]
        if _SKIP_RE.match(url):
            continue
        if '://' in url and not url.startswith('sound://'):
            continue
        if url.startswith('sound://'):
            refs.add(('sound', url[8:]))
            continue
        if url.startswith('/'):
            url = url[1:]
        refs.add(('file', url))
    for m in _SOUND_RE.finditer(html):
        refs.add(('sound', m.group(1)))
    return refs


def resolve(name, disk_files, mdd):
    """Find *name* on disk (case-insensitive) or inside the MDD.

    Returns ('disk', abs_path) | ('mdd', None) | None
    """
    key = _norm(name)
    if mdd is not None and mdd.has(name):
        return ('mdd', name)
    if key in disk_files:
        return ('disk', disk_files[key])
    return None


def detect(mdx, mdd, dict_dir, log=None):
    """Detect the components a dictionary needs.

    *mdx*      - MdxReader instance
    *mdd*      - MddReader instance or None
    *dict_dir* - folder next to the .mdx (may not exist)
    """
    log = log or (lambda msg: None)
    result = DetectionResult()
    result.has_mdd = mdd is not None

    disk_files = {}
    if dict_dir and os.path.isdir(dict_dir):
        try:
            for f in os.listdir(dict_dir):
                low = f.lower()
                if low.endswith(('.css', '.js', '.mjs', '.png', '.jpg',
                                 '.jpeg', '.gif', '.svg', '.webp', '.mp3',
                                 '.wav', '.ogg', '.woff', '.woff2', '.ttf',
                                 '.otf', '.mp4', '.webm', '.ico')):
                    disk_files[_norm(f)] = os.path.join(dict_dir, f)
        except OSError as e:
            log('cannot list dict folder: %s' % e)

    # -- scan the first entries for references ---------------------------
    refs = {}
    sample = 0
    for key in mdx.suggest('', 0) or []:
        pass
    # collect from the beginning of the key list (first 30 entries)
    keys = [k for _, k in mdx._key_list[:30]]
    for key in keys:
        entry = mdx.get(key)
        if not entry:
            continue
        sample += 1
        for kind, name in collect_references(entry):
            refs.setdefault((kind, _norm(name)), name)
        if sample >= 30:
            break

    # -- classify ---------------------------------------------------------
    mdd_names = set()
    if mdd is not None:
        try:
            mdd_names = {_norm(n) for n in mdd.names()}
        except Exception:
            pass

    for (kind, nkey), name in refs.items():
        ext = os.path.splitext(name)[1].lower()
        ctype = _EXTS.get(ext, 'other')
        found = resolve(name, disk_files, mdd)
        if kind == 'sound':
            result.sounds.add(name)
        if kind == 'file' and ctype == 'img':
            result.images.add(name)
        if found is None:
            result.missing.add(name)
            continue
        if kind == 'file' and ctype == 'css' and name.lower() not in result._css_seen:
            result.css.append(name)
            result._css_seen.add(name.lower())
            result.has_css = True
        if kind == 'file' and ctype == 'js' and name.lower() not in result._js_seen:
            result.js.append(name)
            result._js_seen.add(name.lower())
            result.has_js = True

    # -- css/js referenced inside the header stylesheet attribute ---------
    ss = mdx.attrs.get('StyleSheet', '')
    for m in re.finditer(r'[^\s]+\.css', ss, re.IGNORECASE):
        name = m.group(0)
        if resolve(name, disk_files, mdd) and name not in result.css:
            result.css.append(name)
            result.has_css = True

    # -- sibling JS injection ---------------------------------------------
    # Common convention: the dictionary ships ``X.css`` and ``X.js`` but
    # only the CSS is referenced from the entries (OALD8C does this).
    siblings = set()
    if result.has_css:
        for name in result.css:
            siblings.add(_stem(name))
    if mdd is not None:
        for n in mdd_names:
            if n.endswith('.css'):
                siblings.add(_stem(n))
    for stem in sorted(siblings):
        for ext in ('.js', '.mjs'):
            js_name = stem + ext
            if resolve(js_name, disk_files, mdd) and js_name.lower() not in result._js_seen:
                result.js.append(js_name)
                result._js_seen.add(js_name.lower())
                result.has_js = True

    # -- fallback: companion files sharing the dictionary's own name -----
    if not result.has_css or not result.has_js:
        base = os.path.splitext(os.path.basename(mdx.path))[0].lower()
        for suffix in ('', ):
            stem = base
            css = stem + '.css'
            js = stem + '.js'
            if not result.has_css and resolve(css, disk_files, mdd):
                result.css.append(css)
                result._css_seen.add(css.lower())
                result.has_css = True
            if not result.has_js and resolve(js, disk_files, mdd):
                result.js.append(js)
                result._js_seen.add(js.lower())
                result.has_js = True

    log('detection: css=%r js=%r mdd=%s missing=%d'
        % (result.css, result.js, result.has_mdd, len(result.missing)))
    return result
