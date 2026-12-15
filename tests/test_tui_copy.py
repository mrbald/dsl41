"""Frozen output, client requests and keyboard safety (DL-604)."""

from __future__ import annotations

import asyncio
import gc
import weakref

import pytest

pytest.importorskip("textual")
from rich.text import Text  # noqa: E402
from textual.app import App  # noqa: E402
from textual.widgets import HelpPanel, Input, Static  # noqa: E402
from test_runner_tui import _HistoryReplies, _queue_keys, _wait_for_ui  # noqa: E402
from test_tui_history import _viewer  # noqa: E402

from dsl41 import runner_tui as ui, tui_copy as copy  # noqa: E402


def _requests(app):
    sent = []
    app.copy_to_clipboard("sentinel")
    deliver = app.copy_to_clipboard

    def record(text):
        sent.append(text)
        deliver(text)

    app.copy_to_clipboard = record
    return sent


def test_dl604_closed_copy_releases_area_and_document_before_a_theme_change(short_root):
    async def scenario():
        async with _viewer(short_root, _HistoryReplies()) as (app, pilot):
            themes = []
            app.watch(app, "theme", lambda theme: themes.append(theme), init=False)
            closed = []
            await pilot.press("tab", "tab", "tab")
            for key in ("escape", "q"):
                await pilot.press("c")
                assert isinstance(app.focused, copy.CopyArea)
                closed.extend((weakref.ref(app.focused), weakref.ref(app.focused.document)))
                await pilot.press(key)
                assert isinstance(app.focused, ui._Console)

            def released():
                gc.collect()
                return all(ref() is None for ref in closed)

            # Textual prunes stale watchers on a theme change. Check before that (DL-604).
            await _wait_for_ui(pilot, released, interval_s=0.2)
            app.theme = "textual-light" if app.theme != "textual-light" else "textual-dark"
            await pilot.pause()
            assert themes == [app.theme]

    asyncio.run(scenario())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_dl604_visible_copy_and_focus_boundaries(short_root, size):
    async def scenario():
        replies = _HistoryReplies()
        async with _viewer(short_root, replies, size=size) as (app, pilot):
            sent = _requests(app)
            app._tail_step()
            main = app.screen
            pager = app.query_one(ui._LogTail)
            console = app.query_one(ui._Console)
            pager.feed(["first", "last"])
            await pilot.press("tab", "tab")
            for output in (pager, console, pager):
                assert app.focused is output
                zoom = main.maximized
                button = next(key for key in main.query("FooterKey") if key.key == "c")
                assert "Copy" in button.render().plain
                assert button.region.right <= size[0] and button.region.bottom == size[1]
                await pilot.click(button, offset=(3, 0))
                await pilot.pause()
                assert isinstance(app.focused, copy.CopyArea)
                await pilot.press("f1")
                assert app.screen.query(HelpPanel)
                await pilot.press("f1", "escape")
                assert app.screen is main and app.focused is output and main.maximized is zoom
                _queue_keys(app, ("c", "c"), ("q", "q"), ("s", "s"), ("colon", ":"))
                await pilot.pause()
                assert isinstance(app.focused, copy.CopyArea)
                await pilot.press(*"sfkiIhHnNudmoEv", "colon", "slash", "space", "plus")
                assert isinstance(app.focused, copy.CopyArea)
                _queue_keys(app, ("q", "q"), ("q", "q"), ("tab", "\t"), ("s", "s"))
                await pilot.pause()
                assert app.screen is main and app.focused is output and main.maximized is zoom
                if output is console:
                    await pilot.press("m")
                elif not zoom:
                    await pilot.press("tab")
            assert not sent
            assert {r["cmd"] for r in replies.requests} <= {"status", "transitions", "explain"}

    asyncio.run(scenario())


