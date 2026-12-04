"""Bounded, offline TeX-subset layout using only Qt fonts and vector painting.

Call on the Qt GUI thread after creating a QGuiApplication. Delimiters such as
``\\(...\\)`` belong to the caller, not this parser. Unsupported or malformed
input raises MathSyntaxError so that the caller can retain the original source.
This is deliberately not a TeX interpreter: there are no macros, HTML, files,
URLs, subprocesses, or external rendering dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from PySide6.QtCore import QPointF, QRectF, QThread, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QFontMetricsF, QGuiApplication, QImage,
    QPainter, QPainterPath, QPen,
)

MAX_EXPRESSION = 4096
MAX_NODES = 1000
MAX_DEPTH = 24
MAX_IMAGE_WIDTH = 4096
MAX_IMAGE_HEIGHT = 2048
MAX_IMAGE_PIXELS = 8_000_000


class MathSyntaxError(ValueError):
    """Invalid, unsupported, or too large a mathematical expression."""


@dataclass(frozen=True)
class MathImage:
    """Logical-pixel dimensions/baseline, plus a transparent DPR-aware image."""

    width: float
    height: float
    baseline: float
    image: QImage


@dataclass(frozen=True)
class _Node:
    kind: str
    value: str = ""
    children: tuple[_Node, ...] = ()


_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "epsilon": "ϵ", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π",
    "varpi": "ϖ", "rho": "ρ", "varrho": "ϱ", "sigma": "σ",
    "varsigma": "ς", "tau": "τ", "upsilon": "υ", "phi": "ϕ",
    "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    "times": "×", "cdot": "·", "div": "÷", "pm": "±", "mp": "∓",
    "approx": "≈", "sim": "∼", "simeq": "≃", "equiv": "≡",
    "ne": "≠", "neq": "≠", "le": "≤", "leq": "≤", "ge": "≥",
    "geq": "≥", "ll": "≪", "gg": "≫", "in": "∈", "notin": "∉",
    "subset": "⊂", "subseteq": "⊆", "supset": "⊃", "supseteq": "⊇",
    "cup": "∪", "cap": "∩", "emptyset": "∅", "forall": "∀",
    "exists": "∃", "neg": "¬", "land": "∧", "lor": "∨",
    "infty": "∞", "partial": "∂", "nabla": "∇", "ell": "ℓ",
    "sum": "∑", "prod": "∏", "int": "∫", "oint": "∮",
    "to": "→", "rightarrow": "→", "leftarrow": "←",
    "leftrightarrow": "↔", "Rightarrow": "⇒", "Leftarrow": "⇐",
    "Leftrightarrow": "⇔", "mapsto": "↦", "propto": "∝",
    "cdots": "⋯", "ldots": "…", "dots": "…", "vdots": "⋮",
    "ddots": "⋱", "prime": "′", "degree": "°",
    "langle": "⟨", "rangle": "⟩", "lbrace": "{", "rbrace": "}",
    "vert": "|", "Vert": "‖", "lvert": "|", "rvert": "|",
    "lVert": "‖", "rVert": "‖",
}
_FUNCTIONS = {"sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos",
              "arctan", "sinh", "cosh", "tanh", "log", "ln", "exp", "lim",
              "max", "min", "det", "dim", "gcd", "sup", "inf"}
_SPACES = {",": ".17", ":": ".22", ";": ".28", "!": "-.12",
           " ": ".33", "quad": "1", "qquad": "2", "enspace": ".5"}
_ENVIRONMENTS = {"matrix", "bmatrix", "pmatrix", "Bmatrix", "vmatrix",
                 "Vmatrix", "cases", "aligned"}
_ESCAPES = {"{", "}", "_", "%", "#", "$", "&"}
_BINARY = set("+−=<>×÷±∓≈∼≃≡≠≤≥≪≫∈∉⊂⊆⊃⊇∪∩∧∨→←↔⇒⇐⇔∝")


def _letter(char: str) -> bool:
    return "a" <= char <= "z" or "A" <= char <= "Z"


class _Parser:
    def __init__(self, source: str):
        self.source = source
        self.pos = 0
        self.nodes = 0

    def _node(self, kind: str, value: str = "", children=()) -> _Node:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise MathSyntaxError("Formula contains too many elements")
        return _Node(kind, value, tuple(children))

    @staticmethod
    def _depth(depth: int):
        if depth > MAX_DEPTH:
            raise MathSyntaxError("Formula nesting is too deep")

    def _spaces(self):
        while self.pos < len(self.source) and self.source[self.pos].isspace():
            self.pos += 1

    def _is_command(self, name: str) -> bool:
        end = self.pos + len(name) + 1
        return (self.source.startswith("\\" + name, self.pos)
                and (end == len(self.source) or not _letter(self.source[end])))

    def _command(self) -> str:
        self.pos += 1
        start = self.pos
        if start == len(self.source):
            raise MathSyntaxError("Unfinished command")
        if _letter(self.source[self.pos]):
            while self.pos < len(self.source) and _letter(self.source[self.pos]):
                self.pos += 1
        else:
            self.pos += 1
        return self.source[start:self.pos]

    def _stop(self) -> str:
        if self.pos == len(self.source):
            return "eof"
        char = self.source[self.pos]
        if char in "}&":
            return char
        if self.source.startswith("\\\\", self.pos):
            return "row"
        if self._is_command("end"):
            return "end"
        if self._is_command("right"):
            return "right"
        return ""

    def _sequence(self, depth: int, stops=frozenset()) -> _Node:
        self._depth(depth)
        children = []
        while True:
            self._spaces()
            stop = self._stop()
            if stop == "eof" or stop in stops:
                break
            if stop:
                raise MathSyntaxError("Unexpected formula delimiter")
            children.append(self._scripts(self._atom(depth), depth))
        return self._node("sequence", children=children)

    def _group(self, depth: int) -> _Node:
        self._depth(depth)
        self._spaces()
        if self.pos == len(self.source) or self.source[self.pos] != "{":
            raise MathSyntaxError("Expected a braced argument")
        self.pos += 1
        result = self._sequence(depth + 1, {"}"})
        if self.pos == len(self.source):
            raise MathSyntaxError("Unclosed brace")
        self.pos += 1
        return result

    def _argument(self, depth: int) -> _Node:
        self._depth(depth + 1)
        self._spaces()
        if self.pos == len(self.source) or self._stop():
            raise MathSyntaxError("Missing formula argument")
        if self.source[self.pos] == "{":
            return self._group(depth)
        return self._atom(depth + 1)

    def _scripts(self, base: _Node, depth: int) -> _Node:
        sub = sup = None
        while True:
            self._spaces()
            if self.pos == len(self.source) or self.source[self.pos] not in "^_":
                break
            marker = self.source[self.pos]
            self.pos += 1
            if (marker == "_" and sub is not None) or (marker == "^" and sup is not None):
                raise MathSyntaxError("Duplicate superscript or subscript")
            value = self._argument(depth)
            if marker == "_":
                sub = value
            else:
                sup = value
        if sub is None and sup is None:
            return base
        return self._node("scripts", children=(base, sub or self._node("empty"),
                                               sup or self._node("empty")))

    def _name(self) -> str:
        self._spaces()
        if self.pos == len(self.source) or self.source[self.pos] != "{":
            raise MathSyntaxError("Expected an environment name")
        self.pos += 1
        start = self.pos
        while self.pos < len(self.source) and _letter(self.source[self.pos]):
            self.pos += 1
        if self.pos == len(self.source) or self.source[self.pos] != "}":
            raise MathSyntaxError("Invalid environment name")
        name = self.source[start:self.pos]
        self.pos += 1
        return name

    def _text(self, depth: int) -> str:
        self._spaces()
        if self.pos == len(self.source) or self.source[self.pos] != "{":
            raise MathSyntaxError("Expected braced text")
        self.pos += 1
        nesting = 1
        chars = []
        while self.pos < len(self.source):
            char = self.source[self.pos]
            self.pos += 1
            if char == "\\":
                self.pos -= 1
                name = self._command()
                if name in _ESCAPES or name == " ":
                    chars.append(name)
                elif name == "textbackslash":
                    chars.append("\\")
                else:
                    raise MathSyntaxError("Unsupported command in text")
            elif char == "{":
                nesting += 1
                self._depth(depth + nesting)
            elif char == "}":
                nesting -= 1
                if not nesting:
                    return "".join(chars)
            else:
                chars.append(" " if char.isspace() else char)
        raise MathSyntaxError("Unclosed text argument")

    def _delimiter(self, left: bool) -> str:
        self._spaces()
        if self.pos == len(self.source):
            raise MathSyntaxError("Missing scalable delimiter")
        char = self.source[self.pos]
        if char == "\\":
            name = self._command()
            char = _SYMBOLS.get(name, name if name in {"{", "}", "|"} else "")
            if name == "|":
                char = "‖"
        else:
            self.pos += 1
        allowed = "([{⟨|‖." if left else ")]}⟩|‖."
        if char not in allowed or not char:
            raise MathSyntaxError("Unsupported scalable delimiter")
        return char

    def _environment(self, depth: int) -> _Node:
        self._depth(depth + 1)
        name = self._name()
        if name not in _ENVIRONMENTS:
            raise MathSyntaxError("Unsupported math environment")
        rows, cells = [], []
        while True:
            cell = self._sequence(depth + 1, {"&", "row", "end"})
            stop = self._stop()
            if stop == "eof":
                raise MathSyntaxError("Unclosed math environment")
            # A final row separator is valid; do not invent an extra empty row.
            if not (stop == "end" and rows and not cells and not cell.children):
                cells.append(cell)
            if stop == "&":
                self.pos += 1
                continue
            if cells:
                rows.append(self._node("row", children=cells))
                cells = []
            if stop == "row":
                self.pos += 2
                continue
            self._command()  # end
            if self._name() != name:
                raise MathSyntaxError("Mismatched math environment")
            break
        if name != "aligned" and len({len(row.children) for row in rows}) > 1:
            raise MathSyntaxError("Matrix rows must have the same column count")
        if name == "cases" and any(len(row.children) > 2 for row in rows):
            raise MathSyntaxError("Cases supports at most two columns")
        return self._node("matrix", name, rows)

    def _atom(self, depth: int) -> _Node:
        self._depth(depth)
        self._spaces()
        if self.pos == len(self.source):
            raise MathSyntaxError("Missing formula element")
        char = self.source[self.pos]
        if char == "{":
            return self._group(depth)
        self.pos += 1
        if char in "^_}&$%#":
            raise MathSyntaxError("Unexpected formula character")
        if char != "\\":
            return self._node("glyph", "−" if char == "-" else "′" if char == "'" else char)
        self.pos -= 1
        name = self._command()
        if name in _SYMBOLS:
            return self._node("glyph", _SYMBOLS[name])
        if name in _FUNCTIONS:
            return self._node("text", name)
        if name in _SPACES:
            return self._node("space", _SPACES[name])
        if name in _ESCAPES:
            return self._node("glyph", name)
        if name in {"frac", "dfrac", "tfrac"}:
            numerator = self._argument(depth)
            denominator = self._argument(depth)
            return self._node("fraction", name, (numerator, denominator))
        if name == "sqrt":
            self._spaces()
            index = self._node("empty")
            if self.pos < len(self.source) and self.source[self.pos] == "[":
                self.pos += 1
                start = self.pos
                # The optional index is parsed by the same grammar, not evaluated.
                index = self._index(depth + 1)
                if self.pos == start:
                    raise MathSyntaxError("Missing root index")
            return self._node("root", children=(self._argument(depth), index))
        if name in {"text", "operatorname"}:
            return self._node("text", self._text(depth))
        if name in {"mathrm", "mathbf", "mathit"}:
            return self._node("style", name, (self._group(depth + 1),))
        if name in {"hat", "widehat", "bar", "overline", "vec", "overrightarrow",
                    "boxed", "underline", "tilde", "widetilde"}:
            return self._node("accent", name, (self._argument(depth),))
        if name == "begin":
            return self._environment(depth)
        if name == "left":
            left = self._delimiter(True)
            child = self._sequence(depth + 1, {"right"})
            if not self._is_command("right"):
                raise MathSyntaxError("Missing matching right delimiter")
            self._command()
            right = self._delimiter(False)
            return self._node("delimiters", left + right, (child,))
        raise MathSyntaxError("Unsupported math command: \\" + name)

    def _index(self, depth: int) -> _Node:
        self._depth(depth)
        children = []
        while True:
            self._spaces()
            if self.pos == len(self.source) or self._stop():
                raise MathSyntaxError("Unclosed root index")
            if self.source[self.pos] == "]":
                self.pos += 1
                break
            children.append(self._scripts(self._atom(depth), depth))
        if not children:
            raise MathSyntaxError("Missing root index")
        return self._node("sequence", children=children)

    def parse(self) -> _Node:
        result = self._sequence(0)
        if self.pos != len(self.source):
            raise MathSyntaxError("Unexpected trailing formula input")
        if not result.children:
            raise MathSyntaxError("Empty formula")
        return result


@dataclass(frozen=True)
class _Box:
    width: float
    ascent: float
    descent: float
    children: tuple = ()  # (x, baseline offset, _Box)
    text: str = ""
    font: QFont | None = None
    text_x: float = 0.0
    paths: tuple = ()  # (QPainterPath, stroke width)

    @property
    def height(self) -> float:
        return self.ascent + self.descent

    def paint(self, painter: QPainter, x: float, baseline: float):
        if self.font is not None:
            painter.setFont(self.font)
            painter.drawText(QPointF(x + self.text_x, baseline), self.text)
        for path, width in self.paths:
            painter.save()
            pen = QPen(painter.pen().color(), width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.translate(x, baseline)
            painter.drawPath(path)
            painter.restore()
        for dx, dy, child in self.children:
            child.paint(painter, x + dx, baseline + dy)


class _Layout:
    def __init__(self, point_size: float, dpr: float):
        self.point_size = point_size
        self.dpr = dpr
        available = set(QFontDatabase.families())
        self.family = next((name for name in ("Cambria Math", "Segoe UI") if name in available),
                           QFont().defaultFamily())
        self.fonts: dict[tuple, QFont] = {}
        self.metrics: dict[tuple, QFontMetricsF] = {}

    @staticmethod
    def em(size: float) -> float:
        return max(5.0, size * 96.0 / 72.0)

    def font(self, size: float, style: str, italic=False) -> tuple[QFont, QFontMetricsF]:
        key = (round(self.em(size)), style, italic)
        if key not in self.fonts:
            font = QFont()
            font.setFamilies([self.family, "Segoe UI"])
            font.setPixelSize(key[0])
            font.setItalic(style == "mathit" or (style == "math" and italic))
            font.setBold(style == "mathbf")
            self.fonts[key] = font
            self.metrics[key] = QFontMetricsF(font)
        return self.fonts[key], self.metrics[key]

    def box(self, width, ascent, descent, **kwargs) -> _Box:
        values = (width, ascent, descent)
        if (not all(math.isfinite(value) for value in values)
                or min(values) < 0
                or width * self.dpr > MAX_IMAGE_WIDTH - 8
                or (ascent + descent) * self.dpr > MAX_IMAGE_HEIGHT - 8):
            raise MathSyntaxError("Formula image is too large")
        return _Box(width, ascent, descent, **kwargs)

    def text(self, text: str, size: float, style: str) -> _Box:
        font, metrics = self.font(size, style, len(text) == 1 and _letter(text))
        bounds = metrics.boundingRect(text)
        left = min(0.0, bounds.left())
        right = max(metrics.horizontalAdvance(text), bounds.right())
        return self.box(right - left, max(metrics.ascent(), -bounds.top()),
                        max(metrics.descent(), bounds.bottom()),
                        text=text, font=font, text_x=-left)

    def layout(self, node: _Node, size: float, style="math") -> _Box:
        em = self.em(size)
        kind = node.kind
        if kind == "empty":
            return self.box(0.0, 0.0, 0.0)
        if kind == "glyph":
            glyph = self.text(node.value, size, style)
            if node.value in _BINARY:
                pad = em * .13
                return self.box(glyph.width + pad * 2, glyph.ascent, glyph.descent,
                                children=((pad, 0, glyph),))
            return glyph
        if kind == "text":
            return self.text(node.value, size, "mathrm")
        if kind == "space":
            # Negative thin spaces cannot make the enclosing box negative.
            return self.box(max(0.0, float(node.value) * em), 0.0, 0.0)
        if kind == "style":
            return self.layout(node.children[0], size, node.value)
        if kind == "sequence":
            children, width, ascent, descent = [], 0.0, 0.0, 0.0
            for item in node.children:
                child = self.layout(item, size, style)
                children.append((width, 0, child))
                width += child.width
                ascent, descent = max(ascent, child.ascent), max(descent, child.descent)
                self.box(width, ascent, descent)
            return self.box(width, ascent, descent, children=tuple(children))
        if kind == "scripts":
            base = self.layout(node.children[0], size, style)
            sub = self.layout(node.children[1], size * .72, style)
            sup = self.layout(node.children[2], size * .72, style)
            sup_y = min(-em * .48, -base.ascent + sup.descent + em * .1)
            sub_y = max(em * .27 + sub.ascent * .45, base.descent + sub.ascent * .65)
            if sub.height and sup.height:
                sub_y = max(sub_y, sup_y + sup.descent + em * .15 + sub.ascent)
            children = [(0, 0, base)]
            ascent, descent = base.ascent, base.descent
            for child, y in ((sub, sub_y), (sup, sup_y)):
                if child.height:
                    children.append((base.width + em * .04, y, child))
                    ascent, descent = max(ascent, child.ascent - y), max(descent, child.descent + y)
            return self.box(base.width + em * .04 + max(sub.width, sup.width), ascent, descent,
                            children=tuple(children))
        if kind == "fraction":
            factor = {"frac": .9, "dfrac": 1.0, "tfrac": .72}[node.value]
            numerator, denominator = (self.layout(child, size * factor, style) for child in node.children)
            pad, gap, stroke, axis = em * .18, em * .16, max(.7, em * .05), em * .25
            width = max(numerator.width, denominator.width) + 2 * pad
            ny = -axis - gap - stroke / 2 - numerator.descent
            dy = -axis + gap + stroke / 2 + denominator.ascent
            path = QPainterPath(QPointF(pad * .3, -axis))
            path.lineTo(width - pad * .3, -axis)
            return self.box(width, max(0, numerator.ascent - ny), max(0, denominator.descent + dy),
                            children=(((width - numerator.width) / 2, ny, numerator),
                                      ((width - denominator.width) / 2, dy, denominator)),
                            paths=((path, stroke),))
        if kind == "root":
            body = self.layout(node.children[0], size, style)
            index = self.layout(node.children[1], size * .55, style)
            extra = max(0, index.width - em * .4)
            bx, top = extra + em * .85, -body.ascent - em * .14
            width = bx + body.width + em * .12
            path = QPainterPath(QPointF(extra + em * .05, -em * .25))
            path.lineTo(extra + em * .24, -em * .4)
            path.lineTo(extra + em * .43, body.descent - em * .06)
            path.lineTo(extra + em * .72, top)
            path.lineTo(width, top)
            children = [(bx, 0, body)]
            ascent = -top + em * .05
            if index.height:
                iy = top + index.ascent * .35
                children.append((0, iy, index))
                ascent = max(ascent, index.ascent - iy)
            return self.box(width + em * .05, ascent, max(body.descent, em * .05),
                            children=tuple(children), paths=((path, max(.7, em * .055)),))
        if kind == "accent":
            return self.accent(node, size, style)
        if kind == "matrix":
            return self.matrix(node, size, style)
        if kind == "delimiters":
            return self.delimited(self.layout(node.children[0], size, style),
                                  node.value[0], node.value[1], size)
        raise MathSyntaxError("Unsupported formula structure")

    def accent(self, node: _Node, size: float, style: str) -> _Box:
        body = self.layout(node.children[0], size, style)
        em = self.em(size)
        pad, stroke = em * .12, max(.7, em * .05)
        width = max(body.width, em * .35) + pad * 2
        top, bottom = -body.ascent - em * .12, body.descent + em * .12
        path = QPainterPath()
        ascent, descent = body.ascent, body.descent
        if node.value == "boxed":
            path.addRect(QRectF(stroke / 2, top, width - stroke, bottom - top))
            ascent, descent = -top + stroke, bottom + stroke
        elif node.value == "underline":
            path.moveTo(pad / 2, bottom)
            path.lineTo(width - pad / 2, bottom)
            descent = bottom + stroke
        else:
            if node.value in {"hat", "widehat"}:
                path.moveTo(pad, top)
                path.lineTo(width / 2, top - em * .22)
                path.lineTo(width - pad, top)
            elif node.value in {"tilde", "widetilde"}:
                path.moveTo(pad, top)
                path.cubicTo(width * .4, top - em * .28,
                             width * .6, top + em * .12, width - pad, top - em * .12)
            else:
                path.moveTo(pad / 2, top)
                path.lineTo(width - pad / 2, top)
                if node.value in {"vec", "overrightarrow"}:
                    path.moveTo(width - pad / 2 - em * .2, top - em * .14)
                    path.lineTo(width - pad / 2, top)
                    path.lineTo(width - pad / 2 - em * .2, top + em * .14)
            ascent = -top + em * .3
        return self.box(width, ascent, descent,
                        children=(((width - body.width) / 2, 0, body),), paths=((path, stroke),))

    def matrix(self, node: _Node, size: float, style: str) -> _Box:
        em = self.em(size)
        rows = [[self.layout(cell, size, style) for cell in row.children] for row in node.children]
        count = max((len(row) for row in rows), default=0)
        widths = [max((row[col].width for row in rows if col < len(row)), default=0)
                  for col in range(count)]
        metrics = self.font(size, style)[1]
        heights = [(max([metrics.ascent(), *(cell.ascent for cell in row)]),
                    max([metrics.descent(), *(cell.descent for cell in row)])) for row in rows]
        gap_x, gap_y = em * (.45 if node.value == "aligned" else .75), em * .4
        height = sum(a + d for a, d in heights) + gap_y * max(0, len(rows) - 1)
        width = sum(widths) + gap_x * max(0, count - 1)
        ascent = height / 2 + em * .25
        descent = max(0, height - ascent)
        children, y = [], -ascent
        for row, (a, d) in zip(rows, heights):
            x = 0.0
            for col, cell in enumerate(row):
                if node.value == "aligned":
                    offset = widths[col] - cell.width if col % 2 == 0 else 0
                elif node.value == "cases":
                    offset = 0
                else:
                    offset = (widths[col] - cell.width) / 2
                children.append((x + offset, y + a, cell))
                x += widths[col] + gap_x
            y += a + d + gap_y
        body = self.box(width, ascent, descent, children=tuple(children))
        delimiters = {"bmatrix": "[]", "pmatrix": "()", "Bmatrix": "{}",
                      "vmatrix": "||", "Vmatrix": "‖‖", "cases": "{."}
        if node.value in delimiters:
            left, right = delimiters[node.value]
            return self.delimited(body, left, right, size)
        return body

    def delimited(self, body: _Box, left: str, right: str, size: float) -> _Box:
        em = self.em(size)
        top, bottom = -max(body.ascent, em * .8) - em * .08, max(body.descent, em * .2) + em * .08
        height, stroke = bottom - top, max(.8, em * .055)
        paths = []

        def bracket(char: str, x: float) -> float:
            if char == ".":
                return 0.0
            width = em * (.42 if char in "{}" else .33)
            path = QPainterPath()
            if char in "[]":
                edge, tip = (x + stroke, x + width) if char == "[" else (x + width - stroke, x)
                path.moveTo(tip, top)
                path.lineTo(edge, top)
                path.lineTo(edge, bottom)
                path.lineTo(tip, bottom)
            elif char in "()":
                edge, middle = (x + width, x - width * .15) if char == "(" else (x, x + width * 1.15)
                path.moveTo(edge, top)
                path.cubicTo(middle, top + height * .18, middle, bottom - height * .18, edge, bottom)
            elif char in "{}":
                edge, mid, tip = ((x + width, x + width * .45, x) if char == "{"
                                  else (x, x + width * .55, x + width))
                center = (top + bottom) / 2
                path.moveTo(edge, top)
                path.cubicTo(mid, top, mid, top, mid, top + height * .25)
                path.cubicTo(mid, center, tip, center, tip, center)
                path.cubicTo(mid, center, mid, center, mid, bottom - height * .25)
                path.cubicTo(mid, bottom, mid, bottom, edge, bottom)
            elif char in "⟨⟩":
                edge, tip = (x + width, x) if char == "⟨" else (x, x + width)
                path.moveTo(edge, top)
                path.lineTo(tip, (top + bottom) / 2)
                path.lineTo(edge, bottom)
            else:
                positions = (.28, .72) if char == "‖" else (.5,)
                for fraction in positions:
                    path.moveTo(x + width * fraction, top)
                    path.lineTo(x + width * fraction, bottom)
            paths.append((path, stroke))
            return width + em * .1

        lw = bracket(left, 0)
        rw = bracket(right, lw + body.width + em * .1)
        return self.box(lw + body.width + (em * .1 + rw if rw else 0),
                        -top + stroke, bottom + stroke,
                        children=((lw, 0, body),), paths=tuple(paths))


def render_math(expression: str, *, color="#253247", point_size=11.5, dpr=2.0) -> MathImage:
    """Paint a safe TeX subset, or raise MathSyntaxError without dropping input.

    ``width``, ``height`` and ``baseline`` are logical pixels (baseline from the
    image's top). Physical QImage dimensions include DPR and are capped before
    allocation at 4096×2048 and strictly fewer than 8,000,000 pixels. Use the
    supplied baseline when aligning an inline image with surrounding text.
    """
    if not isinstance(expression, str) or len(expression) > MAX_EXPRESSION:
        raise MathSyntaxError("Formula must be a string of at most 4096 characters")
    if any((ord(char) < 32 and char not in "\t\r\n") or 0xD800 <= ord(char) <= 0xDFFF
           for char in expression):
        raise MathSyntaxError("Unsupported control character")
    try:
        if isinstance(point_size, bool) or isinstance(dpr, bool):
            raise ValueError
        point_size, dpr = float(point_size), float(dpr)
        if not (math.isfinite(point_size) and 1 <= point_size <= 144
                and math.isfinite(dpr) and .5 <= dpr <= 4):
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise MathSyntaxError("Invalid formula size or device pixel ratio") from exc
    try:
        ink = QColor(color)
    except (TypeError, ValueError) as exc:
        raise MathSyntaxError("Invalid formula color") from exc
    if not ink.isValid():
        raise MathSyntaxError("Invalid formula color")
    root = _Parser(expression).parse()
    app = QGuiApplication.instance()
    if not isinstance(app, QGuiApplication):
        raise RuntimeError("Math rendering requires a QGuiApplication")
    if QThread.currentThread() != app.thread():
        raise RuntimeError("Math rendering must run on the Qt GUI thread")
    box = _Layout(point_size, dpr).layout(root, point_size)
    padding = 2.0
    pixels_w = max(1, math.ceil((box.width + padding * 2) * dpr))
    pixels_h = max(1, math.ceil((box.height + padding * 2) * dpr))
    if (pixels_w > MAX_IMAGE_WIDTH or pixels_h > MAX_IMAGE_HEIGHT
            or pixels_w * pixels_h >= MAX_IMAGE_PIXELS):
        raise MathSyntaxError("Formula image is too large")
    image = QImage(pixels_w, pixels_h, QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise MathSyntaxError("Could not allocate formula image")
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setPen(ink)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        box.paint(painter, padding, padding + box.ascent)
        # A fallback emoji font may have colored glyphs. Preserve alpha but tint
        # all glyphs/strokes to the requested theme color, without HTML parsing.
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(QRectF(0, 0, pixels_w / dpr, pixels_h / dpr), ink)
    finally:
        painter.end()
    return MathImage(pixels_w / dpr, pixels_h / dpr, padding + box.ascent, image)
