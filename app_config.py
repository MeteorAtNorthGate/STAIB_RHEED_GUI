import configparser
from pathlib import Path
import re
import sys
import tempfile


class AppConfig:
	"""读取 INI 配置，并在保存时保留未修改的配置行和注释。"""
	FIELD_TYPES = {
		"idle": {"ENERGY_IDLE": float, "FILAMENT_IDLE": float},
		"working": {"ENERGY_WORK": float, "FILAMENT_WORK": float},
		"calibration": {
			"GRID_CAL": float, "FOCUS_CAL": float, "X_CAL": float,
			"Y_CAL": float, "BEAM_ROCK": float,
		},
		"ramp": {"ENERGY_RAMP": float, "FILAMENT_RAMP": float},
		"plc": {
			"PLC_COM_PORT": str, "PLC_SLAVE_ID": int, "PLC_BAUD_RATE": int,
			"PLC_DATA_BITS": int, "PLC_PARITY": str, "PLC_STOP_BITS": int,
		},
	}

	def __init__(self, path=None):
		bundled_path = Path(__file__).resolve().with_name("config.ini")
		if path is None:
			if getattr(sys, "frozen", False):
				path = Path(sys.executable).resolve().with_name("config.ini")
				# 打包后的首次启动，将默认配置放到 exe 旁以便后续修改和保存。
				if not path.exists():
					path.write_bytes(bundled_path.read_bytes())
			else:
				path = bundled_path
		self.path = Path(path)
		parser = self._parse(self.path.read_bytes().decode("utf-8-sig"))
		for section, fields in self.FIELD_TYPES.items():
			for key, convert in fields.items():
				setattr(self, key, convert(parser.get(section, key)))

	@staticmethod
	def _parse(text):
		parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
		parser.optionxform = str
		parser.read_string(text)
		return parser

	def save_values(self, section, values):
		"""只更新指定节中的指定键；成功写入后同步内存中的预设。"""
		if section not in self.FIELD_TYPES or not values.keys() <= self.FIELD_TYPES[section].keys():
			raise ValueError(f"未知的配置项: {section}, {list(values)}")
		original = self.path.read_bytes()
		text = original.decode("utf-8-sig")
		parser = self._parse(text)
		formatted = {}
		for key, value in values.items():
			parser.get(section, key)  # 缺少目标项时报告错误，不覆盖其他配置。
			convert = self.FIELD_TYPES[section][key]
			formatted[key] = f"{value:.2f}" if convert is float else str(convert(value))

		lines = []
		current_section = None
		updated = set()
		for line in text.splitlines(keepends=True):
			header = re.match(r"^[ \t]*\[([^\]]+)\]", line)
			if header:
				current_section = header.group(1)
			elif current_section == section:
				option = re.match(
					r"^([ \t]*(\w+)[ \t]*[=:][ \t]*)([^#;\r\n]*?)([ \t]*(?:[#;][^\r\n]*)?)(\r\n|\r|\n)?$",
					line,
				)
				if option and option.group(2) in formatted:
					key = option.group(2)
					line = option.group(1) + formatted[key] + option.group(4) + (option.group(5) or "")
					updated.add(key)
			lines.append(line)
		if updated != set(formatted):
			raise ValueError(f"无法更新配置项: {set(formatted) - updated}")

		encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
		temp_path = None
		try:
			with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as temp_file:
				temp_path = Path(temp_file.name)
				temp_file.write("".join(lines).encode(encoding))
			temp_path.replace(self.path)
		finally:
			if temp_path is not None and temp_path.exists():
				temp_path.unlink()
		for key, value in formatted.items():
			setattr(self, key, self.FIELD_TYPES[section][key](value))