def test_dl604_live_drag_empty_filter_and_input_copy(short_root):
    async def scenario():
        async with _viewer(short_root, _HistoryReplies()) as (app, pilot):
            sent = _requests(app)
            notices = []
            app.notify = lambda message, **kwargs: notices.append(message)
            app._tail_step()
            pager = app.query_one(ui._LogTail)
            await pilot.press("m", "c")
            assert "No displayed" in notices[-1]
            pager.feed(["hello world"])
            await pilot.press("ampersand", "x", "enter", "c")
            assert len(notices) == 2 and "No displayed" in notices[-1]
            await pilot.press("ampersand", "ctrl+u", "enter")
            assert pager._display == ["hello world"]
            await pilot.press("m", "tab", "tab")
            for widget in (pager, app.query_one(ui._Console)):
                await pilot.mouse_down(widget, offset=(1, 1))
                await pilot.hover(widget, offset=(6, 1))
                await pilot.mouse_up(widget, offset=(6, 1))
                await pilot.press("ctrl+c", "super+c")
                assert "Press c" in notices[-1]
                assert not sent and app.clipboard == "sentinel"
            for key in ("colon", "slash"):
                await pilot.press(key, "c", "shift+left", "ctrl+c")
                assert isinstance(app.focused, Input) and app.focused.value == "c"
                await pilot.press("escape")
            assert sent == ["c", "c"]

    asyncio.run(scenario())


@pytest.mark.parametrize("events", [False, True])
def test_dl604_exact_selection_controls_and_frozen_source(short_root, events):
    async def scenario():
        async with _viewer(short_root, _HistoryReplies(), size=(80, 24)) as (app, pilot):
            app._tail_step()
            sent = _requests(app)
            controls = "".join(
                chr(n) for n in range(160) if (n < 32 or n >= 127) and n not in (9, 10)
            )
            lines = ["abcdef   ", "", "a\x1b[31mb\tc" + controls + "界e\u0301", "end", ""]
            expected = "abcdef   \n\na[31mb\tc界e\u0301\nend\n"
            if events:
                output = app.query_one(ui._Console)
                output.clear()
                lines[3] = "end\u2028x\u2029"
                expected = expected.replace("end", lines[3])
                for line in lines:
                    output.write(Text(line, style="red"))
            else:
                output = app.query_one(ui._LogTail)
                output.feed(lines)
            output.focus()
            await pilot.pause()
            await pilot.press("c", "ctrl+c", "enter")
            area = app.focused
            assert area.text == expected and area.read_only and not area.soft_wrap
            assert not sent and app.clipboard == "sentinel"
            x, y = area.gutter.left, area.gutter.top
            await pilot.mouse_down(area, offset=(x + 1, y))
            await pilot.hover(area, offset=(x + 4, y))
            await pilot.mouse_up(area, offset=(x + 4, y))
            assert area.selected_text == "bcd"
            assert not sent
            await pilot.press("ctrl+c", "f6", "enter", "home", "shift+right", "ctrl+c")
            assert sent == ["bcd", "abcdef   ", "a"]
            await pilot.press("ctrl+a")
            assert area.selected_text == expected
            if events:
                output.clear()
                output.write("later")
            else:
                output.feed(["later"])
            await pilot.resize_terminal(120, 40)
            await pilot.press("ctrl+x", "enter", "f7", "ctrl+c")
            assert sent == ["bcd", "abcdef   ", "a", expected, expected]
            assert f"Requested {len(expected.encode())} bytes" in str(
                app.screen.query_one("#copy-result", Static).content
            )
            await pilot.press("escape")
            assert app.focused is output and output.lines[-1].text.startswith("later")

    asyncio.run(scenario())


