"""Upwork cron watcher: poll the Upwork MCP for new jobs and notify."""

from importlib.metadata import PackageNotFoundError, version as _version

try:
    __version__ = _version("upwork-cron")
except PackageNotFoundError:  # running from an uninstalled source tree
    __version__ = "0.0.0+unknown"
