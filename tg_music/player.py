from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .mpv_ipc import MpvIpcClient, connect_ipc


def get_mpv_install_hint() -> str:
    if sys.platform == "win32":
        return "winget install mpv.mpv  (o scoop install mpv)"
    elif sys.platform == "darwin":
        return "brew install mpv"
    else:
        return "sudo apt install mpv  (o sudo pacman -S mpv / sudo dnf install mpv)"


def ensure_mpv() -> None:
    if shutil.which("mpv") is None:
        hint = get_mpv_install_hint()
        raise RuntimeError(
            f"No encuentro 'mpv' en el sistema. 'tg-music' requiere mpv para reproducir audio.\n"
            f"Instálalo con: {hint}\n"
            f"Para comprobar tu sistema ejecuta: tg-music doctor"
        )


def play_file(path: str | Path, volume: int = 100) -> None:
    ensure_mpv()
    subprocess.run(["mpv", "--no-video", f"--volume={volume}", str(path)], check=False)


def _ipc_path() -> str:
    if sys.platform == "win32":
        # Con PID para que dos instancias no compartan la misma tubería.
        return rf"\\.\pipe\tg-music-mpv-{os.getpid()}"
    return os.path.join(tempfile.gettempdir(), "tg-music-mpv.sock")


def _remove_ipc_socket() -> None:
    """Borra el socket Unix sobrante. Las named pipes desaparecen con mpv."""
    if sys.platform == "win32":
        return
    try:
        os.remove(_ipc_path())
    except OSError:
        pass


def _send_ipc_command(command: list) -> None:
    payload = (json.dumps({"command": command}) + "\n").encode()
    # En Windows la tubería puede estar ocupada un instante entre dos clientes.
    for _ in range(20):
        try:
            conn = connect_ipc(_ipc_path())
        except FileNotFoundError:
            return  # mpv no está en marcha
        except OSError:
            time.sleep(0.01)
            continue
        try:
            conn.sendall(payload)
        except OSError:
            pass  # IPC error; player continues running
        finally:
            conn.close()
        return


class BackgroundPlayer:
    def __init__(self, volume: int = 100, crossfade: int = 0) -> None:
        self.process: subprocess.Popen | None = None
        self.volume = max(0, min(150, volume))
        self.crossfade = max(0, min(10, crossfade))
        self._state_lock = threading.Lock()
        self.position = 0.0
        self.paused = False
        self.duration: float | None = None
        self._ipc = MpvIpcClient(_ipc_path(), self)

    def play(self, path: str | Path) -> None:
        ensure_mpv()
        self.stop()
        sock_path = _ipc_path()
        _remove_ipc_socket()
        cmd = [
            "mpv",
            "--no-video",
            "--no-terminal",
            "--really-quiet",
            "--keep-open=no",
            f"--volume={self.volume}",
            f"--input-ipc-server={sock_path}",
        ]
        if self.crossfade > 0:
            cmd.extend([f"--af=lavfi=[afade=t=in:st=0:d={self.crossfade}]"])
        cmd.append(str(path))
        self.process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self._state_lock:
            self.position = 0.0
            self.paused = False
        self._ipc.start()

    def stop(self) -> None:
        self._ipc.stop()
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        self.process = None
        _remove_ipc_socket()

    def is_playing(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def returncode(self) -> int | None:
        if self.process is None:
            return None
        return self.process.poll()

    def get_position(self) -> float:
        with self._state_lock:
            return self.position

    def is_paused(self) -> bool:
        with self._state_lock:
            return self.paused

    def get_duration(self) -> float | None:
        with self._state_lock:
            return self.duration

    def _set_position(self, value: float) -> None:
        with self._state_lock:
            self.position = value

    def _set_paused(self, value: bool) -> None:
        with self._state_lock:
            self.paused = value

    def _set_duration(self, value: float | None) -> None:
        with self._state_lock:
            self.duration = value

    def pause(self) -> None:
        _send_ipc_command(["set_property", "pause", True])

    def resume(self) -> None:
        _send_ipc_command(["set_property", "pause", False])

    def toggle_pause(self) -> None:
        _send_ipc_command(["cycle", "pause"])

    def seek(self, delta_seconds: float) -> None:
        _send_ipc_command(["seek", delta_seconds])

    def seek_to(self, position_seconds: float) -> None:
        _send_ipc_command(["set_property", "time-pos", max(0.0, position_seconds)])

    def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(150, volume))
        _send_ipc_command(["set_property", "volume", self.volume])