def test_dl604_transfer_and_capture_limits(short_root):
    edge = "界" * 10922 + "ab"
    assert len(edge.encode()) == copy.TRANSFER_BYTES
    assert isinstance(copy.snapshot(["x" * 500] * 10000, "s", "", 0, 0), copy.Snapshot)
    assert "Narrow" in copy.snapshot(["界" * 210] * 10000, "s", "", 0, 0)
    assert "tabs" in copy.snapshot(["\t" * 65537], "s", "", 0, 0)
    assert "6 MiB" in copy.snapshot(["x" * copy.SNAPSHOT_BYTES, ""], "s", "", 0, 0)

    async def scenario():
        async with _viewer(short_root, _HistoryReplies()) as (app, pilot):
            sent = _requests(app)
            app._tail_step()
            app.query_one(ui._LogTail).feed([edge, "x"])
            await pilot.press("m", "c", "ctrl+a", "enter", "super+c")
            assert not sent and app.clipboard == "sentinel"
            await pilot.press("up", "f6", "ctrl+c")
            assert sent == [edge]

    asyncio.run(scenario())


def test_dl604_filtered_display_outlives_buffer_and_seed_label(short_root, monkeypatch):
    path = short_root / "synthetic"
    path.write_bytes(b"x" * 150 + b"keep\n")
    replies = _HistoryReplies()
    replies.status["jobs"]["trace_job"]["log_err"] = str(path)
    monkeypatch.setattr(ui, "_TAIL_SEED_BYTES", 15)
    monkeypatch.setattr(ui, "_PAGER_BUFFER_LINES", 3)

    async def scenario():
        async with _viewer(short_root, replies) as (app, pilot):
            await pilot.press("o", "m", "c")
            assert "err tail" in app.screen.view.heading and "offset 140" in app.screen.view.heading
            assert "partial" in app.screen.view.heading
            await pilot.press("escape")
            pager = app.focused
            pager.apply_line_filter("keep")
            pager.apply_search("keep", False)
            pager.feed(["hidden"] * 4)
            assert "xxxxxxxxxxkeep" not in pager._buffer
            await pilot.press("c")
            view = app.screen.view
            assert view.text == "xxxxxxxxxxkeep" and "filtered" in view.heading
            assert "Older lines dropped" in view.heading and "offset" not in view.heading
            path.write_bytes(b"keep\n")
            app._tail_step()
            assert app.screen.view == view and pager.seed_offset == 0
            await pilot.press("escape", "c")
            assert "offset 0" in app.screen.view.heading and app.focused.text == "keep"

    asyncio.run(scenario())


def test_dl604_rendered_eviction_and_deferred_console():
    async def scenario():
        console = ui._Console()
        console.max_lines = 3
        console.write_entry(Text("x" * 100 + "\tend"), (1, 0))
        console.write("notice")
        async with App().run_test(size=(80, 24)) as pilot:
            await pilot.app.mount(console)
            await _wait_for_ui(pilot, lambda: len(console.lines) == 3)

            def freeze():
                return console._plain.freeze(console._start_line, len(console.lines), 0, 0)

            assert freeze().text == "x" * 100 + "\tend\nnotice"
            console.write_entry(Text("next"), (2, 0))
            assert "Omitted 1" in freeze().heading and freeze().text == "notice\nnext"
            assert console.earlier_from() == (2, 0)
            console.forget_keys()
            assert freeze().text == "notice\nnext" and console.earlier_from() is None
            console.write_entry(Text("z" * 400), (3, 0))
            assert "No complete" in freeze()
            console.write(Text("ok"))
            assert freeze().text == "ok" and "Omitted 2" in freeze().heading
            console.clear()
            assert "No displayed" in freeze()

    asyncio.run(scenario())


def test_dl604_console_byte_gaps(monkeypatch):
    monkeypatch.setattr(copy, "SNAPSHOT_BYTES", 6)
    writes = copy.ConsoleText()
    writes.record("abc", 0, 1, 0)
    writes.record("界", 1, 2, 0)
    assert writes.freeze(0, 2, 0, 0).text == "界"
    writes.record(None, 2, 3, 0)
    writes.record("a", 3, 4, 0)
    view = writes.freeze(0, 4, 0, 0)
    assert view.text == "a" and "Omitted 3" in view.heading and "6 MiB limit" in view.heading


