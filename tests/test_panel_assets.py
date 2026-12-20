"""Static checks over the panel code.

The panel is JavaScript and these Python tests never run it. But the costliest
mistake here turned out to be structural rather than logical: an edit removed a
method together with the block it lived in and left the call behind. In Chromium
the branch with the call never ran, so everything looked fine, and the breakage
only showed up in the user's Safari. These checks catch that class of problem at
once.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

PANEL_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "xmeye" / "panel"
SOURCES = sorted(PANEL_DIR.glob("*.js"))

#: Calls of the form ``this._something(`` — these are what must be defined.
_CALL = re.compile(r"this\.(_[A-Za-z][A-Za-z0-9]*)\s*\(")

#: Method definitions inside a class. ``get``/``set`` count: an accessor that
#: returns a function is called exactly like a method, and reads like one.
_METHOD = re.compile(
    r"^\s{2}(?:async\s+|get\s+|set\s+)?(_[A-Za-z][A-Za-z0-9]*)\s*\(", re.MULTILINE
)

#: Assignments of the form ``this._something = () =>`` also make a method callable.
_ASSIGNED = re.compile(r"this\.(_[A-Za-z][A-Za-z0-9]*)\s*=")


def test_panel_sources_exist() -> None:
    assert SOURCES, "the panel directory holds no modules"


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_every_called_method_is_defined(source: Path) -> None:
    """Every ``this._method()`` must be defined in the same module."""
    text = source.read_text(encoding="utf-8")
    defined = set(_METHOD.findall(text)) | set(_ASSIGNED.findall(text))
    called = set(_CALL.findall(text))

    missing = sorted(called - defined)
    assert not missing, (
        f"{source.name}: called but not defined: {missing}. "
        "Most likely the method vanished during a text edit."
    )


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_syntax_is_valid(source: Path) -> None:
    """A syntax check through node, when node is available."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")
    result = subprocess.run(
        [node, "--check", str(source)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_no_leftover_duplicate_methods(source: Path) -> None:
    """The same method must not be defined twice.

    A duplicate means an edit added a new version without removing the old one:
    the last definition wins, and it is almost never the intended one.
    """
    names = _METHOD.findall(source.read_text(encoding="utf-8"))
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert not duplicates, f"{source.name}: methods defined twice: {duplicates}"


def test_panel_imports_resolve() -> None:
    """Every import of a sibling module must point at a file that exists."""
    pattern = re.compile(r"""["'](\./[^"'?]+\.js)""")
    for source in SOURCES:
        for target in pattern.findall(source.read_text(encoding="utf-8")):
            assert (PANEL_DIR / target).exists(), f"{source.name} → {target} is missing"


#: Fields assigned a plain value (a flag, a number, a string) and also used as an
#: object (``.something``) are nearly always two meanings sharing one name.
#: ``null`` is left out: assigning it to an object field is ordinary teardown.
_SCALAR_ASSIGN = re.compile(
    r"""this\.(_[A-Za-z][A-Za-z0-9]*)\s*=\s*"""
    r"""(?:true|false|"[^"\n]*"|'[^'\n]*'|\d+(?:\.\d+)?)\s*;"""
)
_OBJECT_USE = re.compile(r"this\.(_[A-Za-z][A-Za-z0-9]*)\.[A-Za-z]")


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_no_scalar_and_object_name_collision(source: Path) -> None:
    """One field must not be both a plain value and an object.

    This is exactly how the player broke twice. First ``_pending`` meant "time to
    configure the decoder" to the read loop while the drawing code stored a frame
    in it, so every frame triggered a reconfigure. Then ``_player`` held the live
    playback method ("native"/"hls") *and* the archive player object, so
    ``_stopPlayback()`` nulled the method and the viewer silently dropped to
    snapshots at one frame per second.

    Neither produced an error anywhere near the cause.
    """
    text = source.read_text(encoding="utf-8")
    scalars = set(_SCALAR_ASSIGN.findall(text))
    objects = set(_OBJECT_USE.findall(text))

    collisions = sorted(scalars & objects)
    assert not collisions, (
        f"{source.name}: {collisions} are used both as a plain value and as an "
        "object. Give the two meanings different names."
    )


#: ``dataset.someName`` reads in the handlers, and the ``data-some-name``
#: attributes the templates write.
_DATASET_READ = re.compile(r"\.dataset\.([A-Za-z][A-Za-z0-9]*)")
_DATA_ATTR = re.compile(r"data-([a-z][a-z0-9-]*)\s*=")


def _camel(attribute: str) -> str:
    head, *tail = attribute.split("-")
    return head + "".join(part.capitalize() for part in tail)


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_dataset_reads_have_matching_attributes(source: Path) -> None:
    """Every ``dataset.x`` read must have a ``data-x`` written somewhere.

    Markup and handlers sit hundreds of lines apart, so renaming an attribute in
    one place and not the other produces a control that silently does nothing.
    """
    text = source.read_text(encoding="utf-8")
    written = {_camel(name) for name in _DATA_ATTR.findall(text)}
    read = set(_DATASET_READ.findall(text))

    orphans = sorted(read - written)
    assert not orphans, (
        f"{source.name}: handlers read {orphans}, but no template writes them."
    )


#: The wall methods that run while players already exist, and so reach the
#: reconciling half of ``_startWall`` rather than its dialling half.
_RECONCILERS = ("_syncWallPlayers", "_sendWallChannels")


def test_wall_restart_clears_the_players_first() -> None:
    """A wall restart asked for from a reconciler must stop the wall first.

    ``_startWall`` reconciles when players exist and dials when none do, and
    ``_syncWallPlayers`` is what reconciling calls. So a reconciler that asks for
    a restart without clearing gets its own caller back, forever: the browser tab
    locks up with no error, and the page has to be killed. That is not a
    hypothetical — it happened, and the only symptom was an unresponsive panel.
    """
    lines = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8").splitlines()
    method = None
    unguarded = []
    for number, line in enumerate(lines):
        found = re.match(r"\s{2}(?:async\s+)?(_[A-Za-z0-9]+)\(", line)
        if found:
            method = found.group(1)
        if method in _RECONCILERS and "this._startWall()" in line:
            before = "\n".join(lines[max(0, number - 5) : number])
            if "this._stopWall()" not in before:
                unguarded.append(f"{method}, line {number + 1}")

    assert not unguarded, (
        f"restart without clearing the wall first: {unguarded}. Call "
        "this._stopWall() immediately before, or _startWall comes straight back."
    )


def test_paced_playback_never_empties_its_own_read_ahead() -> None:
    """The archive's queue must not be shed the way the live one is.

    Live viewing shows frames as they arrive, so a full queue means the browser
    is hopelessly behind and the only sane move is to drop everything and wait
    for a keyframe. The archive holds the identical queue back on purpose — it
    is a read-ahead buffer, filled at seven times real time and drained by a
    clock, so full is its normal state. Applying the live rule there discarded a
    group of pictures every few seconds and left the decoder waiting for a
    keyframe with nothing on screen. The two cases are one function apart, which
    is exactly how they came to share a rule they should not.
    """
    source = (PANEL_DIR / "native-player.js").read_text(encoding="utf-8")
    body = re.search(r"\n  _enqueue\([^)]*\) \{(.*?)\n  \}\n", source, re.S)
    assert body, "_enqueue is gone from the player; this test needs updating"

    clearing = [
        line
        for line in body.group(1).splitlines()
        if "_backlog.length = 0" in line or "_backlog.length=0" in line
    ]
    if clearing:
        guard = re.search(r"if \(!this\.rate && this\._backlog\.length >= BACKLOG\)", body.group(1))
        assert guard, (
            "_enqueue empties the backlog without checking this.rate first, so "
            "archive playback sheds the read-ahead it is deliberately holding."
        )


#: The timeline methods that run on every wheel notch and every drag frame.
_TIMELINE_REDRAWS = ("_zoomTimeline", "_panTimeline", "_drawTrack", "_placeCursor")


def test_zooming_the_timeline_does_not_redraw_the_panel() -> None:
    """Zooming must repaint the bar, not the page.

    ``_render()`` rebuilds the archive tab, and rebuilding it replaces the
    canvas the archive player is drawing into — so a wheel notch would restart
    playback, and a drag would restart it sixty times a second. The bar is
    redrawn on its own instead, which is why ``_drawTrack`` exists at all. The
    cheap way to write these methods is the one that breaks that, so it is
    worth saying out loud.
    """
    lines = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8").splitlines()
    method = None
    offenders = []
    for number, line in enumerate(lines):
        found = re.match(r"\s{2}(?:async\s+)?(_[A-Za-z0-9]+)\(", line)
        if found:
            method = found.group(1)
        if method in _TIMELINE_REDRAWS and "this._render()" in line:
            offenders.append(f"{method}, line {number + 1}")

    assert not offenders, (
        f"the timeline calls this._render() from {offenders}, which rebuilds the "
        "archive player's canvas. Redraw the bar with this._drawTrack() instead."
    )


def test_the_list_toggle_is_not_mistaken_for_a_layout() -> None:
    """The CH button sits among the layout buttons and must not join them.

    Every ``.layout`` is bound to a handler that reads ``data-layout`` and
    makes it the wall's layout. The toggle has no such attribute, so giving it
    the class — the obvious way to borrow the look — sets the layout to NaN on
    the first click and the wall has no shape at all. It was written that way
    first.
    """
    source = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8")
    assert 'id="pickertoggle"' in source, "the toggle is gone; this test needs updating"
    # Anchored on the id and read backwards to its own <button>. The class
    # value holds a template expression with quotes of its own, which is what
    # defeated a plain class="..." pattern — it matched nothing, and the test
    # failed on correct code, which is no better than passing on broken code.
    at = source.index('id="pickertoggle"')
    tag = source[source.rindex("<button", 0, at) : at]
    value = re.search(r'class="(.*)"', tag, re.S)
    assert value, "the toggle has no class attribute"
    classes = re.sub(r"\$\{[^}]*\}", "", value.group(1)).split()
    assert "layout" not in classes, (
        "the CH toggle carries the layout class, so the layout handler will "
        "read its missing data-layout and set the layout to NaN"
    )


def test_hiding_the_list_does_not_redraw_the_wall() -> None:
    """A class on the container, never a redraw — the cameras keep playing."""
    lines = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8").splitlines()
    inside, offenders = False, []
    for number, line in enumerate(lines, 1):
        found = re.match(r"\s{2}(?:async\s+)?(_[A-Za-z0-9]+)\(", line)
        if found:
            inside = found.group(1) == "_togglePicker"
        if inside and ("this._render()" in line or "_reflowWall()" in line):
            offenders.append(number)
    assert not offenders, f"_togglePicker redraws the wall at lines {offenders}"


def test_a_pinch_never_ends_in_a_seek() -> None:
    """The finger left over from a pinch may pan, but lifting it is not a tap.

    The first version of pinch-to-zoom gave that finger a fresh press with
    ``moved`` false, so lifting it without dragging counted as a tap and started
    playback wherever it rested. On a phone that is nearly every pinch — two
    fingers spread, both lift, and the archive jumps. Measured with synthetic
    touches before the fix: one seek per pinch; after it, none.
    """
    source = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8")
    bind = re.search(r"\n  _bindTimeline\(root\) \{(.*?)\n  \}\n", source, re.S)
    assert bind, "_bindTimeline is gone; this test needs updating"
    branch = re.search(
        r"if \(pointers\.size === 1\) \{(.*?)\n\s*return;", bind.group(1), re.S
    )
    assert branch, "the pinch-dissolves-to-one-finger branch is gone"
    assert "press.moved = true" in branch.group(1), (
        "a finger left over from a pinch starts a press that can still count as "
        "a tap, so lifting it after a pinch seeks"
    )


def test_a_held_ptz_key_is_let_go_every_way_a_pointer_can_leave() -> None:
    """A key that misses its release leaves the panel repeating "keep turning".

    The server stops a camera when the repeats stop, but repeats that never stop
    keep it turning to its end stop. ``pointerup`` alone misses a touch the
    browser takes over for scrolling (``pointercancel``) and a capture lost to
    a redraw (``lostpointercapture``), so all three must release, and the
    tile's own click must not open the camera mid-press.
    """
    source = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8")
    bind = source.split("\n  _bindPtz(root) {", 1)
    assert len(bind) == 2, "_bindPtz is gone; this test needs updating"
    body = bind[1].split("\n  }\n", 1)[0]
    for event in ("pointerup", "pointercancel", "lostpointercapture"):
        assert re.search(rf'addEventListener\("{event}", release\)', body), (
            f"a held PTZ key is not let go on {event}"
        )
    assert "setPointerCapture" in body, "a release off the key would be missed"
    assert "stopPropagation" in body, "a press on the pad would open the camera"


def _method(source: str, name: str) -> str:
    parts = source.split(f"\n  {name}(", 1)
    assert len(parts) == 2, f"{name} is gone; this test needs updating"
    return parts[1].split("\n  }\n", 1)[0]


def test_the_figures_live_behind_the_i_and_stay_current() -> None:
    """The recorder's figures are in the card behind the "i", on every screen.

    They had a row of their own above the tabs on a desktop, which pushed the
    wall down. The card is drawn once and kept current by ``_patch`` through
    ``data-field``, the status marks in the bar through ``data-status``.
    """
    source = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8")
    shell = _method(source, "_shell")
    assert "this._deviceCard(d)" in shell, "the card is no longer behind the i"
    assert "<header>" not in shell, "the figures are back in a row of their own"
    assert 'data-field="${field}"' in _method(source, "_deviceCard")
    patch = _method(source, "_patch")
    assert "querySelectorAll(`[data-field=" in patch
    assert "[data-status]" in patch, "the recording mark would freeze"


def test_every_tab_has_an_icon_and_a_name() -> None:
    """The tabs are icons; each still has its label as tooltip and accessible name."""
    source = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8")
    shell = _method(source, "_shell")
    keys = re.findall(r'\["(\w+)", t\("', shell)
    assert keys, "the tab list is no longer built from [key, label] pairs"
    icons = source.split("const TAB_ICONS = {", 1)[1].split("};", 1)[0]
    for key in keys:
        assert re.search(rf"\b{key}: \"mdi:[\w-]+\"", icons), f"tab {key} has no icon"
    assert 'aria-label="${label}"' in shell and 'title="${label}"' in shell


def test_switching_sound_does_not_reload_the_tile() -> None:
    """Sound goes on and off on the stream the tile is already playing.

    A version moved a heard tile to the main stream, which redialled it — the
    picture blanked and reloaded on every press of the speaker. Recorders send
    the sound with every stream, so nothing about sound may restart a tile.
    """
    source = (PANEL_DIR / "xmeye-panel.js").read_text(encoding="utf-8")
    toggle = source.split("\n  _toggleWallSound(index) {", 1)
    assert len(toggle) == 2, "_toggleWallSound is gone; this test needs updating"
    body = toggle[1].split("\n  }\n", 1)[0]
    assert "_restartWallTile" not in body, "switching sound reloads the tile"
    stream = source.split("\n  _wallStream(index) {", 1)[1].split("\n  }\n", 1)[0]
    assert "_soundChannel" not in stream, "the tile's stream depends on its sound"
