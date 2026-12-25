# SPDX-License-Identifier: GPL-3.0-or-later
"""The Celsius or Fahrenheit switch (2026-12-23). It took the place of "Show the HH mark on the display".

One switch for every temperature the user is shown: the pump glass, the sensor tiles, the Fans page and
the one face name that carries a range. Only what is shown converts; readings, easing, thresholds,
gauges and everything saved stay in Celsius. Hermetic: every device call is a stand-in and the config
is a private file, as in test_fixlist_1216.
"""
import inspect
import json
import math
import re
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image
from PySide6.QtWidgets import QCheckBox

from hardware_hub import config, lcd_render
from hardware_hub import nzxt_display_tab as display
from test_fixlist_1216 import _on_disk, _seen, display_tab, reopened, whole_window

# The sizes some checks below name are those of the typeface the developer's glass is drawn in: their own, in
# the app's local fonts folder (the app ships none, licence review item 2). Without it the faces are drawn in
# a free font: every text must still stand clear, but its sizes are that font's, and those checks
# are left out.
REFERENCE_FONTS = config.DIR / "fonts"
REFERENCE = all((REFERENCE_FONTS / name).is_file() for name in ("bold.otf", "regular.otf"))


@pytest.fixture(autouse=True)
def glass_typeface(monkeypatch):
    if REFERENCE:
        monkeypatch.setattr(lcd_render, "LOCAL_FONTS", REFERENCE_FONTS)

SWITCH = "Show temperatures in Fahrenheit"
NOW = datetime(2026, 12, 23, 10, 10, 30)  # the clock faces draw the time: hold it still
DEGREES = r"\d+°F?"  # a temperature as the glass writes it: "45°" or "113°F"


# ---------------------------------------------------------------------------
# Conversion and rounding
# ---------------------------------------------------------------------------
def test_a_reading_is_converted_only_for_show_and_rounded_to_a_whole_degree():
    assert [lcd_render.shown_temp(celsius, "f") for celsius in (0, 100, -40)] == [32, 212, -40]
    assert lcd_render.shown_temp(37.0, "f") == pytest.approx(98.6)
    assert lcd_render.shown_temp(45.9, "c") == lcd_render.shown_temp(45.9) == 45.9
    # On the glass Celsius is written as it always was: cut to a whole degree, a bare degree sign.
    assert [lcd_render._temp_text(celsius) for celsius in (45.0, 45.9, 100.0)] == ["45°", "45°", "100°"]
    # Fahrenheit is worked from the reading itself, not from the cut Celsius number, to the nearest degree.
    assert [lcd_render._temp_text(celsius, "f") for celsius in (45.0, 45.9, 37.0, 37.2, 37.8, 26.3, 100.0)] == [
        "113°F", "115°F", "99°F", "99°F", "100°F", "79°F", "212°F"]
    assert (lcd_render.unit_mark("c"), lcd_render.unit_mark("f")) == ("°C", "°F")
    # Anything that is not "f" is Celsius: a missing or broken setting can never show a wrong unit.
    assert lcd_render._temp_text(45.9, None) == "45°" and lcd_render.unit_mark(None) == "°C"
    assert lcd_render.shown_temp(45.9, "F") == 45.9
    # The one face name that carries temperatures: the CPU gauge's range.
    assert display.gauge_name() == display.MODES["gauge"][0] == "Temp Gauge — CPU (30–95°C)"
    assert display.gauge_name("f") == "Temp Gauge — CPU (86–203°F)"


# ---------------------------------------------------------------------------
# The switch: at once, saved, remembered, not an edit
# ---------------------------------------------------------------------------
def _tiles(tab):
    return {key: label.text() for key, label in tab._sensor_values.items()}


def _fans(tab):
    return {name: f"{label.text()} {label.unit.text()}" for name, label in (("coolant", tab.coolant_label), ("gpu", tab.gpu_temp_label))}


