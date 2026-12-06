"""core/tui/screens/other_cfg.py - Other webapp settings screen (diff truncation limits)."""

from __future__ import annotations

import curses
from typing import Any

from core.config import (
    DEFAULT_COMMIT_DIFF_MAX_KB,
    DEFAULT_COMMIT_DIFF_MAX_LINES,
    DEFAULT_FILE_DIFF_MAX_KB,
)
from core.tui.screens.base import BaseScreen
from core.tui.screens.parser_dist import wrap_help
from core.tui.theme import (
    PAIR_BORDER,
    PAIR_DEFAULT,
    PAIR_HEADER,
    PAIR_MUTED,
    draw_box,
    get_color,
    safe_addstr,
)
from core.tui.widgets import Button, ModalDialog, StatusBar, TextInput

HELP_TOPICS: dict[str, tuple[str, list[str]]] = {
    "file_diff_max_kb": (
        "File Diff Max (KB)",
        [
            "Maximum unified diff size in KiB returned by GET /webapi/tools/diff/file (webapp.diff.file_diff_max_kb).",
            "Env override: KERNELINFO_FILE_DIFF_MAX_KB.",
            "Set to 0 for unlimited (no server-side truncation).",
        ],
    ),
    "commit_diff_max_kb": (
        "Commit Diff Max (KB)",
        [
            "Maximum git diff output in KiB read for commit diffs (webapp.diff.commit_diff_max_kb).",
            "Env override: KERNELINFO_COMMIT_DIFF_MAX_KB.",
            "Set to 0 for unlimited (note: tree-import commits can be very large).",
        ],
    ),
    "commit_diff_max_lines": (
        "Commit Diff Max Lines",
        [
            "Maximum diff rows stored across a commit diff response (webapp.diff.commit_diff_max_lines).",
            "Env override: KERNELINFO_COMMIT_DIFF_MAX_LINES.",
            "Set to 0 for unlimited (addition/deletion counts remain exact either way).",
        ],
    ),
    "overview": (
        "Help",
        [
            "Move to a field to see its help here (F1 opens it in a dialog).",
            "- Webapp Diff Limits: control server-side diff truncation for NodeMap, Compare, and Commits.",
            "- 0 disables the corresponding limit; positive integers specify KB (1024 bytes) or line count.",
        ],
    ),
}

_FORM_MIN_W = 48
_HELP_MIN_W = 30


