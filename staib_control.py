import sys
import time
import math
import configparser
import re
from ctypes import windll, c_int, c_char, c_float
from pathlib import Path

from app_config import AppConfig
from serial.tools import list_ports

from PySide6.QtWidgets import (
	QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
	QLabel, QSlider, QMessageBox, QPushButton, QTextEdit
)
from PySide6.QtCore import Qt, Signal, QObject, QTimer
from PySide6.QtGui import QPainter, QColor, QBrush, QFont, QTextCursor, QIcon

# 尝试导入 pymodbus 库
try:
	from pymodbus.client import ModbusSerialClient
except ImportError:
	print("错误: 未找到 pymodbus 库。")
	print("请通过 'pip install pymodbus' 命令安装。")
	sys.exit(1)

# 从程序目录读取配置，不依赖启动时的工作目录。
config = AppConfig()


# =============================================================================
# 0. Custom Stream for Logging
# =============================================================================
class Stream(QObject):
	"""自定义流对象，用于将 print 输出重定向到 QTextEdit。"""
	newText = Signal(str)

	def write(self, text):
		self.newText.emit(str(text))

	def flush(self):
		pass


# =============================================================================
# 1. Hardware Controller Classes
# =============================================================================
class HardwareController:
	"""处理与 USB3000.dll 的所有交互。"""

	def __init__(self):
		self.dll = None
		self.device_open = False
		self.dummy_mode = False
		# --- 引脚定义 ---
		self.DevIndex = c_int(config.USB3000_DEVICE_INDEX)
		self.GRID = c_char(1)
		self.FOCUS = c_char(2)
		self.BEAM_BLANKING = c_char(3)
		self.FILAMENT = c_char(4)
		self.ENERGY = c_char(5)
		self.DEFLECTION_X = c_char(6)
		self.DEFLECTION_Y = c_char(7)
		self.BEAM_ROCKING = c_char(8)
		self.COMPUTER_CONTROL = c_char(11)

		try:
			dll_path = Path(__file__).resolve().parent / 'lib' / 'x64' / 'USB3000.dll'
			self.dll = windll.LoadLibrary(str(dll_path))
			print("成功加载 USB3000.dll")
		except OSError as e:
			print(f"无法加载 USB3000.dll: {e}")
			print("--- USB3000 将以虚拟模式运行 ---")
			self.dummy_mode = True

	def open_device(self) -> bool:
		if self.device_open:
			return True
		if self.dummy_mode:
			self.device_open = True
			return True
		if self.dll:
			if self._try_open_device(self.DevIndex.value):
				return True
			print("原 USB3 设备连接失败，正在重新枚举采集卡...")
			try:
				device_count = self.dll.FindUSB3DAQ()
				if config.USB3000_SERIAL_NUMBER:
					for index in range(max(0, device_count)):
						if self._try_open_device(index):
							return True
				else:
					# 首次连接尚无序列号时，刷新设备列表后重试原索引。
					if 0 <= self.DevIndex.value < device_count and self._try_open_device(self.DevIndex.value):
						return True
			except (OSError, AttributeError) as e:
				print(f"重新枚举 USB3 设备失败: {e}")
			print("错误: 未能找到并打开目标 USB3 设备，将以虚拟模式运行。")
			self.device_open = False
			self.dummy_mode = True
		return False

	def _read_serial_number(self, index):
		try:
			# SDK 返回数值序列号；负值为错误代码。设备必须已经打开。
			serial_number = self.dll.USB3ReadDevcieSN(c_int(index))
			if serial_number >= 0:
				return str(serial_number)
			print(f"读取 USB3 设备 {index} 序列号失败: {serial_number}")
		except (OSError, AttributeError) as e:
			print(f"读取 USB3 设备 {index} 序列号失败: {e}")
		return ""

	def _try_open_device(self, index):
		device_index = c_int(index)
		try:
			result = self.dll.USB3OpenDevice(device_index)
		except (OSError, AttributeError) as e:
			print(f"打开 USB3 设备 {index} 失败: {e}")
			return False
		if result != 0:
			print(f"打开 USB3 设备 {index} 失败，错误代码: {result}")
			return False
		serial_number = self._read_serial_number(index)
		if config.USB3000_SERIAL_NUMBER and serial_number != config.USB3000_SERIAL_NUMBER:
			# 枚举索引可能变化，未确认身份的采集卡不能用于后续输出。
			self.dll.USB3CloseDevice(device_index)
			print(f"USB3 设备 {index} 的序列号不匹配，已关闭。")
			return False
		self.DevIndex = device_index
		self.device_open = True
		self.dummy_mode = False
		print(f"USB3 设备已成功打开，索引: {index}，序列号: {serial_number or '未能读取'}。")
		values = {"USB3000_DEVICE_INDEX": index}
		if serial_number:
			values["USB3000_SERIAL_NUMBER"] = serial_number
		try:
			config.save_values("usb3000", values)
		except (OSError, ValueError, configparser.Error) as e:
			print(f"USB3 设备已连接，但无法保存设备配置到 {config.path}: {e}")
		return True

	def close_device(self):
		if self.device_open and not self.dummy_mode and self.dll:
			self.dll.USB3CloseDevice(self.DevIndex)
			print("USB3 设备已关闭。")
		self.device_open = False

	def set_voltage(self, channel: c_char, voltage: float):
		if self.dummy_mode:
			print(f"dummy_mode: 设置通道 {ord(channel.value)} 为 {voltage:.2f} V")
			return
		if self.device_open and self.dll:
			self.dll.SetUSB3AoImmediately(self.DevIndex, channel, c_float(voltage))