def test_the_switch_shows_fahrenheit_at_once_saves_it_and_touches_no_device():
    with whole_window() as w:
        window, tab, fans = w.window, w.window.display_tab, w.window.fans_tab
        switch = tab.unit_check
        assert isinstance(switch, QCheckBox) and switch.text() == SWITCH  # a switch like the one it replaces
        assert not switch.isChecked() and window.changes.applied["temp_unit"] == "c"  # Celsius until he says otherwise
        tab._refresh()
        fans._refresh()
        assert _tiles(tab) == {"cpu": "45 °C", "liquid": "35 °C", "gpu": "51 °C", "load": "20 %"}
        assert _fans(fans) == {"coolant": "35.0 °C", "gpu": "50 °C"}
        names = lambda: [tab.mode_combo.itemText(tab.mode_combo.findData("gauge")), tab.face_checks["gauge"].text()]
        assert names() == ["Temp Gauge — CPU (30–95°C)"] * 2
        assert not [text for text in _seen(window) if "°F" in text]  # every text and tooltip of the window, walked
        before = _on_disk()
        w.calls.clear()

        switch.setChecked(True)  # no Apply, no restart
        assert _tiles(tab) == {"cpu": "113 °F", "liquid": "95 °F", "gpu": "124 °F", "load": "20 %"}
        assert _fans(fans) == {"coolant": "95.0 °F", "gpu": "122 °F"}  # the Fans page too, without waiting for its clock
        assert names() == ["Temp Gauge — CPU (86–203°F)"] * 2
        assert tab.face_checks["gauge"].accessibleName() == "Carousel face Temp Gauge — CPU (86–203°F)"
        assert not [text for text in _seen(window) if "°C" in text]  # nothing he can read is left in Celsius
        after = _on_disk()
        assert after.pop("temp_unit") == "f"
        assert after == {key: value for key, value in before.items() if key != "temp_unit"}  # nothing else was written
        assert not window.changes.pending and not window.reset_btn.isVisible()  # the unit is not an edit
        assert w.calls == []  # and choosing it asked no device for anything
        tab._push_live()  # the glass follows with the next picture drawn for it, the way every frame goes out
        assert w.names() == ["set_lcd_sensor_frame"]

        switch.setChecked(False)  # and back
        assert _tiles(tab)["cpu"] == "45 °C" and _fans(fans)["coolant"] == "35.0 °C" and names()[0].endswith("(30–95°C)")
        assert _on_disk()["temp_unit"] == "c"
        # The gauge face's subtitle is its name: it follows too.
        tab.mode_combo.setCurrentIndex(tab.mode_combo.findData("gauge"))
        assert tab.mode_subtitle.text() == "Temp Gauge — CPU (30–95°C)"
        switch.setChecked(True)
        assert tab.mode_subtitle.text() == "Temp Gauge — CPU (86–203°F)"


def test_the_unit_is_remembered_and_anything_else_in_the_file_means_celsius():
    assert config.DEFAULT["temp_unit"] == "c"
    with whole_window() as w:
        w.window.display_tab.unit_check.setChecked(True)
        saved = _on_disk()
        with reopened(w.app) as window:  # as after closing and opening the app
            tab = window.display_tab
            assert tab.unit_check.isChecked() and window.changes.applied["temp_unit"] == "f"
            assert _fans(window.fans_tab) == {"coolant": "— °F", "gpu": "— °F"}  # right before its first reading
            tab._refresh()
            assert _tiles(tab)["cpu"] == "113 °F"
            assert tab.mode_combo.itemText(tab.mode_combo.findData("gauge")) == "Temp Gauge — CPU (86–203°F)"
        for nonsense in ("k", "F", "fahrenheit", None, 7, True, ["f"], {"unit": "f"}):
            config.FILE.write_text(json.dumps({**saved, "temp_unit": nonsense}))
            assert config.load()["temp_unit"] == "c", nonsense
        with reopened(w.app) as window:
            assert not window.display_tab.unit_check.isChecked()
            window.display_tab._refresh()
            assert _tiles(window.display_tab)["cpu"] == "45 °C"
        config.FILE.write_text(json.dumps({key: value for key, value in saved.items() if key != "temp_unit"}))
        assert config.load()["temp_unit"] == "c"  # a file from before the switch existed, as the developer's is today


