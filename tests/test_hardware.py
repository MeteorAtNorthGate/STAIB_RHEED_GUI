from contextlib import chdir
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from app_config import AppConfig
import staib_control


CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.ini"


class USB3000ConnectionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "config.ini"
        self.path.write_bytes(CONFIG_PATH.read_bytes())
        self.config = AppConfig(self.path)
        self.enterContext(patch.object(staib_control, "config", self.config))
        self.enterContext(patch.object(sys, "stdout", io.StringIO()))
        self.dll = Mock()
        self.dll.USB3OpenDevice.return_value = 0
        self.dll.USB3ReadDevcieSN.return_value = 12345678
        self.dll.FindUSB3DAQ.return_value = 0
        self.enterContext(patch.object(staib_control.windll, "LoadLibrary", return_value=self.dll))

    def remember_device(self, index=0, serial="12345678"):
        self.config.save_values("usb3000", {
            "USB3000_DEVICE_INDEX": index,
            "USB3000_SERIAL_NUMBER": serial,
        })

    def opened_indices(self):
        return [call.args[0].value for call in self.dll.USB3OpenDevice.call_args_list]

    def closed_indices(self):
        return [call.args[0].value for call in self.dll.USB3CloseDevice.call_args_list]

    def test_dll_load_uses_bundle_resource_path_from_another_working_directory(self):
        bundle_dir = self.path.parent.resolve() / "_internal"
        with chdir(self.path.parent), patch.object(staib_control, "__file__", str(bundle_dir / "staib_control.py")):
            staib_control.HardwareController()
        staib_control.windll.LoadLibrary.assert_called_once_with(str(bundle_dir / "lib" / "x64" / "USB3000.dll"))

    def test_success_remembers_serial_and_index_without_enumerating(self):
        self.remember_device(index=2, serial="")
        controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertTrue(controller.device_open)
        self.assertFalse(controller.dummy_mode)
        self.assertEqual(self.opened_indices(), [2])
        self.dll.FindUSB3DAQ.assert_not_called()
        reloaded = AppConfig(self.path)
        self.assertEqual(reloaded.USB3000_DEVICE_INDEX, 2)
        self.assertEqual(reloaded.USB3000_SERIAL_NUMBER, "12345678")
        self.assertEqual(reloaded.PLC_COM_PORT, "COM3")

    def test_failed_open_finds_remembered_device_after_index_changes(self):
        self.remember_device()
        self.dll.FindUSB3DAQ.return_value = 3
        self.dll.USB3OpenDevice.side_effect = [-1, -1, 0, 0]
        self.dll.USB3ReadDevcieSN.side_effect = [87654321, 12345678]
        controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertEqual(self.opened_indices(), [0, 0, 1, 2])
        self.assertEqual(self.closed_indices(), [1])
        self.assertEqual(controller.DevIndex.value, 2)
        self.assertTrue(controller.device_open)
        self.assertFalse(controller.dummy_mode)
        self.assertEqual(AppConfig(self.path).USB3000_DEVICE_INDEX, 2)
        controller.set_voltage(controller.GRID, 1.5)
        self.assertEqual(self.dll.SetUSB3AoImmediately.call_args.args[0].value, 2)
        controller.close_device()
        self.assertEqual(self.closed_indices(), [1, 2])
        self.assertFalse(controller.device_open)

    def test_reused_index_is_rejected_before_searching_for_saved_serial(self):
        self.remember_device()
        self.dll.FindUSB3DAQ.return_value = 2
        self.dll.USB3ReadDevcieSN.side_effect = [87654321, 87654321, 12345678]
        controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertEqual(self.opened_indices(), [0, 0, 1])
        self.assertEqual(self.closed_indices(), [0, 0])
        self.assertEqual(controller.DevIndex.value, 1)
        self.assertEqual(AppConfig(self.path).USB3000_SERIAL_NUMBER, "12345678")
        self.dll.SetUSB3AoImmediately.assert_not_called()

    def test_unmatched_devices_close_before_virtual_fallback_and_keep_saved_identity(self):
        self.remember_device()
        original = self.path.read_bytes()
        self.dll.FindUSB3DAQ.return_value = 2
        self.dll.USB3ReadDevcieSN.return_value = 87654321
        controller = staib_control.HardwareController()
        self.assertFalse(controller.open_device())
        self.assertEqual(self.opened_indices(), [0, 0, 1])
        self.assertEqual(self.closed_indices(), [0, 0, 1])
        self.assertFalse(controller.device_open)
        self.assertTrue(controller.dummy_mode)
        self.assertEqual(self.path.read_bytes(), original)
        controller.set_voltage(controller.GRID, 1.5)
        self.dll.SetUSB3AoImmediately.assert_not_called()

    def test_empty_device_list_falls_back_without_overwriting_config(self):
        self.remember_device()
        original = self.path.read_bytes()
        self.dll.USB3OpenDevice.return_value = -1
        controller = staib_control.HardwareController()
        self.assertFalse(controller.open_device())
        self.dll.FindUSB3DAQ.assert_called_once()
        self.assertTrue(controller.dummy_mode)
        self.assertEqual(self.path.read_bytes(), original)

    def test_first_run_retries_configured_index_after_refresh(self):
        self.dll.USB3OpenDevice.side_effect = [-1, 0]
        self.dll.FindUSB3DAQ.return_value = 1
        controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertEqual(self.opened_indices(), [0, 0])
        self.assertEqual(AppConfig(self.path).USB3000_SERIAL_NUMBER, "12345678")

    def test_failed_identity_read_rejects_device_when_serial_is_saved(self):
        self.remember_device()
        self.dll.USB3ReadDevcieSN.return_value = -4
        controller = staib_control.HardwareController()
        self.assertFalse(controller.open_device())
        self.assertEqual(self.closed_indices(), [0])
        self.assertTrue(controller.dummy_mode)
        self.assertEqual(AppConfig(self.path).USB3000_SERIAL_NUMBER, "12345678")

    def test_first_run_identity_error_keeps_connection_and_leaves_serial_empty(self):
        self.dll.USB3ReadDevcieSN.return_value = -4
        controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertTrue(controller.device_open)
        self.assertFalse(controller.dummy_mode)
        self.assertEqual(AppConfig(self.path).USB3000_SERIAL_NUMBER, "")

    def test_enumeration_error_reaches_virtual_fallback(self):
        self.remember_device()
        self.dll.USB3OpenDevice.return_value = -1
        self.dll.FindUSB3DAQ.side_effect = OSError("disconnected")
        controller = staib_control.HardwareController()
        self.assertFalse(controller.open_device())
        self.assertTrue(controller.dummy_mode)

    def test_config_save_failure_keeps_real_device_connected(self):
        controller = staib_control.HardwareController()
        original = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("read only")):
            self.assertTrue(controller.open_device())
        self.assertTrue(controller.device_open)
        self.assertFalse(controller.dummy_mode)
        self.assertEqual(self.path.read_bytes(), original)

    def test_already_open_device_does_not_reopen_or_reenumerate(self):
        controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertTrue(controller.open_device())
        self.assertEqual(self.opened_indices(), [0])
        self.dll.FindUSB3DAQ.assert_not_called()

    def test_missing_dll_keeps_existing_virtual_mode_without_saving_identity(self):
        original = self.path.read_bytes()
        with patch.object(staib_control.windll, "LoadLibrary", side_effect=OSError("missing DLL")):
            controller = staib_control.HardwareController()
        self.assertTrue(controller.open_device())
        self.assertTrue(controller.dummy_mode)
        self.assertEqual(self.path.read_bytes(), original)
        self.dll.USB3OpenDevice.assert_not_called()


if __name__ == "__main__":
    unittest.main()
