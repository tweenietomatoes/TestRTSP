"""Load, validate, and apply defaults to YAML configuration."""

from __future__ import annotations
import math
import sys
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlparse

import yaml

from models import AppConfig, CameraConfig, StreamConfig, Settings


VALID_TRANSPORTS = {"tcp", "udp"}


def load_config(path: str) -> AppConfig:
    """Read and validate YAML config, return AppConfig.

    Exits on missing file, parse error, or validation failure.
    """
    config_path = Path(path)
    if not config_path.is_file():
        _die(f"Config file not found: {path}")

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as e:
        _die(f"YAML parse error: {e}")
    except OSError as e:
        _die(f"Cannot read config file: {e}")

    if not isinstance(raw, dict):
        _die("Config file must be a valid YAML dictionary.")

    raw_cameras = raw.get("cameras")
    if not raw_cameras or not isinstance(raw_cameras, list):
        _die("At least one camera must be defined under 'cameras'.")

    cameras: list[CameraConfig] = []
    for i, cam in enumerate(raw_cameras):
        if not isinstance(cam, dict):
            _die(f"cameras[{i}]: each camera must be a dict.")
        name = cam.get("name")
        if not name or not isinstance(name, str):
            _die(f"cameras[{i}]: 'name' is required (string).")

        transports = _parse_transports(cam, i, name)

        raw_streams = cam.get("streams")
        if not raw_streams or not isinstance(raw_streams, list):
            _die(f"cameras[{i}] ({name}): 'streams' is required (non-empty list).")
        streams = _parse_streams(raw_streams, i, name)

        # Validate all streams target the same host (parsed string, no DNS)
        _validate_same_host(streams, i, name)

        cameras.append(CameraConfig(
            name=name,
            streams=streams,
            transports=transports,
        ))

    raw_settings = raw.get("settings", {})
    if not isinstance(raw_settings, dict):
        raw_settings = {}

    settings = Settings(
        duration=_int_or_die(raw_settings.get("duration", 60), "settings.duration"),
        ping_interval=_float_or_die(raw_settings.get("ping_interval", 0.2),
                                    "settings.ping_interval"),
        freeze_threshold_sec=_float_or_die(raw_settings.get("freeze_threshold_sec", 1.0),
                                           "settings.freeze_threshold_sec"),
        warmup_sec=_int_or_die(raw_settings.get("warmup_sec", 3), "settings.warmup_sec"),
        max_restarts=_int_or_die(raw_settings.get("max_restarts", 3), "settings.max_restarts"),
        output_dir=str(raw_settings.get("output_dir", "./reports")),
    )

    # Range checks
    if settings.duration < 5:
        _die("settings.duration must be at least 5 seconds.")
    if settings.ping_interval <= 0:
        _die("settings.ping_interval must be positive.")
    if settings.freeze_threshold_sec <= 0:
        _die("settings.freeze_threshold_sec must be positive.")
    if settings.warmup_sec < 0:
        _die("settings.warmup_sec cannot be negative.")
    if settings.max_restarts < 0:
        _die("settings.max_restarts cannot be negative.")
    if settings.warmup_sec >= settings.duration:
        _die(f"settings.warmup_sec ({settings.warmup_sec}) must be less than "
             f"settings.duration ({settings.duration}).")

    return AppConfig(cameras=cameras, settings=settings)


