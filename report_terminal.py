"""Live terminal dashboard with Unicode progress bar.

Thread-safe: updated while media_probe and ping are running.
"""

from __future__ import annotations
import sys
import threading
import time

from models import VERSION
from utils import format_codec


class LiveDashboard:
    """Single-line progress bar that refreshes in the terminal.

    Usage:
        dash = LiveDashboard(camera_name, host, transport, duration, expected_fps)
        dash.start()
        dash.update(rtt=2.3, fps=24.8, ...)
        dash.stop()
    """

    def __init__(self, camera_name: str, host: str, transport: str,
                 duration: int, expected_fps: float | None = None,
                 no_live: bool = False):
        self.camera_name = camera_name
        self.host = host
        self.transport = transport.upper()
        self._duration = duration
        self.expected_fps = expected_fps
        self.no_live = no_live

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._start_time: float = 0.0

        # Live values
        self._rtt_avg: float = 0.0
        self._loss_pct: float = 0.0
        self._fps: float = 0.0
        self._freezes: int = 0
        self._crashes: int = 0
        self._phase: str = "connecting"
        self._warmup_eta: float = 0.0

    def start(self) -> None:
        if self.no_live:
            return
        self._start_time = time.monotonic()
        self._thread = threading.Thread(
            target=self._refresh_loop, daemon=True, name="dashboard"
        )
        self._thread.start()

    @property
    def start_time(self) -> float:
        """Monotonic timestamp when the dashboard started."""
        return self._start_time

    def update(self, rtt_avg: float = 0.0, loss_pct: float = 0.0,
               fps: float = 0.0, freezes: int = 0, crashes: int = 0,
               phase: str = "measuring", warmup_eta: float = 0.0) -> None:
        """Update live values. Thread-safe."""
        with self._lock:
            self._rtt_avg = rtt_avg
            self._loss_pct = loss_pct
            self._fps = fps
            self._freezes = freezes
            self._crashes = crashes
            self._phase = phase
            self._warmup_eta = warmup_eta

    def set_duration(self, new_duration: float) -> None:
        """Update total duration (e.g. when connection delay shifts deadline). Thread-safe."""
        with self._lock:
            if new_duration > self._duration:
                self._duration = new_duration

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)
        if not self.no_live:
            self._render()
            sys.stdout.write("\n")
            sys.stdout.flush()

    def _refresh_loop(self) -> None:
        while not self._stop_event.is_set():
            self._render()
            self._stop_event.wait(timeout=1.0)

    def _render(self) -> None:
        """Draw a single-line progress bar."""
        elapsed = time.monotonic() - self._start_time if self._start_time else 0

        with self._lock:
            duration = self._duration
            rtt = self._rtt_avg
            loss = self._loss_pct
            fps = self._fps
            freezes = self._freezes
            crashes = self._crashes
            phase = self._phase
            warmup_eta = self._warmup_eta

        duration_s = int(duration)
        elapsed_s = min(int(elapsed), duration_s)
        pct = min(elapsed / duration, 1.0) if duration > 0 else 0
        bar_len = 20
        filled = int(bar_len * pct)
        bar = "\u2588" * filled + "\u2591" * (bar_len - filled)

        if phase == "connecting":
            status = "Connecting..."
        elif phase == "warmup":
            eta_s = max(0, int(warmup_eta))
            status = f"Warmup ({eta_s}s left)"
        else:
            if self.expected_fps is not None:
                status = (f"FPS={fps:.1f}/{self.expected_fps:.0f}  "
                          f"Freeze={freezes}  Crash={crashes}")
            else:
                status = (f"FPS={fps:.1f}  "
                          f"Freeze={freezes}  Crash={crashes}")

        line = (
            f"\r  [{bar}] {elapsed_s:3d}s/{duration_s}s  "
            f"RTT={rtt:.0f}ms  Loss={loss:.1f}%  "
            f"{status}"
        )

        # Pad to clear leftover chars from previous longer line
        sys.stdout.write(f"{line:<100}")
        sys.stdout.flush()


def print_stage(stage_num: int, total: int, text: str) -> None:
    """Print a step indicator like [1/4] Doing something..."""
    print(f"  [{stage_num}/{total}] {text}")


