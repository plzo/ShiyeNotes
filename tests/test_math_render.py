"""Real Qt image/layout checks for the deliberately limited offline math parser."""
import math
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QLabel

from shiye.math_render import (
    MAX_IMAGE_HEIGHT, MAX_IMAGE_PIXELS, MAX_IMAGE_WIDTH, MathImage,
    MathSyntaxError, _Layout, _Parser, render_math,
)


class MathRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def pixels(image):
        # No files, external sample data, user profile, or rendering services.
        return [image.pixelColor(x, y) for y in range(image.height())
                for x in range(image.width())]

    def assert_image(self, result):
        self.assertIsInstance(result, MathImage)
        self.assertFalse(result.image.isNull())
        self.assertGreater(result.width, 0)
        self.assertGreater(result.height, 0)
        self.assertGreater(result.baseline, 0)
        self.assertLess(result.baseline, result.height)
        self.assertLessEqual(result.image.width(), MAX_IMAGE_WIDTH)
        self.assertLessEqual(result.image.height(), MAX_IMAGE_HEIGHT)
        self.assertLess(result.image.width() * result.image.height(), MAX_IMAGE_PIXELS)
        self.assertTrue(any(color.alpha() for color in self.pixels(result.image)))
        self.assertEqual(result.image.pixelColor(0, 0).alpha(), 0)

    def test_synthetic_normalization_fraction_and_matrix(self):
        formulas = [
            r"\hat{z}_j=\frac{z_j-\mu_{\text{group}}}{\sqrt{\sigma^2+\epsilon}}",
            r"Q=\begin{bmatrix}3&-5&0&7\\-2&4&6&-8\end{bmatrix}",
            r"\text{Band 2}\times\alpha\approx\beta+\cdots+\gamma",
        ]
        for formula in formulas:
            with self.subTest(formula=formula):
                self.assert_image(render_math(formula))

    def test_nested_fractions_root_index_and_operators(self):
        formulas = [
            r"\dfrac{1+\tfrac{p}{q}}{\sqrt{1+\frac{u^2}{v_1}}}",
            r"\sqrt[3]{a^2+b^2}",
            r"\sum_{j=0}^{m}j^2+\int_0^1 f(x)\,dx",
            r"\sin(\theta)+\log x\leq\infty",
            r"\mathbf{AB}+\mathrm{cm}+\mathit{xy}",
            r"\bar{x}+\vec{v}+\boxed{n^2}+\underline{y}+\widetilde{AB}",
        ]
        for formula in formulas:
            with self.subTest(formula=formula):
                self.assert_image(render_math(formula))

    def test_script_order_is_identical_and_attaches_to_base(self):
        left = render_math(r"a_i^2")
        right = render_math(r"a^2_i")
        self.assertEqual((left.width, left.height, left.baseline),
                         (right.width, right.height, right.baseline))
        self.assertEqual(left.image, right.image)
        plain = render_math("a")
        self.assertGreater(left.baseline, plain.baseline)
        self.assertGreater(left.height - left.baseline, plain.height - plain.baseline)
        self.assert_image(render_math(r"{a+b}_{i+1}^{\frac{1}{2}}"))

    def test_ascii_minus_uses_mathematical_minus(self):
        self.assertEqual(render_math("-3").image, render_math("−3").image)

    def test_fraction_bar_and_root_overbar_are_vector_ink(self):
        fraction = render_math(r"\frac{a}{b}", dpr=1)
        root = render_math(r"\sqrt{x+y}", dpr=1)
        for result in (fraction, root):
            with self.subTest(size=(result.width, result.height)):
                self.assert_image(result)
                longest = max(sum(result.image.pixelColor(x, y).alpha() > 80
                                  for x in range(result.image.width()))
                              for y in range(result.image.height()))
                self.assertGreater(longest, result.image.width() * .5)

    def test_matrix_environment_variants_and_alignment(self):
        for env in ("matrix", "bmatrix", "pmatrix", "Bmatrix", "vmatrix", "Vmatrix"):
            with self.subTest(env=env):
                self.assert_image(render_math(r"\begin{" + env + r"}1&2\\3&-4\\\end{" + env + "}"))
        self.assert_image(render_math(r"\begin{cases}x&\text{if positive}\\-x&\text{otherwise}\end{cases}"))
        self.assert_image(render_math(r"\begin{aligned}a&=b+c\\d&=e\end{aligned}"))
        one = render_math(r"\begin{bmatrix}1&2\end{bmatrix}")
        two = render_math(r"\begin{bmatrix}1&2\\3&4\end{bmatrix}")
        self.assertGreater(two.height, one.height * 1.5)
        bare = render_math(r"\begin{matrix}1&2\\3&4\end{matrix}")
        self.assertGreater(two.width, bare.width)

    def test_scalable_delimiters_and_nested_matrix(self):
        for formula in (
            r"\left(\frac{x}{y}\right)",
            r"\left[\sqrt{x^2}\right]",
            r"\left\{x\right.",
            r"\left\langle a_i\right\rangle",
            r"\left\Vert z\right\Vert",
            r"\begin{pmatrix}\begin{matrix}1&2\\3&4\end{matrix}&0\end{pmatrix}",
        ):
            with self.subTest(formula=formula):
                self.assert_image(render_math(formula))

    def test_unknown_malformed_and_trailing_garbage_fail_closed(self):
        formulas = [
            r"\unknown{abc}", r"x+\input{secret}", r"\includegraphics{https://example.invalid/a}",
            r"\href{url}{x}", r"\htmlClass{x}{y}", r"\newcommand{\x}{1}",
            "", " \t\n", "x}", "{x", "x&y", "x\\\\y", "x$", "x%", "x#",
            "\\", r"x_", r"x^", r"x_i_j", r"x^2^3", r"x^_j",
            r"\frac{x}", r"\sqrt", r"\sqrt[]{x}", r"\sqrt[3{x}",
            r"\text{x", r"\text{\unknown}", r"\text x", r"\mathrm x",
            r"\left(x", r"\right)", r"\left)x\right(", r"\left(x\right)\right]",
            r"\begin{array}a\end{array}", r"\begin{matrix}1&2\\3\end{matrix}",
            r"\begin{matrix}1\end{bmatrix}", r"\begin{matrix}1",
            r"\begin{cases}1&2&3\end{cases}", r"\end{matrix}",
        ]
        for formula in formulas:
            with self.subTest(formula=formula), self.assertRaises(MathSyntaxError):
                render_math(formula)

    def test_input_node_and_depth_limits_before_qt_allocation(self):
        formulas = [
            "a" * 4097, "a" * 1001,
            "{" * 25 + "x" + "}" * 25,
            r"\sqrt{" * 25 + "x" + "}" * 25,
            r"x^{" * 25 + "1" + "}" * 25,
            r"\frac{1}{" * 25 + "x" + "}" * 25,
            "\x00x", "\ud800", "\x1bx",
        ]
        with patch("shiye.math_render.QImage", side_effect=AssertionError("image must not allocate")):
            for formula in formulas:
                with self.subTest(length=len(formula)), self.assertRaises(MathSyntaxError):
                    render_math(formula)

    def test_rejects_invalid_size_and_color(self):
        for options in (
            {"point_size": 0}, {"point_size": -1}, {"point_size": 145},
            {"point_size": float("nan")}, {"point_size": float("inf")},
            {"point_size": True}, {"point_size": None},
            {"dpr": 0}, {"dpr": .1}, {"dpr": 5}, {"dpr": float("nan")},
            {"dpr": True}, {"color": "not-a-color"}, {"color": object()},
        ):
            with self.subTest(options=options), self.assertRaises(MathSyntaxError):
                render_math("x", **options)

    def test_oversized_layout_and_pixel_budget_reject_before_image(self):
        huge_formulas = [
            (r"\text{" + "W" * 2000 + "}", {}),
            ("W" * 950, {}),
            (r"\begin{matrix}" + r"1\\" * 350 + r"\end{matrix}", {}),
            (r"\frac{" * 20 + "x" + "}{y}" * 20, {"point_size": 144, "dpr": 4}),
        ]
        with patch("shiye.math_render.QImage", side_effect=AssertionError("image must not allocate")):
            for formula, options in huge_formulas:
                with self.subTest(length=len(formula)), self.assertRaises(MathSyntaxError):
                    render_math(formula, **options)

    def test_dpr_uses_logical_dimensions_and_baseline(self):
        small = render_math(r"x_2+\frac{1}{y}", dpr=1)
        large = render_math(r"x_2+\frac{1}{y}", dpr=2)
        self.assertEqual(large.image.devicePixelRatio(), 2)
        self.assertAlmostEqual(small.width, large.width, delta=.5)
        self.assertAlmostEqual(small.height, large.height, delta=.5)
        self.assertEqual(small.baseline, large.baseline)
        self.assert_image(render_math("x", point_size=1, dpr=.5))
        self.assert_image(render_math("x", point_size=144, dpr=4))

    def test_transparent_images_respect_light_and_dark_color(self):
        for color in ("#253247", "#e3eaf3"):
            result = render_math(r"\hat{x}_i+\sqrt{\epsilon}", color=color)
            expected = QColor(color)
            opaque = [pixel for pixel in self.pixels(result.image) if pixel.alpha() == 255]
            self.assertTrue(opaque)
            self.assertTrue(all(pixel.rgb() == expected.rgb() for pixel in opaque))
            self.assertEqual(result.image.pixelColor(0, 0).alpha(), 0)

    def test_plain_text_not_html_and_emoji_bounded(self):
        source = r"\text{<img src='x'>Channel 9</img>}"
        result = render_math(source)
        literal = render_math(r"\text{Channel 9}")
        self.assertGreater(result.width, literal.width * 2)
        self.assert_image(result)
        emoji = render_math(r"\text{A🙂B}", color="#e3eaf3")
        self.assert_image(emoji)
        opaque = [pixel for pixel in self.pixels(emoji.image) if pixel.alpha() == 255]
        self.assertTrue(all(pixel.rgb() == QColor("#e3eaf3").rgb() for pixel in opaque))

    def test_no_gui_app_is_python_error_not_native_crash(self):
        with patch("shiye.math_render.QGuiApplication.instance", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "QGuiApplication"):
                render_math("x")

    def test_layout_bounds_enclose_children_and_strokes(self):
        layout = _Layout(11.5, 2)
        for expression in (
            r"x_i^2", r"\sqrt[7]{\frac{a}{b}}", r"\boxed{\hat{y}}",
            r"\left(\begin{matrix}1&2\\-3&4\end{matrix}\right)",
        ):
            box = layout.layout(_Parser(expression).parse(), 11.5)
            stack = [box]
            while stack:
                item = stack.pop()
                for x, y, child in item.children:
                    self.assertGreaterEqual(x, -1e-6)
                    self.assertLessEqual(x + child.width, item.width + 1e-6)
                    self.assertGreaterEqual(y - child.ascent, -item.ascent - 1e-6)
                    self.assertLessEqual(y + child.descent, item.descent + 1e-6)
                    stack.append(child)
                for path, stroke in item.paths:
                    bounds = path.boundingRect()
                    self.assertGreaterEqual(bounds.left() - stroke / 2, -1e-6)
                    self.assertLessEqual(bounds.right() + stroke / 2, item.width + 1e-6)
                    self.assertGreaterEqual(bounds.top() - stroke / 2, -item.ascent - 1e-6)
                    self.assertLessEqual(bounds.bottom() + stroke / 2, item.descent + 1e-6)

    def test_real_qt_widget_can_display_image(self):
        result = render_math(r"\frac{a^2+b^2}{\sqrt{c}}")
        label = QLabel()
        label.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        label.setPixmap(QPixmap.fromImage(result.image))
        label.resize(math.ceil(result.width + 20), math.ceil(result.height + 20))
        label.show()
        self.app.processEvents()
        self.assertTrue(label.isVisible())
        self.assertFalse(label.grab().isNull())
        label.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
