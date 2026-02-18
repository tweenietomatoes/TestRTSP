"""Data models for test results and configuration."""

from __future__ import annotations
from dataclasses import dataclass, field

VERSION = "0.1.0"


@dataclass
class PingSample:
    wallclock: float    # monotonic-based, for chart correlation
    rtt_ms: float


@dataclass
class WifiInfo:
    interface: str
    ssid: str
    signal_dbm: int
    frequency_ghz: float
    rx_bitrate_mbps: float
    tx_bitrate_mbps: float
    link_quality: str                               # from /proc/net/wireless
    retry_count: int | None = None
    bandwidth_headroom_approx_mbps: float | None = None


@dataclass
class NetworkResult:
    target_host: str = ""
    ping_samples: list[PingSample] = field(default_factory=list)
    rtt_avg_ms: float = 0.0
    rtt_p95_ms: float = 0.0
    rtt_p99_ms: float = 0.0
    packet_loss_pct: float = 0.0
    jitter_ms: float = 0.0
    wifi: WifiInfo | None = None
    ping_interval_downgraded: bool = False          # fell back to 1.0s
    ping_unavailable: bool = False


@dataclass
class RtspControlResult:
    available: bool = False
    describe_time_ms: float = 0.0
    setup_time_ms: float = 0.0
    play_time_ms: float = 0.0
    total_handshake_ms: float = 0.0
    error_codes: dict[int, int] = field(default_factory=dict)
    sdp_info: dict = field(default_factory=dict)
    error_message: str = ""


@dataclass
class FreezeEvent:
    wallclock: float
    pts_time: float
    duration_sec: float


@dataclass
class MediaResult:
    transport: str = ""
    duration_actual_sec: float = 0.0

    rtp_lost_packets: int = 0
    rtp_reorder_count: int = 0
    max_delay_reached: int = 0
    rtp_metrics_observed: bool = False              # did we see any RTP logs?
    showinfo_lines_seen: int = 0                    # 0 = no frames at all
    progress_lines_seen: int = 0

    codec: str = ""
    resolution: str = ""
    decoded_fps_avg: float = 0.0
    expected_fps: float | None = None
    fps_series: list[tuple[float, float]] = field(default_factory=list)
    bitrate_series: list[tuple[float, float]] = field(default_factory=list)
    bitrate_avg_kbps: float = 0.0
    bitrate_p95_kbps: float = 0.0
    freeze_pts_events: list[FreezeEvent] = field(default_factory=list)
    freeze_wall_events: list[FreezeEvent] = field(default_factory=list)
    total_freeze_duration_sec: float = 0.0          # PTS-gap based
    black_total_sec: float = 0.0                    # blackdetect
    black_event_count: int = 0
    content_freeze_total_sec: float = 0.0           # freezedetect
    content_freeze_event_count: int = 0
    bitrate_available: bool = False
    declared_bitrate_kbps: float | None = None
    bitrate_source: str = ""
    pts_violations: int = 0
    gop_sizes: list[int] = field(default_factory=list)
    gop_avg: float = 0.0
    decode_errors: int = 0
    ffmpeg_crash_count: int = 0                     # excludes reconnects
    dropped_lines: int = 0                          # queue overflow
    warmup_frames_excluded: int = 0
    cpu_overload_detected: bool = False
    ffmpeg_log_tail: list[str] = field(default_factory=list)
    ffmpeg_crash_tail: list[str] = field(default_factory=list)
    probe_error: str = ""


@dataclass
class StreamConfig:
    """Single stream within a camera."""
    label: str
    url: str
    expected_fps: float | None = None
    expected_bitrate_kbps: float | None = None


@dataclass
class CameraConfig:
    """Camera with one or more streams."""
    name: str
    streams: list[StreamConfig] = field(default_factory=list)
    transports: list[str] = field(default_factory=lambda: ["tcp"])


@dataclass
class StreamTestResult:
    stream_label: str = ""
    stream_url_redacted: str = ""
    rtsp_control: dict[str, RtspControlResult] = field(default_factory=dict)
    media: dict[str, MediaResult] = field(default_factory=dict)
    quality_score: int = 0


@dataclass
class CameraTestResult:
    camera_name: str = ""
    camera_host: str = ""                           # from URL, before DNS
    camera_ip: str = ""                             # resolved, or same as host
    test_start: str = ""
    test_duration_sec: int = 0
    network: NetworkResult = field(default_factory=NetworkResult)
    streams: dict[str, StreamTestResult] = field(default_factory=dict)
    quality_score: int = 0                          # worst stream score


@dataclass
class Settings:
    duration: int = 60
    ping_interval: float = 0.2
    freeze_threshold_sec: float = 1.0
    warmup_sec: int = 3
    max_restarts: int = 3
    output_dir: str = "./reports"


@dataclass
class AppConfig:
    cameras: list[CameraConfig] = field(default_factory=list)
    settings: Settings = field(default_factory=Settings)