def test_the_unit_stays_through_apply_and_undo_and_is_no_part_of_a_profile():
    with whole_window() as w:
        window, tab = w.window, w.window.display_tab
        tab.thickness_slider.setValue(90)  # an edit is waiting ...
        tab.unit_check.setChecked(True)  # ... when the unit is chosen
        assert set(window.changes.pending) == {"display.thickness"}  # the unit did not join the edits
        assert _on_disk()["nzxt_display"]["thickness"] == 76  # and saving it saved nothing that waits for Apply
        window.apply_changes()
        assert not window.changes.pending
        assert (_on_disk()["temp_unit"], _on_disk()["nzxt_display"]["thickness"]) == ("f", 90)  # the Apply's own save kept it
        tab.thickness_slider.setValue(60)
        window.discard_changes()  # Undo edits: the thickness goes back, the unit stays
        assert tab.thickness_slider.value() == 90 and tab.unit_check.isChecked() and _on_disk()["temp_unit"] == "f"
        window.profile_combo.setCurrentText("Balanced")  # a profile brings fans and lights, never a unit
        window.apply_changes()
        assert tab.unit_check.isChecked() and _on_disk()["temp_unit"] == "f"
        assert "temp_unit" not in json.dumps(_on_disk().get("lighting_profiles", {}))


# ---------------------------------------------------------------------------
# Both units on every face of the glass
# ---------------------------------------------------------------------------
def _faces(cpu, gpu, liquid, load, unit, thickness=76):
    """Every face that shows a temperature, called as the display tab calls it (_render_frame)."""
    r = lcd_render
    thermal = r.gradient_stops("thermal")
    ring = {"thickness": thickness, "unit": unit}
    c, g, q, u = ("cpu_temp", cpu), ("gpu_temp", gpu), ("liquid", liquid), ("gpu_load", load)
    return {
        "base": lambda: r.render_liquid_ring(liquid, label="LIQUID", metric_key="liquid", ring_gradient=thermal, **ring),
        "base, GPU temp": lambda: r.render_liquid_ring(gpu, label="GPU TEMP", metric_key="gpu_temp", ring_gradient=thermal, **ring),
        "gauge": lambda: r.render_liquid_ring(cpu, label="CPU", warn=75, crit=88, temp_min=30, temp_max=95,
                                              ring_gradient=thermal, **ring),
        "dual": lambda: r.render_cam_dual(0, 0, gradient=thermal, metrics=[c, g], **ring),
        "triple": lambda: r.render_cam_triple(0, 0, 0, gradient=thermal, metrics=[g, c, q], **ring),
        "triple, the developer's": lambda: r.render_cam_triple(0, 0, 0, gradient=thermal, metrics=[g, c, u], **ring),
        "square": lambda: r.render_square(liquid, gradient=thermal, **ring),
        "dual bar": lambda: r.render_dual_bar(cpu, gpu, gradient=thermal, **ring),
        "clock analog": lambda: r.render_clock("clock_analog", cpu, gpu, liquid, now=NOW, gradient=thermal, unit=unit),
        "clock digital": lambda: r.render_clock("clock_digital", cpu, gpu, liquid, now=NOW, gradient=thermal, unit=unit),
        "clock gradient": lambda: r.render_clock("clock_gradient", cpu, gpu, liquid, is12=True, now=NOW, gradient=thermal, unit=unit),
        "legacy 1": lambda: r.render_legacy_metrics([c], gradient=thermal, unit=unit),
        "legacy 2": lambda: r.render_legacy_metrics([c, g], gradient=thermal, unit=unit),
        "legacy 3": lambda: r.render_legacy_metrics([c, g, q], gradient=thermal, unit=unit),
        "legacy 4": lambda: r.render_legacy_metrics([c, g, q, u], gradient=thermal, unit=unit),
        "legacy 3, other order": lambda: r.render_legacy_metrics([q, g, c], gradient=thermal, unit=unit),
        "legacy 4, other order": lambda: r.render_legacy_metrics([g, c, u, q], gradient=thermal, unit=unit),
    }


