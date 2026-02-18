"""Media analysis via ffmpeg (one process at a time, restarted on crash).

showinfo filter + verbose log -> frame-level metrics + RTP stats.
No frame objects stored; counters updated per-line and discarded.
"""

from __future__ import annotations
import os
import re
import threading
import time
from collections import deque

from models import FreezeEvent, MediaResult
from ffmpeg_runner import FFProcess
from net_probe import NftCounter
from utils import percentile, RTSP_CRED_RE


def _read_rx_bytes(iface: str) -> int:
    """Read cumulative received bytes from sysfs (kernel counter, zero CPU cost)."""
    try:
        with open(f"/sys/class/net/{iface}/statistics/rx_bytes") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


SHOWINFO_RE = re.compile(
    r"\[Parsed_showinfo_\d+.*\] "
    r"n:\s*(\d+)\s+"
    r"pts:\s*\d+\s+"
    r"pts_time:([\d.]+)\s+"
    r".*?iskey:(\d)"
)

# ffmpeg progress line: "frame=  303 fps=5.4 q=-0.0 ... bitrate= 325.6kbits/s"
PROGRESS_RE = re.compile(
    r"frame=\s*\d+\s+fps=\s*[\d.]+\s+.*?bitrate=\s*(?:[\d.]+kbits/s|N/A)"
)

RTP_LOSS_RE = re.compile(r"RTP: missed (\d+) packets")
RTP_REORDER_RE = re.compile(r"RTP:.*out of order")
MAX_DELAY_RE = re.compile(r"max delay reached")
DECODE_ERROR_RE = re.compile(
    r"decode error|corrupt|concealing \d+ DC|missing reference frame", re.IGNORECASE
)
# blackdetect: one line per event with start/end/duration
_NUM = r"([0-9]+(?:\.[0-9]+)?)"
BLACK_EVENT_RE = re.compile(
    rf"black_start:{_NUM}\s+black_end:{_NUM}\s+black_duration:{_NUM}"
)
# freezedetect: 3 metadata lines per event; prefix optional (varies by ffmpeg build)
FREEZE_START_RE = re.compile(rf"(?:lavfi\.freezedetect\.)?freeze_start:\s*{_NUM}")
FREEZE_DUR_RE = re.compile(rf"(?:lavfi\.freezedetect\.)?freeze_duration:\s*{_NUM}")

# Stream info line: "Stream #0:0: Video: h264 ..., 640x480 [, ... 4096 kb/s] ..."
STREAM_INFO_RE = re.compile(
    r"Stream\s+#\d+:\d+.*Video:\s*([a-zA-Z0-9_]+).*?,\s*(\d+x\d+)"
    r"(?:[^,]*,\s*(\d+)\s*kb/s)?"
)