def print_test_summary(camera_name: str, stream_label: str, host: str,
                       transport: str, network, media, score: int) -> None:
    """Print static test results table after a test completes."""
    if media.rtp_metrics_observed:
        rtp_line = f"Lost={media.rtp_lost_packets}  OOO={media.rtp_reorder_count}  MaxDelay={media.max_delay_reached}"
    else:
        rtp_line = "N/A (no RTP logs observed)"

    flags = []
    if media.dropped_lines > 0:
        flags.append("UNRELIABLE (queue overflow)")
    if media.cpu_overload_detected:
        flags.append("INCONCLUSIVE (CPU OVERLOAD)")
    if network.ping_unavailable:
        flags.append("INCONCLUSIVE (Ping unavailable — network quality unknown)")
    if media.probe_error:
        flags.append(f"TOOL ERROR: {media.probe_error}")

    print()
    print("=" * 60)
    print(f"  TestRTSP v{VERSION} — TEST RESULT")
    print(f"  {camera_name}/{stream_label} ({host}) — {transport.upper()}")
    print("=" * 60)
    print(f"  Duration:   {media.duration_actual_sec:.1f}s")
    print(f"  Codec:      {format_codec(media.codec, media.resolution)}")
    if network.ping_unavailable:
        print(f"  Network:    Ping unavailable (could not start ping process)")
    else:
        print(f"  Network:    RTT avg={network.rtt_avg_ms:.1f}ms  "
              f"p95={network.rtt_p95_ms:.1f}ms  "
              f"Loss={network.packet_loss_pct:.1f}%  Jitter={network.jitter_ms:.1f}ms")

    if network.wifi:
        w = network.wifi
        wifi_parts = [f"{w.signal_dbm} dBm", f"{w.rx_bitrate_mbps:.0f} Mbps rx"]
        wifi_parts.append(f"({w.interface}, {w.frequency_ghz}GHz)")
        if w.retry_count is not None:
            wifi_parts.append(f"retry={w.retry_count}")
        print(f"  WiFi:       {' '.join(wifi_parts)}")

    if network.ping_interval_downgraded:
        print(f"  Note:       Ping interval downgraded to 1.0s (need root for <1s)")

    print(f"  RTP:        {rtp_line}")
    if media.expected_fps is not None:
        print(f"  FPS:        {media.decoded_fps_avg:.1f} / {media.expected_fps:.0f} expected")
    else:
        print(f"  FPS:        {media.decoded_fps_avg:.1f} (expected unknown)")

    bitrate_parts = []
    if media.declared_bitrate_kbps is not None:
        bitrate_parts.append(f"declared={media.declared_bitrate_kbps:.0f} kbps")
    if media.bitrate_available:
        src = f" [{media.bitrate_source}]" if media.bitrate_source else ""
        bitrate_parts.append(f"measured avg={media.bitrate_avg_kbps:.0f} kbps  "
                             f"p95={media.bitrate_p95_kbps:.0f} kbps{src}")
    if bitrate_parts:
        print(f"  Bitrate:    {'  |  '.join(bitrate_parts)}")
    else:
        print(f"  Bitrate:    N/A")

    freeze_line = (f"  Freezes:    {len(media.freeze_pts_events)} events, "
                   f"{media.total_freeze_duration_sec:.2f}s total (PTS-gap)")
    if media.freeze_wall_events and len(media.freeze_wall_events) != len(media.freeze_pts_events):
        n = len(media.freeze_wall_events)
        freeze_line += f"  +{n} delivery stall{'s' if n != 1 else ''}"
    print(freeze_line)
    if media.black_event_count > 0 or media.content_freeze_event_count > 0:
        print(f"  Content:    black={media.black_event_count} events "
              f"({media.black_total_sec:.2f}s)  "
              f"pixel-freeze={media.content_freeze_event_count} events "
              f"({media.content_freeze_total_sec:.2f}s)")
    print(f"  GOP avg:    {media.gop_avg:.0f}")
    print(f"  Errors:     decode={media.decode_errors}  "
          f"pts_violations={media.pts_violations}  "
          f"crashes={media.ffmpeg_crash_count}")
    print(f"  Warmup:     {media.warmup_frames_excluded} frames excluded")

    if media.ffmpeg_crash_tail:
        print(f"  Crash log:  (first crash)")
        for line in media.ffmpeg_crash_tail[-5:]:
            print(f"    | {line}")

    if flags:
        for flag in flags:
            print(f"  *** {flag} ***")

    print(f"  SCORE:      {score}/100")
    print("=" * 60)
    print()