@contextmanager
def _drawn():
    """Every text the renderer draws from here on: (text, its box on the glass, the font's size, its colour)."""
    notes, write = [], lcd_render._center_text

    def note(draw, pos, text, font, fill):
        notes.append((text, draw.textbbox(pos, text, font=font, anchor="mm"), font.size, fill))
        return write(draw, pos, text, font, fill)

    with patch.object(lcd_render, "_center_text", side_effect=note):
        yield notes


def _look(render):
    """(what was written, the picture without anything written on it)."""
    with _drawn() as notes:
        render()
    with patch.object(lcd_render, "_center_text"):
        with Image.open(render()) as picture:
            bare = picture.convert("RGB")
    return notes, bare


def _misfits(face, notes, bare):
    """Where a text is cut by the round glass, lies over something else drawn, or meets another text."""
    found = []
    for index, (text, box, _size, _fill) in enumerate(notes):
        whole = (math.floor(box[0]), math.floor(box[1]), math.ceil(box[2]), math.ceil(box[3]))
        reach = max(math.hypot(x - 320, y - 320) for x in whole[::2] for y in whole[1::2])
        if reach > 316:
            found.append(f"{text!r} reaches {reach:.0f} px from the middle; the glass ends at 320")
        if face.startswith("clock"):  # hands and a gradient lie under a clock's texts; its footer has to stay in the dial
            if "CPU" in text and reach > 244:
                found.append(f"{text!r} reaches {reach:.0f} px from the middle; the dial's inside ends at 245")
        elif len(bare.crop(whole).getcolors(maxcolors=4096) or (1, 2)) != 1:
            found.append(f"{text!r} lies over a ring, a divider or a box")
        for other, obox, _, _ in notes[index + 1:]:
            if box[0] < obox[2] and obox[0] < box[2] and box[1] < obox[3] and obox[1] < box[3]:
                found.append(f"{text!r} and {other!r} overlap")
    return found


def test_every_face_writes_the_chosen_unit_and_changes_nothing_else(tmp_path):
    reading = (45.9, 51.4, 35.7, 20.0)
    with patch.object(lcd_render, "DEV_SHM", tmp_path):
        celsius, fahrenheit = _faces(*reading, "c"), _faces(*reading, "f")
        assert len(celsius) == 17
        for face in celsius:
            (c_notes, c_bare), (f_notes, f_bare) = _look(celsius[face]), _look(fahrenheit[face])
            c_shown = [degrees for text, *_ in c_notes for degrees in re.findall(DEGREES, text)]
            f_shown = [degrees for text, *_ in f_notes for degrees in re.findall(DEGREES, text)]
            assert c_shown and set(c_shown) <= {"45°", "51°", "35°"}, (face, c_shown)  # as the glass always wrote them
            assert len(f_shown) == len(c_shown) and set(f_shown) <= {"115°F", "125°F", "96°F"}, (face, f_shown)
            # Only the temperatures differ: the same labels, percentages and clock, in the same colours ...
            rest = lambda notes: [(re.sub(DEGREES, "T", text), fill) for text, _box, _size, fill in notes]
            assert rest(c_notes) == rest(f_notes), face
            # ... on the same picture: rings, bars, dividers and their colours are worked in Celsius.
            assert c_bare.tobytes() == f_bare.tobytes(), face
            assert not _misfits(face, c_notes, c_bare), face
    # Without a unit a face is drawn in Celsius: callers from before the switch get what they got.
    with patch.object(lcd_render, "DEV_SHM", tmp_path), _drawn() as notes:
        lcd_render.render_cam_triple(51.4, 45.9, 35.7)
        lcd_render.render_legacy_metrics([("cpu_temp", 45.9)])
    assert [text for text, *_ in notes if "°" in text] == ["45°", "51°", "35°", "45°"]


