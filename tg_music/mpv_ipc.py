from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time


class _PipeConnection:
    """Named pipe de Windows con la misma interfaz que usamos de un socket.

    Una lectura bloqueante sobre la tubería no se puede interrumpir, así que
    ``recv`` consulta primero cuántos bytes hay disponibles y lanza
    ``socket.timeout`` si no llega nada. Así el hilo lector atiende ``stop()``.
    """

    def __init__(self, path: str) -> None:
        self._fd: int | None = os.open(path, os.O_RDWR | os.O_BINARY)
        self._timeout = 0.5

    def settimeout(self, timeout: float) -> None:
        self._timeout = timeout

    def sendall(self, data: bytes) -> None:
        while data:
            data = data[os.write(self._fd, data) :]

    def recv(self, size: int) -> bytes:
        import _winapi
        import msvcrt

        handle = msvcrt.get_osfhandle(self._fd)
        deadline = time.monotonic() + self._timeout
        while True:
            # Lanza OSError cuando mpv cierra la tubería.
            available = _winapi.PeekNamedPipe(handle)[0]
            if available:
                return os.read(self._fd, min(size, available))
            if time.monotonic() >= deadline:
                raise socket.timeout()
            time.sleep(0.02)

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)


def connect_ipc(path: str, timeout: float = 0.5) -> "socket.socket | _PipeConnection":
    """Conecta con el servidor IPC de mpv: named pipe en Windows, socket Unix en el resto."""
    if sys.platform == "win32":
        conn = _PipeConnection(path)
        conn.settimeout(timeout)
        return conn
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(path)
    except OSError:
        s.close()
        raise
    return s


class MpvIpcClient:
    """Lee el socket IPC de mpv (newline-delimited JSON) para mantener el
    estado de reproducción (posición, pausa, duración) en tiempo real.

    Vive en su propio daemon thread y escribe en el ``BackgroundPlayer`` bajo
    un lock, de forma que el hilo main del TUI y el servicio MPRIS pueden
    leer ``position``/``paused``/``duration`` sin condición de carrera.
    """

    def __init__(self, socket_path: str, player: "object") -> None:
        self._socket_path = socket_path
        self._player = player
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1)

    def _run(self) -> None:
        sock = self._connect_with_retry()
        if sock is None:
            return
        try:
            self._send_observations(sock)
            self._read_loop(sock)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _connect_with_retry(self) -> socket.socket | None:
        # En Windows mpv puede tardar más en crear la tubería la primera vez.
        deadline = time.time() + (5.0 if sys.platform == "win32" else 2.0)
        while not self._stop.is_set():
            # No usar os.path.exists con named pipes: abriría una conexión.
            try:
                return connect_ipc(self._socket_path)
            except OSError:
                pass
            if time.time() > deadline:
                return None
            time.sleep(0.1)
        return None

    def _send_observations(self, sock: socket.socket) -> None:
        for obs_id, prop in ((1, "time-pos"), (2, "pause"), (3, "duration")):
            cmd = {"command": ["observe_property", obs_id, prop]}
            try:
                sock.sendall((json.dumps(cmd) + "\n").encode())
            except OSError:
                return

    def _read_loop(self, sock: socket.socket) -> None:
        sock.settimeout(0.5)
        buffer = b""
        while not self._stop.is_set():
            try:
                data = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            buffer += data
            # mpv manda un objeto JSON por línea; lo incompleto se queda en buffer.
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                self._handle_line(line)

    def _handle_line(self, raw: bytes) -> None:
        raw = raw.strip()
        if not raw:
            return
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        # Respuestas a comandos (si alguna vez usáramos request_id) se ignoran.
        if "request_id" in msg:
            return
        if msg.get("event") != "property-change":
            return
        name = msg.get("name")
        value = msg.get("data")
        if name == "time-pos":
            self._player._set_position(float(value) if isinstance(value, (int, float)) else 0.0)
        elif name == "pause":
            self._player._set_paused(bool(value))
        elif name == "duration":
            self._player._set_duration(float(value) if isinstance(value, (int, float)) else None)