class PLCController:
	"""处理与PLC的所有Modbus RS485通信。"""

	def __init__(self):
		self.client = None
		self.device_open = False
		self.dummy_mode = False
		self.slave_id = config.PLC_SLAVE_ID
		self.valve_state_addr = 0  # 对应 40001
		self.valve_input_addr = 2  # 对应 40003
		self.port = config.PLC_COM_PORT

	def _create_client(self, port):
		try:
			return ModbusSerialClient(
				port=port,
				baudrate=config.PLC_BAUD_RATE,
				bytesize=config.PLC_DATA_BITS,
				parity=config.PLC_PARITY,
				stopbits=config.PLC_STOP_BITS,
				timeout=3
			)
		except Exception as e:
			print(f"初始化 Modbus 客户端失败 ({port}): {e}")
			return None

	@staticmethod
	def _list_ports():
		try:
			return list(list_ports.comports())
		except Exception as e:
			print(f"枚举 PLC 串口失败: {e}")
			return []

	@staticmethod
	def _port_identifiers(port_info):
		"""串口通常没有网卡 MAC，优先使用设备暴露的 MAC 或 USB 唯一序列号。"""
		serial_number = port_info.serial_number or ""
		mac = ""
		for value in (serial_number, port_info.hwid or "", port_info.description or ""):
			match = re.search(r"(?i)(?<![0-9a-f])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f])", value)
			if match:
				mac = match.group().replace("-", ":").upper()
				break
		if serial_number:
			# 不包含 LOCATION，换 USB 插孔或 COM 编号后仍能匹配同一转换器。
			hardware_id = f"SER={serial_number}"
			if port_info.vid is not None and port_info.pid is not None:
				hardware_id = f"VID:PID={port_info.vid:04X}:{port_info.pid:04X} {hardware_id}"
		else:
			hardware_id = port_info.hwid or ""
			if hardware_id.lower() == "n/a":
				hardware_id = ""
		return mac, hardware_id

	def _matches_saved_device(self, port_info):
		mac, hardware_id = self._port_identifiers(port_info)
		if config.PLC_MAC_ADDRESS and mac:
			return mac.replace(":", "").casefold() == re.sub(r"[:-]", "", config.PLC_MAC_ADDRESS).casefold()
		return bool(config.PLC_HARDWARE_ID and hardware_id.casefold() == config.PLC_HARDWARE_ID.casefold())

	def _remember_device(self, port_info):
		values = {"PLC_COM_PORT": self.port}
		if port_info is not None:
			mac, hardware_id = self._port_identifiers(port_info)
			if mac:
				values["PLC_MAC_ADDRESS"] = mac
			if hardware_id:
				values["PLC_HARDWARE_ID"] = hardware_id
			if not mac and not hardware_id:
				print("当前串口未提供 MAC 或硬件标识，无法按设备标识找回端口。")
		try:
			config.save_values("plc", values)
		except (OSError, ValueError, configparser.Error) as e:
			print(f"PLC 已连接，但无法保存串口配置到 {config.path}: {e}")

	def _close_client(self):
		if self.client is not None:
			try:
				self.client.close()
			except Exception as e:
				print(f"关闭 PLC 串口失败: {e}")
		self.client = None
		self.device_open = False

	def _try_connect(self):
		print(f"准备连接到 {self.port} (PLC从站地址: {self.slave_id})...")
		try:
			if self.client is not None and self.client.connect():
				# 打开 COM 不代表 PLC 有响应；只读状态寄存器，避免误记无关串口。
				response = self.client.read_holding_registers(address=self.valve_state_addr, count=1, device_id=self.slave_id)
				if not response.isError() and response.registers:
					self.device_open = True
					self.dummy_mode = False
					print(f"PLC 连接成功！({self.port})")
					return True
				print(f"串口 {self.port} 已打开，但 PLC 未返回有效状态。")
		except Exception as e:
			print(f"连接 PLC 失败 ({self.port}): {e}")
		self._close_client()
		return False

	def open_device(self) -> bool:
		if self.device_open:
			return True
		if self.dummy_mode:
			print("--- PLC 将以虚拟模式运行 ---")
			self.dummy_mode = True
			self.device_open = True
			return True

		ports = None
		self.client = self._create_client(self.port)
		if self._try_connect():
			ports = self._list_ports()
			port_info = next((info for info in ports if info.device.casefold() == self.port.casefold()), None)
			has_saved_id = bool(config.PLC_MAC_ADDRESS or config.PLC_HARDWARE_ID)
			has_current_id = port_info is not None and any(self._port_identifiers(port_info))
			if not has_current_id or not has_saved_id or self._matches_saved_device(port_info):
				self._remember_device(port_info)
				return True
			print(f"串口 {self.port} 的设备标识与已保存的 PLC 不符，继续查找原设备。")
			self._close_client()

		print("原 PLC 串口连接失败，正在按已保存的设备标识查找串口...")
		if ports is None:
			ports = self._list_ports()
		attempted_ports = {self.port.casefold()}
		for port_info in ports:
			if port_info.device.casefold() in attempted_ports or not self._matches_saved_device(port_info):
				continue
			self.port = port_info.device
			attempted_ports.add(self.port.casefold())
			self.client = self._create_client(self.port)
			if self._try_connect():
				self._remember_device(port_info)
				return True

		print("未能连接到目标 PLC，阀门控制将以虚拟模式运行。")
		self.dummy_mode = True
		self.device_open = False
		return False

	def close_device(self):
		if self.device_open and not self.dummy_mode and self.client:
			self._close_client()
			print("PLC 连接已关闭。")
		self.device_open = False

	def read_valve_state(self) -> int:
		"""读取阀门状态 (地址 40001)。"""
		if self.dummy_mode or not self.device_open:
			state = 0  # 虚拟模式下假装阀门已关闭
			print(f"dummy_mode: 读取阀门状态 = {state}")
			return state

		response = self.client.read_holding_registers(address=self.valve_state_addr, count=1, device_id=self.slave_id)
		if not response.isError():
			value = response.registers[0]
			# print(f"成功读取地址 40001 的值: {value}")
			return value
		else:
			print(f"读取地址 40001 失败: {response}")
			return -1

	def write_valve_input(self, value: int):
		"""写入阀门行程 (地址 40003)。"""
		if not (0 <= value <= 100):
			print(f"错误: 阀门输入值 {value} 超出范围 (0-100)")
			return

		if self.dummy_mode or not self.device_open:
			print(f"dummy_mode: 写入阀门行程 = {value}")
			return

		response = self.client.write_register(address=self.valve_input_addr, value=value, device_id=self.slave_id)
		if not response.isError():
			print(f"成功写入值 {value} 到地址 40003")
		else:
			print(f"写入地址 40003 失败: {response}")