def test_three_digit_fahrenheit_fits_every_face_and_its_size_does_not_jump(tmp_path):
    values = lambda notes: [(text, size) for text, _box, size, _fill in notes if re.search(DEGREES, text)]
    with patch.object(lcd_render, "DEV_SHM", tmp_path):
        for reading in ((100.0, 100.0, 100.0, 100.0), (93.0, 101.0, 52.0, 100.0), (45.9, 51.4, 35.7, 20.0), (37.2, 37.9, 24.0, 0.0)):
            for thickness in (76, 75):  # the default, and the developer's
                for face, render in _faces(*reading, "f", thickness).items():
                    notes, bare = _look(render)
                    assert not _misfits(face, notes, bare), (face, reading, thickness)
        boiling = _faces(100.0, 100.0, 100.0, 100.0, "f")
        assert {text for face in boiling for text, _ in values(_look(boiling[face])[0])} == {
            "212°F", "CPU  212°F", "GPU  212°F", "CPU 212°F   GPU 212°F   LIQ 212°F"}
        # The ring may be set from 20 to 120 px thick. A thick one leaves little room: the value
        # gets smaller and stays off the ring, at the thinnest and the thickest and in between.
        for thickness in (20, 90, 100, 120):
            for face, render in _faces(100.0, 100.0, 100.0, 100.0, "f", thickness).items():
                notes, bare = _look(render)
                assert not _misfits(face, notes, bare), (face, thickness)
        sizes = lambda face, thickness: [size for _, size in values(_look(_faces(100.0, 100.0, 100.0, 100.0, "f", thickness)[face])[0])]
        dual, triple = sizes("dual", 76), sizes("triple", 76)
        assert dual == sizes("dual", 20) and sizes("dual", 120)[0] < sizes("dual", 100)[0] < dual[0]
        assert triple == sizes("triple", 20) and sizes("triple", 120) < triple
        assert not REFERENCE or (dual, triple) == ([63, 63], [92, 51, 51])
        # 99 and 100 °F are 37.2 and 37.8 °C, everyday readings: a value keeps its size across them.
        below, above = _faces(37.2, 37.2, 37.2, 50.0, "f"), _faces(37.8, 37.8, 37.8, 50.0, "f")
        for face in below:
            two, three = values(_look(below[face])[0]), values(_look(above[face])[0])
            assert {text[-4:] for text, _ in two} == {"99°F"} and {text[-5:] for text, _ in three} == {"100°F"}, face
            assert [size for _, size in two] == [size for _, size in three], face
        # The developer's face, in both units: Celsius at the sizes it always had, Fahrenheit a little smaller.
        mine = lambda unit: values(_look(_faces(45.9, 51.4, 35.7, 20.0, unit, 75)["triple, the developer's"])[0])
        if REFERENCE:
            assert mine("c") == [("45°", 120), ("51°", 51)]
            assert mine("f") == [("115°F", 92), ("125°F", 51)]


# ---------------------------------------------------------------------------
# Celsius at 100 and long labels: clear of every band, divider and edge of the glass
# ---------------------------------------------------------------------------
# Choices _faces does not hold: a percentage in each place, and every long label of the dual face.
CHOICES = {
    "dual": (("cpu_temp", "gpu_load"), ("gpu_load", "gpu_temp"), ("gpu_mem", "liquid"), ("liquid", "ram"), ("ram", "gpu_mem"),
             ("gpu_temp", "cpu_temp")),
    "triple": (("gpu_load", "gpu_mem", "ram"), ("cpu_temp", "gpu_load", "gpu_mem"), ("ram", "liquid", "gpu_load")),
    "legacy": (("gpu_load",), ("ram", "gpu_mem"), ("gpu_load", "gpu_mem", "ram"), ("gpu_load", "gpu_mem", "ram", "cpu_temp"),
               ("liquid", "ram", "gpu_temp", "gpu_load")),
}


