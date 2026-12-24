"""Application entry point for Dayglass."""

import signal
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from dayglass.ui.main_window import MainWindow
from dayglass.ui.styles import APP_STYLESHEET


def main() -> int:
    """Initialize the application and start the Qt event loop."""

    app = QApplication(sys.argv)
    app.setApplicationName("Dayglass")
    app.setStyleSheet(APP_STYLESHEET)

    window = MainWindow()
    window.show()

    # Logout, shutdown or Ctrl+C must save unsaved notes like closing does.
    def close_and_quit(*_args: object) -> None:
        window.close()
        app.quit()

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(number) != signal.SIG_IGN:  # respect nohup
            signal.signal(number, close_and_quit)
    # Python only runs signal handlers when the interpreter gets a turn.
    wake = QTimer()
    wake.timeout.connect(lambda: None)
    wake.start(250)

    # Qt processes clicks, redraws, and window events in this loop.
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
