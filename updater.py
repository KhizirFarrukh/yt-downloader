"""Keeps yt-dlp up to date. YouTube changes often and older yt-dlp versions stop working, so the
downloader only keeps working with a recent one.

Has no UI code. The functions block (network / pip), so call them from a worker thread.
"""
import json
import subprocess
import sys
import urllib.request

import yt_dlp.version

PYPI_URL = 'https://pypi.org/pypi/yt-dlp/json'
CHECK_TIMEOUT = 10      # Seconds to wait for PyPI
UPDATE_TIMEOUT = 300    # Seconds to wait for pip
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)  # Don't flash a console window on Windows


def installed_version():
    """Version of the yt-dlp loaded in this process; a fresh install only counts after a restart."""
    return yt_dlp.version.__version__


def latest_version():
    """Newest yt-dlp release on PyPI, or None if it couldn't be fetched."""
    try:
        with urllib.request.urlopen(PYPI_URL, timeout=CHECK_TIMEOUT) as response:
            return json.load(response)['info']['version']
    except (OSError, ValueError, KeyError):
        return None


def parse(version):
    # PyPI drops the zero padding ("2026.8.19") that yt-dlp itself reports ("2026.08.19")
    return tuple(int(part) for part in version.split('.') if part.isdigit())


def is_outdated(installed, latest):
    return parse(installed) < parse(latest)


def update():
    """Installs the latest yt-dlp into the Python running this app. Returns (ok, pip's output)."""
    try:
        proc = subprocess.run([sys.executable, '-m', 'pip', 'install', '--upgrade', 'yt-dlp'],
                              capture_output=True, text=True, timeout=UPDATE_TIMEOUT, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, str(err)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()
