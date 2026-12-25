# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared widget pieces, and the one walk that fits a built window to the current theme.

The look itself is in theme.py (token files -> style sheet). Here: the device header of a card, the
card shadow, icons that follow the theme, the keyboard-focus mark, and restyle(), which sets every
value a Qt style sheet cannot reach (spacing, fixed sizes, shadows, tinted icons, heading case).
"""
import weakref

import shiboken6
from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton, QBoxLayout, QCheckBox, QComboBox, QFrame, QGraphicsDropShadowEffect, QGroupBox, QHBoxLayout, QLabel,
    QLayout, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionButton, QStylePainter, QVBoxLayout, QWidget,
)

from . import theme


def __getattr__(name):
    """QSS, ACCENT and BG_STAGE for the older tests: read from the default theme, no longer constants."""
    if name == "QSS":
        return theme.qss(theme.load(theme.DEFAULT))
    if name in ("ACCENT", "BG_STAGE"):
        return theme.load(theme.DEFAULT)["color"]["accent" if name == "ACCENT" else "bg"]
    raise AttributeError(name)


# ---------- icons that follow the theme ----------

def _tint(reference):
    """'textMuted' (a colour name) or 'nav.selected.icon' (a widget value) -> the token value."""
    if reference and reference.count(".") == 2:
        return theme.widget(*reference.split("."))
    return reference


def set_icon(target, name, tint, size="icon", on_tint=None, hover_tint=None):
    """Give a label or a button an icon from icons/, tinted from the theme. restyle() re-tints it.

    size is a key of the theme's `size` block or a number of pixels. on_tint is the colour while a
    checkable button is checked, hover_tint the colour under the pointer (InputMarks swaps it).
    """
    for key, value in (("hhIcon", name), ("hhTint", tint), ("hhSize", size), ("hhOnTint", on_tint),
                       ("hhHoverTint", hover_tint)):
        target.setProperty(key, value)
    _apply_icon(target)


def _apply_icon(target, hover=False):
    size = target.property("hhSize")
    px = theme.current()["size"].get(size, 16) if isinstance(size, str) else int(size)
    name = target.property("hhIcon")
    pixmap = theme.icon(name, _tint(target.property("hhHoverTint" if hover else "hhTint")), px)
    if isinstance(target, QAbstractButton):
        icon = QIcon()
        for mode in (QIcon.Mode.Normal, QIcon.Mode.Active, QIcon.Mode.Selected):
            icon.addPixmap(pixmap, mode, QIcon.State.Off)
            icon.addPixmap(theme.icon(name, _tint(target.property("hhOnTint")), px)
                           if target.property("hhOnTint") else pixmap, mode, QIcon.State.On)
        icon.addPixmap(theme.icon(name, "textDisabled", px), QIcon.Mode.Disabled)
        target.setIcon(icon)
        target.setIconSize(QSize(px, px))
    else:
        target.setPixmap(pixmap)
        target.setFixedSize(px, px)


# ---------- device cards ----------

class ElidedLabel(QLabel):
    """A one-line label that gives way when its row runs short: its text then ends in "…".

    A plain QLabel never gets narrower than its text, so one long device name made a whole page
    wider than a narrow window. text() stays what was set.
    """
    def minimumSizeHint(self):
        return QSize(self.fontMetrics().horizontalAdvance("Mmmm…"), super().minimumSizeHint().height())

    def paintEvent(self, event):
        room = self.contentsRect()
        words = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, room.width())
        painter = QPainter(self)
        self.style().drawItemText(painter, room, self.alignment().value, self.palette(), self.isEnabled(), words, self.foregroundRole())
        painter.end()


class ElidedCheckBox(QCheckBox):
    """A switch whose words give way like an ElidedLabel's: when its row runs short they end in "…".

    A plain QCheckBox never gets narrower than its words, and so the longest switch decided how
    narrow a whole page could get. text() stays what was set.
    """
    def __init__(self, text=""):
        super().__init__(text)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)  # Qt's own policy for a check box cannot shrink

    def minimumSizeHint(self):
        hint, type_ = super().minimumSizeHint(), self.fontMetrics()
        return QSize(min(hint.width(), hint.width() - type_.horizontalAdvance(self.text()) + type_.horizontalAdvance("Mmmm…")), hint.height())

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        if self.width() < self.sizeHint().width():  # only then: at its own width a switch is drawn as Qt draws it
            room = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxContents, option, self).width()
            option.text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, room)
        QStylePainter(self).drawControl(QStyle.ControlElement.CE_CheckBox, option)


def device_header(title, subtitle="", icon="device"):
    """The badge/name/subtitle row of a device card. The badge holds an icon from icons/ (SPEC 7.1)."""
    row = QHBoxLayout()
    row.setObjectName("deviceHeader")
    badge = QFrame()
    badge.setObjectName("deviceBadge")
    picture = QLabel(badge)
    picture.setObjectName("badgeIcon")
    set_icon(picture, icon if (theme.HERE / "icons" / f"{icon}.svg").is_file() else "device", "badge.default.icon")
    row.addWidget(badge)
    names = QVBoxLayout()
    names.setSpacing(0)
    name = ElidedLabel(title)
    name.setObjectName("deviceTitle")
    names.addWidget(name)
    if subtitle:
        detail = QLabel(subtitle)
        detail.setObjectName("deviceSubtitle")
        detail.setWordWrap(True)
        names.addWidget(detail)
    row.addLayout(names, 1)
    return row


def set_card_state(card, state):
    """A card's look: 'default', 'notDetected' (dashed, badge dimmed) or 'error' (SPEC 5.2)."""
    card.setProperty("state", "" if state == "default" else state)
    for part in [card, *card.findChildren(QFrame, "deviceBadge")]:
        if part is not card:
            part.setProperty("state", "inactive" if state == "notDetected" else "")
            for picture in part.findChildren(QLabel, "badgeIcon"):
                picture.setProperty("hhTint", f"badge.{'inactive' if state == 'notDetected' else 'default'}.icon")
                _apply_icon(picture)
        part.style().unpolish(part)
        part.style().polish(part)
    add_card_shadow(card)


