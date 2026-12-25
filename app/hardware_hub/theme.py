# SPDX-License-Identifier: GPL-3.0-or-later
"""Themes: one token file per theme -> the Qt style sheet, the palette, tinted icons and the mark.

The token files in themes/ are the design's, shipped unchanged (design SPEC section 2). Nothing in
here talks to a device, and a theme is no part of a profile. Parts that a Qt style sheet cannot
reach read the same theme object through current(), so a theme switch repaints them too.
"""
import json
import logging
import re
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
ORDER = ("graphite", "paper", "terminal", "ocean")  # the order of the Theme box (SPEC 3)
DEFAULT = "graphite"  # the design's recommendation, not chosen yet. One word to change.
# Height of the mark in the top bar (SPEC 6.2). The token files do not carry it.
MARK_HEIGHT = {"graphite": 20, "paper": 20, "terminal": 14, "ocean": 22}
_PARTS = ("color", "font", "radius", "space", "size", "shadow", "widgets", "logo")
_current = None


# ---------- loading ----------

def _read(theme_id):
    with open(HERE / "themes" / f"{theme_id}.json") as f:
        t = json.load(f)
    if not isinstance(t, dict) or t.get("schema") != 1 or any(not isinstance(t.get(p), dict) for p in _PARTS):
        raise ValueError("not a schema 1 theme file")
    return t


def load(theme_id=DEFAULT):
    """The theme with this id. An unknown id or an unreadable file gives Graphite and one log line."""
    try:
        if theme_id not in ORDER:
            raise ValueError("unknown theme id")
        return _read(theme_id)
    except (OSError, ValueError, TypeError) as exc:  # a JSON error is a ValueError
        log.warning("Theme %r cannot be used (%s); using Graphite", theme_id, exc)
        return _read(DEFAULT)


def names():
    """[(id, name)] of the themes that can be read, in the order of the Theme box."""
    found = []
    for theme_id in ORDER:
        try:
            found.append((theme_id, _read(theme_id)["name"]))
        except (OSError, ValueError, KeyError):
            log.warning("Theme file %s.json cannot be read; left out of the Theme box", theme_id)
    return found


def current():
    """The theme the window wears now (Graphite until use() says otherwise)."""
    global _current
    if _current is None:
        _current = load(DEFAULT)
    return _current


def use(theme_id):
    """Make this theme the current one and return it."""
    global _current
    _current = load(theme_id)
    return _current


# ---------- reading values ----------

def color(value, theme=None):
    """A widget or logo value as a CSS colour: a name from `color`, 'transparent', or a literal (SPEC 2.2)."""
    return (theme or current())["color"].get(value, value)


def qcolor(value, theme=None):
    """The same as a QColor. rgba() in the token files has its alpha as 0 to 1."""
    css = color(value, theme)
    rgba = re.fullmatch(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)", css)
    if rgba:
        return QColor(int(rgba[1]), int(rgba[2]), int(rgba[3]), round(float(rgba[4]) * 255))
    return QColor(0, 0, 0, 0) if css == "transparent" else QColor(css)


def widget(block, state, prop, theme=None):
    """widgets.<block>.<state>.<prop>; a state that leaves it out takes the block's default (SPEC 2.2)."""
    states = (theme or current())["widgets"][block]
    return states.get(state, {}).get(prop, states.get("default", {}).get(prop))


def font(size="body", weight="regular", theme=None):
    """A QFont from the tokens, for the parts painted by hand."""
    t = theme or current()
    f = QFont()
    f.setFamilies(t["font"]["family"])
    f.setPixelSize(t["font"]["size"][size])
    f.setWeight(QFont.Weight(t["font"]["weight"][weight]))
    return f


