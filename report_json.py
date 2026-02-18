"""JSON report writer"""

from __future__ import annotations
import dataclasses
import json
import os
from datetime import datetime
from pathlib import Path

from models import CameraTestResult, VERSION
from utils import sanitize_filename, RTSP_CRED_RE


def write_json_report(result: CameraTestResult, output_dir: str,
                      camera_ip: str, camera_name: str = "") -> Path:
    """Write a single camera result to a JSON file. Returns the file path."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    short_hash = os.urandom(3).hex()
    safe_name = sanitize_filename(camera_name) if camera_name else ""
    prefix = f"{safe_name}_{camera_ip}" if safe_name else camera_ip
    filename = f"{prefix}_{timestamp}_{short_hash}.json"
    filepath = Path(output_dir) / filename

    data = _result_to_dict(result)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, default=str)

    return filepath


def _result_to_dict(result: CameraTestResult) -> dict:
    """Convert CameraTestResult to dict with credential scrubbing."""
    d = {
        "generator": "TestRTSP",
        "version": VERSION,
        "schema_version": 2,
        **dataclasses.asdict(result),
    }
    _redact_all(d)
    return d


def _redact_all(d: dict) -> None:
    """Scrub any credentials from log tails and stream URLs."""
    streams = d.get("streams", {})
    if isinstance(streams, dict):
        for label, stream_dict in streams.items():
            if not isinstance(stream_dict, dict):
                continue
            # Belt-and-suspenders: re-redact stream URL
            if "stream_url_redacted" in stream_dict:
                url = stream_dict["stream_url_redacted"]
                if isinstance(url, str):
                    stream_dict["stream_url_redacted"] = RTSP_CRED_RE.sub(
                        r'\1****@', url)
            # Traverse media results per transport
            media = stream_dict.get("media", {})
            if isinstance(media, dict):
                for transport_key, media_dict in media.items():
                    if isinstance(media_dict, dict):
                        _redact_log_tails(media_dict)
            # Traverse rtsp_control per transport
            rtsp = stream_dict.get("rtsp_control", {})
            if isinstance(rtsp, dict):
                for transport_key, rtsp_dict in rtsp.items():
                    if isinstance(rtsp_dict, dict):
                        # SDP info might contain URLs
                        sdp = rtsp_dict.get("sdp_info", {})
                        if isinstance(sdp, dict):
                            for k, v in sdp.items():
                                if isinstance(v, str):
                                    sdp[k] = RTSP_CRED_RE.sub(r'\1****@', v)


def _redact_log_tails(media_dict: dict) -> None:
    """Scrub credentials from ffmpeg log tail fields."""
    for tail_key in ("ffmpeg_log_tail", "ffmpeg_crash_tail"):
        if tail_key in media_dict:
            media_dict[tail_key] = [
                RTSP_CRED_RE.sub(r'\1****@', line)
                for line in media_dict[tail_key]
            ]