def _choice(face, keys, value, unit="c", thickness=76):
    """A dual, triple or Legacy face with the readings `keys` chosen for it, each reading `value`."""
    chosen, look = [(key, value) for key in keys], {"gradient": lcd_render.gradient_stops("thermal"), "unit": unit}
    if face == "dual":
        return lambda: lcd_render.render_cam_dual(0, 0, metrics=chosen, thickness=thickness, **look)
    if face == "triple":
        return lambda: lcd_render.render_cam_triple(0, 0, 0, metrics=chosen, thickness=thickness, **look)
    return lambda: lcd_render.render_legacy_metrics(chosen, **look)


def _numbers(render):
    """The size of every number a face writes, in the order it writes them."""
    return [size for text, _box, size, _fill in _look(render)[0] if re.search(r"\d", text)]


def test_celsius_at_100_stands_clear_on_every_face_and_below_100_is_drawn_as_before(tmp_path):
    """"100°" and "100%" are the widest texts a Celsius face writes. They lay over the band of the
    dual face (at the default ring already) and of the triple face (over 107 px), crossed the divider
    and the edge of the glass on the Legacy faces, and met a second "100%" beside them."""
    with patch.object(lcd_render, "DEV_SHM", tmp_path):
        for thickness in (76, 75, 20, 90, 108, 120):  # the default, the developer's, the thinnest, thick ones
            faces = {name: render for name, render in _faces(100.0, 100.0, 100.0, 100.0, "c", thickness).items()
                     if thickness == 76 or not name.startswith(("clock", "legacy"))}  # those have no ring
            faces.update({f"{face} {keys}": _choice(face, keys, 100.0, "c", thickness)
                          for face in CHOICES for keys in CHOICES[face] if thickness == 76 or face != "legacy"})
            for name, render in faces.items():
                notes, bare = _look(render)
                assert not _misfits(name, notes, bare), (name, thickness)
        # It gives way by getting smaller, and by how many digits it has, never by which ones.
        assert _numbers(_choice("dual", ("cpu_temp", "gpu_load"), 100.0)) == [79, 73]  # "100°" stood clear of the default ring
        assert _numbers(_choice("triple", ("gpu_temp", "cpu_temp", "liquid"), 100.0, thickness=120))[0] < 120
        cells = lambda count: [round(cell[2] * lcd_render.CANVAS) for cell in lcd_render.LAYOUT[count]]
        four = _numbers(_choice("legacy", ("cpu_temp", "gpu_temp", "liquid", "gpu_load"), 100.0))
        assert all(size <= cell for size, cell in zip(four, cells(4))) and four != cells(4)  # they had to give way
        for face, keys, thickness in (("dual", ("cpu_temp", "gpu_temp"), 100), ("triple", ("gpu_temp", "cpu_temp", "liquid"), 115),
                                      ("legacy", ("cpu_temp", "gpu_temp", "liquid"), 76)):
            assert len({tuple(_numbers(_choice(face, keys, value, "c", thickness))) for value in (100.0, 108.0, 111.0, 117.0)}) == 1, face
        # Below 100 every number has the size it always had, however thick the ring: the glass
        # looks as it did. Only three digits give way.
        for value in (45.9, 99.9):
            for thickness in (20, 76, 120):
                assert _numbers(_choice("dual", ("cpu_temp", "gpu_load"), value, "c", thickness)) == [79, 79]
                assert _numbers(_choice("triple", ("gpu_temp", "cpu_temp", "gpu_load"), value, "c", thickness)) == [120, 51, 51]
            for keys in (("cpu_temp",), ("cpu_temp", "gpu_temp"), ("cpu_temp", "gpu_temp", "liquid"),
                         ("cpu_temp", "gpu_temp", "liquid", "gpu_load")):
                assert _numbers(_choice("legacy", keys, value)) == cells(len(keys))  # each its cell's size (LAYOUT)