class MediaProbe:
    """Analyze a stream via ffmpeg showinfo + verbose log.

    Usage:
        probe = MediaProbe(url, "tcp", duration=60, expected_fps=25,
                           warmup_sec=3, freeze_threshold_sec=1.0, max_restarts=3)
        result = probe.run()
    """

    def __init__(self, url: str, transport: str, duration: int,
                 expected_fps: float | None, warmup_sec: int,
                 freeze_threshold_sec: float, max_restarts: int,
                 stop_event: threading.Event | None = None,
                 net_iface: str = "",
                 nft_counter: NftCounter | None = None):
        self.url = url
        self.transport = transport
        self.duration = duration
        self.expected_fps = expected_fps
        self.warmup_sec = warmup_sec
        self.freeze_threshold_sec = freeze_threshold_sec
        self.max_restarts = max_restarts
        self._stop_event = stop_event or threading.Event()
        self._net_iface = net_iface
        self._nft_counter = nft_counter

        # Lock for fields read by get_live_stats() from the dashboard thread
        self._stats_lock = threading.Lock()

        # Accumulated results
        self.freeze_pts_events: list[FreezeEvent] = []
        self.freeze_wall_events: list[FreezeEvent] = []
        self.fps_series: list[tuple[float, float]] = []
        self.bitrate_series: list[tuple[float, float]] = []
        self.rtp_lost: int = 0
        self.rtp_reorder: int = 0
        self.rtp_metrics_observed: bool = False
        self.decode_errors: int = 0
        self.ffmpeg_crash_count: int = 0
        self._freeze_count: int = 0             # guarded by _stats_lock
        self.max_delay_reached: int = 0
        self.bitrate_available: bool = False
        self._bitrate_source: str = ""  # "nftables" or "rx_bytes"
        self.showinfo_lines_seen: int = 0
        self.progress_lines_seen: int = 0
        self._black_total_sec: float = 0.0
        self._black_event_count: int = 0
        self._content_freeze_total_sec: float = 0.0
        self._content_freeze_event_count: int = 0
        self._content_freeze_open_start: float | None = None  # open freeze event PTS
        self.codec: str = ""
        self.resolution: str = ""
        self._declared_bitrate_kbps: float | None = None
        self._warmup_frame_count: int = 0
        self._warmup_done: bool = False
        self._warmup_end_pts: float = 0.0  # PTS of first post-warmup frame

        # Per-frame state (reset on ffmpeg restart)
        self._prev_pts: float | None = None
        self._prev_read_time: float | None = None
        self._current_sec_frames: int = 0
        self._current_sec_start: float | None = None
        self._last_keyframe_n: int = -1  # -1 = sentinel, skip first GOP calc

        # Accumulated counters (persist across restarts)
        self._gop_sizes: list[int] = []
        self._pts_violations: int = 0
        self._frame_count: int = 0
        self._total_dropped_lines: int = 0

        # Network rx_bytes bitrate tracking (persists across restarts — kernel counter)
        self._prev_rx_bytes: int = 0
        self._prev_rx_time: float = 0.0

        # NTP-safe time base
        self._t0_wall: float = 0.0
        self._t0_mono: float = 0.0
        self._warmup_mono_end: float | None = None

        # CPU guard
        self._cpu_overload_detected = False

        # Timing
        self._run_start_mono: float = 0.0
        self._total_run_sec: float = 0.0
        self._measurement_start_mono: float = 0.0  # set when warmup ends
        self._measurement_end_mono: float = 0.0    # snapshot at deadline
        self._deadline: float = 0.0

        # Keep tail of ffmpeg output for diagnostics
        self._ffmpeg_log_tail: list[str] = []
        self._ffmpeg_crash_tail: list[str] = []
        self._LOG_TAIL_SIZE = 30

    def _stable_wallclock(self) -> float:
        return self._t0_wall + (time.monotonic() - self._t0_mono)

    def get_live_stats(self) -> dict:
        """Snapshot of live metrics for the dashboard (~1Hz)."""
        with self._stats_lock:
            return {
                "deadline": self._deadline,
                "measurement_start": self._measurement_start_mono,
                "frame_count": self._frame_count,
                "freeze_count": self._freeze_count,
                "crash_count": self.ffmpeg_crash_count,
                "warmup_end": self._warmup_mono_end or 0.0,
            }

    def run(self) -> MediaResult:
        """Run the media test, return results when done."""
        self._t0_wall = time.time()
        self._t0_mono = time.monotonic()
        # Warmup starts lazily on first frame (not affected by connection delay)
        self._warmup_mono_end = None

        # Initial deadline; adjusted once first frame arrives
        self._deadline = self._t0_mono + self.warmup_sec + self.duration
        consecutive_fails = 0

        while time.monotonic() < self._deadline and not self._stop_event.is_set():
            remaining_time = self._deadline - time.monotonic()
            if remaining_time <= 0:
                break

            self._run_start_mono = time.monotonic()
            ff = self._create_ffprocess(remaining_time + self.warmup_sec + 30)
            ff.start()

            run_tail: deque[str] = deque(maxlen=self._LOG_TAIL_SIZE)

            for line in ff.stream_lines():
                self._process_line(line)
                run_tail.append(line)
                if time.monotonic() >= self._deadline or self._stop_event.is_set():
                    break

            # Snapshot measurement time before ff.stop() adds delay
            now_mono = time.monotonic()
            if self._measurement_start_mono > 0 and now_mono >= self._deadline:
                self._measurement_end_mono = now_mono

            run_elapsed = now_mono - self._run_start_mono
            self._total_run_sec += run_elapsed

            self._ffmpeg_log_tail = list(run_tail)

            ff.stop()
            self._total_dropped_lines += ff.dropped_lines
            self._check_cpu()

            if time.monotonic() >= self._deadline or self._stop_event.is_set():
                break

            # ffmpeg exited before deadline — crash or normal exit?
            is_crash = ff.stalled or (
                ff.exit_code is not None and ff.exit_code != 0
                and not ff.terminated_by_us
            )
            if is_crash:
                with self._stats_lock:
                    self.ffmpeg_crash_count += 1
                    crash_count = self.ffmpeg_crash_count
                consecutive_fails += 1
                # Save the first crash log for diagnostics
                if not self._ffmpeg_crash_tail:
                    self._ffmpeg_crash_tail = list(run_tail)
                if crash_count > self.max_restarts:
                    break
            else:
                consecutive_fails = 0

            # Finalize open freeze before PTS state resets (new ffmpeg = new PTS timeline)
            if self._content_freeze_open_start is not None:
                effective_start = max(self._content_freeze_open_start, self._warmup_end_pts)
                if self._prev_pts is not None and self._prev_pts > effective_start:
                    self._content_freeze_total_sec += self._prev_pts - effective_start
                    self._content_freeze_event_count += 1
                self._content_freeze_open_start = None

            # Reset per-frame state before reconnect (ffmpeg n= resets)
            self._prev_pts = None
            self._prev_read_time = None
            self._current_sec_frames = 0
            self._current_sec_start = None
            self._last_keyframe_n = -1
            self._warmup_end_pts = 0.0  # PTS resets on new ffmpeg; no warmup clipping

            # Exponential backoff: 1s -> 2s -> 4s -> 5s max
            wait = min(2 ** (consecutive_fails - 1), 5) if consecutive_fails > 0 else 1.0
            remaining_after_wait = self._deadline - time.monotonic()
            if remaining_after_wait <= 0:
                break
            time.sleep(min(wait, remaining_after_wait))

        return self._build_result()

    def _create_ffprocess(self, timeout: float) -> FFProcess:
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-v", "verbose",
            "-rtsp_transport", self.transport,
            "-timeout", "5000000",
            "-i", self.url,
            "-vf", "showinfo,blackdetect=d=0.2:pix_th=0.10:pic_th=0.95,freezedetect=n=-60dB:d=2",
            "-an", "-f", "null", "-",
        ]
        return FFProcess(cmd, timeout=timeout, stall_timeout=10.0,
                         external_stop=self._stop_event)

    def _process_line(self, line: str) -> None:
        """Parse a single line of ffmpeg output."""
        # showinfo frame line
        m = SHOWINFO_RE.search(line)
        if m:
            self.showinfo_lines_seen += 1
            n = int(m.group(1))
            pts_time = float(m.group(2))
            iskey = m.group(3) == "1"
            self._on_frame(n, pts_time, iskey)
            return

        # Progress line (count only; bitrate comes from rx_bytes)
        m = PROGRESS_RE.search(line)
        if m:
            self.progress_lines_seen += 1
            return

        # Skip error/quality metrics during warmup — they would be
        # normalized against post-warmup duration, inflating rates.
        # Stream info (codec + resolution) is still captured during warmup.
        # Freezedetect start/end are tracked so cross-boundary events can be clipped.
        if not self._warmup_done:
            m = FREEZE_START_RE.search(line)
            if m:
                if self._content_freeze_open_start is None:
                    self._content_freeze_open_start = float(m.group(1))
                return
            m = FREEZE_DUR_RE.search(line)
            if m:
                # Freeze ended during warmup — discard entirely
                self._content_freeze_open_start = None
                return
            if not self.codec:
                m = STREAM_INFO_RE.search(line)
                if m:
                    self.codec = m.group(1)
                    self.resolution = m.group(2)
                    if m.group(3):
                        self._declared_bitrate_kbps = float(m.group(3))
            return

        m = RTP_LOSS_RE.search(line)
        if m:
            self.rtp_lost += int(m.group(1))
            self.rtp_metrics_observed = True
            return

        if RTP_REORDER_RE.search(line):
            self.rtp_reorder += 1
            self.rtp_metrics_observed = True
            return

        if MAX_DELAY_RE.search(line):
            self.max_delay_reached += 1
            return

        if DECODE_ERROR_RE.search(line):
            self.decode_errors += 1
            return

        m = BLACK_EVENT_RE.search(line)
        if m:
            black_start = float(m.group(1))
            black_end = float(m.group(2))
            # Clip to post-warmup only
            effective_start = max(black_start, self._warmup_end_pts)
            dur = max(0.0, black_end - effective_start)
            if dur > 0:
                self._black_total_sec += dur
                self._black_event_count += 1
            return

        m = FREEZE_DUR_RE.search(line)
        if m:
            dur = float(m.group(1))
            # Clip duration if event started during warmup
            if (self._content_freeze_open_start is not None
                    and self._content_freeze_open_start < self._warmup_end_pts):
                freeze_end_pts = self._content_freeze_open_start + dur
                dur = max(0.0, freeze_end_pts - self._warmup_end_pts)
            self._content_freeze_total_sec += dur
            self._content_freeze_event_count += 1
            self._content_freeze_open_start = None
            return

        m = FREEZE_START_RE.search(line)
        if m:
            # Only open if not already open (guard against duplicate start lines)
            if self._content_freeze_open_start is None:
                self._content_freeze_open_start = float(m.group(1))
            return

        # Stream info (codec + resolution + optional bitrate, grab once)
        if not self.codec:
            m = STREAM_INFO_RE.search(line)
            if m:
                self.codec = m.group(1)
                self.resolution = m.group(2)
                if m.group(3):
                    self._declared_bitrate_kbps = float(m.group(3))
                return

    def _on_frame(self, n: int, pts_time: float, iskey: bool) -> None:
        """Called for each decoded frame. No frame objects stored."""
        now_mono = time.monotonic()
        read_time = self._stable_wallclock()

        # Lazy warmup: starts on first frame, so connection delay doesn't eat into it
        if self._warmup_mono_end is None:
            warmup_end = now_mono + self.warmup_sec
            with self._stats_lock:
                self._warmup_mono_end = warmup_end
                self._deadline = warmup_end + self.duration

        is_warmup = now_mono < self._warmup_mono_end

        if is_warmup:
            self._warmup_frame_count += 1
            self._prev_pts = pts_time
            self._prev_read_time = read_time
            if iskey:
                self._last_keyframe_n = n
            return

        # Record measurement start (once)
        if self._measurement_start_mono == 0.0:
            with self._stats_lock:
                self._measurement_start_mono = now_mono
            self._warmup_done = True
            self._warmup_end_pts = pts_time

        # PTS-gap freeze detection
        if self._prev_pts is not None:
            pts_gap = pts_time - self._prev_pts
            if pts_gap > self.freeze_threshold_sec:
                self.freeze_pts_events.append(FreezeEvent(
                    wallclock=read_time, pts_time=self._prev_pts, duration_sec=pts_gap
                ))
                with self._stats_lock:
                    self._freeze_count += 1

        # Wallclock-gap freeze detection
        if self._prev_read_time is not None:
            wall_gap = read_time - self._prev_read_time
            if wall_gap > self.freeze_threshold_sec:
                self.freeze_wall_events.append(FreezeEvent(
                    wallclock=read_time, pts_time=pts_time, duration_sec=wall_gap
                ))

        # PTS monotonicity check
        if self._prev_pts is not None and pts_time < self._prev_pts:
            self._pts_violations += 1

        # GOP size tracking
        if iskey:
            if self._last_keyframe_n >= 0 and n > self._last_keyframe_n:
                self._gop_sizes.append(n - self._last_keyframe_n)
            self._last_keyframe_n = n

        # Per-second FPS counter (normalized by actual bucket duration)
        if self._current_sec_start is None:
            self._current_sec_start = read_time
            # Initialize bitrate tracking baseline at measurement start
            self._prev_rx_bytes = self._read_byte_counter()
            self._prev_rx_time = read_time
        elapsed = read_time - self._current_sec_start
        if elapsed >= 1.0:
            self.fps_series.append((self._current_sec_start,
                                    round(self._current_sec_frames / elapsed, 1)))
            # Bitrate sample: prefer nftables (per-IP) over rx_bytes (per-iface)
            rx_now = self._read_byte_counter()
            if rx_now > 0:
                delta_bytes = rx_now - self._prev_rx_bytes
                delta_t = read_time - self._prev_rx_time
                if delta_t > 0.5 and delta_bytes >= 0:
                    kbps = (delta_bytes * 8) / (1000 * delta_t)
                    self.bitrate_series.append((self._current_sec_start, round(kbps, 1)))
                    self.bitrate_available = True
                self._prev_rx_bytes = rx_now
                self._prev_rx_time = read_time
            self._current_sec_frames = 0
            self._current_sec_start = read_time

        self._current_sec_frames += 1
        self._prev_pts = pts_time
        self._prev_read_time = read_time
        with self._stats_lock:
            self._frame_count += 1

    def _read_byte_counter(self) -> int:
        """Read bytes from nftables counter (per-IP) or rx_bytes (per-iface).

        Returns 0 if neither source is available.
        """
        if self._nft_counter and self._nft_counter.available:
            val = self._nft_counter.read_bytes()
            if val > 0:
                self._bitrate_source = "nftables"
                return val
        if self._net_iface:
            self._bitrate_source = "rx_bytes"
            return _read_rx_bytes(self._net_iface)
        return 0

    def _check_cpu(self) -> None:
        """Flag if system load exceeds CPU count (results may be skewed)."""
        try:
            load1, _, _ = os.getloadavg()
            cpu_count = os.cpu_count() or 1
            if load1 > cpu_count:
                self._cpu_overload_detected = True
        except OSError:
            pass

    def _build_result(self) -> MediaResult:
        """Assemble collected data into a MediaResult."""
        # No partial bucket flush: incomplete buckets inflate FPS
        # (e.g. 3 frames / 0.5s = 6.0 on a 5fps stream) and break
        # fps_series / bitrate_series alignment.

        # Effective measurement duration (after warmup)
        if self._measurement_start_mono > 0:
            end = self._measurement_end_mono or time.monotonic()
            effective_duration = max(end - self._measurement_start_mono, 0.1)
        else:
            effective_duration = max(self._total_run_sec, 0.1)
        fps_avg = self._frame_count / effective_duration if effective_duration > 0 else 0.0

        # Bitrate stats
        bitrate_values = [b for _, b in self.bitrate_series]
        bitrate_avg = sum(bitrate_values) / len(bitrate_values) if bitrate_values else 0.0
        bitrate_p95 = percentile(bitrate_values, 95)

        # Total freeze time (PTS-gap based)
        total_freeze = sum((e.duration_sec for e in self.freeze_pts_events), 0.0)

        # Average GOP size
        gop_avg = sum(self._gop_sizes) / len(self._gop_sizes) if self._gop_sizes else 0.0

        # Finalize open freezedetect event (test ended during content freeze)
        if self._content_freeze_open_start is not None:
            effective_start = max(self._content_freeze_open_start, self._warmup_end_pts)
            if self._prev_pts is not None and self._prev_pts > effective_start:
                open_dur = self._prev_pts - effective_start
            else:
                open_dur = 0.0  # can't compute reliably; event still counted
            self._content_freeze_total_sec += open_dur
            self._content_freeze_event_count += 1

        # Scrub credentials from log tails
        redacted_tail = [
            RTSP_CRED_RE.sub(r'\1****@', line)
            for line in self._ffmpeg_log_tail
        ]
        redacted_crash_tail = [
            RTSP_CRED_RE.sub(r'\1****@', line)
            for line in self._ffmpeg_crash_tail
        ]

        return MediaResult(
            transport=self.transport,
            duration_actual_sec=round(effective_duration, 2),
            rtp_lost_packets=self.rtp_lost,
            rtp_reorder_count=self.rtp_reorder,
            max_delay_reached=self.max_delay_reached,
            rtp_metrics_observed=self.rtp_metrics_observed,
            showinfo_lines_seen=self.showinfo_lines_seen,
            progress_lines_seen=self.progress_lines_seen,
            codec=self.codec,
            resolution=self.resolution,
            decoded_fps_avg=round(fps_avg, 2),
            expected_fps=self.expected_fps,
            fps_series=self.fps_series,
            bitrate_series=self.bitrate_series,
            bitrate_avg_kbps=round(bitrate_avg, 2),
            bitrate_p95_kbps=round(bitrate_p95, 2),
            freeze_pts_events=self.freeze_pts_events,
            freeze_wall_events=self.freeze_wall_events,
            total_freeze_duration_sec=round(total_freeze, 3),
            black_total_sec=round(self._black_total_sec, 3),
            black_event_count=self._black_event_count,
            content_freeze_total_sec=round(self._content_freeze_total_sec, 3),
            content_freeze_event_count=self._content_freeze_event_count,
            bitrate_available=self.bitrate_available,
            declared_bitrate_kbps=self._declared_bitrate_kbps,
            bitrate_source=self._bitrate_source,
            pts_violations=self._pts_violations,
            gop_sizes=self._gop_sizes,
            gop_avg=round(gop_avg, 1),
            decode_errors=self.decode_errors,
            ffmpeg_crash_count=self.ffmpeg_crash_count,
            dropped_lines=self._total_dropped_lines,
            warmup_frames_excluded=self._warmup_frame_count,
            cpu_overload_detected=self._cpu_overload_detected,
            ffmpeg_log_tail=redacted_tail,
            ffmpeg_crash_tail=redacted_crash_tail,
        )
