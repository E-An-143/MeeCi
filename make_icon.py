import os
import sys

from PIL import Image

base = os.path.dirname(os.path.abspath(__file__))

# prefer an explicit logo file next to the app
src = None
for name in ('meeci-icon-transparent.svg', 'logo.svg',
             'logo.png', 'logo.jpg', 'logo.jpeg', 'logo.ico'):
    cand = os.path.join(base, name)
    if os.path.isfile(cand):
        src = cand
        break

if src is None:
    # fall back to any image inside dicts/ or the app folder
    for folder in (os.path.join(base, 'dicts'), base):
        if not os.path.isdir(folder):
            continue
        for root, _dirs, names in os.walk(folder):
            for n in sorted(names):
                if n.lower().endswith(('.png', '.jpg', '.jpeg', '.svg')):
                    src = os.path.join(root, n)
                    break
            if src:
                break
        if src:
            break

if src is None:
    print('no image found for icon')
    sys.exit(1)

if src.lower().endswith('.svg'):
    # rasterise the SVG with Qt's SVG renderer (Pillow cannot read SVG)
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer
    renderer = QSvgRenderer(src)
    size = renderer.defaultSize()
    if size.isEmpty() or size.width() <= 0 or size.height() <= 0:
        size = QSize(1024, 1024)
    img = QImage(size, QImage.Format.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    renderer.render(p)
    p.end()
    pil = Image.frombuffer('RGBA', (img.width(), img.height()),
                           img.constBits().tobytes(), 'raw', 'RGBA', 0, 1)
else:
    pil = Image.open(src).convert('RGBA')

out = os.path.join(base, 'icon.ico')
pil.save(out, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print('icon.ico created from', src)