def radius(name, box, theme=None):
    """A corner radius Qt will draw: never more than half the box (999 in a token file means fully round)."""
    return max(0, min((theme or current())["radius"][name], box // 2))


# ---------- pictures ----------

@lru_cache(maxsize=None)
def _svg(relative):
    return (HERE / relative).read_text()


def dpr():
    screen = QGuiApplication.primaryScreen()
    return screen.devicePixelRatio() if screen else 1.0


def _render(svg, width, height, ratio):
    """SVG text -> a pixmap of width x height logical pixels, sharp at the screen's pixel ratio."""
    pix = QPixmap(max(1, round(width * ratio)), max(1, round(height * ratio)))
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, pix.width(), pix.height()))
    painter.end()
    pix.setDevicePixelRatio(ratio)
    return pix


def icon(name, tint, size, theme=None):
    """icons/<name>.svg in one colour, size x size (SPEC 7.1: tint by replacing #000000)."""
    paint = qcolor(tint, theme)
    if not paint.alpha():  # 'transparent' in a token file means draw nothing
        blank = QPixmap(size, size)
        blank.fill(Qt.GlobalColor.transparent)
        return blank
    return _render(_svg(f"icons/{name}.svg").replace("#000000", paint.name()), size, size, dpr())


def mark(theme=None):
    """The one-colour mark for inside the window: letters in logo.glyph, the dot in logo.dot (SPEC 6.3)."""
    t = theme or current()
    svg = _svg("logo/hh-mark-mono.svg").replace("#000000", qcolor(t["logo"]["glyph"], t).name())
    svg = svg.replace("<circle ", '<circle fill="%s" ' % qcolor(t["logo"]["dot"], t).name())
    height = MARK_HEIGHT.get(t.get("id"), 20)
    return _render(svg, height * 46 / 32, height, dpr())


def app_icon():
    """Window, tray and launcher icon: the Graphite tile as drawn, the same in every theme (SPEC 6.2, 6.3)."""
    result = QIcon()
    for size in (16, 32, 48, 64, 128, 256):
        result.addPixmap(_render(_svg("logo/hh-mark-16.svg" if size == 16 else "logo/hh-mark.svg"), size, size, 1))
    return result


def _switch_svg(t, state, focused=False):
    """One switch picture drawn from the tokens: track, outline and knob (SPEC 2.3, `switch`)."""
    w, h = t["size"]["switchW"], t["size"]["switchH"]
    knob = h - 6
    edge = t["size"]["focusRing"] if focused else t["size"]["border"]
    outline = qcolor("focus" if focused else widget("switch", state, "border", t), t)
    x = w - 3 - knob if state == "on" else 3
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            f'<rect x="{edge / 2}" y="{edge / 2}" width="{w - edge}" height="{h - edge}" rx="{radius("handle", h - edge, t)}" '
            f'fill="{qcolor(widget("switch", state, "track", t), t).name()}" '
            f'stroke="{outline.name()}" stroke-opacity="{outline.alphaF():.3f}" stroke-width="{edge}"/>'
            f'<rect x="{x}" y="3" width="{knob}" height="{knob}" rx="{radius("handle", knob, t)}" '
            f'fill="{qcolor(widget("switch", state, "knob", t), t).name()}"/></svg>')


def _write_images(t):
    """Switch and chevron pictures in this theme's colours, for the style sheet's image: url().

    A Qt style sheet takes pictures only from files. They go to the app's private runtime folder
    (the one the LCD frames use), one folder per theme id, so a path always holds the same picture.
    """
    from .lcd_render import DEV_SHM
    folder = DEV_SHM / "theme" / str(t.get("id", DEFAULT))
    pictures = {f"chevron-{state}": _svg("icons/chevron-down.svg").replace(
                    "#000000", qcolor(widget("input", state, "icon", t), t).name())
                for state in ("default", "hover", "disabled")}
    for state in ("off", "on"):
        pictures[f"switch-{state}"] = _switch_svg(t, state)
        pictures[f"switch-{state}-focus"] = _switch_svg(t, state, focused=True)
    pictures["switch-disabled"] = _switch_svg(t, "disabled")
    try:
        DEV_SHM.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, svg in pictures.items():
            (folder / f"{name}.svg").write_text(svg)
    except OSError as exc:  # the window still comes up, without these pictures
        log.warning("Theme pictures could not be written to %s: %s", folder, exc)
    return {name: (folder / f"{name}.svg").as_posix() for name in pictures}


