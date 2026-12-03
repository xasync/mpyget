"""mpyget - Fetch MicroPython (mip) packages directly into local ./lib."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("mpyget")
except PackageNotFoundError:
    __version__ = "0.0.0-dev"