def test_a_long_label_on_the_dual_face_stays_off_the_band_in_both_units(tmp_path):
    """Only "CPU" and "GPU" are short enough for 34 px beside a ring of any thickness. "GPU TEMP",
    "GPU LOAD", "GPU MEM", "LIQUID" and "MEM" lay over the band from 78, 80, 82, 103 and 116 px on.
    There each now gets smaller; where a label stood clear it is drawn as it always was."""
    with patch.object(lcd_render, "DEV_SHM", tmp_path):
        for unit in ("c", "f"):
            for keys in CHOICES["dual"]:
                for thickness in (76, 77, 78, 80, 82, 90, 103, 116, 120):
                    notes, bare = _look(_choice("dual", keys, 45.9, unit, thickness))
                    labels = {text: size for text, _box, size, _fill in notes if not re.search(r"\d", text)}
                    assert len(labels) == 2, keys
                    # (a Celsius number below 100 still lies over a ring this thick: not a label's doing)
                    touching = [found for found in _misfits("dual", notes, bare) if any(repr(text) in found for text in labels)]
                    assert not touching, (keys, unit, thickness)
                    assert not REFERENCE or thickness > 77 or set(labels.values()) == {34}, (keys, unit, thickness)
                    assert not REFERENCE or labels.get("CPU", 34) == 34  # a short one never has to give way
                    if thickness == 120 and REFERENCE:
                        assert all(12 <= size < 34 for text, size in labels.items() if text != "CPU"), labels


# ---------------------------------------------------------------------------
# What is worked in Celsius stays in Celsius
# ---------------------------------------------------------------------------
def test_levels_bars_and_gauge_ranges_are_the_same_in_both_units():
    assert lcd_render.THRESHOLDS == {"cpu": (75, 88), "gpu": (85, 100), "liquid": (42, 50)}
    assert {key: entry[2:] for key, entry in lcd_render.METRICS.items()} == {
        "cpu_temp": (20, 90), "gpu_temp": (20, 90), "liquid": (20, 60), "gpu_load": (0, 100), "gpu_mem": (0, 100), "ram": (0, 100)}
    with display_tab() as t:
        tiles = t.tab._sensor_tiles

        def show(fahrenheit, **readings):
            t.sensors.update(readings)
            t.tab.unit_check.setChecked(fahrenheit)
            t.tab._sensor_read_tick()
            t.tab._eased_at -= 60  # long enough for the shown value to have eased to the reading
            t.tab._refresh()
            return ({key: tile.value.text() for key, tile in tiles.items()},
                    {key: (tile.property("state"), "" if tile.word.isHidden() else tile.word.text(), tile.bar.fraction)
                     for key, tile in tiles.items()})

        for readings, c_texts, f_texts in (
                (dict(cpu_temp=74.0, liquid=41.0, gpu_temp=84.0), ("74 °C", "41 °C", "84 °C"), ("165 °F", "106 °F", "183 °F")),
                (dict(cpu_temp=75.0, liquid=42.0, gpu_temp=85.0), ("75 °C", "42 °C", "85 °C"), ("167 °F", "108 °F", "185 °F")),
                (dict(cpu_temp=88.0, liquid=50.0, gpu_temp=100.0), ("88 °C", "50 °C", "100 °C"), ("190 °F", "122 °F", "212 °F")),
                (dict(cpu_temp=0.0, liquid=0.0, gpu_temp=0.0), ("—", "—", "—"), ("—", "—", "—"))):
            (c_shown, c_levels), (f_shown, f_levels) = show(False, **readings), show(True, **readings)
            assert tuple(c_shown[key] for key in ("cpu", "liquid", "gpu")) == c_texts
            assert tuple(f_shown[key] for key in ("cpu", "liquid", "gpu")) == f_texts
            assert c_shown["load"] == f_shown["load"] == "20 %"  # a percentage is no temperature
            assert c_levels == f_levels, readings  # "Warm", "Too hot", "No reading" and the bar: no different in Fahrenheit
        assert [c_levels[key][1] for key in ("cpu", "liquid", "gpu")] == ["No reading"] * 3
        assert show(True, cpu_temp=75.0, liquid=50.0, gpu_temp=84.0)[1]["cpu"][:2] == ("warm", "Warm")
        assert tiles["liquid"].word.text() == "Too hot" and tiles["gpu"].property("state") == "normal"
        # What the tab reads and eases is Celsius whatever is shown.
        assert (t.tab._target_cpu_temp, t.tab._shown_temps["cpu_temp"]) == (75.0, pytest.approx(75.0))