def palette(theme=None):
    """The colours for what Qt draws itself (colour picker, file chooser, menus)."""
    t = theme or current()
    p = QPalette()
    for role, name in ((QPalette.ColorRole.Window, "bg"), (QPalette.ColorRole.WindowText, "text"),
                       (QPalette.ColorRole.Base, "control"), (QPalette.ColorRole.AlternateBase, "surface"),
                       (QPalette.ColorRole.Text, "text"), (QPalette.ColorRole.Button, "control"),
                       (QPalette.ColorRole.ButtonText, "text"), (QPalette.ColorRole.BrightText, "text"),
                       (QPalette.ColorRole.Highlight, "accent"), (QPalette.ColorRole.HighlightedText, "onAccent"),
                       (QPalette.ColorRole.ToolTipBase, t["widgets"]["tooltip"]["bg"]),
                       (QPalette.ColorRole.ToolTipText, t["widgets"]["tooltip"]["text"]),
                       (QPalette.ColorRole.PlaceholderText, "textMuted"), (QPalette.ColorRole.Link, "accentText"),
                       (QPalette.ColorRole.Light, "controlHover"), (QPalette.ColorRole.Midlight, "controlHover"),
                       (QPalette.ColorRole.Mid, "border"), (QPalette.ColorRole.Dark, "border"),
                       (QPalette.ColorRole.Shadow, "bg")):
        p.setColor(role, qcolor(name, t))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, qcolor("textDisabled", t))
    return p


# ---------- the style sheet ----------

