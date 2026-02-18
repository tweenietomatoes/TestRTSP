"""URL parsing, percentile, jitter, filename helpers."""

from __future__ import annotations
import re
import socket
import statistics
import subprocess
from urllib.parse import urlparse, urlunparse


def parse_rtsp_url(url: str) -> dict:
    """Break an RTSP URL into its components."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or 554
    return {
        "scheme": parsed.scheme or "rtsp",
        "host": host,
        "port": port,
        "path": parsed.path or "/",
        "username": parsed.username or "",
        "password": parsed.password or "",
        "query": parsed.query or "",
    }


def redact_url(url: str) -> str:
    """Mask password in URL: rtsp://admin:pass@... -> rtsp://admin:****@..."""
    parsed = urlparse(url)
    if parsed.password:
        userinfo = parsed.username or ""
        userinfo += ":****"
        host = parsed.hostname or ""
        host_port = f"[{host}]" if ":" in host else host
        if parsed.port:
            host_port += f":{parsed.port}"
        new_netloc = f"{userinfo}@{host_port}"
        return urlunparse(parsed._replace(netloc=new_netloc))
    return url


def percentile(data: list[float], p: float) -> float:
    """Compute the p-th percentile (0-100). Returns 0.0 for empty list."""
    if not data:
        return 0.0
    if len(data) == 1:
        return data[0]
    sorted_data = sorted(data)
    k = (p / 100.0) * (len(sorted_data) - 1)
    f = int(k)
    c = f + 1
    if c >= len(sorted_data):
        return sorted_data[-1]
    d = k - f
    return sorted_data[f] * (1 - d) + sorted_data[c] * d


def compute_jitter(rtt_values: list[float]) -> float:
    """Average of consecutive RTT differences. Returns 0.0 if <2 samples."""
    if len(rtt_values) < 2:
        return 0.0
    diffs = [abs(rtt_values[i] - rtt_values[i - 1]) for i in range(1, len(rtt_values))]
    return statistics.mean(diffs)


def format_codec(codec: str, resolution: str = "") -> str:
    """Turn ffmpeg codec name into something readable, with resolution if given.

    "hevc" -> "H.265 (HEVC) 2880x1620"
    "h264" -> "H.264 640x480"
    """
    CODEC_NAMES = {
        "hevc": "H.265 (HEVC)",
        "h264": "H.264",
        "h265": "H.265",
        "mpeg4": "MPEG-4",
        "mjpeg": "MJPEG",
        "vp8": "VP8",
        "vp9": "VP9",
        "av1": "AV1",
    }
    name = CODEC_NAMES.get(codec.lower(), codec) if codec else "N/A"
    if resolution:
        return f"{name} {resolution}"
    return name


def resolve_to_ip(host: str) -> str:
    """Resolve a hostname to an IPv4 address. Returns host string as-is on failure."""
    try:
        results = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        if results:
            return results[0][4][0]
    except (socket.gaierror, OSError):
        pass
    return host


def detect_net_iface(target_ip: str) -> str:
    """Detect the network interface used to reach a target IP via routing table."""
    try:
        result = subprocess.run(
            ["ip", "route", "get", target_ip],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return ""
        parts = result.stdout.split()
        idx = parts.index("dev") if "dev" in parts else -1
        if 0 <= idx < len(parts) - 1:
            return parts[idx + 1]
    except Exception:
        pass
    return ""


def sanitize_filename(name: str) -> str:
    """Replace filesystem-unsafe characters with underscores."""
    return re.sub(r'[^\w\-.]', '_', name).strip('_')


# Shared credential-scrubbing regex for RTSP URLs in log lines
RTSP_CRED_RE = re.compile(r'(rtsp://[^:]+:)[^@]+@')