# =============================================================================
# 2. Ramping Manager Class
# =============================================================================
class RampingManager(QObject):
	"""管理所有适用通道的电压ramp。"""

	def __init__(self, controller: HardwareController, parent=None):
		super().__init__(parent)
		self.controller = controller
		self._targets = {}
		self._currents = {}
		self._ramps = {}
		self._timer = QTimer(self)
		self._timer.setInterval(50)
		self._timer.timeout.connect(self._update_all_voltages)
		self._last_update_time = 0

	def start(self):
		self._last_update_time = time.time()
		self._timer.start()

	def set_initial_state(self, channel: c_char, voltage: float, ramp_rate: float):
		self._targets[channel.value] = voltage
		self._currents[channel.value] = voltage
		self._ramps[channel.value] = ramp_rate
		self.controller.set_voltage(channel, voltage)

	def set_target(self, channel: c_char, voltage: float, ramp_rate: float):
		if channel.value not in self._currents:
			self._currents[channel.value] = 0.0
		self._targets[channel.value] = voltage
		self._ramps[channel.value] = ramp_rate

	def _update_all_voltages(self):
		now = time.time()
		delta_t = now - self._last_update_time
		self._last_update_time = now
		if delta_t <= 0: return

		for ch_val, target_v in self._targets.items():
			current_v = self._currents.get(ch_val, 0.0)
			if abs(current_v - target_v) < 0.001: continue
			ramp_rate = self._ramps.get(ch_val, 1.0)
			max_change = ramp_rate * delta_t
			new_v = min(current_v + max_change, target_v) if target_v > current_v else max(current_v - max_change,
																						   target_v)
			self._currents[ch_val] = new_v
			self.controller.set_voltage(c_char(ch_val), new_v)


