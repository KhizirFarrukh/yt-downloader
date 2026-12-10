"""Start the YouTube downloader: python main.py

On Windows it reopens itself without a console window. Add --console to keep the console, e.g. to
watch for errors; otherwise they go to errors.log.
"""
import subprocess
import sys
import time
from pathlib import Path

ERROR_LOG = Path(__file__).with_name('errors.log')


class ErrorLog:
    """Stands in for stderr when there's no console, so tracebacks aren't lost. The file is only
    created once something is written."""

    def __init__(self, path):
        self.path = path
        self.file = None

    def write(self, text):
        if self.file is None:
            self.file = open(self.path, 'a', encoding='utf-8', buffering=1)
            self.file.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        return self.file.write(text)

    def flush(self):
        if self.file:
            self.file.flush()


def relaunch_windowless():
    """Starts the app again under pythonw.exe, which opens no console window (nor a taskbar entry for
    one). Returns whether that worked, in which case this process should just exit."""
    if sys.platform != 'win32' or sys.stderr is None or '--console' in sys.argv:
        return False  # Not Windows, already windowless, or asked to keep the console
    pythonw = Path(sys.executable).with_name('pythonw.exe')
    if not pythonw.exists():
        return False
    try:
        subprocess.Popen([str(pythonw), str(Path(__file__).resolve()), *sys.argv[1:]],
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                         close_fds=True)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    if not relaunch_windowless():
        if sys.stderr is None:
            sys.stderr = ErrorLog(ERROR_LOG)
        from gui import main  # Imported only here: loading yt-dlp would keep the console up a moment longer
        main()