def test_the_easing_goes_on_through_a_change_of_unit_without_a_jump():
    draw = display.lcd_render.render_cam_triple
    with display_tab() as t, patch.object(display.lcd_render, "render_cam_triple", wraps=draw) as drawn:
        t.app.processEvents()  # startup replay: the applied face is on the glass
        sent = lambda: (dict(drawn.call_args.kwargs["metrics"])["cpu_temp"], drawn.call_args.kwargs["unit"])
        assert sent() == (45.0, "c")
        clock = [display.time.monotonic()]
        with patch.object(display, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            t.tab._eased_temps()  # from here the tab's clock moves only when this test moves it
            t.sensors["cpu_temp"] = 85.0  # a jump, as this CPU does at idle
            t.tab._sensor_read_tick()
            handed, tiles = [], []
            for second in range(1, 7):
                clock[0] += 1.0
                if second == 4:
                    t.tab.unit_check.setChecked(True)  # in the middle of the climb
                t.tab._push_live()
                handed.append(sent())
                t.tab._show_sensors()
                tiles.append(t.tab._sensor_values["cpu"].text())
        assert [unit for _, unit in handed] == ["c", "c", "c", "f", "f", "f"]
        # The renderer is handed Celsius in both units, on one curve: the switch moves no value.
        celsius = [value for value, _ in handed]
        assert celsius == pytest.approx([85 - 40 * math.exp(-second / t.tab.EASE_TAU_S) for second in range(1, 7)])
        assert tiles == ["64 °C", "74 °C", "80 °C", "180 °F", "182 °F", "184 °F"]  # 82.2, 83.6 and 84.3 °C, converted
        assert len(set(t.frames[-6:])) == 6  # six different pictures went to the glass


# ---------------------------------------------------------------------------
# Nothing is left of the HH mark switch
# ---------------------------------------------------------------------------
def test_nothing_is_left_of_the_hh_mark_switch():
    assert not hasattr(lcd_render, "_draw_mark")  # nothing can draw the mark on the glass
    renderers = [getattr(lcd_render, name) for name in dir(lcd_render) if name.startswith("render_")]
    assert len(renderers) >= 8 and not [r.__name__ for r in renderers if "logo" in inspect.signature(r).parameters]
    assert "logo" not in config.DEFAULT["nzxt_display"]
    # An older config file still carries the key. Whatever it says, the glass shows the same picture
    # (the developer had the switch off: no mark), and it loads without complaint.
    pictures = []
    for said in (False, True, "yes", None):
        with display_tab(logo=said) as t:
            t.app.processEvents()
            pictures.append(t.frames[-1])
            assert "display.logo" not in t.tab.changes.baseline  # it can never become an edit
    with display_tab() as t:  # and a file without the key
        t.app.processEvents()
        pictures.append(t.frames[-1])
        # A saved profile that carries another answer stages what it always did, and nothing for the mark.
        t.tab.stage_settings({**t.tab.changes.applied["nzxt_display"], "logo": True, "thickness": 100})
        assert set(t.tab.changes.pending) == {"display.thickness"}
    assert len(set(pictures)) == 1
    with whole_window(logo=False) as w:  # the developer's file says false
        tab = w.window.display_tab
        assert not hasattr(tab, "logo_check")
        assert {box.text() for box in tab.findChildren(QCheckBox)} == {"12-hour clock (digital)", SWITCH}
        assert not [text for text in _seen(w.window) if "HH mark" in text or "mark on the display" in text]
        tab.thickness_slider.setValue(90)
        w.window.apply_changes()
        # The key itself is left in his file as it stands: nothing reads it, and a return to the
        # build before this one would still find his answer there.
        assert _on_disk()["nzxt_display"]["logo"] is False