def ensure_output_dir(output_dir: str) -> Path:
    """Create output directory if needed, return its Path."""
    p = Path(output_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _parse_transports(cam: dict, i: int, name: str) -> list[str]:
    """Parse transports from camera dict. Accepts list or string."""
    raw = cam.get("transports")
    if raw is None:
        return ["tcp"]

    # Single string -> coerce to list
    if isinstance(raw, str):
        raw = raw.lower().strip()
        result = [t.strip() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, list):
        result = [str(t).lower().strip() for t in raw]
    else:
        _die(f"cameras[{i}] ({name}): 'transports' must be a list or string.")

    for t in result:
        if t not in VALID_TRANSPORTS:
            _die(f"cameras[{i}] ({name}): transport '{t}' invalid. Valid: {VALID_TRANSPORTS}")
    if not result:
        _die(f"cameras[{i}] ({name}): 'transports' must not be empty.")
    return result


def _parse_streams(raw_streams: list, i: int, name: str) -> list[StreamConfig]:
    """Parse and validate the streams list."""
    streams: list[StreamConfig] = []
    seen_labels: set[str] = set()

    for j, s in enumerate(raw_streams):
        if not isinstance(s, dict):
            _die(f"cameras[{i}].streams[{j}] ({name}): must be a dict.")

        label = s.get("label")
        if not label or not isinstance(label, str):
            _die(f"cameras[{i}].streams[{j}] ({name}): 'label' is required (string).")
        label = label.strip()
        if not label:
            _die(f"cameras[{i}].streams[{j}] ({name}): 'label' must not be blank.")

        # Collision detection: normalize for uniqueness, keep original casing
        label_key = label.lower()
        if label_key in seen_labels:
            _die(f"cameras[{i}].streams[{j}] ({name}): "
                 f"duplicate stream label '{label}' (case-insensitive).")
        seen_labels.add(label_key)

        url = s.get("url")
        if not url or not isinstance(url, str):
            _die(f"cameras[{i}].streams[{j}] ({name}/{label}): 'url' is required (string).")
        _validate_url(url, f"cameras[{i}].streams[{j}] ({name}/{label})")

        expected_fps = _parse_optional_float(
            s.get("expected_fps"), f"cameras[{i}].streams[{j}].expected_fps")
        if expected_fps is not None and expected_fps <= 0:
            _die(f"cameras[{i}].streams[{j}].expected_fps must be positive, got: {expected_fps}")

        expected_bitrate = _parse_optional_float(
            s.get("expected_bitrate_kbps"), f"cameras[{i}].streams[{j}].expected_bitrate_kbps")
        if expected_bitrate is not None and expected_bitrate <= 0:
            _die(f"cameras[{i}].streams[{j}].expected_bitrate_kbps must be positive, "
                 f"got: {expected_bitrate}")

        streams.append(StreamConfig(
            label=label,
            url=url,
            expected_fps=expected_fps,
            expected_bitrate_kbps=expected_bitrate,
        ))

    return streams


def _validate_url(url: str, context: str) -> None:
    """Validate an RTSP URL structure."""
    if not url.startswith("rtsp://"):
        # Only show scheme, never raw URL (may contain credentials on typo)
        scheme_end = url.find("://")
        hint = url[:scheme_end] if scheme_end > 0 else "(no scheme)"
        _die(f"{context}: URL must start with 'rtsp://', got scheme: {hint}")
    try:
        parsed = urlparse(url)
        if not parsed.hostname:
            _die(f"{context}: no host found in URL.")
        if parsed.port is not None:
            if not (1 <= parsed.port <= 65535):
                _die(f"{context}: port out of range: {parsed.port}")
    except ValueError as e:
        _die(f"{context}: URL parse error: {e}")


def _validate_same_host(streams: list[StreamConfig], i: int, name: str) -> None:
    """Ensure all streams within a camera target the same (hostname, port)."""
    if len(streams) <= 1:
        return
    host_ports: set[tuple[str, int]] = set()
    for s in streams:
        parsed = urlparse(s.url)
        hp = (parsed.hostname or "", parsed.port or 554)
        host_ports.add(hp)
    if len(host_ports) > 1:
        _die(f"cameras[{i}] ({name}): all streams must target the same host:port. "
             f"Found: {host_ports}")


def _die(msg: str) -> NoReturn:
    print(f"CONFIG ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def _float_or_die(value, field_name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        _die(f"{field_name} must be numeric, got: {value!r}")
        raise  # unreachable, keeps mypy happy
    if not math.isfinite(result):
        _die(f"{field_name} must be a finite number, got: {value!r}")
    return result


def _int_or_die(value, field_name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        _die(f"{field_name} must be an integer, got: {value!r}")
        raise  # unreachable, keeps mypy happy


def _parse_optional_float(value, field_name: str) -> float | None:
    """Parse a float that may be None/omitted. Rejects inf/nan."""
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        _die(f"{field_name} must be numeric, got: {value!r}")
        raise  # unreachable
    if not math.isfinite(result):
        _die(f"{field_name} must be a finite number, got: {value!r}")
    return result