def test_dl604_earlier_page_and_history_change_behind_copy(short_root, monkeypatch):
    replies = _HistoryReplies()
    replies.rows = replies.entries("stored", 18, transition="INACTIVE->STARTING")
    monkeypatch.setattr(ui, "_JOIN_LIMIT", 5)
    monkeypatch.setattr(ui, "_PAGER_BUFFER_LINES", 7)

    async def scenario():
        async with _viewer(short_root, replies) as (app, pilot):
            await pilot.press("E", "E")
            await _wait_for_ui(pilot, lambda: app._pager_pin and not app._pager_pin.reading)
            pin = app._pager_pin
            pager = app.focused
            shown = "\n".join(pager._display)
            requests = list(replies.requests)
            await pilot.press("c", "ctrl+a", "ctrl+c")
            assert "stored events before seq" in app.screen.view.heading
            assert "Newest lines dropped" in app.screen.view.heading
            assert app.clipboard == shown and replies.requests == requests
            await pilot.press("escape")
            assert app._pager_pin is pin and app.focused is pager
            await pilot.press("c")
            replies.baseline = "period-b"
            replies.status["baseline_id"] = replies.baseline
            await app._refresh()
            assert app._pager_pin is None
            assert app.focused.text == shown and "stored events" in app.screen.view.heading
            await pilot.press("escape")
            assert app.focused is pager and not pager._label

    asyncio.run(scenario())


def test_dl604_paused_position_survives_arrival_and_resize(short_root):
    async def scenario():
        async with _viewer(short_root, _HistoryReplies(), size=(80, 24)) as (app, pilot):
            app._tail_step()
            pager = app.query_one(ui._LogTail)
            lines = [f"line {i}" + "a" * 200 for i in range(100)]
            pager.feed(lines)
            await pilot.press("m", "g")
            pager.scroll_to(y=30, x=15, animate=False)
            await pilot.pause()
            await pilot.press("c")
            assert app.focused.cursor_location == (30, 15)
            assert app.focused.scroll_offset == (15, 30)
            pager.feed(["arrival"])
            await pilot.resize_terminal(120, 40)
            assert app.focused.text == "\n".join(lines)
            await pilot.press("escape")
            assert app.focused is pager and pager.scroll_y == 30
            await pilot.press("F")
            assert pager.is_vertical_scroll_end

    asyncio.run(scenario())


def test_dl604_quit_after_console_copy_and_ctrl_q_in_copy(short_root):
    async def scenario():
        async with _viewer(short_root, _HistoryReplies()) as (app, pilot):
            await pilot.press("tab", "tab", "tab", "c")
            assert isinstance(app.focused, copy.CopyArea)
            _queue_keys(app, ("escape", None), ("q", "q"))
            await pilot.pause()
            assert isinstance(app.focused, ui._Console) and not app._exit
            await pilot.press("q")
            assert app._exit
        async with _viewer(short_root, _HistoryReplies()) as (app, pilot):
            await pilot.press("tab", "tab", "tab", "c", "ctrl+q")
            assert app._exit

    asyncio.run(scenario())


def test_dl604_console_refusals_offer_native_copy(short_root, monkeypatch):
    async def scenario():
        async with _viewer(short_root, _HistoryReplies()) as (app, pilot):
            sent = _requests(app)
            notices = []
            app.notify = lambda message, **kwargs: notices.append(message)
            console = app.query_one(ui._Console)
            console.clear()
            console.focus()
            for _ in range(256):
                console.write(Text("\t" * 256))
            console.write(Text("\t"))
            await pilot.pause()
            await pilot.press("c")
            assert "65,536 tabs" in notices[-1]
            # Exercise the size refusal on the same retained writes (DL-604).
            monkeypatch.setattr(copy, "SNAPSHOT_BYTES", 65536)
            await pilot.press("c")
            assert "6 MiB" in notices[-1]
            assert len(notices) == 2
            assert all("terminal" in message and "&" not in message for message in notices)
            assert app.focused is console and not sent and app.clipboard == "sentinel"

    asyncio.run(scenario())
