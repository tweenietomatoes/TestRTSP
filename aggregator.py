"""Quality score computation (0-100).

Rate-based metrics are normalized per-minute (or per-hour for crashes),
so a 30s test and a 30min test produce comparable scores.
"""

from __future__ import annotations
from models import MediaResult, NetworkResult


def compute_quality_score(network: NetworkResult, media: MediaResult,
                          duration_sec: float) -> int:
    """Weighted quality score from network + media metrics."""
    score = 100

    # Internal tool error -> score 0 (not a stream quality issue)
    if media.probe_error:
        return 0

    # No frames decoded at all -> test failed
    if media.showinfo_lines_seen == 0:
        return 0

    # Floor at 30s-equivalent to avoid extreme per-minute rates on short tests.
    # Without this, a single 0.5s freeze in a 5s test = 6/min -> max penalty.
    dur_min = max(duration_sec / 60.0, 0.5)

    # Network
    # Skip if ping wasn't available (avoid false penalties)
    if not network.ping_unavailable:
        if network.packet_loss_pct > 1.0:
            score -= 20
        elif network.packet_loss_pct > 0.1:
            score -= 10

        if network.rtt_p95_ms > 50:
            score -= 10
        elif network.rtt_p95_ms > 20:
            score -= 5

    # RTP loss rate
    if media.rtp_metrics_observed:
        lost_per_min = media.rtp_lost_packets / dur_min
        if lost_per_min > 10:
            score -= 20
        elif lost_per_min > 1:
            score -= 10
        elif lost_per_min > 0:
            score -= 5

    # FPS ratio
    if media.expected_fps and media.expected_fps > 0:
        fps_ratio = media.decoded_fps_avg / media.expected_fps
    else:
        fps_ratio = 1.0
    if fps_ratio < 0.90:
        score -= 15
    elif fps_ratio < 0.95:
        score -= 5

    # Freeze duration
    freeze_per_min = media.total_freeze_duration_sec / dur_min
    if freeze_per_min > 5:
        score -= 20
    elif freeze_per_min > 1:
        score -= 10
    elif len(media.freeze_pts_events) > 0:
        score -= 5

    # Content: black frames + pixel freeze
    # Capped at 20 total: overlapping failures shouldn't double-penalize
    content_penalty = 0
    if media.black_total_sec > 0:
        black_per_min = media.black_total_sec / dur_min
        if black_per_min > 5:
            content_penalty += 15
        elif black_per_min > 1:
            content_penalty += 10
        else:
            content_penalty += 5

    if media.content_freeze_total_sec > 0:
        cfreeze_per_min = media.content_freeze_total_sec / dur_min
        if cfreeze_per_min > 5:
            content_penalty += 15
        elif cfreeze_per_min > 1:
            content_penalty += 10
        else:
            content_penalty += 5

    score -= min(content_penalty, 20)

    # Decode errors
    errors_per_min = media.decode_errors / dur_min
    if errors_per_min > 5:
        score -= 15
    elif errors_per_min > 0:
        score -= 5

    # Crashes
    if media.ffmpeg_crash_count > 0:
        if duration_sec < 60:
            # Short test: use raw counts to avoid extreme per-hour rates
            # (1 crash in 5s = 720/hr is misleading)
            if media.ffmpeg_crash_count > 1:
                score -= 20
            else:
                score -= 10
        elif duration_sec > 0:
            crash_per_hour = media.ffmpeg_crash_count / (duration_sec / 3600.0)
            if crash_per_hour > 4:
                score -= 20
            elif crash_per_hour > 1:
                score -= 10
            else:
                score -= 5

    # Can't claim perfect score without network verification
    if network.ping_unavailable:
        score = min(score, 95)

    return max(0, score)