def add_card_shadow(card):
    """Give a card the theme's shadow; themes without one (blur 0, or shadow off for this card state) get none."""
    spec = theme.current()["shadow"]
    effect = card.graphicsEffect()
    if not isinstance(effect, QGraphicsDropShadowEffect):
        effect = QGraphicsDropShadowEffect(card)
        card.setGraphicsEffect(effect)
    effect.setBlurRadius(spec["blur"])
    effect.setOffset(spec["x"], spec["y"])
    effect.setColor(theme.qcolor(spec["color"]))
    effect.setEnabled(bool(spec["blur"] and theme.widget("card", card.property("state") or "default", "shadow")))


class _ListRow(QStyledItemDelegate):
    """Rows of an open dropdown: the chosen one is tinted and ticked (SPEC 2.3, popupRow)."""
    def __init__(self, combo):
        super().__init__(combo)
        self._combo = combo

    def paint(self, painter, option, index):
        # Only in the open list: Qt also asks this delegate to draw the closed box's own text.
        chosen = index.row() == self._combo.currentIndex() and self._combo.view().isVisible()
        if chosen and not option.state & QStyle.StateFlag.State_Selected:
            corner = max(0, theme.current()["radius"]["control"] - 2)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.qcolor(theme.widget("popupRow", "selected", "bg")))
            painter.drawRoundedRect(option.rect, corner, corner)
            painter.restore()
        super().paint(painter, option, index)
        if chosen:
            box = option.rect
            painter.drawPixmap(box.right() - 24, box.center().y() - 7,
                               theme.icon("check", theme.widget("popupRow", "selected", "check"), 16))


# ---------- status chips ----------

