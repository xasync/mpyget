# mpyget

**Fetch MicroPython (`mip`) packages directly into local `./lib` — no hardware required.**

[![PyPI](https://shields.io)](https://pypi.org)
[![Python](https://shields.io)](https://pypi.org)
[![License](https://shields.io)](LICENSE)

---

## Overview

`mpyget` is a standalone, zero-dependency CLI for downloading MicroPython packages straight into your local project directory. 

Unlike `mpremote mip`, which requires a physical microcontroller connected over serial, `mpyget` operates entirely on your host machine—retrieving readable `.py` source files and resolving nested dependencies for seamless IDE autocomplete and deployment.

## Installation & Usage

Run on-demand via [`uvx`](https://astral.sh):

```bash
uvx mpyget install usb-device-hid
```

Or install globally:

```bash
uv tool install mpyget
pip install mpyget
```

### Common Commands

```bash
# Install into ./lib (default)
mpyget install usb-device-hid

# Specify a custom target directory
mpyget install urequests --target ./src/lib

# Install directly from a GitHub repository
mpyget install github:org/repo
```

## Key Capabilities

- **Hardware-Free Execution** — Resolves and downloads packages completely offline from target devices, eliminating `no device found` errors during local development.
- **IDE-First Source Retrieval** — Pulls raw `.py` files rather than pre-compiled `.mpy` bytecode, enabling full static analysis, type hints, and navigation in **PyCharm** and **VS Code**.
- **Recursive Dependency Resolution** — Automatically traverses and fetches transitive `deps` declared in `package.json` manifests.
- **Dual-Source Support** — Compatible with both the official `micropython-lib` index (`pi/v2`) and third-party GitHub `package.json` repositories.
- **Zero External Dependencies** — Built exclusively on the Python standard library for instant startup and zero environment conflicts.

## IDE Integration

1. **Fetch**: Run `mpyget install <package>` in your project root to populate `./lib`.
2. **Index**: Mark `./lib` as **Sources Root** in PyCharm, or add `./lib` to `python.analysis.extraPaths` in VS Code.
3. **Deploy**: Use your IDE's standard run/sync action to flash both your application code and `./lib` onto your ESP32 or RP2040 board.
