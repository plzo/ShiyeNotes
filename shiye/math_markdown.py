"""Recognize bounded TeX math spans without changing saved Markdown source.

Code fences, indented code and inline backtick code are never treated as math.
The editor uses opaque text placeholders, not HTML or arbitrary resource URLs.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import uuid

MAX_FORMULA_CHARS = 4096
MAX_FORMULAS_PER_PAGE = 160
_FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)?(`{3,}|~{3,})")


@dataclass(frozen=True)
class MathSpan:
    start: int
    end: int
    expression: str
    display: bool


def math_spans(text: str) -> list[MathSpan]:
    spans = []
    i = 0
    fence = None
    while i < len(text):
        if i == 0 or text[i - 1] == '\n':
            end_line = text.find('\n', i)
            end_line = len(text) if end_line < 0 else end_line + 1
            line = text[i:end_line]
            match = _FENCE.match(line)
            if fence:
                if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not line[match.end():].strip():
                    fence = None
                i = end_line
                continue
            if match:
                fence = match[1]
                i = end_line
                continue
            if line.startswith(('    ', '\t')):
                i = end_line
                continue
        if text[i] == '`':
            end = i + 1
            while end < len(text) and text[end] == '`':
                end += 1
            close = text.find(text[i:end], end)
            i = close + end - i if close >= 0 else end
            continue
        if text[i] == '\\' and text[i:i + 2] not in ('\\(', '\\['):
            i += 2
            continue
        opener = text[i:i + 2]
        display = opener in ('\\[', '$$')
        if opener in ('\\(', '\\[', '$$'):
            closer = {'\\(': '\\)', '\\[': '\\]', '$$': '$$'}[opener]
            start = i + 2
        elif text[i] == '$' and (i + 1 < len(text) and not text[i + 1].isspace()):
            closer, start, display = '$', i + 1, False
        else:
            i += 1
            continue
        limit = min(len(text), start + MAX_FORMULA_CHARS + len(closer))
        end = start
        found = -1
        while end < limit:
            if not display and text[end] in '\r\n':
                break
            if text.startswith(closer, end):
                if closer != '$' or end > start and not text[end - 1].isspace():
                    found = end
                    break
            if text[end] == '\\' and closer not in ('\\)', '\\]'):
                end += 2
            else:
                end += 1
        if found >= 0 and text[start:found].strip():
            spans.append(MathSpan(i, found + len(closer), text[start:found].strip(), display))
            i = found + len(closer)
        else:
            i += 2 if start == i + 2 else 1
    return spans


def math_markdown(text: str):
    """Return importer text and exact opaque placeholders; unsupported stays source."""
    spans = math_spans(text)[:MAX_FORMULAS_PER_PAGE]
    if not spans:
        return text, []
    nonce = uuid.uuid4().hex
    parts, placeholders, start = [], [], 0
    for index, span in enumerate(spans):
        token = f'SHIYEMATH{nonce}X{index}END'
        parts.extend((text[start:span.start], token))
        placeholders.append((token, span))
        start = span.end
    parts.append(text[start:])
    return ''.join(parts), placeholders