class _SpinClock(QObject):
    """One clock for every spinner on screen: a turn per 0.9 s (SPEC 5.1). It runs only while something spins."""
    def __init__(self):
        super().__init__()
        self.angle = 0.0
        self._spinning = weakref.WeakSet()
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    def spin(self, target, on):
        (self._spinning.add if on else self._spinning.discard)(target)
        if on and not self._timer.isActive():
            self._timer.start()

    def _tick(self):
        self.angle = (self.angle + 360 * self._timer.interval() / 900) % 360
        alive = [target for target in self._spinning if shiboken6.isValid(target)]
        for target in alive:
            target.spin_frame() if hasattr(target, "spin_frame") else target.update()
        if not alive:
            self._timer.stop()


_clock = None


def spin_clock():
    global _clock
    if _clock is None:
        _clock = _SpinClock()
    return _clock


def spinner(tint, size):
    """icons/spinner.svg at the clock's current angle."""
    base = theme.icon("spinner", tint, size)
    turned = QPixmap(base.size())
    turned.setDevicePixelRatio(base.devicePixelRatio())
    turned.fill(Qt.GlobalColor.transparent)
    painter = QPainter(turned)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.translate(size / 2, size / 2)
    painter.rotate(spin_clock().angle)
    painter.drawPixmap(QRectF(-size / 2, -size / 2, size, size), base, QRectF(base.rect()))
    painter.end()
    return turned


