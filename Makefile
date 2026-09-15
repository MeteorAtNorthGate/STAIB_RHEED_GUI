# Build with the project virtual environment when available.
# Override the interpreter with: make PYTHON="C:/path/to/python.exe"
ifneq ($(wildcard .venv/Scripts/python.exe),)
PYTHON ?= .venv/Scripts/python.exe
else
PYTHON ?= python
endif

.DEFAULT_GOAL := build
.PHONY: all build

all: build

# Output: dist/staib_control/staib_control.exe
build:
	"$(PYTHON)" -m PyInstaller --noconfirm --clean staib_control.spec
