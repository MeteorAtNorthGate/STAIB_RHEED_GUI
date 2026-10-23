import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from app_config import AppConfig
import staib_control


CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.ini"


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "config.ini"
        self.path.write_bytes(CONFIG_PATH.read_bytes())
        self.config = AppConfig(self.path)

    def test_loads_numeric_and_plc_settings(self):
        self.assertEqual(self.config.ENERGY_IDLE, 2.87)
        self.assertEqual(self.config.X_CAL, -0.84)
        self.assertEqual(self.config.PLC_COM_PORT, "COM3")
        self.assertEqual(self.config.PLC_PARITY, "N")
        self.assertEqual(self.config.PLC_BAUD_RATE, 9600)
        self.assertIsInstance(self.config.PLC_SLAVE_ID, int)

    def test_calibration_save_preserves_other_bytes_and_comments(self):
        text = self.path.read_text(encoding="utf-8")
        text = text.replace("GRID_CAL = 2.99", "GRID_CAL = 2.99  ; grid comment")
        text += "\n[custom]\nX_CAL = 123 # unrelated key\nnote = keep me\n"
        original = b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8")
        self.path.write_bytes(original)
        values = dict(GRID_CAL=3.21, FOCUS_CAL=6.54, X_CAL=-1.24, Y_CAL=2.46, BEAM_ROCK=-0.78)
        self.config.save_values("calibration", values)
        expected = original
        for before, after in (
            (b"GRID_CAL = 2.99", b"GRID_CAL = 3.21"),
            (b"FOCUS_CAL = 5.61", b"FOCUS_CAL = 6.54"),
            (b"X_CAL = -0.84", b"X_CAL = -1.24"),
            (b"Y_CAL = -2.42", b"Y_CAL = 2.46"),
            (b"BEAM_ROCK = -0.56", b"BEAM_ROCK = -0.78"),
        ):
            expected = expected.replace(before, after)
        self.assertEqual(self.path.read_bytes(), expected)
        reloaded = AppConfig(self.path)
        for key, value in values.items():
            self.assertEqual(getattr(reloaded, key), value)

    def test_preset_save_preserves_external_edits_and_updates_memory(self):
        original = self.path.read_bytes().replace(b"ENERGY_RAMP = 0.08", b"ENERGY_RAMP = 0.09")
        self.path.write_bytes(original)
        self.config.save_values("idle", dict(ENERGY_IDLE=3.45, FILAMENT_IDLE=4.56))
        expected = original.replace(b"ENERGY_IDLE = 2.87", b"ENERGY_IDLE = 3.45")
        expected = expected.replace(b"FILAMENT_IDLE = 4.13", b"FILAMENT_IDLE = 4.56")
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(self.config.ENERGY_IDLE, 3.45)
        self.assertEqual(self.config.FILAMENT_IDLE, 4.56)
        self.assertEqual(AppConfig(self.path).ENERGY_RAMP, 0.09)

    def test_failed_replace_leaves_file_and_memory_unchanged(self):
        original = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("read only")):
            with self.assertRaises(PermissionError):
                self.config.save_values("idle", dict(ENERGY_IDLE=3.45))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.config.ENERGY_IDLE, 2.87)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_legacy_config_gains_usb_device_settings_without_changing_existing_bytes(self):
        text = self.path.read_text(encoding="utf-8")
        start = text.index("[usb3000]")
        end = text.index("#RS485 Gate Valve PLC Settings", start)
        original = b"\xef\xbb\xbf" + (text[:start] + text[end:]).replace("\n", "\r\n").rstrip().encode("utf-8")
        self.path.write_bytes(original)
        config = AppConfig(self.path)
        self.assertEqual(config.USB3000_DEVICE_INDEX, 0)
        self.assertEqual(config.USB3000_SERIAL_NUMBER, "")
        config.save_values("usb3000", dict(USB3000_DEVICE_INDEX=2, USB3000_SERIAL_NUMBER="12345678"))
        expected = original + b"\r\n\r\n[usb3000]\r\nUSB3000_DEVICE_INDEX = 2\r\nUSB3000_SERIAL_NUMBER = 12345678\r\n"
        self.assertEqual(self.path.read_bytes(), expected)
        reloaded = AppConfig(self.path)
        self.assertEqual(reloaded.USB3000_DEVICE_INDEX, 2)
        self.assertEqual(reloaded.USB3000_SERIAL_NUMBER, "12345678")

    def test_partial_usb_config_inserts_missing_key_in_existing_section(self):
        original = self.path.read_bytes().replace(b"USB3000_SERIAL_NUMBER =\n", b"").replace(
            b"USB3000_SERIAL_NUMBER =\r\n", b""
        )
        self.path.write_bytes(original)
        config = AppConfig(self.path)
        config.save_values("usb3000", dict(USB3000_DEVICE_INDEX=1, USB3000_SERIAL_NUMBER="12345678"))
        reloaded = AppConfig(self.path)
        self.assertEqual(reloaded.USB3000_DEVICE_INDEX, 1)
        self.assertEqual(reloaded.USB3000_SERIAL_NUMBER, "12345678")
        self.assertEqual(reloaded.PLC_COM_PORT, "COM3")
        self.assertEqual(self.path.read_bytes().count(b"[usb3000]"), 1)

    def test_missing_required_setting_is_still_reported(self):
        self.path.write_bytes(self.path.read_bytes().replace(b"ENERGY_IDLE = 2.87 #10kV", b""))
        with self.assertRaises(staib_control.configparser.NoOptionError):
            self.config.save_values("idle", dict(ENERGY_IDLE=3.45))

    def test_packaged_app_uses_persistent_config_beside_executable(self):
        self.path.unlink()
        with patch.object(sys, "frozen", True, create=True), patch.object(
            sys, "executable", str(self.path.with_name("staib_control.exe"))
        ):
            config = AppConfig()
            self.assertEqual(config.path, self.path.resolve())
            config.save_values("idle", dict(ENERGY_IDLE=3.45))
            self.assertEqual(AppConfig().ENERGY_IDLE, 3.45)


class WindowConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "config.ini"
        self.path.write_bytes(CONFIG_PATH.read_bytes())
        self.config = AppConfig(self.path)
        self.enterContext(patch.object(staib_control, "config", self.config))
        # 禁止加载真实设备 DLL 或创建串口客户端。
        self.enterContext(patch.object(staib_control.windll, "LoadLibrary", side_effect=OSError("test")))
        self.enterContext(patch.object(staib_control, "ModbusSerialClient", return_value=None))
        self.enterContext(patch.object(staib_control.list_ports, "comports", return_value=[]))
        self.enterContext(patch.object(staib_control.QMessageBox, "warning"))
        self.enterContext(patch.object(sys, "stdout", io.StringIO()))
        self.enterContext(patch.object(
            staib_control.MainWindow, "setup_logging",
            lambda window: setattr(window, "_original_stdout", sys.stdout),
        ))
        self.window = staib_control.MainWindow()
        self.window.ramping_manager._timer.stop()
        self.addCleanup(self.window.deleteLater)

    @patch.object(staib_control.QMessageBox, "question", return_value=staib_control.QMessageBox.StandardButton.Save)
    def test_refresh_buttons_save_separate_presets_and_apply_immediately(self, confirmation):
        original = self.path.read_bytes()
        self.window.energy_slider.setValue(3.45)
        self.window.filament_slider.setValue(4.56)
        self.window.refresh_idle_button.click()
        self.assertIn("Idle", confirmation.call_args.args[1])
        self.assertIn("ENERGY：3.45 V", confirmation.call_args.args[2])
        self.assertIn("FILAMENT：4.56 V", confirmation.call_args.args[2])
        self.assertEqual(confirmation.call_args.args[4], staib_control.QMessageBox.StandardButton.Cancel)
        expected = original.replace(b"ENERGY_IDLE = 2.87", b"ENERGY_IDLE = 3.45")
        expected = expected.replace(b"FILAMENT_IDLE = 4.13", b"FILAMENT_IDLE = 4.56")
        self.assertEqual(self.path.read_bytes(), expected)

        self.window.energy_slider.setValue(8.12)
        self.window.filament_slider.setValue(7.34)
        self.window.refresh_work_button.click()
        self.assertIn("Work", confirmation.call_args.args[1])
        self.assertIn("ENERGY：8.12 V", confirmation.call_args.args[2])
        self.assertIn("FILAMENT：7.34 V", confirmation.call_args.args[2])
        self.assertEqual(confirmation.call_args.args[4], staib_control.QMessageBox.StandardButton.Cancel)
        self.assertEqual(confirmation.call_count, 2)
        expected = expected.replace(b"ENERGY_WORK = 8.62", b"ENERGY_WORK = 8.12")
        expected = expected.replace(b"FILAMENT_WORK = 7.83", b"FILAMENT_WORK = 7.34")
        self.assertEqual(self.path.read_bytes(), expected)

        self.window.idle_button.click()
        self.assertEqual(self.window.energy_slider.value(), 3.45)
        self.assertEqual(self.window.filament_slider.value(), 4.56)
        self.window.work_button.click()
        self.assertEqual(self.window.energy_slider.value(), 8.12)
        self.assertEqual(self.window.filament_slider.value(), 7.34)

    def test_cancelled_or_dismissed_confirmation_does_not_save_presets(self):
        original = self.path.read_bytes()
        original_presets = (self.config.ENERGY_IDLE, self.config.FILAMENT_IDLE,
                            self.config.ENERGY_WORK, self.config.FILAMENT_WORK)
        self.window.energy_slider.setValue(3.45)
        self.window.filament_slider.setValue(4.56)
        for answer in (staib_control.QMessageBox.StandardButton.Cancel,
                       staib_control.QMessageBox.StandardButton.NoButton):
            with self.subTest(answer=answer), patch.object(
                staib_control.QMessageBox, "question", return_value=answer
            ) as confirmation, patch.object(self.config, "save_values", wraps=self.config.save_values) as save:
                self.window.refresh_idle_button.click()
                self.window.refresh_work_button.click()
                self.assertEqual(confirmation.call_count, 2)
                save.assert_not_called()
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual((self.config.ENERGY_IDLE, self.config.FILAMENT_IDLE,
                                  self.config.ENERGY_WORK, self.config.FILAMENT_WORK), original_presets)

    def test_closing_without_changes_preserves_calibration(self):
        original = self.path.read_bytes()
        self.window.closeEvent(QCloseEvent())
        self.assertEqual(self.path.read_bytes(), original)

    def test_direct_close_saves_current_calibration_only(self):
        original = self.path.read_bytes()
        self.window.energy_slider.setValue(9.99)
        self.window.filament_slider.setValue(8.88)
        self.window.grid_slider.slider.setValue(321)
        self.window.focus_slider.setValue(6.54)
        self.window.def_x_slider.setValue(-1.24)
        self.window.def_y_slider.setValue(2.46)
        self.window.beam_rock_slider.setValue(-0.78)
        event = QCloseEvent()
        self.window.closeEvent(event)
        self.assertTrue(event.isAccepted())
        expected = original
        for before, after in (
            (b"GRID_CAL = 2.99", b"GRID_CAL = 3.21"),
            (b"FOCUS_CAL = 5.61", b"FOCUS_CAL = 6.54"),
            (b"X_CAL = -0.84", b"X_CAL = -1.24"),
            (b"Y_CAL = -2.42", b"Y_CAL = 2.46"),
            (b"BEAM_ROCK = -0.56", b"BEAM_ROCK = -0.78"),
        ):
            expected = expected.replace(before, after)
        self.assertEqual(self.path.read_bytes(), expected)

    def test_safe_shutdown_saves_again_on_final_close(self):
        self.window.comp_ctrl.switch.setChecked(True)
        with patch.object(self.window, "initiate_safe_shutdown") as shutdown:
            event = QCloseEvent()
            self.window.closeEvent(event)
            self.assertFalse(event.isAccepted())
            shutdown.assert_called_once()
        self.window.def_x_slider.setValue(-2.34)
        event = QCloseEvent()
        self.window.closeEvent(event)
        self.assertTrue(event.isAccepted())
        self.assertEqual(AppConfig(self.path).X_CAL, -2.34)

    def test_failed_save_reports_error_and_keeps_window_open(self):
        with patch.object(self.config, "save_values", side_effect=PermissionError("read only")), patch.object(
            staib_control.QMessageBox, "warning"
        ) as warning:
            event = QCloseEvent()
            self.window.closeEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertFalse(self.window._is_shutting_down)
            warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
