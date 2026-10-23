import io
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from serial.tools.list_ports_common import ListPortInfo

from app_config import AppConfig
import staib_control


CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.ini"


def serial_port(device, serial_number=None, hwid="n/a", description="USB RS485"):
    info = ListPortInfo(device)
    info.serial_number = serial_number
    info.vid = 0x0403 if serial_number else None
    info.pid = 0x6001 if serial_number else None
    info.hwid = hwid
    info.description = description
    return info


def modbus_client(connected=True):
    client = Mock()
    client.connect.return_value = connected
    client.read_holding_registers.return_value = SimpleNamespace(isError=lambda: False, registers=[0])
    return client


class PLCConnectionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "config.ini"
        self.path.write_bytes(CONFIG_PATH.read_bytes())
        self.config = AppConfig(self.path)
        self.enterContext(patch.object(staib_control, "config", self.config))
        self.output = self.enterContext(patch.object(sys, "stdout", io.StringIO()))
        self.clients = {"COM3": modbus_client()}
        self.factory = self.enterContext(patch.object(
            staib_control, "ModbusSerialClient", side_effect=lambda **kwargs: self.clients[kwargs["port"]]
        ))
        self.ports = self.enterContext(patch.object(staib_control.list_ports, "comports", return_value=[]))

    def remember_usb_adapter(self):
        self.config.save_values("plc", {"PLC_COM_PORT": "COM3", "PLC_HARDWARE_ID": "VID:PID=0403:6001 SER=adapter-123"})

    def assert_real_connection(self, controller, port):
        self.assertTrue(controller.device_open)
        self.assertFalse(controller.dummy_mode)
        self.assertEqual(controller.port, port)
        self.assertIs(controller.client, self.clients[port])

    def test_first_connection_saves_mac_usb_identity_and_port_only_after_plc_responds(self):
        self.ports.return_value = [serial_port(
            "COM3", "adapter-123", description="RS485 MAC=aa-bb-cc-dd-ee-ff"
        )]
        original = self.path.read_bytes()
        controller = staib_control.PLCController()

        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM3")
        saved = AppConfig(self.path)
        self.assertEqual(saved.PLC_COM_PORT, "COM3")
        self.assertEqual(saved.PLC_MAC_ADDRESS, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(saved.PLC_HARDWARE_ID, "VID:PID=0403:6001 SER=adapter-123")
        self.assertEqual(self.path.read_bytes(), original.replace(
            b"PLC_MAC_ADDRESS =", b"PLC_MAC_ADDRESS =AA:BB:CC:DD:EE:FF"
        ).replace(b"PLC_HARDWARE_ID =", b"PLC_HARDWARE_ID =VID:PID=0403:6001 SER=adapter-123"))
        self.clients["COM3"].read_holding_registers.assert_called_once_with(address=0, count=1, device_id=1)
        self.clients["COM3"].write_register.assert_not_called()

    def test_changed_com_and_usb_location_recover_by_serial_and_persist_for_next_start(self):
        self.remember_usb_adapter()
        self.clients["COM3"].connect.return_value = False
        self.clients["COM8"] = modbus_client()
        self.ports.return_value = [
            serial_port("COM5", "other-adapter"),
            serial_port("COM8", "adapter-123", hwid="USB VID:PID=0403:6001 SER=adapter-123 LOCATION=9-2"),
        ]
        controller = staib_control.PLCController()

        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM8")
        self.clients["COM3"].close.assert_called_once()
        self.assertEqual([call.kwargs["port"] for call in self.factory.call_args_list], ["COM3", "COM8"])
        self.factory.assert_called_with(port="COM8", baudrate=9600, bytesize=8, parity="N", stopbits=1, timeout=3)
        self.assertEqual(AppConfig(self.path).PLC_COM_PORT, "COM8")
        controller.close_device()
        with patch.object(staib_control, "config", AppConfig(self.path)):
            next_controller = staib_control.PLCController()
            self.assertTrue(next_controller.open_device())
        self.assert_real_connection(next_controller, "COM8")
        self.assertEqual(self.factory.call_args.kwargs["port"], "COM8")

    def test_recovers_by_mac_despite_address_format_and_hardware_id_changes(self):
        self.config.save_values("plc", {"PLC_MAC_ADDRESS": "aa-bb-cc-dd-ee-ff"})
        self.clients["COM3"].connect.return_value = False
        self.clients["COM8"] = modbus_client()
        self.ports.return_value = [serial_port("COM8", hwid="BLUETOOTH MAC=AA:BB:CC:DD:EE:FF")]

        controller = staib_control.PLCController()
        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM8")
        self.assertEqual(AppConfig(self.path).PLC_MAC_ADDRESS, "AA:BB:CC:DD:EE:FF")

    def test_recovers_by_hardware_id_when_adapter_has_no_serial_or_mac(self):
        hardware_id = "USB VID:PID=1A86:7523 LOCATION=1-2"
        self.config.save_values("plc", {"PLC_HARDWARE_ID": hardware_id})
        self.clients["COM3"].connect.return_value = False
        self.clients["COM8"] = modbus_client()
        self.ports.return_value = [serial_port("COM8", hwid=hardware_id)]

        controller = staib_control.PLCController()
        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM8")
        self.assertEqual(AppConfig(self.path).PLC_HARDWARE_ID, hardware_id)

    def test_open_com_without_plc_response_still_tries_saved_adapter(self):
        for response in (SimpleNamespace(isError=lambda: True), OSError("PLC disconnected")):
            with self.subTest(response=response):
                self.remember_usb_adapter()
                if isinstance(response, Exception):
                    self.clients["COM3"].read_holding_registers.side_effect = response
                else:
                    self.clients["COM3"].read_holding_registers.return_value = response
                self.clients["COM8"] = modbus_client()
                self.ports.return_value = [serial_port("COM8", "adapter-123")]
                controller = staib_control.PLCController()

                self.assertTrue(controller.open_device())
                self.assert_real_connection(controller, "COM8")

    def test_reassigned_configured_com_does_not_overwrite_saved_adapter_identity(self):
        self.remember_usb_adapter()
        self.clients["COM8"] = modbus_client()
        self.ports.return_value = [serial_port("COM3", "other-adapter"), serial_port("COM8", "adapter-123")]

        controller = staib_control.PLCController()
        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM8")
        self.clients["COM3"].close.assert_called_once()
        self.assertEqual(AppConfig(self.path).PLC_HARDWARE_ID, "VID:PID=0403:6001 SER=adapter-123")

    def test_missing_saved_adapter_falls_back_without_opening_unrelated_com_or_changing_config(self):
        self.remember_usb_adapter()
        self.clients["COM3"].connect.return_value = False
        self.ports.return_value = [serial_port("COM8", "other-adapter")]
        original = self.path.read_bytes()
        controller = staib_control.PLCController()

        self.assertFalse(controller.open_device())

        self.assertTrue(controller.dummy_mode)
        self.assertFalse(controller.device_open)
        self.assertIsNone(controller.client)
        self.assertEqual(self.path.read_bytes(), original)
        self.factory.assert_called_once()
        controller.write_valve_input(100)
        self.clients["COM3"].write_register.assert_not_called()

    def test_matched_com_failure_closes_clients_and_keeps_config(self):
        for failure in (False, OSError("port busy")):
            with self.subTest(failure=failure):
                self.remember_usb_adapter()
                self.clients["COM3"] = modbus_client(False)
                self.clients["COM8"] = modbus_client(False)
                if isinstance(failure, Exception):
                    self.clients["COM8"].connect.side_effect = failure
                self.ports.return_value = [serial_port("COM8", "adapter-123")]
                original = self.path.read_bytes()
                controller = staib_control.PLCController()

                self.assertFalse(controller.open_device())

                self.assertTrue(controller.dummy_mode)
                self.assertFalse(controller.device_open)
                self.clients["COM3"].close.assert_called_once()
                self.clients["COM8"].close.assert_called_once()
                self.assertEqual(self.path.read_bytes(), original)

    def test_initial_client_creation_error_still_scans_and_connects(self):
        self.remember_usb_adapter()
        self.clients["COM8"] = modbus_client()
        self.factory.side_effect = [OSError("old port unavailable"), self.clients["COM8"]]
        self.ports.return_value = [serial_port("COM8", "adapter-123")]

        controller = staib_control.PLCController()
        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM8")

    def test_enumeration_failure_uses_existing_virtual_fallback(self):
        self.remember_usb_adapter()
        self.clients["COM3"].connect.return_value = False
        self.ports.side_effect = OSError("enumeration unavailable")
        original = self.path.read_bytes()
        controller = staib_control.PLCController()

        self.assertFalse(controller.open_device())

        self.assertTrue(controller.dummy_mode)
        self.assertFalse(controller.device_open)
        self.assertEqual(self.path.read_bytes(), original)

    def test_enumeration_failure_does_not_break_connected_plc_or_erase_saved_identity(self):
        self.remember_usb_adapter()
        self.ports.side_effect = OSError("enumeration unavailable")
        original = self.path.read_bytes()
        controller = staib_control.PLCController()

        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM3")
        self.assertEqual(self.path.read_bytes(), original)

    def test_config_save_failure_keeps_recovered_plc_connected_and_reports_error(self):
        self.remember_usb_adapter()
        self.clients["COM3"].connect.return_value = False
        self.clients["COM8"] = modbus_client()
        self.ports.return_value = [serial_port("COM8", "adapter-123")]
        original = self.path.read_bytes()
        controller = staib_control.PLCController()

        with patch.object(self.config, "save_values", side_effect=PermissionError("read only")):
            self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM8")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIn("read only", self.output.getvalue())

    def test_temporary_missing_identifiers_do_not_erase_saved_identity_or_break_connection(self):
        self.remember_usb_adapter()
        self.ports.return_value = [serial_port("COM3")]
        original = self.path.read_bytes()
        controller = staib_control.PLCController()

        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM3")
        self.assertEqual(self.path.read_bytes(), original)

    def test_closed_connection_can_be_opened_again(self):
        self.ports.return_value = [serial_port("COM3", "adapter-123")]
        controller = staib_control.PLCController()
        self.assertTrue(controller.open_device())
        controller.close_device()
        self.assertFalse(controller.device_open)
        self.clients["COM3"].close.assert_called_once()

        self.assertTrue(controller.open_device())

        self.assert_real_connection(controller, "COM3")
        self.assertEqual(self.factory.call_count, 2)


if __name__ == "__main__":
    unittest.main()
