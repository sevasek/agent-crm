"""The colour tokens at the top of style.css: contrast and hues.

Each token is `--name: light-dark(oklch(L% C H), oklch(L% C H))`, so the
ratios here come from the same numbers the browser uses.
"""
import math
import re
from pathlib import Path

import pytest

from app.routers.admin import _contrast_ratio

CSS = (Path(__file__).resolve().parents[1] / "app" / "static" / "style.css").read_text()

BASE_HUE = 259  # #2c5aa0, the app's original blue
ACCENT = ("accent", "accent-hover", "check")
STRUCTURE = ("structure", "structure-strong", "control-border")
NEUTRAL = ("bg", "surface", "border", "fg", "muted", "on-accent")
STATUS = ("error", "success", "warning")
BACKGROUNDS = ("bg", "surface", "structure", "structure-strong")

_OKLCH = r"oklch\(([\d.]+)% ([\d.]+) ([\d.]+)\)"
TOKENS = {
    m[1]: {"light": tuple(map(float, m.groups()[1:4])), "dark": tuple(map(float, m.groups()[4:7]))}
    for m in re.finditer(rf"--([\w-]+): light-dark\({_OKLCH}, {_OKLCH}\);", CSS)
}
FALLBACK_CSS = re.search(r"@supports not \(color: light-dark.*?\n}\n", CSS, re.S)[0]
FALLBACK = dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", FALLBACK_CSS))


def _linear_srgb(lightness, chroma, hue):
    """Björn Ottosson's OKLab to linear sRGB."""
    lightness /= 100
    a = chroma * math.cos(math.radians(hue))
    b = chroma * math.sin(math.radians(hue))
    l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
        -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
        -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s,
    )


def _hex(color):
    out = "#"
    for v in _linear_srgb(*color):
        v = min(1, max(0, v))
        v = 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055
        out += f"{round(v * 255):02x}"
    return out


def _pairs():
    """(foreground, background, minimum ratio) for every pair the app uses."""
    for text in ("fg", "muted", "accent", *STATUS):
        yield from ((text, bg, 4.5) for bg in BACKGROUNDS)
    yield from ((status, f"{status}-bg", 4.5) for status in STATUS)
    # The message about the last action: its text, and the Undo button's edge and focus ring.
    for bg in ("success-bg", "error-bg"):
        yield from (("fg", bg, 4.5), ("control-border", bg, 3), ("accent", bg, 3))
    yield from (("on-accent", fill, 4.5) for fill in ("accent", "accent-hover", "success"))
    # The accent is also the focus ring; its 4.5 above covers the 3:1 it needs.
    yield from (("control-border", bg, 3) for bg in BACKGROUNDS)
    yield from (("check", bg, 3) for bg in ("bg", "surface"))


def test_conversion_matches_the_base_blue():
    assert _hex((47.2667, 0.124133, 258.674)) == "#2c5aa0"


@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("fg, bg, minimum", list(_pairs()))
def test_contrast(fg, bg, minimum, mode):
    ratio = _contrast_ratio(_hex(TOKENS[fg][mode]), _hex(TOKENS[bg][mode]))
    assert ratio >= minimum, f"--{fg} on --{bg} ({mode}) is {ratio:.2f}:1"


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_the_white_tick_shows_on_a_ticked_box(mode):
    assert _contrast_ratio("#ffffff", _hex(TOKENS["check"][mode])) >= 3


def test_older_browsers_get_every_token_from_the_light_palette():
    assert FALLBACK == {name: _hex(modes["light"]) for name, modes in TOKENS.items()}


@pytest.mark.parametrize("names, rotation", [(ACCENT, 0), (STRUCTURE, -30), (NEUTRAL, 30)])
def test_hues_are_the_base_rotated(names, rotation):
    for name in names:
        for mode, (_l, _c, hue) in TOKENS[name].items():
            assert hue == BASE_HUE + rotation, (name, mode)


def test_status_hues_are_not_near_the_accent():
    for name in STATUS:
        for _l, _c, hue in TOKENS[name].values():
            assert abs((hue - BASE_HUE + 180) % 360 - 180) >= 60, name


def test_every_colour_exists_in_srgb():
    for name, modes in TOKENS.items():
        for mode, color in modes.items():
            assert all(-0.002 <= v <= 1.002 for v in _linear_srgb(*color)), (name, mode)


def test_colours_come_from_the_tokens():
    """No colour literal outside the palette, and no var() that isn't defined."""
    code = re.sub(r"/\*.*?\*/", "", CSS.replace(FALLBACK_CSS, ""), flags=re.S)
    rules = re.sub(r"--[\w-]+: light-dark\(.*?\);", "", code)
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b(?=[^{}]*;)|\boklch\(|\brgb\(", rules)
    inline = {"--tag-bg-light", "--tag-bg-dark", "--tag-fg-light", "--tag-fg-dark"}
    defined = set(re.findall(r"(--[\w-]+):", code)) | inline
    used = {v for v in re.findall(r"var\((--[\w-]+)", code) if not v.startswith("--pico-")}
    assert used <= defined, used - defined


def test_the_tab_icon_uses_the_palette():
    """A static SVG can't read the tokens, so it holds their hex."""
    icon = (Path(__file__).resolve().parents[1] / "app" / "static" / "favicon.svg").read_text()
    assert re.findall(r"#[0-9a-f]{6}", icon) == [
        _hex(TOKENS[name][mode]) for mode in ("light", "dark") for name in ("accent", "on-accent")]