class Chip(QLabel):
    """A status chip, drawn from the theme's `chip` block (SPEC 2.3).

    The object name says the kind, as the status labels always did: statusOk, statusWarn and
    statusErr are the success, warning and danger chips; chipNeutral, chipBusy and chipInfo the
    others. A leading symbol in the text (as in "⚠ Incomplete") is not drawn: it picks the icon
    drawn in its place. text() stays what was set, symbol and all, so code and screen readers
    read what they always did; words() is what is drawn. An empty chip takes no room.
    """
    KINDS = {"statusOk": "success", "statusWarn": "warning", "statusErr": "danger", "chipNeutral": "neutral",
             "chipBusy": "busy", "chipInfo": "info", "brightnessChip": "info"}
    SYMBOLS = {"✓": "check", "✗": "error", "⚠": "warning", "●": "dot", "○": "absent"}
    PAD = 10

    def __init__(self, text="", kind="chipNeutral", icon=None):
        super().__init__()
        self._icon = None
        self.set(text, kind, icon)

    def words(self):
        """The text as drawn: without the leading symbol that picked the icon."""
        text = self.text()
        return text[1:].lstrip() if text[:1] in self.SYMBOLS else text

    def setText(self, text):
        self.set(text)

    def setObjectName(self, name):  # the kind: a new one is a new look
        super().setObjectName(name)
        self.update()

    def set(self, text, kind=None, icon=None, tooltip=None):
        """Text, kind (an object name from KINDS), icon and tooltip in one go.

        Without `icon` the leading symbol picks it; a busy chip turns the spinner.
        """
        text = text or ""
        if kind:
            super().setObjectName(kind)
        super().setText(text)
        self._icon = icon or self.SYMBOLS.get(text[:1]) or ("spinner" if self.objectName() == "chipBusy" else None)
        spin_clock().spin(self, self._icon == "spinner" and bool(text))
        if tooltip is not None:
            self.setToolTip(tooltip)
        self.updateGeometry()
        self.update()

    @staticmethod
    def icon_size():
        return max(12, theme.current()["size"]["icon"] - 6)  # 12 px, 14 in Ocean (SPEC 2.3)

    @classmethod
    def width_for(cls, text, icon=True):
        advance = QFontMetrics(theme.font("label", "medium")).horizontalAdvance(text)
        return 2 * cls.PAD + advance + (cls.icon_size() + 5 if icon else 0) + 2

    def sizeHint(self):
        if not self.text():
            return QSize(0, 0)
        return QSize(self.width_for(self.words(), bool(self._icon)), theme.current()["size"]["chip"])

    def minimumSizeHint(self):
        return QSize(min(self.sizeHint().width(), 60), self.sizeHint().height())

    def paintEvent(self, event):
        if not self.text():
            return
        kind = self.KINDS.get(self.objectName(), "neutral")
        height = theme.current()["size"]["chip"]
        corner = theme.radius("chip", height)
        ink = theme.qcolor(theme.widget("chip", kind, "text"))
        edge = theme.qcolor(theme.widget("chip", kind, "border"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(edge if edge.alpha() else Qt.PenStyle.NoPen)
        painter.setBrush(theme.qcolor(theme.widget("chip", kind, "bg")))
        painter.drawRoundedRect(QRectF(.5, (self.height() - height) / 2 + .5, self.width() - 1, height - 1), corner, corner)
        x, px = self.PAD, self.icon_size()
        if self._icon:
            top = (self.height() - px) / 2
            if self._icon == "dot":  # "present": a filled dot drawn by the chip itself (SPEC 7.1)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ink)
                painter.drawEllipse(QRectF(x + px / 2 - 3.5, self.height() / 2 - 3.5, 7, 7))
            elif self._icon == "spinner":
                painter.drawPixmap(QRectF(x, top, px, px), spinner(theme.widget("chip", kind, "spinner") or ink.name(), px),
                                   QRectF(0, 0, px * theme.dpr(), px * theme.dpr()))
            else:
                picture = theme.icon(self._icon, ink.name(), px)
                painter.drawPixmap(QRectF(x, top, px, px), picture, QRectF(picture.rect()))
            x += px + 5
        font = theme.font("label", "medium")
        painter.setFont(font)
        painter.setPen(ink)
        room = self.width() - x - self.PAD + 2
        painter.drawText(QRectF(x, 0, room, self.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         QFontMetrics(font).elidedText(self.words(), Qt.TextElideMode.ElideRight, int(room)))
        painter.end()


class SpinButton(QPushButton):
    """A button that shows the turning spinner while its work runs (SPEC 5.1).

    `block` names the token block its busy colours come from: "buttonPrimary" for Apply,
    "button" for an ordinary button such as "Look again".
    """
    def __init__(self, text="", block="buttonPrimary"):
        super().__init__(text)
        self._block = block

    def set_spinning(self, on):
        if on == bool(self.property("hhSpin")):
            return
        self.setProperty("hhSpin", on)
        spin_clock().spin(self, on)
        if on:
            self.spin_frame()
        else:
            self.setIcon(QIcon())

    def set_working(self, on, words=None):
        """An ordinary button's busy look (`button.busy`): the spinner, other words, and no pressing."""
        if words is not None:
            self.setText(words)
        self.setProperty("busy", on)
        self.setEnabled(not on)
        self.style().unpolish(self)
        self.style().polish(self)
        self.set_spinning(on)

    def spin_frame(self):
        picture = spinner(theme.widget(self._block, "busy", "spinner") or theme.widget(self._block, "busy", "text"), 16)
        icon = QIcon()
        for mode in (QIcon.Mode.Normal, QIcon.Mode.Disabled):  # the button is switched off while it spins
            icon.addPixmap(picture, mode)
        self.setIcon(icon)
        self.setIconSize(QSize(16, 16))


class BusyLine(QWidget):
    """The 2 px line under the top bar while changes are applied (SPEC 5.1): a part about 28 %
    wide travels left to right, 1.2 s per pass. It keeps its 2 px when idle and draws nothing."""
    PASS_MS, PART = 1200, 0.28

    def __init__(self):
        super().__init__()
        self.setFixedHeight(2)
        self._at = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._step)

    def set_busy(self, busy):
        if busy and not self._timer.isActive():
            self._at = 0.0
            self._timer.start()
        elif not busy:
            self._timer.stop()
        self.update()

    def _step(self):
        self._at = (self._at + self._timer.interval() / self.PASS_MS) % 1.0
        self.update()

    def paintEvent(self, event):
        if not self._timer.isActive():
            return
        colours = theme.current()["widgets"]["busyLine"]
        painter = QPainter(self)
        painter.fillRect(self.rect(), theme.qcolor(colours["track"]))
        part = self.width() * self.PART
        painter.fillRect(QRectF(-part + self._at * (self.width() + part), 0, part, self.height()), theme.qcolor(colours["fill"]))
        painter.end()


class _SensorBar(QWidget):
    """The bar across a sensor tile, filled on the scale the glass uses."""
    def __init__(self, tile):
        super().__init__(tile)
        self._tile = tile
        self.fraction = 0.0

    def paintEvent(self, event):
        state = self._tile.property("state") or "normal"
        corner = theme.radius("handle", self.height())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.qcolor(theme.widget("sensor", state, "barTrack")))
        painter.drawRoundedRect(QRectF(self.rect()), corner, corner)
        fill = theme.qcolor(theme.widget("sensor", state, "bar"))
        if fill.alpha() and self.fraction > 0:
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(0, 0, max(self.height(), self.width() * min(1.0, self.fraction)), self.height()), corner, corner)
        painter.end()


