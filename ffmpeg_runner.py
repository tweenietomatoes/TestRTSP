"""ffmpeg subprocess with queue-based line reading.

Reader thread pushes stdout lines to a Queue; main thread pulls via
stream_lines() generator with timeout and stall detection.
"""

from __future__ import annotations
import atexit
import queue
import subprocess
import threading
import time
from collections.abc import Iterator


# Track all running ffmpeg processes so atexit can clean them up
_active_procs: set[subprocess.Popen] = set()
_active_lock = threading.Lock()


def _cleanup_all():
    """atexit handler: kill any leftover ffmpeg processes."""
    with _active_lock:
        for proc in _active_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
            except Exception:
                pass
        _active_procs.clear()


atexit.register(_cleanup_all)


class FFProcess:
    """ffmpeg subprocess wrapper with queue-based line reading and watchdog.

    Usage:
        ff = FFProcess(cmd, timeout=65, stall_timeout=10)
        ff.start()
        for line in ff.stream_lines():
            # parse line
        # stop() is called automatically when stream_lines finishes
    """

    def __init__(self, cmd: list[str], timeout: float, stall_timeout: float = 10.0,
                 external_stop: threading.Event | None = None):
        self.cmd = cmd
        self.timeout = timeout
        self.stall_timeout = stall_timeout
        self.proc: subprocess.Popen | None = None
        self.dropped_lines: int = 0
        self.stalled: bool = False
        self.exit_code: int | None = None
        self._lines: queue.Queue[str | None] = queue.Queue(maxsize=10000)
        self._reader_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._external_stop = external_stop
        self._last_line_time: float = 0.0
        self.terminated_by_us: bool = False
        self._started = False

    def start(self) -> None:
        """Launch ffmpeg and start the reader thread."""
        self.proc = subprocess.Popen(
            self.cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,           # line-buffered
            errors="replace",    # bad bytes -> replacement char
        )
        with _active_lock:
            _active_procs.add(self.proc)

        self._reader_thread = threading.Thread(
            target=self._reader_loop, daemon=True, name="ffmpeg-reader"
        )
        self._started = True
        self._reader_thread.start()

    def _reader_loop(self) -> None:
        """Read stdout line by line into the queue. Keep it simple and fast."""
        try:
            if self.proc is None or self.proc.stdout is None:
                return
            for line in self.proc.stdout:
                if self._stop_event.is_set():
                    break
                try:
                    self._lines.put(line.rstrip("\n"), timeout=1.0)
                except queue.Full:
                    self.dropped_lines += 1
        except Exception:
            pass
        # Sentinel: end of stream
        try:
            self._lines.put(None, timeout=2.0)
        except queue.Full:
            pass

    def stream_lines(self) -> Iterator[str]:
        """Pull lines from queue with timeout and stall detection.

        Yields each line as a string. Calls stop() when done.
        """
        if not self._started:
            return

        try:
            deadline = time.monotonic() + self.timeout
            self._last_line_time = time.monotonic()

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break

                # Check for external shutdown (e.g. SIGINT)
                if self._external_stop and self._external_stop.is_set():
                    break

                try:
                    line = self._lines.get(timeout=min(remaining, 2.0))
                    if line is None:
                        break
                    self._last_line_time = time.monotonic()
                    yield line
                except queue.Empty:
                    # Did the process die?
                    if self.proc is not None and self.proc.poll() is not None:
                        break
                    # Stall detection
                    if time.monotonic() - self._last_line_time > self.stall_timeout:
                        self.stalled = True
                        break
        finally:
            self.stop()

    def stop(self) -> None:
        """Gracefully stop ffmpeg: SIGTERM -> 3s wait -> SIGKILL."""
        self._stop_event.set()
        if self.proc is not None and self.proc.poll() is None:
            self.terminated_by_us = True
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass  # D-state process; abandon

        # Wait for the reader thread to finish so dropped_lines is final
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2)

        if self.proc is not None:
            self.exit_code = self.proc.returncode
            with _active_lock:
                _active_procs.discard(self.proc)
