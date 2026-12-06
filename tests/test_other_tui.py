"""tests/test_other_tui.py - Unit tests for OtherSettingsScreen and 'O' Other menu integration."""

from __future__ import annotations

import curses
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.config import (
    DEFAULT_COMMIT_DIFF_MAX_KB,
    DEFAULT_COMMIT_DIFF_MAX_LINES,
    DEFAULT_FILE_DIFF_MAX_KB,
)
from core.tui.app import TUIApp
from core.tui.screens.main_menu import MainMenuScreen
from core.tui.screens.other_cfg import HELP_TOPICS, OtherSettingsScreen
from core.tui.screens.scoped_config import ScopedConfigMenuScreen
from tests.test_tui import MockCursesWindow


class _MockApp:
    """Minimal TUIApp stub exposing config, dirty flag, and pop_screen tracking."""

    def __init__(self, config: dict | None = None) -> None:
        self.config = config if config is not None else {}
        self.is_dirty = False
        self.popped = False

    def pop_screen(self) -> None:
        self.popped = True


class TestOtherMenuIntegration(unittest.TestCase):
    """Verify MainMenuScreen and ScopedConfigMenuScreen expose 'O' -> OtherSettingsScreen."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"
        self.app = TUIApp(self.config_path)
        self.win = MockCursesWindow(30, 110)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_main_menu_has_other_and_opens_screen(self) -> None:
        menu = MainMenuScreen(self.win, self.app)
        keys = [item[0] for item in MainMenuScreen.MENU_ITEMS]
        self.assertIn("O", keys)
        self.assertEqual(MainMenuScreen.MENU_ITEMS[-1][0], "Q")
        self.assertEqual(MainMenuScreen.HOTKEYS["o"], "O")
        title_o = next(item[1] for item in MainMenuScreen.MENU_ITEMS if item[0] == "O")
        self.assertEqual(title_o, "Other")

        for ch in (ord("o"), ord("O")):
            with patch.object(self.app, "push_screen") as mock_push:
                self.assertTrue(menu.handle_key(ch))
                self.assertTrue(mock_push.called)
                self.assertIsInstance(mock_push.call_args[0][0], OtherSettingsScreen)

    def test_scoped_menu_exposes_other_only_for_webapp(self) -> None:
        webapp_menu = ScopedConfigMenuScreen(self.win, self.app, "webapp")
        self.assertIn("O", [item[0] for item in webapp_menu.menu_items])
        self.assertEqual(webapp_menu.hotkeys["o"], "O")
        with patch.object(self.app, "push_screen") as mock_push:
            self.assertTrue(webapp_menu.handle_key(ord("o")))
            self.assertIsInstance(mock_push.call_args[0][0], OtherSettingsScreen)

        for svc in ("daemon", "api"):
            scoped = ScopedConfigMenuScreen(self.win, self.app, svc)
            self.assertNotIn("O", [item[0] for item in scoped.menu_items])
            self.assertNotIn("o", scoped.hotkeys)


class TestOtherSettingsScreen(unittest.TestCase):
    """Test suite for OtherSettingsScreen loading, validation, help, and persistence."""

    def setUp(self) -> None:
        self.win = MockCursesWindow(24, 100)

    def test_loads_defaults_and_existing_values(self) -> None:
        empty_app = _MockApp({})
        s_def = OtherSettingsScreen(self.win, empty_app)
        self.assertEqual(s_def.inp_file_diff_max_kb.get_value(), str(DEFAULT_FILE_DIFF_MAX_KB))
        self.assertEqual(s_def.inp_commit_diff_max_kb.get_value(), str(DEFAULT_COMMIT_DIFF_MAX_KB))
        self.assertEqual(s_def.inp_commit_diff_max_lines.get_value(), str(DEFAULT_COMMIT_DIFF_MAX_LINES))

        cfg_app = _MockApp({
            "webapp": {
                "diff": {
                    "file_diff_max_kb": 1024,
                    "commit_diff_max_kb": 0,
                    "commit_diff_max_lines": 50000,
                }
            }
        })
        s_cfg = OtherSettingsScreen(self.win, cfg_app)
        self.assertEqual(s_cfg.inp_file_diff_max_kb.get_value(), "1024")
        self.assertEqual(s_cfg.inp_commit_diff_max_kb.get_value(), "0")
        self.assertEqual(s_cfg.inp_commit_diff_max_lines.get_value(), "50000")

    def test_draw_and_help_topics(self) -> None:
        screen = OtherSettingsScreen(self.win, _MockApp({}))
        screen.draw()
        text = "\n".join(str(args[2]) for name, args, _ in self.win.calls if name == "addstr" and len(args) >= 3)
        self.assertIn("Other Settings (Webapp Diff Limits)", text)
        self.assertIn("Webapp Diff Limits", text)
        self.assertEqual(screen.current_help_topic(), "file_diff_max_kb")
        screen.focus_widget(1)
        self.assertEqual(screen.current_help_topic(), "commit_diff_max_kb")
        screen.focus_widget(2)
        self.assertEqual(screen.current_help_topic(), "commit_diff_max_lines")
        screen.focus_widget(3)
        self.assertEqual(screen.current_help_topic(), "overview")
        self.assertIn("overview", HELP_TOPICS)

    def test_invalid_values_rejected_without_mutating_config(self) -> None:
        app = _MockApp({"webapp": {"diff": {"file_diff_max_kb": 4096}}})
        screen = OtherSettingsScreen(self.win, app)
        for bad_val in ("", "-1", "12.5", "abc"):
            screen.inp_file_diff_max_kb.set_value(bad_val)
            with patch("core.tui.screens.other_cfg.ModalDialog") as mock_dlg:
                self.assertFalse(screen.save())
                self.assertTrue(mock_dlg.called)
                self.assertEqual(mock_dlg.call_args[0][1], "Invalid Value")
            self.assertFalse(app.is_dirty)
            self.assertFalse(app.popped)
            self.assertEqual(app.config["webapp"]["diff"]["file_diff_max_kb"], 4096)

    def test_save_valid_values_including_zero_and_cancel_confirm(self) -> None:
        app = _MockApp({})
        screen = OtherSettingsScreen(self.win, app)
        screen.inp_file_diff_max_kb.set_value("0")
        screen.inp_commit_diff_max_kb.set_value("32768")
        screen.inp_commit_diff_max_lines.set_value("0")
        self.assertTrue(screen.save())
        self.assertTrue(app.is_dirty)
        self.assertTrue(app.popped)
        self.assertEqual(app.config["webapp"]["diff"], {
            "file_diff_max_kb": 0,
            "commit_diff_max_kb": 32768,
            "commit_diff_max_lines": 0,
        })

        # Unsaved edit prompts on Esc
        app2 = _MockApp({})
        screen2 = OtherSettingsScreen(self.win, app2)
        screen2.inp_file_diff_max_kb.set_value("2048")
        with patch.object(screen2, "confirm_discard", return_value=False) as mock_confirm:
            self.assertTrue(screen2.handle_key(27))
            self.assertTrue(mock_confirm.called)
            self.assertFalse(app2.popped)

    def test_tui_app_round_trip_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            app = TUIApp(cfg_path)
            app.stdscr = MockCursesWindow(30, 110)
            screen = OtherSettingsScreen(app.stdscr, app)
            app.push_screen(screen)
            screen.inp_file_diff_max_kb.set_value("1234")
            screen.inp_commit_diff_max_kb.set_value("5678")
            screen.inp_commit_diff_max_lines.set_value("90000")
            self.assertTrue(screen.save())
            ok, msg = app.save_config()
            self.assertTrue(ok, msg)

            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["webapp"]["diff"], {
                "file_diff_max_kb": 1234,
                "commit_diff_max_kb": 5678,
                "commit_diff_max_lines": 90000,
            })

            app_reloaded = TUIApp(cfg_path)
            screen_reloaded = OtherSettingsScreen(app.stdscr, app_reloaded)
            self.assertEqual(screen_reloaded.inp_file_diff_max_kb.get_value(), "1234")
            self.assertEqual(screen_reloaded.inp_commit_diff_max_kb.get_value(), "5678")
            self.assertEqual(screen_reloaded.inp_commit_diff_max_lines.get_value(), "90000")


if __name__ == "__main__":
    unittest.main()