class Figures(QLabel):
    """A reading whose digits are all one width, so its unit stays put as the number changes (SPEC 5.4).

    The style sheet still decides family, size, weight and colour. It cannot ask for tabular
    figures, and a font set on the widget is replaced whenever the sheet is applied again, so they
    are switched on here, where the text is measured and painted. Of the four theme fonts only
    Adwaita Sans (Graphite) has digits of unequal width.
    """
    def _font(self):
        font = QFont(self.font())
        font.setFeature(QFont.Tag("tnum"), 1)
        return font

    def sizeHint(self):
        return QSize(QFontMetrics(self._font()).horizontalAdvance(self.text()), super().sizeHint().height())

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setFont(self._font())
        self.style().drawItemText(painter, self.contentsRect(), self.alignment().value, self.palette(), self.isEnabled(), self.text(), self.foregroundRole())
        painter.end()


class SensorTile(QFrame):
    """One live sensor (SPEC 5.4): its name, the value, a word when it is not normal, and a bar.

    States: normal, warm, hot, noReading. The style sheet colours the tile by its `state`.
    """
    def __init__(self, name):
        super().__init__()
        self.setObjectName("sensorTile")
        column = QVBoxLayout(self)
        column.setObjectName("sensorTileBody")
        top = QHBoxLayout()
        self.label = QLabel(name)
        self.label.setObjectName("sensorLabel")
        top.addWidget(self.label)
        top.addStretch()
        self.word = QLabel("")
        self.word.setObjectName("sensorWord")
        self.word.hide()
        top.addWidget(self.word)
        column.addLayout(top)
        self.value = Figures("—")
        self.value.setObjectName("displayValue")
        column.addWidget(self.value)
        self.bar = _SensorBar(self)
        column.addWidget(self.bar)
        self.show_reading("—", "noReading", 0.0, "")

    def show_reading(self, text, state, fraction, word):
        self.value.setText(text)
        self.word.setText(word)
        self.word.setVisible(bool(word))
        self.bar.fraction = fraction
        if self.property("state") != state:
            self.setProperty("state", state)
            for part in (self, self.label, self.word, self.value):
                part.style().unpolish(part)
                part.style().polish(part)
        self.bar.update()