# =============================================================================
# 3. Custom Widget Classes
# =============================================================================
class ToggleSwitch(QWidget):
	stateChanged = Signal(int)

	def __init__(self, parent=None, width=60):
		super().__init__(parent)
		self.setFixedSize(width, 30)
		self._checked = False
		self.setCursor(Qt.CursorShape.PointingHandCursor)

	def isChecked(self): return self._checked

	def setChecked(self, checked):
		if self._checked != checked:
			self._checked = checked
			self.stateChanged.emit(5 if self._checked else 0)
			self.update()

	def mousePressEvent(self, event):
		self.setChecked(not self._checked)
		super().mousePressEvent(event)

	def paintEvent(self, event):
		p = QPainter(self)
		p.setRenderHint(QPainter.RenderHint.Antialiasing)
		bg = QColor("#4CAF50") if self._checked else QColor("#BDBDBD")
		p.setPen(Qt.PenStyle.NoPen)
		p.setBrush(QBrush(bg))
		p.drawRoundedRect(self.rect(), 15, 15)
		pos = self.width() - 26 if self._checked else 4
		p.setBrush(QBrush(QColor("#FFFFFF")))
		p.drawEllipse(pos, 4, 22, 22)


class ToggleControl(QWidget):
	stateChanged = Signal(int)

	def __init__(self, name: str, parent=None):
		super().__init__(parent)
		layout = QVBoxLayout(self)
		layout.setContentsMargins(0, 5, 0, 5)
		layout.setSpacing(5)
		self.label = QLabel(name)
		self.label.setFont(QFont("Arial", 10, QFont.Weight.Bold))
		self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
		self.switch = ToggleSwitch()
		self.switch.stateChanged.connect(self.stateChanged)
		sw_layout = QHBoxLayout()
		sw_layout.addStretch()
		sw_layout.addWidget(self.switch)
		sw_layout.addStretch()
		layout.addWidget(self.label)
		layout.addLayout(sw_layout)


class ValueSlider(QWidget):
	"""通用滑块控件，可自定义范围和单位。"""
	valueChanged = Signal(float)

	def __init__(self, name: str, min_v: float, max_v: float, unit: str = "V", parent=None):
		super().__init__(parent)
		self.min_v, self.max_v, self.unit = min_v, max_v, unit
		self._value = 0.0
		self.slider_min, self.slider_max = 0, 1000
		layout = QGridLayout(self)
		layout.setContentsMargins(0, 5, 0, 5)
		self.name_label = QLabel(name)
		self.name_label.setFont(QFont("Arial", 10, QFont.Weight.Bold))
		self.slider = QSlider(Qt.Orientation.Horizontal)
		self.slider.setRange(self.slider_min, self.slider_max)
		self.value_label = QLabel(f"0.00 {self.unit}")
		self.value_label.setMinimumWidth(60)
		self.value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		layout.addWidget(self.name_label, 0, 0)
		layout.addWidget(self.slider, 1, 0)
		layout.addWidget(self.value_label, 1, 1)
		self.slider.valueChanged.connect(self._on_slider_change)

	def setValue(self, value: float):
		self._value = float(value)
		self.slider.blockSignals(True)
		pos = self.slider_min + ((value - self.min_v) / (self.max_v - self.min_v)) * (self.slider_max - self.slider_min)
		self.slider.setValue(int(pos))
		self.value_label.setText(f"{value:.2f} {self.unit}")
		self.slider.blockSignals(False)
		self.valueChanged.emit(value)

	def value(self):
		return round(self._value, 2)

	def _on_slider_change(self, pos: int):
		value = self.min_v + (pos / self.slider_max) * (self.max_v - self.min_v)
		self._value = value
		self.value_label.setText(f"{value:.2f} {self.unit}")
		self.valueChanged.emit(value)


class StateDisplay(QWidget):
	"""用于显示PLC状态的控件。"""

	def __init__(self, name: str, parent=None):
		super().__init__(parent)
		self.setMinimumHeight(60)
		layout = QVBoxLayout(self)
		name_label = QLabel(name)
		name_label.setFont(QFont("Arial", 10, QFont.Weight.Bold))
		name_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

		val_layout = QHBoxLayout()
		self.indicator = QWidget()
		self.indicator.setFixedSize(20, 20)
		self.value_label = QLabel("N/A")
		self.value_label.setFont(QFont("Arial", 12, QFont.Weight.Bold))

		val_layout.addStretch()
		val_layout.addWidget(self.indicator)
		val_layout.addWidget(self.value_label)
		val_layout.addStretch()

		layout.addWidget(name_label)
		layout.addLayout(val_layout)
		self.setState(-1)

	def setState(self, state: int):
		# 更新：0=关闭, 1=打开, 2=中间状态
		state_map = {
			0: ("Closed", "#4CAF50"),       # 绿色
			1: ("Open", "#FBC02D"),         # 黄色
			2: ("Intermediate", "#D32F2F"), # 红色
			-1: ("Unknown", "#BDBDBD")      # 灰色
		}
		text, color = state_map.get(state, ("Error", "#000000"))
		self.value_label.setText(f"{state} ({text})")
		self.indicator.setStyleSheet(f"background-color: {color}; border-radius: 10px;")


