"""Render HELP.md (the in-app user guide) as a styled HTML page."""

import os
import re

BASE = os.path.dirname(os.path.abspath(__file__))
HELP_PATH = os.path.join(BASE, 'HELP.md')

_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
  background: #f3f5f9;
  color: #1e293b;
}
header {
  position: sticky; top: 0;
  display: flex; align-items: center; justify-content: space-between;
  padding: 10px 18px;
  background: #ffffff;
  border-bottom: 1px solid #e3e8f0;
  font-weight: 600;
  z-index: 10;
}
header button {
  border: 1px solid #e3e8f0;
  border-radius: 8px;
  background: #fff;
  color: #1e293b;
  padding: 6px 18px;
  font-size: 13px;
  cursor: pointer;
}
header button:hover { border-color: #2563eb; color: #2563eb; }
main { max-width: 780px; margin: 0 auto; padding: 20px 24px 60px; }
h1 { font-size: 22px; margin: 26px 0 12px; }
h2 { font-size: 18px; margin: 30px 0 10px; border-bottom: 1px solid #e3e8f0; padding-bottom: 6px; }
h3 { font-size: 15px; margin: 20px 0 8px; }
p { font-size: 14px; line-height: 1.9; margin: 8px 0; }
ul, ol { margin: 8px 0 8px 24px; }
li { font-size: 14px; line-height: 1.9; }
b { color: #1d4ed8; }
code {
  background: #eef1f6;
  border-radius: 4px;
  padding: 1px 6px;
  font-size: 13px;
  font-family: Consolas, monospace;
}
blockquote {
  margin: 10px 0;
  padding: 8px 14px;
  background: #eef4ff;
  border-left: 3px solid #2563eb;
  border-radius: 6px;
  font-size: 14px;
  line-height: 1.9;
}
hr { border: none; border-top: 1px solid #e3e8f0; margin: 26px 0; }
"""


def _slug(text):
    return re.sub(r'[^\w]+', '-', text.strip().lower(), flags=re.UNICODE)


def _inline(text):
    text = (text.replace('&', '&amp;').replace('<', '&lt;')
                .replace('>', '&gt;'))
    text = text.replace(r'\*', '*').replace(r'\_', '_')
    text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    return text


def render():
    """Convert HELP.md to a full standalone HTML page."""
    with open(HELP_PATH, encoding='utf-8') as f:
        lines = f.read().splitlines()

    out = []
    list_tag = None
    quote = []

    def close_list():
        nonlocal list_tag
        if list_tag:
            out.append('</%s>' % list_tag)
            list_tag = None

    def flush_quote():
        nonlocal quote
        if quote:
            out.append('<blockquote>%s</blockquote>' % '<br>'.join(
                _inline(q) for q in quote))
            quote = []

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            close_list()
            flush_quote()
            continue
        if line.strip() == '---':
            close_list()
            flush_quote()
            out.append('<hr>')
            continue
        m = re.match(r'^(#{1,4})\s+(.*)$', line)
        if m:
            close_list()
            flush_quote()
            level = len(m.group(1))
            text = m.group(2)
            out.append('<h%d id="%s">%s</h%d>'
                       % (level, _slug(text), _inline(text), level))
            continue
        if line.startswith('>'):
            close_list()
            quote.append(line[1:].strip())
            continue
        m = re.match(r'^\s*[-*]\s+(.*)$', line)
        if m:
            flush_quote()
            if list_tag != 'ul':
                close_list()
                out.append('<ul>')
                list_tag = 'ul'
            out.append('<li>%s</li>' % _inline(m.group(1)))
            continue
        m = re.match(r'^\s*\d+\.\s+(.*)$', line)
        if m:
            flush_quote()
            if list_tag != 'ol':
                close_list()
                out.append('<ol>')
                list_tag = 'ol'
            out.append('<li>%s</li>' % _inline(m.group(1)))
            continue
        flush_quote()
        close_list()
        out.append('<p>%s</p>' % _inline(line))

    close_list()
    flush_quote()

    return (
        '<!DOCTYPE html><html lang="zh-CN"><head>\n'
        '<meta charset="utf-8">\n'
        '<title>MEECI 觅词 · 使用帮助</title>\n'
        '<style>%s</style>\n</head>\n'
        '<body>\n'
        '<header><span>MEECI 觅词 · 使用帮助</span>'
        '<button onclick="window.parent &amp;&amp; window.parent.closeHelp()">'
        '返回</button></header>\n'
        '<main>%s</main>\n'
        '</body></html>'
        % (_CSS, '\n'.join(out)))