def apply_swatch(button):
    """The colour square on a colour button, with the hex value as its text (SPEC 2.3, swatch)."""
    t = theme.current()
    side = t["size"]["icon"] - 2
    corner = t["radius"]["control"] / 2
    ratio = theme.dpr()
    pixmap = QPixmap(round(side * ratio), round(side * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(theme.qcolor(t["widgets"]["swatch"]["border"]))
    painter.setBrush(QColor(button.property("hhSwatch")))
    painter.drawRoundedRect(QRectF(.5, .5, side - 1, side - 1), corner, corner)
    painter.end()
    icon = QIcon()
    for mode in (QIcon.Mode.Normal, QIcon.Mode.Disabled):  # a locked button still shows which colour it holds
        icon.addPixmap(pixmap, mode)
    button.setIcon(icon)
    button.setIconSize(QSize(side, side))


def set_swatch(button, colour):
    """Show a chosen colour on its button: the square and the hex value. restyle() redraws it."""
    button.setProperty("hhSwatch", colour.name())
    button.setText(" " + colour.name().upper())
    apply_swatch(button)


# ---------- keyboard focus and hover ----------

class InputMarks(QObject):
    """Two looks a style sheet cannot give, served by one filter installed on the application.

    - The widget that got focus from the keyboard is marked [kbFocus="true"], and only that draws a
      focus ring: a mouse click leaves none behind (SPEC 2.4).
    - An icon with a hover tint takes it while the pointer is over its button.
    """
    _KEYS = (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason)
    _FOCUS = (QEvent.Type.FocusIn, QEvent.Type.FocusOut)
    _HOVER = (QEvent.Type.Enter, QEvent.Type.Leave)

    def eventFilter(self, target, event):
        kind = event.type()
        if kind in self._FOCUS and target.isWidgetType():
            on = kind == QEvent.Type.FocusIn and event.reason() in self._KEYS
            if bool(target.property("kbFocus")) != on:
                target.setProperty("kbFocus", on)
                target.style().unpolish(target)
                target.style().polish(target)
        elif kind in self._HOVER and target.isWidgetType() and target.property("hhHoverTint"):
            _apply_icon(target, hover=kind == QEvent.Type.Enter and target.isEnabled())
        return False


# ---------- fitting a built window to the theme ----------

def restyle(root):
    """Set what the style sheet cannot: spacing, fixed sizes, shadows, icon tints, heading case.

    Called for the whole window when it is built and at every theme switch, and for cards made
    later. Widgets and layouts are found by object name, so there is no per-theme layout code.
    """
    t = theme.current()
    space, size = t["space"], t["size"]
    page, card, gap, unit = space["page"], space["card"], space["controlGap"], space["unit"]
    upper = t["font"]["sectionCase"] == "upper"
    edge = size["border"]
    ruled = t["widgets"]["titleRow"]["rule"] != "transparent"  # a line under the title row: the page starts below it
    # A fan row holds a slider with its range under it. Rows too low for the two lines (Terminal's
    # 40 px) carry them side by side instead; the token `size.row` decides, no theme is named.
    caption_line = QFontMetrics(theme.font("caption")).height()
    low_rows = size["row"] < max(size["sliderHandleH"], 16) + 8 + caption_line + 8
    for layout in root.findChildren(QLayout):
        name = layout.objectName()
        if name == "pageRoot":
            layout.setContentsMargins(page, 2 * unit if ruled else 0, page, page)
            layout.setSpacing(space["cardGap"])
        elif name == "cardList":
            layout.setSpacing(space["cardGap"])
        elif name == "titleRow":
            # page padding above (2 px of it is the busy line); below, the card padding, or the rule
            layout.setContentsMargins(page, page - 2, page, 2 * unit - edge if ruled else card - edge)
            layout.setSpacing(space["controlPadX"])
        elif name == "sliderStack":
            layout.setDirection(QBoxLayout.Direction.LeftToRight if low_rows else QBoxLayout.Direction.BottomToTop)
            layout.setSpacing(space["controlPadX"] if low_rows else 0)
            layout.setContentsMargins(0, 0 if low_rows else 4, 0, 0 if low_rows else 4)
            caption = layout.itemAt(0).widget()  # every range as wide as the widest, so the sliders line up
            caption.setMinimumWidth(QFontMetrics(theme.font("caption")).horizontalAdvance("00–100%") + 2 if low_rows else 0)
        elif name == "readoutStack":
            layout.setDirection(QBoxLayout.Direction.LeftToRight if low_rows else QBoxLayout.Direction.TopToBottom)
            layout.setSpacing(space["controlPadX"] if low_rows else 0)
            # Side by side, every row keeps the same room for speed and mode (also a row that has
            # no mode), so the sliders of all cards end on one line.
            speed_w = QFontMetrics(theme.font("body")).horizontalAdvance("Actual: 100%") + 2
            mode_w = QFontMetrics(theme.font("caption")).horizontalAdvance("Auto (BIOS)") + 2
            speed, mode = layout.itemAt(0).widget(), layout.itemAt(1).widget() if layout.count() > 1 else None
            if mode:
                mode.setMinimumWidth(mode_w if low_rows else 0)
            speed.setMinimumWidth(125 if not low_rows else speed_w if mode else speed_w + space["controlPadX"] + mode_w)
        elif name == "deviceHeader":  # the header of a card with rows under it
            # In the design pictures the first row starts 16 px under the header where rows are
            # filled, 8 px (Paper: 4) where they are ruled. The card's own row gap is part of that.
            ruled_rows = t["widgets"]["row"]["rule"] != "transparent"
            layout.setContentsMargins(0, 0, 0, max(0, (2 if ruled_rows else 4) * unit - space["rowGap"]))
            layout.setSpacing(space["controlPadX"])
        elif name in ("sensorGrid", "chipRow"):
            layout.setSpacing(gap)
        elif name == "cardRow":  # a card that is one row: its header carries the controls and the chip
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(space["controlPadX"])
        elif name == "sideColumn":
            layout.setContentsMargins(gap, card, gap, card)
            layout.setSpacing(space["unit"])
    for item in [root, *root.findChildren(QWidget)]:
        name = item.objectName()
        if name == "card":
            if item.layout():  # the token is the padding from the card's outer edge; its outline is part of it
                item.layout().setContentsMargins(*[card - edge] * 4)
                item.layout().setSpacing(space["rowGap"])
            add_card_shadow(item)
        elif name == "deviceBadge":
            item.setFixedSize(size["badge"], size["badge"])
            for picture in item.findChildren(QLabel):  # the icon sits in the middle of its badge
                picture.move((size["badge"] - size["icon"]) // 2, (size["badge"] - size["icon"]) // 2)
        elif name == "sensorTile":
            item.layout().setContentsMargins(*[space["tile"]] * 4)
            item.layout().setSpacing(unit)
            item.bar.setFixedHeight(size["sensorBar"])
        elif name == "cardNote":  # the sentence under a one-row card's header
            item.setContentsMargins(0, gap, 0, 0)
        elif name == "chipSlot":
            # A column as wide as the widest chip of a fan row, so the sliders line up. The room is
            # a wish (a spacer), not a must: in a narrow window it is the first thing to give way.
            room = Chip.width_for("Firmware override")
            item.setMaximumWidth(room)
            item.layout().itemAt(0).spacerItem().changeSize(room, 0, QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            item.layout().invalidate()
        elif isinstance(item, Chip):
            item.updateGeometry()
            item.update()
        elif name == "fanRow" and item.layout():
            item.layout().setContentsMargins(space["controlPadX"], 0, space["controlPadX"], 0)
            item.layout().setSpacing(space["card"])
            number = item.findChild(QLabel, "bigNumber")  # room for "100%" in this theme's type: no digit is cut, and the slider's end stays put
            number.ensurePolished()
            number.setMinimumWidth(number.fontMetrics().horizontalAdvance("100%") + 2)
        elif name == "topBar":
            item.setFixedHeight(size["topBar"])
        elif name == "flatSection" and isinstance(item, QGroupBox):
            if item.layout():
                item.layout().setContentsMargins(0, 0, 0, 0)
                if item.layout().objectName() != "sensorGrid":
                    item.layout().setSpacing(gap)
            if item.property("hhTitle") is None:
                item.setProperty("hhTitle", item.title())
            title = item.property("hhTitle")
            item.setTitle(title.upper() if upper else title)
        if item.property("hhIcon"):
            _apply_icon(item)
        if item.property("hhSwatch"):
            apply_swatch(item)
        if isinstance(item, QComboBox) and not item.property("hhRows"):
            item.setItemDelegate(_ListRow(item))
            item.setProperty("hhRows", True)
