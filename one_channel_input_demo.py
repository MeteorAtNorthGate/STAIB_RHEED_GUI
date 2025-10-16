import sys
import time
import math
from ctypes import windll, c_int, c_char, c_float

DevIndex = c_int(0)
channel = c_int(9)

if __name__ == "__main__":
	usb3000 = windll.LoadLibrary(r'.\lib\x64\USB3000.dll')
	if usb3000.USB3OpenDevice(DevIndex) == 0:
		print("USB3 设备已成功打开。")
	else:
		print("寄了")

	voltage = c_float(64)

	while 1:
		print("请输入电压（-10~10），输入1000退出循环")
		voltage = float(input())
		if voltage != 1000:
			usb3000.SetUSB3AoImmediately(DevIndex, channel, c_float(voltage))
			print(f"设置通道 {channel.value} 为 {voltage:.2f} V")
		else:
			break

	usb3000.USB3CloseDevice(c_int(0))
	print("USB3 设备已关闭。")

_ = input()
	
