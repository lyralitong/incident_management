"""Render the fixed grading report in a browser without Markdown client styling."""

from __future__ import annotations

import re
from html import escape, unescape
from pathlib import Path
from urllib.parse import urlsplit

from report_renderer import REVIEW_PREFIX, REVIEW_SECTION

_LINK = re.compile(r"\[([^\]\n]+)\]\((?:<([^>\n]+)>|([^\s)]+))\)")
_HEADING = re.compile(r"^(#{2,4}) (.+)$")
_REVIEW_LINE = f"- {REVIEW_PREFIX}"

_STYLES = """
:root { color-scheme: light; }
body { margin: 0; background: #f7f8fa; color: #182231; font: 16px/1.65 Inter, system-ui, sans-serif; }
main { max-width: 960px; margin: 0 auto; padding: 32px clamp(18px, 5vw, 64px) 52px; background: white; }
h1 { font-size: clamp(21px, 3vw, 30px); margin: 0 0 1.1em; line-height: 1.35; }
h2 { font-size: 22px; margin: 1.5em 0 .65em; padding-top: .5em; border-top: 1px solid #d9dfe6; }
h3 { font-size: 18px; margin: 1.2em 0 .35em; }
p { margin: .6em 0 1em; }
a { color: #134e9b; overflow-wrap: anywhere; }
ul { padding-left: 1.5em; margin: 0 0 1em; }
li { margin: .45em 0; }
.manual-review { color: #c00000; font-weight: 700; }
.report-line { overflow-wrap: anywhere; }
"""


def _safe_link(target: str) -> str | None:
    if target.startswith("/") and not target.startswith("//"):
        return Path(target).as_uri()
    try:
        parsed = urlsplit(target)
    except ValueError:
        return None
    return target if parsed.scheme in {"http", "https"} and parsed.netloc else None


def _inline(text: str) -> str:
    pieces: list[str] = []
    start = 0
    for match in _LINK.finditer(text):
        label, angled, bare = match.groups()
        target = _safe_link(angled or bare)
        pieces.append(escape(text[start:match.start()]))
        if target:
            pieces.append(f'<a href="{escape(target)}">{escape(label)}</a>')
        else:
            pieces.append(escape(match.group()))
        start = match.end()
    pieces.append(escape(text[start:]))
    return "".join(pieces)


def render_incident_grading_html(report_markdown: str) -> str:
    """Render only markup emitted by the deterministic report renderer."""
    lines = [
        '<!doctype html>', '<html lang="zh-CN">', '<head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<title>事故定级报告</title>', f"<style>{_STYLES}</style>", "</head><body><main>",
    ]
    fields: list[str] = []
    in_review = False
    in_list = False
    for raw in report_markdown.splitlines() + [""]:
        line = raw.rstrip()
        is_review = in_review and line.startswith(_REVIEW_LINE) and line.endswith("</strong>")
        if fields and (not line or _HEADING.match(line)):
            lines.append(f'<p class="report-line">{"<br>".join(fields)}</p>')
            fields.clear()
        if in_list and not is_review:
            lines.append("</ul>")
            in_list = False
        if is_review:
            if not in_list:
                lines.append("<ul>")
                in_list = True
            content = unescape(line[len(_REVIEW_LINE):-len("</strong>")])
            lines.append(f'<li><strong class="manual-review">{escape(content)}</strong></li>')
        elif heading := _HEADING.match(line):
            level = len(heading[1]) - 1
            lines.append(f"<h{level}>{escape(heading[2])}</h{level}>")
            in_review = line == REVIEW_SECTION
        elif line.startswith("**最终定级：") and line.endswith("**"):
            lines.append(f"<p><strong>{escape(line[2:-2])}</strong></p>")
        elif line:
            fields.append(_inline(line))
    lines.append("</main></body></html>")
    return "\n".join(lines) + "\n"
