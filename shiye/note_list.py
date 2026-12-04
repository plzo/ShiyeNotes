"""Pixel scrolling with a short eased wheel transition; keeps native selection keys."""
from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt
from PySide6.QtWidgets import QListWidget, QAbstractItemView


class NoteList(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self._wheel = QPropertyAnimation(self.verticalScrollBar(), b'value', self)
        self._wheel.setDuration(110)
        self._wheel.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.verticalScrollBar().setSingleStep(18)
        self.verticalScrollBar().sliderPressed.connect(self._wheel.stop)

    def wheelEvent(self, event):
        pixel = event.pixelDelta().y()
        if pixel:
            self._wheel.stop()
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() - pixel)
            event.accept()
            return
        delta = event.angleDelta().y()
        if not delta:
            return super().wheelEvent(event)
        bar = self.verticalScrollBar()
        target = self._wheel.endValue() if self._wheel.state() == QPropertyAnimation.State.Running else bar.value()
        target = max(bar.minimum(), min(bar.maximum(), int(target) - round(delta / 120 * 72)))
        self._wheel.stop()
        self._wheel.setStartValue(bar.value())
        self._wheel.setEndValue(target)
        self._wheel.start()
        event.accept()

    def keyPressEvent(self, event):
        self._wheel.stop()
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        self._wheel.stop()
        if event.button() == Qt.MouseButton.RightButton:
            # The context menu owns right-click targeting; keep the current
            # multiselection and editor draft until an explicit action is chosen.
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            event.accept()
            return
        super().mouseReleaseEvent(event)
