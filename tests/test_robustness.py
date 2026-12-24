"""Replays of start-up, shutdown, file permission and installer faults."""
import os
import signal
import stat
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from dayglass.database.notes_repository import NotesRepository
from dayglass.database.task_repository import TaskRepository
from dayglass.services.wallpaper import DEFAULT_ACCENT, extract_dominant_color

ROOT = Path(__file__).resolve().parents[1]


def _png(path, width, height):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                     + chunk(b"IDAT", zlib.compress(b"\0" * 100)) + chunk(b"IEND", b""))


def test_a_huge_wallpaper_falls_back_instead_of_stopping_the_app(tmp_path):
    _png(tmp_path / "huge.png", 30000, 30000)
    assert extract_dominant_color(tmp_path / "huge.png") == DEFAULT_ACCENT


def test_a_fifo_wallpaper_does_not_hang(tmp_path):
    os.mkfifo(tmp_path / "pipe.png")
    code = "import sys; from dayglass.services.wallpaper import extract_dominant_color as e; e(sys.argv[1])"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    subprocess.run([sys.executable, "-c", code, str(tmp_path / "pipe.png")], env=env, timeout=10, check=True)


def test_a_new_database_is_private(tmp_path):
    path = tmp_path / "data" / "dayglass.sqlite3"
    TaskRepository(path).add_task("secret", "2026-11-07")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_unsaved_notes_are_written_when_the_app_is_signalled(tmp_path, number):
    database = tmp_path / "signal.sqlite3"
    child = f"""
from PySide6.QtCore import QTimer
import dayglass.main as main
from dayglass.database.task_repository import TaskRepository
from dayglass.ui.main_window import MainWindow

def build():
    window = MainWindow(task_repository=TaskRepository({str(database)!r}), watch_wallpaper=False)
    def type_note():
        window._notes_input.setPlainText("typed just before logout")
        window._notes_save_timer.start(30000)
        print(window._today, flush=True)
    QTimer.singleShot(50, type_note)
    return window

main.MainWindow = build
raise SystemExit(main.main())
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "QT_QPA_PLATFORM": "offscreen"}
    process = subprocess.Popen([sys.executable, "-c", child], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    try:
        day = process.stdout.readline().strip()
        time.sleep(0.2)
        process.send_signal(number)
        assert process.wait(10) == 0
    finally:
        process.kill()
        process.wait()
    assert NotesRepository(database).get_notes(day) == "typed just before logout"


@pytest.fixture
def install(tmp_path):
    """Run the real scripts in a throwaway home with a stand-in for python3 and pip."""
    home, tools, source = tmp_path / "my home", tmp_path / "tools", tmp_path / "source"
    for folder in (home, tools, source / "scripts", source / "assets"):
        folder.mkdir(parents=True)
    for name in ("scripts/install_desktop.sh", "assets/dayglass.svg"):
        (source / name).write_bytes((ROOT / name).read_bytes())
    (source / ".env").write_text("SECRET=1\n")
    fake = tools / "python3"
    fake.write_text(
        '#!/bin/sh\nmkdir -p "$3/bin"\n'
        'printf \'#!/bin/sh\\n[ -n "$SLOWPIP" ] && sleep "$SLOWPIP"\\nexit 0\\n\' > "$3/bin/python"\n'
        'chmod +x "$3/bin/python"\n'
    )
    fake.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{tools}:/usr/bin:/bin"}
    command = ["bash", str(source / "scripts" / "install_desktop.sh")]

    def run(**extra):
        return subprocess.Popen(command, env={**env, **extra}, start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return home, run


def test_installer_quotes_the_launcher_and_leaves_env_files_behind(install):
    home, run = install
    assert run().wait(30) == 0
    share = home / ".local" / "share"
    entry = (share / "applications" / "dayglass.desktop").read_text()
    assert f'Exec="{share}/dayglass/app/venv/bin/dayglass"' in entry
    assert not (share / "dayglass" / "app" / ".env").exists()


def test_installer_does_not_write_through_a_dangling_symlink(install, tmp_path):
    home, run = install
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "dayglass").symlink_to(tmp_path / "victim")
    assert run().wait(30) == 1
    assert not (tmp_path / "victim").exists()


def test_an_interrupted_install_cleans_up(install):
    home, run = install
    process = run(SLOWPIP="3")
    app = home / ".local" / "share" / "dayglass" / "app"
    deadline = time.time() + 10
    while not (app / "venv" / "bin" / "python").exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    os.killpg(process.pid, signal.SIGINT)
    process.wait(30)
    assert not app.exists()