class OtherSettingsScreen(BaseScreen):
    """Configuration screen for miscellaneous webapp limits (`webapp.diff`)."""

    def __init__(self, stdscr: Any, app: Any = None) -> None:
        super().__init__(stdscr, app)

        if self.app is not None and hasattr(self.app, "config") and isinstance(self.app.config, dict):
            webapp_cfg = self.app.config.get("webapp")
            if not isinstance(webapp_cfg, dict):
                webapp_cfg = {}
                self.app.config["webapp"] = webapp_cfg
        else:
            webapp_cfg = {}

        self.webapp_cfg = webapp_cfg
        diff_cfg = webapp_cfg.get("diff") if isinstance(webapp_cfg.get("diff"), dict) else {}

        cur_file_kb = str(
            diff_cfg.get("file_diff_max_kb")
            if diff_cfg.get("file_diff_max_kb") is not None
            else DEFAULT_FILE_DIFF_MAX_KB
        )
        cur_commit_kb = str(
            diff_cfg.get("commit_diff_max_kb")
            if diff_cfg.get("commit_diff_max_kb") is not None
            else DEFAULT_COMMIT_DIFF_MAX_KB
        )
        cur_commit_lines = str(
            diff_cfg.get("commit_diff_max_lines")
            if diff_cfg.get("commit_diff_max_lines") is not None
            else DEFAULT_COMMIT_DIFF_MAX_LINES
        )

        # Box: Webapp Diff Limits (y=2, h=6 -> rows 3..6)
        self.inp_file_diff_max_kb = TextInput(
            y=3, x=4, width=14, label="File Diff Max (KB)", value=cur_file_kb, label_width=24
        )
        self.inp_commit_diff_max_kb = TextInput(
            y=4, x=4, width=14, label="Commit Diff Max (KB)", value=cur_commit_kb, label_width=24
        )
        self.inp_commit_diff_max_lines = TextInput(
            y=5, x=4, width=14, label="Commit Diff Max Lines", value=cur_commit_lines, label_width=24
        )

        self.btn_save = Button(y=9, x=4, label="Save Settings", on_click=self.save)
        self.btn_cancel = Button(y=9, x=24, label="Cancel", on_click=self.cancel)

        self.status_bar = StatusBar(
            shortcuts=[
                ("Tab/Down", "Next"),
                ("Shift-Tab/Up", "Prev"),
                ("S", "Save"),
                ("F1/?", "Help"),
                ("Esc", "Back"),
            ]
        )

        self.widgets = [
            self.inp_file_diff_max_kb,
            self.inp_commit_diff_max_kb,
            self.inp_commit_diff_max_lines,
            self.btn_save,
            self.btn_cancel,
        ]

        self.help_topic_for = {
            id(self.inp_file_diff_max_kb): "file_diff_max_kb",
            id(self.inp_commit_diff_max_kb): "commit_diff_max_kb",
            id(self.inp_commit_diff_max_lines): "commit_diff_max_lines",
        }
        self.focus_widget(0)
        self.mark_form_clean()

    def current_help_topic(self) -> str:
        """Return the HELP_TOPICS key for the focused widget ('overview' when it has none)."""
        return self.help_topic_for.get(id(self.get_focused_widget()), "overview")

    def show_help_dialog(self) -> None:
        """Show the focused widget's help topic in a modal dialog."""
        title, paragraphs = HELP_TOPICS[self.current_help_topic()]
        ModalDialog(self.stdscr, title, "\n".join(paragraphs), ["OK"]).show()

    def _layout_widths(self, max_x: int) -> tuple[int, int]:
        """Return (form box width, help panel width); the panel width is 0 when it does not fit."""
        if max_x - 4 - 1 - _FORM_MIN_W < _HELP_MIN_W:
            return max(40, min(72, max_x - 4)), 0
        box_w = min(72, max(_FORM_MIN_W, max_x - 4 - 1 - 40))
        return box_w, max_x - 2 - box_w - 1 - 2

    def _draw_help_panel(self, y: int, x: int, h: int, w: int) -> None:
        """Draw the focused widget's help topic in a bordered panel."""
        title, paragraphs = HELP_TOPICS[self.current_help_topic()]
        draw_box(self.stdscr, y, x, h, w, title=title, color_pair=PAIR_BORDER)
        inner_h = h - 2
        lines = wrap_help(paragraphs, w - 4)
        if len(lines) > inner_h:
            lines = lines[: max(0, inner_h - 1)] + ["... F1: full text"]
        for i, line in enumerate(lines):
            attr = get_color(PAIR_MUTED) if line.startswith("... F1") else get_color(PAIR_DEFAULT)
            safe_addstr(self.stdscr, y + 1 + i, x + 2, line, attr)

    def _validate_fields(self) -> tuple[dict[str, int], list[str]]:
        """Validate all numeric diff-limit inputs; return (parsed_values, errors)."""
        values: dict[str, int] = {}
        errors: list[str] = []
        specs = (
            ("file_diff_max_kb", self.inp_file_diff_max_kb),
            ("commit_diff_max_kb", self.inp_commit_diff_max_kb),
            ("commit_diff_max_lines", self.inp_commit_diff_max_lines),
        )
        for key, widget in specs:
            raw = widget.get_value().strip()
            if not raw or not raw.isdigit():
                errors.append(f"{widget.label}: '{raw}' must be a whole number >= 0")
            else:
                values[key] = int(raw)
        return values, errors

    def draw(self) -> None:
        """Render the Other settings screen."""
        self.clear()
        max_y, max_x = self.get_maxyx()

        title = "Other Settings (Webapp Diff Limits)"
        safe_addstr(self.stdscr, 1, 2, title, get_color(PAIR_HEADER) | curses.A_BOLD)

        box_w, help_w = self._layout_widths(max_x)
        draw_box(self.stdscr, 2, 2, 6, box_w, title="Webapp Diff Limits", color_pair=PAIR_BORDER)
        note = "0 = unlimited (no server-side truncation)"
        safe_addstr(self.stdscr, 6, 4, note[: max(1, box_w - 4)], get_color(PAIR_MUTED))

        if help_w:
            self._draw_help_panel(2, 2 + box_w + 1, max(4, max_y - 3), help_w)

        for widget in self.widgets:
            if hasattr(widget, "draw"):
                widget.draw(self.stdscr)

        self.status_bar.draw(self.stdscr)
        self.refresh()

    def handle_key(self, ch: int) -> bool:
        """Handle navigation, shortcuts, and widget key events."""
        if ch in (9, curses.KEY_DOWN):
            self.focus_next()
            return True
        if ch in (curses.KEY_UP, getattr(curses, "KEY_BTAB", 353), 353):
            self.focus_prev()
            return True
        if ch == 27:
            self.cancel()
            return True
        if ch == 19:
            self.save()
            return True
        if ch == getattr(curses, "KEY_F1", 265):
            self.show_help_dialog()
            return True

        focused = self.get_focused_widget()
        if focused is not None and hasattr(focused, "handle_key") and focused.handle_key(ch):
            return True

        if ch == ord("?"):
            self.show_help_dialog()
            return True
        if ch in (ord("s"), ord("S")):
            self.save()
            return True
        if ch in (10, 13, curses.KEY_ENTER):
            if focused is self.btn_save:
                self.save()
                return True
            if focused is self.btn_cancel:
                self.cancel()
                return True

        return False

    def save(self) -> bool:
        """Validate and persist diff settings to `app.config['webapp']['diff']`, mark dirty, and pop screen."""
        parsed, errors = self._validate_fields()
        if errors:
            ModalDialog(
                self.stdscr,
                "Invalid Value",
                "Settings were not saved:\n" + "\n".join(errors),
                ["OK"],
            ).show()
            return False

        if self.app is not None and hasattr(self.app, "config") and isinstance(self.app.config, dict):
            webapp_cfg = self.app.config.setdefault("webapp", {})
            if not isinstance(webapp_cfg, dict):
                webapp_cfg = {}
                self.app.config["webapp"] = webapp_cfg
        else:
            webapp_cfg = self.webapp_cfg

        diff_cfg = webapp_cfg.get("diff")
        if not isinstance(diff_cfg, dict):
            diff_cfg = {}
            webapp_cfg["diff"] = diff_cfg
        diff_cfg["file_diff_max_kb"] = parsed["file_diff_max_kb"]
        diff_cfg["commit_diff_max_kb"] = parsed["commit_diff_max_kb"]
        diff_cfg["commit_diff_max_lines"] = parsed["commit_diff_max_lines"]

        self.webapp_cfg = webapp_cfg

        if self.app is not None:
            if hasattr(self.app, "is_dirty"):
                self.app.is_dirty = True
            if hasattr(self.app, "pop_screen") and callable(self.app.pop_screen):
                self.app.pop_screen()
        self.mark_form_clean()
        return True

    def cancel(self) -> None:
        """Dismiss screen without persisting changes (confirming first when edits are unsaved)."""
        if not self.confirm_discard():
            return
        if self.app is not None and hasattr(self.app, "pop_screen") and callable(self.app.pop_screen):
            self.app.pop_screen()