# =============================================================================
# 4. Main Application Window
# =============================================================================
class MainWindow(QMainWindow):
	def __init__(self):
		super().__init__()
		self.setWindowTitle("Staib Instruments Control Panel")
		self.setMinimumSize(1000, 600)
		self._is_shutting_down = False
		self.is_valve_busy = False  # 阀门忙碌状态标志

		self.controller = HardwareController()
		self.plc_controller = PLCController()
		self.ramping_manager = RampingManager(self.controller, self)

		central_widget = QWidget()
		self.setCentralWidget(central_widget)
		main_layout = QVBoxLayout(central_widget)

		# --- 顶部布局 ---
		top_layout = QGridLayout()
		top_layout.setContentsMargins(10, 10, 10, 10)
		top_layout.setSpacing(10)
		self.comp_ctrl = ToggleControl("手动控制 / 软件控制")
		self.comp_ctrl.stateChanged.connect(self.safe_toggle_computer_control)
		top_layout.addWidget(self.comp_ctrl, 0, 0)
		preset_button_layout = QGridLayout()
		preset_button_layout.setHorizontalSpacing(15)
		preset_button_layout.setVerticalSpacing(4)
		self.idle_button = QPushButton("Idle")
		self.idle_button.setMinimumWidth(75)
		self.work_button = QPushButton("Work")
		self.work_button.setMinimumWidth(75)
		self.refresh_idle_button = QPushButton("记录 Idle 预设")
		self.refresh_idle_button.setToolTip("将当前 ENERGY 和 FILAMENT 保存为 Idle 预设")
		self.refresh_work_button = QPushButton("记录 Work 预设")
		self.refresh_work_button.setToolTip("将当前 ENERGY 和 FILAMENT 保存为 Work 预设")
		self.refresh_idle_button.setStyleSheet("font-size: 8pt; padding: 3px 6px;")
		self.refresh_work_button.setStyleSheet("font-size: 8pt; padding: 3px 6px;")
		self.idle_button.setStyleSheet("padding: 8px; font-weight: bold;")
		self.work_button.setStyleSheet("padding: 8px; font-weight: bold;")
		preset_button_layout.addWidget(self.idle_button, 0, 0)
		preset_button_layout.addWidget(self.work_button, 0, 1)
		preset_button_layout.addWidget(self.refresh_idle_button, 1, 0)
		preset_button_layout.addWidget(self.refresh_work_button, 1, 1)
		top_layout.addLayout(preset_button_layout, 0, 1, Qt.AlignmentFlag.AlignCenter)
		self.beam_blank = ToggleControl("BEAM BLANKING（遮挡 / 打开）")
		self.beam_blank.stateChanged.connect(
			lambda v: self.controller.set_voltage(self.controller.BEAM_BLANKING, float(v)))
		top_layout.addWidget(self.beam_blank, 0, 2)
		top_layout.setColumnStretch(0, 1)
		top_layout.setColumnStretch(1, 1)
		top_layout.setColumnStretch(2, 1)
		main_layout.addLayout(top_layout)

		# --- 滑块布局 ---
		sliders_layout = QGridLayout()
		sliders_layout.setSpacing(20)
		sliders_layout.setContentsMargins(10, 10, 10, 10)
		self.energy_slider = ValueSlider("ENERGY（电压）", 0.0, 10.0)
		self.filament_slider = ValueSlider("FILAMENT（电子束流）", 0.0, 10.0)
		self.grid_slider = ValueSlider("GRID", 0.0, 10.0)
		self.focus_slider = ValueSlider("FOCUS", 0.0, 10.0)
		self.def_x_slider = ValueSlider("DEFLECTION X", -10.0, 10.0)
		self.def_y_slider = ValueSlider("DEFLECTION Y", -10.0, 10.0)
		self.beam_rock_slider = ValueSlider("BEAM ROCKING", -10.0, 10.0)
		sliders_layout.addWidget(self.energy_slider, 0, 0)
		sliders_layout.addWidget(self.filament_slider, 0, 1)
		sliders_layout.addWidget(self.grid_slider, 1, 0)
		sliders_layout.addWidget(self.focus_slider, 1, 1)
		sliders_layout.addWidget(self.def_x_slider, 2, 0)
		sliders_layout.addWidget(self.def_y_slider, 2, 1)

		# 【布局修改 1/3】: BEAM_ROCKING 现在只占用 (3, 0)
		sliders_layout.addWidget(self.beam_rock_slider, 3, 0)

		# --- PLC 阀门控制 (更新布局) ---
		self.valve_control = ToggleControl("插板阀（关 / 开）")
		self.valve_state_display = StateDisplay("插板阀状态")

		# 【布局修改 2/3】: 创建一个新容器来水平排列PLC控件
		plc_container = QWidget()
		plc_layout = QHBoxLayout(plc_container)
		plc_layout.setContentsMargins(0, 0, 0, 0)  # 确保紧凑
		plc_layout.addWidget(self.valve_control)
		plc_layout.addWidget(self.valve_state_display)

		# 【布局修改 3/3】: 将PLC容器添加到 (3, 1)，即 BEAM_ROCKING 旁边
		sliders_layout.addWidget(plc_container, 3, 1)

		# (原第4行控件已被移到第3行)
		# sliders_layout.addWidget(self.valve_input_slider, 4, 0)
		# sliders_layout.addWidget(self.valve_state_display, 4, 1)

		main_layout.addLayout(sliders_layout)
		main_layout.addStretch()

		# --- 输出面板 ---
		self.output_panel = QTextEdit()
		self.output_panel.setReadOnly(True)
		self.output_panel.setFont(QFont("Courier", 9))
		self.output_panel.setStyleSheet("background-color: #f0f0f0; border: 1px solid #ccc;")
		self.output_panel.setFixedHeight(150)
		main_layout.addWidget(self.output_panel)

		# --- 定时器 ---
		self.valve_read_timer = QTimer(self)
		self.valve_read_timer.timeout.connect(self.perform_periodic_valve_read)
		self.valve_read_counter = 0

		self.shutdown_poll_timer = QTimer(self)
		self.shutdown_poll_timer.timeout.connect(self.check_shutdown_progress)
		self.on_shutdown_complete_callback = None

		# --- 连接信号 ---
		# (此部分与上一版本完全相同)
		self.idle_button.clicked.connect(self.set_idle_state)
		self.work_button.clicked.connect(self.set_work_state)
		self.refresh_idle_button.clicked.connect(lambda: self.save_preset("idle"))
		self.refresh_work_button.clicked.connect(lambda: self.save_preset("working"))
		self.energy_slider.valueChanged.connect(
			lambda v: self.ramping_manager.set_target(self.controller.ENERGY, v, config.ENERGY_RAMP))
		self.filament_slider.valueChanged.connect(
			lambda v: self.ramping_manager.set_target(self.controller.FILAMENT, v, config.FILAMENT_RAMP))
		self.grid_slider.valueChanged.connect(lambda v: self.controller.set_voltage(self.controller.GRID, v))
		self.focus_slider.valueChanged.connect(lambda v: self.controller.set_voltage(self.controller.FOCUS, v))
		self.def_x_slider.valueChanged.connect(lambda v: self.controller.set_voltage(self.controller.DEFLECTION_X, v))
		self.def_y_slider.valueChanged.connect(lambda v: self.controller.set_voltage(self.controller.DEFLECTION_Y, v))
		self.beam_rock_slider.valueChanged.connect(
			lambda v: self.controller.set_voltage(self.controller.BEAM_ROCKING, v))
		self.valve_control.stateChanged.connect(self.on_valve_toggle_changed)

		# --- 初始化 ---
		self.setup_logging()
		self.open_devices_and_show_status()
		self.initialize_states()
		self.ramping_manager.start()

	#
	# =========================================================================
	# (以下所有的方法均与上一版本相同，此处为保持完整性而保留)
	# =========================================================================
	#

	def setup_logging(self):
		self._stream = Stream()
		self._stream.newText.connect(self.on_new_text)
		sys.stdout = self._stream
		self._original_stdout = sys.__stdout__

	def on_new_text(self, text: str):
		self.output_panel.moveCursor(QTextCursor.MoveOperation.End)
		self.output_panel.insertPlainText(text)

	def initialize_states(self):
		print("正在初始化通道状态...")
		# 模拟通道
		self.energy_slider.setValue(config.ENERGY_IDLE)
		self.filament_slider.setValue(config.FILAMENT_IDLE)
		self.grid_slider.setValue(config.GRID_CAL)
		self.focus_slider.setValue(config.FOCUS_CAL)
		self.def_x_slider.setValue(config.X_CAL)
		self.def_y_slider.setValue(config.Y_CAL)
		self.beam_rock_slider.setValue(config.BEAM_ROCK)
		self.ramping_manager.set_initial_state(self.controller.ENERGY, config.ENERGY_IDLE, config.ENERGY_RAMP)
		self.ramping_manager.set_initial_state(self.controller.FILAMENT, config.FILAMENT_IDLE, config.FILAMENT_RAMP)

		# PLC 通道 (更新：启动时关闭阀门)
		self.valve_control.switch.setChecked(False)  # (False 对应 0V 信号)
		self.plc_controller.write_valve_input(100)  # (False 对应 100 = Closed)

		# 启动后读取一次阀门状态
		initial_state = self.plc_controller.read_valve_state()
		self.valve_state_display.setState(initial_state)
		print("初始化完成。")

	def save_config_values(self, section, values):
		try:
			config.save_values(section, values)
		except (OSError, ValueError, configparser.Error) as e:
			print(f"保存配置失败: {e}")
			QMessageBox.warning(self, "保存配置失败", f"无法保存到 {config.path}。\n{e}")
			return False
		print(f"已保存 [{section}] 配置: {values}")
		return True

	def save_preset(self, section):
		preset_name = {"idle": "Idle", "working": "Work"}[section]
		suffix = preset_name.upper()
		energy = self.energy_slider.value()
		filament = self.filament_slider.value()
		answer = QMessageBox.question(
			self,
			f"确认记录 {preset_name} 预设",
			f"将用以下数值覆盖 {preset_name} 预设：\n\n"
			f"ENERGY：{energy:.2f} V\n"
			f"FILAMENT：{filament:.2f} V\n\n"
			"是否保存？",
			QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
			QMessageBox.StandardButton.Cancel,
		)
		if answer != QMessageBox.StandardButton.Save:
			return False
		return self.save_config_values(section, {
			f"ENERGY_{suffix}": energy,
			f"FILAMENT_{suffix}": filament,
		})

	def save_calibration(self):
		return self.save_config_values("calibration", {
			"GRID_CAL": self.grid_slider.value(),
			"FOCUS_CAL": self.focus_slider.value(),
			"X_CAL": self.def_x_slider.value(),
			"Y_CAL": self.def_y_slider.value(),
			"BEAM_ROCK": self.beam_rock_slider.value(),
		})

	def set_idle_state(self):
		if self.is_valve_busy:
			print("请等待电机运动完成")
			return
		print("设置状态为: Idle")
		self.energy_slider.setValue(config.ENERGY_IDLE)
		self.filament_slider.setValue(config.FILAMENT_IDLE)
		self.valve_control.switch.setChecked(False)

	def set_work_state(self):
		if self.is_valve_busy:
			print("请等待电机运动完成")
			return
		print("设置状态为: Work")
		self.energy_slider.setValue(config.ENERGY_WORK)
		self.filament_slider.setValue(config.FILAMENT_WORK)
		self.valve_control.switch.setChecked(True)

	def on_valve_toggle_changed(self, voltage_value: float):
		"""
		当阀门开关被切换时调用。
		voltage_value: 0.0 (Off) 或 5.0 (On)
		"""
		if self.is_valve_busy:
			print("请等待电机运动完成")
			# 改进：防止状态不同步，将开关恢复原状
			self.valve_control.switch.blockSignals(True)
			# voltage_value > 0 意味着刚被打开，重置为 False (Off)
			# voltage_value == 0 意味着刚被关闭，重置为 True (On)
			self.valve_control.switch.setChecked(voltage_value == 0)
			self.valve_control.switch.blockSignals(False)
			return

		# 映射:
		# Off (0V) -> 100 (Closed)
		# On  (5V) -> 0   (Open)
		plc_value = 100 if voltage_value == 0 else 0

		print(f"设置阀门为: {'Closed (100)' if plc_value == 100 else 'Open (0)'}")
		self.plc_controller.write_valve_input(plc_value)

		self.valve_read_timer.stop()  # 停止之前的读取序列
		QTimer.singleShot(1000, self.start_periodic_valve_read)

	def start_periodic_valve_read(self):
		print("1秒后开始连续读取阀门状态...")
		self.is_valve_busy = True  # 设置忙碌状态
		self.valve_read_counter = 0
		self.valve_read_timer.setInterval(1000)
		self.perform_periodic_valve_read()  # 立即执行第一次
		self.valve_read_timer.start()

	def perform_periodic_valve_read(self):
		if self.valve_read_counter >= 15:
			self.valve_read_timer.stop()
			self.is_valve_busy = False  # 清除忙碌状态
			print("阀门状态读取完成 (17秒，阀门正常会在15秒内完成整个行程)。")
			return

		# print(f"第 {self.valve_read_counter + 1}/15 次读取阀门状态...")
		state = self.plc_controller.read_valve_state()
		self.valve_state_display.setState(state)
		self.valve_read_counter += 1

	def open_devices_and_show_status(self):
		if not self.controller.open_device():
			QMessageBox.warning(self, "未能打开设备", "未能连接到采集卡 (USB3000)。\n程序将以虚拟模式运行。")
		if not self.plc_controller.open_device():
			QMessageBox.warning(self, "未能打开设备",
								f"未能连接到PLC ({config.PLC_COM_PORT})。\n阀门控制将以虚拟模式运行。")

	def initiate_safe_shutdown(self, on_complete):
		"""
		启动一个安全关闭序列: 1. 关闭阀门 -> 2. 执行后续回调。
		"""
		self.on_shutdown_complete_callback = on_complete

		current_valve_state = self.plc_controller.read_valve_state()
		# 更新：状态0是完全关闭
		if current_valve_state == 0:
			print("阀门已经关闭，直接继续。")
			if self.on_shutdown_complete_callback:
				self.on_shutdown_complete_callback()
			return

		print("安全关闭: 正在关闭阀门，请稍候...")
		self.plc_controller.write_valve_input(100)  # 更新：写入100来关闭
		self.shutdown_poll_timer.start(500)  # 每0.5秒检查一次状态

	def check_shutdown_progress(self):
		"""由 shutdown_poll_timer 调用的轮询函数。"""
		print("正在检查阀门状态...")
		state = self.plc_controller.read_valve_state()
		self.valve_state_display.setState(state)
		# 更新：状态0是完全关闭
		if state == 0:
			self.shutdown_poll_timer.stop()
			print("阀门已确认关闭。")
			if self.on_shutdown_complete_callback:
				self.on_shutdown_complete_callback()

	def _ramp_analog_to_idle_and_continue(self, final_action_callback):
		"""将模拟通道降至Idle状态，然后执行最终操作。"""
		current_e = self.ramping_manager._currents.get(self.controller.ENERGY.value, 0.0)
		current_f = self.ramping_manager._currents.get(self.controller.FILAMENT.value, 0.0)
		is_idle = math.isclose(current_e, config.ENERGY_IDLE) and math.isclose(current_f, config.FILAMENT_IDLE)

		delay_ms = 0
		if not is_idle:
			print("系统不处于 idle 状态，ramp到idle...")
			self.set_idle_state()
			time_e = abs(current_e - config.ENERGY_IDLE) / config.ENERGY_RAMP
			time_f = abs(current_f - config.FILAMENT_IDLE) / config.FILAMENT_RAMP
			delay_ms = int(max(time_e, time_f) * 1000) + 100
		else:
			print("系统已处于 Idle 状态。")

		print(f"预计ramp时间: {delay_ms / 1000:.1f} 秒。")
		QTimer.singleShot(delay_ms, final_action_callback)

	def _final_action_disable_control(self):
		"""最终操作：仅关闭 Computer Control，不退出程序。"""
		print("Ramp完成。关闭 Computer Control 以交由手动控制。")
		self.comp_ctrl.switch.blockSignals(True)
		self.comp_ctrl.switch.setChecked(False)
		self.comp_ctrl.switch.blockSignals(False)
		self.controller.set_voltage(self.controller.COMPUTER_CONTROL, 0.0)

	# 注意：此处不关闭设备或应用程序

	def _final_action_exit_app(self):
		"""最终操作：关闭 Computer Control 并完全退出程序。"""
		print("Ramp完成。关闭所有设备并退出。")
		self.comp_ctrl.switch.blockSignals(True)
		self.comp_ctrl.switch.setChecked(False)
		self.comp_ctrl.switch.blockSignals(False)
		self.controller.set_voltage(self.controller.COMPUTER_CONTROL, 0.0)
		self.controller.close_device()
		self.plc_controller.close_device()
		self.close()  # 再次调用 closeEvent，此时 _is_shutting_down 为 True

	def safe_toggle_computer_control(self, voltage_value: float):
		# 如果是打开 Computer Control，直接执行
		if voltage_value > 0:
			self.controller.set_voltage(self.controller.COMPUTER_CONTROL, voltage_value)
			return

		# 如果是关闭 Computer Control，启动安全关闭序列，但不退出程序
		print("请求关闭 Computer Control，启动安全关闭流程...")
		self.initiate_safe_shutdown(
			on_complete=lambda: self._ramp_analog_to_idle_and_continue(self._final_action_disable_control)
		)

	def closeEvent(self, event):
		if not self.save_calibration():
			event.ignore()
			return

		if self._is_shutting_down:
			print("正在关闭应用程序...")
			sys.stdout = self._original_stdout  # 恢复 stdout
			event.accept()
			return

		if not self.comp_ctrl.switch.isChecked():
			print("Computer Control 已关闭。直接退出。")
			self.controller.close_device()
			self.plc_controller.close_device()
			sys.stdout = self._original_stdout
			event.accept()
			return

		event.ignore()
		print("关闭请求：Computer Control 处于开启状态。")
		self._is_shutting_down = True
		# 启动安全关闭序列，并最终退出程序
		self.initiate_safe_shutdown(
			on_complete=lambda: self._ramp_analog_to_idle_and_continue(self._final_action_exit_app)
		)

# =============================================================================
# 5. Application Entry Point
# =============================================================================
if __name__ == "__main__":
	if sys.platform == "win32":
		# 在创建窗口前设置应用标识，供 Windows 任务栏识别和分组。
		windll.shell32.SetCurrentProcessExplicitAppUserModelID("StaibInstruments.USB3000.ControlPanel")
	app = QApplication(sys.argv)
	# PyInstaller 会将运行时资源放在打包后的 __file__ 所在目录。
	app_icon = QIcon(str(Path(__file__).resolve().with_name("staib_controller.ico")))
	app.setWindowIcon(app_icon)
	window = MainWindow()
	window.setWindowIcon(app_icon)
	window.show()
	sys.exit(app.exec())