def qss(theme=None):
    """The whole Qt style sheet for one theme. Every colour, size and font in it comes from the tokens."""
    t = theme or current()
    W, S, R, P = t["widgets"], t["size"], t["radius"], t["space"]
    size, weight = t["font"]["size"], t["font"]["weight"]
    img = _write_images(t)
    b, ring, ctl, pad = S["border"], S["focusRing"], S["control"], P["controlPadX"]

    def c(value):
        return color(value, t)

    def st(block, state, prop):
        return c(widget(block, state, prop, t))

    def rad(name, box):
        return radius(name, box, t)

    def box(height, edge=b):  # min and max height of the content, for a box `height` high over all
        return f"min-height: {height - 2 * edge}px; max-height: {height - 2 * edge}px;"

    def button(selector, block, r, extra=""):
        """A push button in all its states. Keyboard focus recolours its border (SPEC 2.4's fallback)."""
        return f"""
{selector} {{ background: {st(block, 'default', 'bg')}; border: {b}px solid {st(block, 'default', 'border')};
    border-radius: {r}px; padding: 0 {pad}px; {box(ctl)} color: {st(block, 'default', 'text')}; {extra} }}
{selector}:hover {{ background: {st(block, 'hover', 'bg')}; border-color: {st(block, 'hover', 'border')}; color: {st(block, 'hover', 'text')}; }}
{selector}:pressed {{ background: {st(block, 'pressed', 'bg')}; border-color: {st(block, 'pressed', 'border')}; color: {st(block, 'pressed', 'text')}; }}
{selector}:disabled {{ background: {st(block, 'disabled', 'bg')}; border-color: {st(block, 'disabled', 'border')}; color: {st(block, 'disabled', 'text')}; }}
{selector}[busy="true"] {{ background: {st(block, 'busy', 'bg')}; border-color: {st(block, 'busy', 'border')}; color: {st(block, 'busy', 'text')}; }}
{selector}[kbFocus="true"] {{ border: {ring}px solid {st(block, 'focus', 'ring')}; padding: 0 {pad - (ring - b)}px; {box(ctl, ring)} }}"""

    families = ", ".join(f'"{name}"' for name in t["font"]["family"])
    row_rule = W["row"]["rule"] != "transparent"
    section_rule = W["section"]["rulePlace"]
    section_h = size["section"] + 6  # the height of a section heading's own line
    handle_edge = S["sliderHandleBorder"]
    handle_w, handle_h, track = S["sliderHandleW"], S["sliderHandleH"], S["sliderTrack"]
    round_track = rad("handle", track)
    item_h = ctl - 4
    chevron = pad + 16  # the width kept free for the chevron at the right of a dropdown

    def handle(state, focused=False):
        edge = ring if focused else handle_edge
        outline = "focus" if focused else widget("slider", state, "handleBorder", t)
        return (f"background: {st('slider', state, 'handle')}; border: {edge}px solid {c(outline)}; "
                f"width: {handle_w - 2 * edge}px; height: {handle_h - 2 * edge}px; "
                f"margin: {-(handle_h - track) // 2}px 0; border-radius: {rad('handle', min(handle_w, handle_h))}px;")

    sheet = f"""
/* base */
QWidget {{ font-family: {families}; font-size: {size['body']}px; color: {c('text')}; }}
QMainWindow, QDialog, QWidget#mainArea {{ background: {c('bg')}; }}
QLabel {{ background: transparent; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QWidget#tabPage, QWidget#displayControls, QWidget#previewRail {{ background: transparent; }}

/* window chrome */
QFrame#topBar {{ background: {c(W['topBar']['bg'])}; border: none; border-bottom: {b}px solid {c(W['topBar']['border'])}; }}
QLabel#appName {{ color: {c(W['topBar']['text'])}; font-size: {size['title'] - 1}px; font-weight: {weight['medium']}; }}
QLabel#profileLabel {{ color: {c(W['topBar']['label'])}; font-size: {size['label']}px; }}
QFrame#sidebar {{ background: {c(W['sidebar']['bg'])}; border: none; border-right: {b}px solid {c(W['sidebar']['border'])};
    min-width: {S['sidebar'] - b}px; max-width: {S['sidebar'] - b}px; }}
QLabel#themeCaption, QLabel#sideCaption {{ color: {c('textMuted')}; font-size: {size['caption']}px; }}
QPushButton#windowBtn, QPushButton#closeBtn {{ background: {st('windowButton', 'default', 'bg')}; border: none; border-radius: 0;
    padding: 0; {box(S['topBar'] - b, 0)} }}
QPushButton#windowBtn:hover {{ background: {st('windowButton', 'hover', 'bg')}; }}
QPushButton#windowBtn:pressed {{ background: {st('windowButton', 'pressed', 'bg')}; }}
QPushButton#closeBtn:hover {{ background: {st('windowButton', 'closeHover', 'bg')}; }}
QPushButton#closeBtn:pressed {{ background: {st('windowButton', 'closePressed', 'bg')}; }}
QPushButton#sidebarBtn {{ background: {st('nav', 'default', 'bg')}; border: {b}px solid {st('nav', 'default', 'border')};
    border-radius: {rad('control', S['navItem'])}px; text-align: left; padding: 0 {pad}px; {box(S['navItem'])}
    color: {st('nav', 'default', 'text')}; font-weight: {weight[widget('nav', 'default', 'weight', t)]}; }}
QPushButton#sidebarBtn:hover {{ background: {st('nav', 'hover', 'bg')}; border-color: {st('nav', 'hover', 'border')}; color: {st('nav', 'hover', 'text')}; }}
QPushButton#sidebarBtn:checked {{ background: {st('nav', 'selected', 'bg')}; border-color: {st('nav', 'selected', 'border')};
    color: {st('nav', 'selected', 'text')}; font-weight: {weight[widget('nav', 'selected', 'weight', t)]}; }}
QPushButton#sidebarBtn[kbFocus="true"] {{ border: {ring}px solid {st('nav', 'focus', 'ring')}; padding: 0 {pad - (ring - b)}px; {box(S['navItem'], ring)} }}
QLabel#sectionTitle {{ font-size: {size['page']}px; font-weight: {weight['bold']}; }}
QFrame#titleRule {{ background: {c(W['titleRow']['rule'])}; border: none; margin: 0 {P['page']}px; min-height: {b}px; max-height: {b}px; }}

/* cards, rows, badges, section headings */
QGroupBox#card, QFrame#card {{ background: {st('card', 'default', 'bg')}; border: {b}px {widget('card', 'default', 'borderStyle', t)} {st('card', 'default', 'border')};
    border-radius: {R['card']}px; margin-top: 0; padding: 0; }}
QGroupBox#card[state="notDetected"], QFrame#card[state="notDetected"] {{ background: {st('card', 'notDetected', 'bg')};
    border: {b}px {widget('card', 'notDetected', 'borderStyle', t)} {st('card', 'notDetected', 'border')}; }}
QGroupBox#card[state="error"], QFrame#card[state="error"] {{ background: {st('card', 'error', 'bg')};
    border: {b}px {widget('card', 'error', 'borderStyle', t)} {st('card', 'error', 'border')}; }}
QGroupBox#card[state="notDetected"] QLabel#deviceTitle {{ color: {st('card', 'notDetected', 'title')}; }}
QFrame#fanRow {{ background: {'transparent' if row_rule else c(W['row']['bg'])};
    border: {'none' if row_rule else f"{b}px solid {c(W['row']['border'])}"};
    {f"border-top: {b}px solid {c(W['row']['rule'])};" if row_rule else ""}
    border-radius: {0 if row_rule else rad('row', S['row'])}px; min-height: {S['row'] - (b if row_rule else 2 * b)}px; }}
QFrame#fanRow QLabel#label {{ color: {c(W['row']['caption'])}; }}
QFrame#fanRow QLabel#rowName {{ color: {c(W['row']['label'])}; }}
QFrame#deviceBadge {{ background: {st('badge', 'default', 'bg')}; border: {b}px solid {st('badge', 'default', 'border')};
    border-radius: {rad('badge', S['badge'])}px; }}
QFrame#deviceBadge[state="inactive"] {{ background: {st('badge', 'inactive', 'bg')}; border-color: {st('badge', 'inactive', 'border')}; }}
QGroupBox#flatSection {{ background: transparent; border: none; margin-top: {section_h + 4}px; padding-top: 2px;
    font-size: {size['section']}px; font-weight: {weight['medium']}; }}
QGroupBox#flatSection::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 0; padding: 0;
    color: {c(W['section']['text'])}; }}
{f"QGroupBox#flatSection {{ border-top: {b}px solid {c(W['section']['rule'])}; padding-top: 8px; }}" if section_rule == 'below' else ""}
{f'''QGroupBox#flatSection {{ border-top: {b}px solid {c(W['section']['rule'])}; margin-top: {section_h // 2 + 4}px; padding-top: {section_h // 2 + 4}px; }}
QGroupBox#flatSection::title {{ background: {st('card', 'default', 'bg')}; padding-right: {P['controlGap']}px; }}''' if section_rule == 'beside' else ""}

/* text by use (SPEC 2.3) */
QLabel#deviceTitle {{ color: {st('card', 'default', 'title')}; font-size: {size['title']}px; font-weight: {weight['bold']}; }}
QLabel#deviceSubtitle, QLabel#cardNote {{ color: {st('card', 'default', 'subtitle')}; font-size: {size['label']}px; }}
QLabel#helper, QLabel#cardHeader {{ color: {c('textMuted')}; font-size: {size['caption']}px; }}
QLabel#label {{ color: {c('textMuted')}; }}
QLabel#bigNumber {{ font-size: {size['value']}px; font-weight: {weight['bold']}; }}
QLabel#displayValue {{ font-size: {size['display']}px; font-weight: {weight['bold']}; }}
QLabel#reading {{ font-size: {size['title']}px; font-weight: {weight['bold']}; }}

/* status chips (the labels named statusOk, statusWarn, statusErr are the success, warning and danger chips) */
QLabel#statusOk, QLabel#statusWarn, QLabel#statusErr, QLabel#brightnessChip, QLabel#chipNeutral {{
    border-radius: {rad('chip', S['chip'])}px; padding: 0 10px; {box(S['chip'])}
    font-size: {size['label']}px; font-weight: {weight['medium']}; }}
QLabel#statusOk {{ color: {st('chip', 'success', 'text')}; background: {st('chip', 'success', 'bg')}; border: {b}px solid {st('chip', 'success', 'border')}; }}
QLabel#statusWarn {{ color: {st('chip', 'warning', 'text')}; background: {st('chip', 'warning', 'bg')}; border: {b}px solid {st('chip', 'warning', 'border')}; }}
QLabel#statusErr {{ color: {st('chip', 'danger', 'text')}; background: {st('chip', 'danger', 'bg')}; border: {b}px solid {st('chip', 'danger', 'border')}; }}
QLabel#brightnessChip {{ color: {st('chip', 'info', 'text')}; background: {st('chip', 'info', 'bg')}; border: {b}px solid {st('chip', 'info', 'border')}; }}
QLabel#chipNeutral {{ color: {st('chip', 'neutral', 'text')}; background: {st('chip', 'neutral', 'bg')}; border: {b}px solid {st('chip', 'neutral', 'border')}; }}

/* live sensor tiles (SPEC 5.4) */
QFrame#sensorTile {{ background: {st('sensor', 'normal', 'bg')}; border: none; border-radius: {R['row']}px; }}
QFrame#sensorTile QLabel#sensorLabel {{ color: {st('sensor', 'normal', 'label')}; font-size: {size['label']}px; }}
QFrame#sensorTile QLabel#displayValue {{ color: {st('sensor', 'normal', 'value')}; font-size: {size['display']}px; font-weight: {weight['bold']}; }}
QFrame#sensorTile QLabel#sensorWord {{ font-size: {size['label']}px; font-weight: {weight['medium']}; }}
QFrame#sensorTile[state="warm"] {{ background: {st('sensor', 'warm', 'bg')}; }}
QFrame#sensorTile[state="warm"] QLabel#sensorLabel {{ color: {st('sensor', 'warm', 'label')}; }}
QFrame#sensorTile[state="warm"] QLabel#displayValue {{ color: {st('sensor', 'warm', 'value')}; }}
QFrame#sensorTile[state="warm"] QLabel#sensorWord {{ color: {st('sensor', 'warm', 'value')}; }}
QFrame#sensorTile[state="hot"] {{ background: {st('sensor', 'hot', 'bg')}; }}
QFrame#sensorTile[state="hot"] QLabel#sensorLabel {{ color: {st('sensor', 'hot', 'label')}; }}
QFrame#sensorTile[state="hot"] QLabel#displayValue {{ color: {st('sensor', 'hot', 'value')}; }}
QFrame#sensorTile[state="hot"] QLabel#sensorWord {{ color: {st('sensor', 'hot', 'value')}; }}
QFrame#sensorTile[state="noReading"] {{ background: {st('sensor', 'noReading', 'bg')}; }}
QFrame#sensorTile[state="noReading"] QLabel#sensorLabel {{ color: {st('sensor', 'noReading', 'label')}; }}
QFrame#sensorTile[state="noReading"] QLabel#displayValue {{ color: {st('sensor', 'noReading', 'value')}; }}
QFrame#sensorTile[state="noReading"] QLabel#sensorWord {{ color: {st('sensor', 'noReading', 'label')}; }}

/* buttons */
{button('QPushButton', 'button', rad('control', ctl))}
{button('QPushButton#applyPending', 'button', rad('primary', ctl), f"font-weight: {weight['bold']};")}
QPushButton#applyPending[mode="pending"] {{ background: {st('buttonPrimary', 'default', 'bg')}; border-color: {st('buttonPrimary', 'default', 'border')}; color: {st('buttonPrimary', 'default', 'text')}; }}
QPushButton#applyPending[mode="pending"]:hover {{ background: {st('buttonPrimary', 'hover', 'bg')}; border-color: {st('buttonPrimary', 'hover', 'border')}; color: {st('buttonPrimary', 'hover', 'text')}; }}
QPushButton#applyPending[mode="pending"]:pressed {{ background: {st('buttonPrimary', 'pressed', 'bg')}; border-color: {st('buttonPrimary', 'pressed', 'border')}; color: {st('buttonPrimary', 'pressed', 'text')}; }}
QPushButton#applyPending[mode="busy"], QPushButton#applyPending[mode="busy"]:disabled {{ background: {st('buttonPrimary', 'busy', 'bg')}; border-color: {st('buttonPrimary', 'busy', 'border')}; color: {st('buttonPrimary', 'busy', 'text')}; }}
QPushButton#applyPending[kbFocus="true"] {{ border-color: {st('buttonPrimary', 'focus', 'ring')}; }}
QPushButton#resetPending, QPushButton#textBtn {{ background: transparent; border: none; padding: 0 4px; color: {st('buttonText', 'default', 'text')};
    text-decoration: {'underline' if widget('buttonText', 'default', 'underline', t) else 'none'}; }}
QPushButton#resetPending:hover, QPushButton#textBtn:hover {{ background: transparent; color: {st('buttonText', 'hover', 'text')};
    text-decoration: {'underline' if widget('buttonText', 'hover', 'underline', t) else 'none'}; }}
QPushButton#resetPending:pressed, QPushButton#textBtn:pressed {{ background: transparent; color: {st('buttonText', 'pressed', 'text')};
    text-decoration: {'underline' if widget('buttonText', 'pressed', 'underline', t) else 'none'}; }}
QPushButton#resetPending:disabled, QPushButton#textBtn:disabled {{ background: transparent; color: {st('buttonText', 'disabled', 'text')}; }}
QPushButton#resetPending[kbFocus="true"], QPushButton#textBtn[kbFocus="true"] {{ border: {ring}px solid {st('buttonText', 'focus', 'ring')}; padding: 0 {4 - ring}px; }}

/* dropdowns and their lists */
QComboBox, QToolButton#dropdown {{ background: {st('input', 'default', 'bg')}; border: {b}px solid {st('input', 'default', 'border')};
    border-radius: {rad('control', ctl)}px; padding: 0 {chevron}px 0 {pad}px; {box(ctl)} color: {st('input', 'default', 'text')}; }}
QToolButton#dropdown {{ text-align: left; }}
QComboBox:hover, QToolButton#dropdown:hover {{ background: {st('input', 'hover', 'bg')}; border-color: {st('input', 'hover', 'border')}; }}
QComboBox:on, QToolButton#dropdown:pressed {{ background: {st('input', 'open', 'bg')}; border-color: {st('input', 'open', 'border')}; }}
QComboBox:disabled, QToolButton#dropdown:disabled {{ background: {st('input', 'disabled', 'bg')}; border-color: {st('input', 'disabled', 'border')}; color: {st('input', 'disabled', 'text')}; }}
QComboBox[kbFocus="true"], QToolButton#dropdown[kbFocus="true"] {{ border: {ring}px solid {st('input', 'focus', 'ring')};
    padding: 0 {chevron - (ring - b)}px 0 {pad - (ring - b)}px; {box(ctl, ring)} }}
QComboBox::drop-down {{ border: none; width: {chevron}px; subcontrol-origin: border; subcontrol-position: center right; }}
QComboBox::down-arrow {{ image: url({img['chevron-default']}); width: 16px; height: 16px; }}
QComboBox::down-arrow:hover, QComboBox::down-arrow:on {{ image: url({img['chevron-hover']}); }}
QComboBox::down-arrow:disabled {{ image: url({img['chevron-disabled']}); }}
QComboBox QAbstractItemView, QFrame#facePopup {{ background: {c(W['popup']['bg'])}; border: {b}px solid {c(W['popup']['border'])};
    border-radius: {R['popup']}px; padding: 4px; outline: 0; }}
QComboBox QAbstractItemView::item {{ min-height: {item_h}px; padding: 0 8px; border-radius: {max(0, R['control'] - 2)}px;
    color: {st('popupRow', 'default', 'text')}; background: {st('popupRow', 'default', 'bg')}; }}
QComboBox QAbstractItemView::item:selected {{ background: {st('popupRow', 'hover', 'bg')}; color: {st('popupRow', 'hover', 'text')}; }}
QComboBox QAbstractItemView::item:disabled {{ color: {st('popupRow', 'disabled', 'text')}; }}
QPushButton#popupRow {{ background: {st('popupRow', 'default', 'bg')}; border: none; border-radius: {max(0, R['control'] - 2)}px;
    color: {st('popupRow', 'default', 'text')}; text-align: left; padding: 0 8px; min-height: {item_h}px; max-height: {item_h}px; font-size: {size['body']}px; }}
QPushButton#popupRow:hover {{ background: {st('popupRow', 'hover', 'bg')}; }}
QPushButton#popupRow:checked, QPushButton#popupRow:checked:hover {{ background: {st('popupRow', 'selected', 'bg')}; color: {st('popupRow', 'selected', 'text')}; font-weight: {weight['bold']}; }}
QPushButton#popupRow:disabled {{ background: transparent; color: {st('popupRow', 'disabled', 'text')}; }}
QLineEdit, QSpinBox {{ background: {st('input', 'default', 'bg')}; border: {b}px solid {st('input', 'default', 'border')};
    border-radius: {rad('control', ctl)}px; padding: 0 {P['controlGap']}px; min-height: {ctl - 2 * b}px; color: {st('input', 'default', 'text')}; }}

/* sliders and switches */
QSlider:horizontal {{ background: transparent; min-height: {max(handle_h, 16) + 8}px; }}
QSlider::groove:horizontal {{ background: transparent; height: {track}px; }}
QSlider::sub-page:horizontal {{ background: {st('slider', 'default', 'fill')}; border-radius: {round_track}px; }}
QSlider::add-page:horizontal {{ background: {st('slider', 'default', 'track')}; border-radius: {round_track}px; }}
QSlider::handle:horizontal {{ {handle('default')} }}
QSlider::handle:horizontal:hover {{ {handle('hover')} }}
QSlider::handle:horizontal:pressed {{ {handle('pressed')} }}
QSlider::sub-page:horizontal:disabled {{ background: {st('slider', 'disabled', 'fill')}; }}
QSlider::add-page:horizontal:disabled {{ background: {st('slider', 'disabled', 'track')}; }}
QSlider::handle:horizontal:disabled {{ {handle('disabled')} }}
QSlider[kbFocus="true"]::handle:horizontal {{ {handle('default', focused=True)} }}
QCheckBox {{ spacing: {P['controlGap']}px; background: transparent; }}
QCheckBox::indicator {{ width: {S['switchW']}px; height: {S['switchH']}px; image: url({img['switch-off']}); }}
QCheckBox::indicator:checked {{ image: url({img['switch-on']}); }}
QCheckBox::indicator:disabled {{ image: url({img['switch-disabled']}); }}
QCheckBox[kbFocus="true"]::indicator {{ image: url({img['switch-off-focus']}); }}
QCheckBox[kbFocus="true"]::indicator:checked {{ image: url({img['switch-on-focus']}); }}

/* small parts */
QToolTip {{ background: {c(W['tooltip']['bg'])}; border: {b}px solid {c(W['tooltip']['border'])}; color: {c(W['tooltip']['text'])}; padding: 6px; }}
QScrollBar:vertical {{ background: {c(W['scrollbar']['track'])}; width: 6px; margin: 0; border: none; }}
QScrollBar:horizontal {{ background: {c(W['scrollbar']['track'])}; height: 6px; margin: 0; border: none; }}
QScrollBar::handle {{ background: {c(W['scrollbar']['thumb'])}; border-radius: {rad('handle', 6)}px; min-height: 24px; min-width: 24px; }}
QScrollBar::handle:hover {{ background: {c(W['scrollbar']['thumbHover'])}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QMenu {{ background: {c(W['popup']['bg'])}; border: {b}px solid {c(W['popup']['border'])}; padding: 4px; }}
QMenu::item {{ padding: 6px 16px; color: {st('popupRow', 'default', 'text')}; }}
QMenu::item:selected {{ background: {st('popupRow', 'hover', 'bg')}; }}
"""
    return sheet
