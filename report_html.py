"""HTML report with embedded matplotlib charts (base64 PNG).

Charts (per stream per transport):
1. RTT Distribution (histogram + p95/p99 lines) — once per camera
2. FPS Timeline
3. Bitrate Timeline
4. RTT-Freeze Correlation (dual panel)
5. Freeze Timeline
6. TCP vs UDP Comparison (per stream, when multiple transports)
7. Stream Comparison (when multiple streams)
"""

from __future__ import annotations
import base64
import io
import os
from datetime import datetime
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from markupsafe import Markup
from jinja2 import Environment, BaseLoader

from models import (CameraTestResult, StreamTestResult, NetworkResult,
                    MediaResult, VERSION)
from utils import format_codec, sanitize_filename


_LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 272.5 80" width="220" height="65">'
    '<defs><filter id="dot-glow" x="-100%" y="-100%" width="300%" height="300%" '
    'filterUnits="objectBoundingBox" color-interpolation-filters="sRGB">'
    '<feGaussianBlur in="SourceGraphic" stdDeviation="1.5" result="blur"/>'
    '<feColorMatrix in="blur" type="matrix" '
    'values="1 0 0 0 0 0 1 0 0 0 0 0 1 0 0 0 0 0 0.35 0" result="glow"/>'
    '<feMerge><feMergeNode in="glow"/><feMergeNode in="SourceGraphic"/></feMerge>'
    '</filter></defs>'
    '<g id="logo"><g id="logotype">'
    '<path d="M549 1118H319V1384H183V1118H17V1000H183V255C183 81 290 -23 468 -11'
    'C503 -10 541 -4 570 5L542 122C518 117 488 112 469 111C367 101 319 153 319 264'
    'V1000H549Z" fill="#000" transform="translate(10,58) scale(0.026367,-0.026367)"/>'
    '<path d="M624 -24C849 -24 1001 98 1052 239L923 280C882 182 782 98 625 98'
    'C399 98 256 264 250 518H1079V577C1079 957 848 1133 603 1133C311 1133 113 890 113 552'
    'C113 213 311 -24 624 -24ZM250 635C262 841 401 1011 603 1011C803 1011 928 852 942 635Z"'
    ' fill="#000" transform="translate(24.61,58) scale(0.026367,-0.026367)"/>'
    '<path d="M527 -24C774 -24 945 113 945 304C945 452 852 552 662 598L491 639'
    'C353 672 291 731 291 825C291 936 398 1015 546 1015C693 1015 768 939 803 837L927 869'
    'C875 1030 756 1133 545 1133C319 1133 154 1004 154 817C154 666 249 566 441 520L623 476'
    'C744 447 805 386 805 296C805 183 694 97 525 97C377 97 279 162 247 297L117 266'
    'C157 78 307 -24 527 -24Z" fill="#000" transform="translate(54.41,58) scale(0.026367,-0.026367)"/>'
    '<path d="M549 1118H319V1384H183V1118H17V1000H183V255C183 81 290 -23 468 -11'
    'C503 -10 541 -4 570 5L542 122C518 117 488 112 469 111C367 101 319 153 319 264'
    'V1000H549Z" fill="#000" transform="translate(80.78,58) scale(0.026367,-0.026367)"/>'
    '<path d="M660 1560H533L53 -224H180Z" fill="#000" '
    'transform="translate(95.39,58) scale(0.026367,-0.026367)"/>'
    '<path d="M135 0H440V532H680L964 0H1302L985 581C1155 654 1249 801 1249 1005'
    'C1249 1298 1055 1490 716 1490H135ZM440 779V1238H659C846 1238 934 1155 934 1005'
    'C934 856 846 779 660 779Z" fill="#000" transform="translate(112.69,58) scale(0.026367,-0.026367)"/>'
    '<path d="M75 1237H531V0H837V1237H1292V1490H75Z" fill="#000" '
    'transform="translate(146.65,58) scale(0.026367,-0.026367)"/>'
    '<path d="M681 -22C1043 -22 1256 153 1256 424C1256 674 1062 802 811 860L676 893'
    'C550 923 438 970 438 1081C438 1181 526 1253 682 1253C835 1253 930 1184 941 1065H1236'
    'C1231 1327 1015 1510 685 1510C361 1510 125 1330 125 1061C125 844 276 717 528 656L692 615'
    'C854 575 949 528 949 426C949 313 841 236 678 236C513 236 392 311 382 462H85'
    'C94 145 323 -22 681 -22Z" fill="#000" transform="translate(181.20,58) scale(0.026367,-0.026367)"/>'
    '<path d="M135 0H440V487H709C1052 487 1249 692 1249 987C1249 1280 1055 1490 716 1490H135Z'
    'M440 733V1238H659C846 1238 934 1137 934 987C934 837 846 733 660 733Z" fill="#000" '
    'transform="translate(215.05,58) scale(0.026367,-0.026367)"/>'
    '</g>'
    '<rect id="dot" x="250.54" y="47" width="12" height="12" fill="#60A5FA" filter="url(#dot-glow)"/>'
    '</g></svg>'
)


def write_html_report(result: CameraTestResult, output_dir: str,
                      camera_ip: str, camera_name: str = "",
                      filepath: Path | None = None) -> Path:
    """Write a camera test result (all streams) to an HTML file."""
    if filepath is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        short_hash = os.urandom(3).hex()
        safe_name = sanitize_filename(camera_name) if camera_name else ""
        prefix = f"{safe_name}_{camera_ip}" if safe_name else camera_ip
        filename = f"{prefix}_{timestamp}_{short_hash}.html"
        filepath = Path(output_dir) / filename

    # Generate charts per stream
    net = result.network
    rtt_chart = _chart_rtt_histogram(net)

    stream_charts: dict[str, list[tuple[str, str]]] = {}

    for label, sr in result.streams.items():
        charts: list[tuple[str, str]] = []
        for tk, media in sr.media.items():
            suffix = f" ({tk.upper()})" if len(sr.media) > 1 else ""
            c = _chart_fps_timeline(media, f"{label}{suffix}")
            if c:
                charts.append((f"FPS Timeline \u2014 {label}{suffix}", c))
            if media.bitrate_available:
                c = _chart_bitrate_timeline(media, f"{label}{suffix}")
                if c:
                    charts.append((f"Bitrate Timeline \u2014 {label}{suffix}", c))
            c = _chart_rtt_freeze_correlation(net, media, f"{label}{suffix}")
            if c:
                charts.append((f"RTT \u2013 Freeze Correlation \u2014 {label}{suffix}", c))
            if media.freeze_pts_events:
                c = _chart_freeze_timeline(media, f"{label}{suffix}")
                if c:
                    charts.append((f"Freeze Events \u2014 {label}{suffix}", c))

        # Transport comparison for this stream
        if len(sr.media) > 1:
            c = _chart_transport_comparison(sr.media, label)
            if c:
                charts.append((f"TCP vs UDP \u2014 {label}", c))

        stream_charts[label] = charts

    # Cross-stream comparison
    stream_comparison = ""
    if len(result.streams) > 1:
        stream_comparison = _chart_stream_comparison(result.streams)

    html = _render_template(result, camera_ip, rtt_chart, stream_charts,
                            stream_comparison)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(html)

    return filepath


def _fig_to_base64(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return Markup(base64.b64encode(buf.read()).decode("ascii"))


def _chart_rtt_histogram(net: NetworkResult) -> str:
    if not net.ping_samples:
        return ""
    rtt_values = [s.rtt_ms for s in net.ping_samples]
    fig, ax = plt.subplots(figsize=(8, 4))
    try:
        ax.hist(rtt_values, bins=min(50, len(rtt_values)), color="#4A90D9",
                edgecolor="white", alpha=0.8)
        ax.axvline(net.rtt_p95_ms, color="#E74C3C", linestyle="--",
                   label=f"p95={net.rtt_p95_ms:.1f}ms")
        ax.axvline(net.rtt_p99_ms, color="#E67E22", linestyle="--",
                   label=f"p99={net.rtt_p99_ms:.1f}ms")
        ax.set_xlabel("RTT (ms)")
        ax.set_ylabel("Count")
        ax.set_title("RTT Distribution")
        ax.legend()
        ax.grid(True, alpha=0.3)
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


def _chart_fps_timeline(media: MediaResult, title_suffix: str = "") -> str:
    if not media.fps_series:
        return ""
    times = [t - media.fps_series[0][0] for t, _ in media.fps_series]
    fps_vals = [f for _, f in media.fps_series]
    fig, ax = plt.subplots(figsize=(10, 4))
    try:
        ax.plot(times, fps_vals, color="#27AE60", linewidth=1, label="Decoded FPS")
        if media.expected_fps is not None:
            ax.axhline(media.expected_fps, color="#E74C3C", linestyle="--",
                       label=f"Expected ({media.expected_fps:.0f})")
        ax.set_xlabel("Time (s)")
        ax.set_ylabel("FPS")
        ax.set_title(f"FPS Timeline \u2014 {title_suffix}" if title_suffix else "FPS Timeline")
        ax.legend()
        ax.grid(True, alpha=0.3)
        ax.set_ylim(bottom=0)
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


def _chart_bitrate_timeline(media: MediaResult, title_suffix: str = "") -> str:
    if not media.bitrate_series:
        return ""
    times = [t - media.bitrate_series[0][0] for t, _ in media.bitrate_series]
    bvals = [b for _, b in media.bitrate_series]
    fig, ax = plt.subplots(figsize=(10, 4))
    try:
        ax.plot(times, bvals, color="#8E44AD", linewidth=1, label="Bitrate")
        avg = media.bitrate_avg_kbps
        ax.axhline(avg, color="#E74C3C", linestyle="--", label=f"Avg ({avg:.0f} kbps)")
        ax.set_xlabel("Time (s)")
        ax.set_ylabel("Bitrate (kbps)")
        title = f"Bitrate Timeline \u2014 {title_suffix}" if title_suffix else "Bitrate Timeline"
        ax.set_title(title)
        ax.legend()
        ax.grid(True, alpha=0.3)
        ax.set_ylim(bottom=0)
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


def _chart_rtt_freeze_correlation(net: NetworkResult, media: MediaResult,
                                   title_suffix: str = "") -> str:
    if not net.ping_samples:
        return ""
    t0 = net.ping_samples[0].wallclock
    ping_times = [s.wallclock - t0 for s in net.ping_samples]
    ping_rtt = [s.rtt_ms for s in net.ping_samples]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 6), sharex=True,
                                    gridspec_kw={"height_ratios": [3, 1]})
    try:
        ax1.plot(ping_times, ping_rtt, color="#4A90D9", linewidth=0.8, alpha=0.7)
        ax1.set_ylabel("RTT (ms)")
        title = f"RTT \u2013 Freeze Correlation \u2014 {title_suffix}" if title_suffix else "RTT \u2013 Freeze Correlation"
        ax1.set_title(title)
        ax1.grid(True, alpha=0.3)

        for ev in media.freeze_pts_events:
            x = ev.wallclock - t0
            ax2.axvspan(x - ev.duration_sec, x, color="#E74C3C", alpha=0.6)
        ax2.set_xlabel("Time (s)")
        ax2.set_ylabel("Freeze")
        ax2.set_yticks([])
        ax2.grid(True, alpha=0.3)

        fig.tight_layout()
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


def _chart_freeze_timeline(media: MediaResult, title_suffix: str = "") -> str:
    if not media.freeze_pts_events:
        return ""
    t0 = media.freeze_pts_events[0].wallclock
    fig, ax = plt.subplots(figsize=(10, 2.5))
    try:
        for ev in media.freeze_pts_events:
            x = ev.wallclock - t0
            ax.barh(0, ev.duration_sec, left=x - ev.duration_sec, height=0.5,
                    color="#E74C3C", alpha=0.7)
        ax.set_xlabel("Time (s)")
        title = (f"Freeze Events ({len(media.freeze_pts_events)} total, "
                 f"{media.total_freeze_duration_sec:.2f}s)")
        if title_suffix:
            title += f" \u2014 {title_suffix}"
        ax.set_title(title)
        ax.set_yticks([])
        ax.grid(True, alpha=0.3, axis="x")
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


def _chart_transport_comparison(media_dict: dict[str, MediaResult],
                                 stream_label: str = "") -> str:
    transports = list(media_dict.keys())
    if len(transports) < 2:
        return ""

    metrics = ["RTP Lost", "FPS Avg", "Freeze (s)", "Errors"]
    data: dict[str, list[float]] = {}
    for t in transports:
        m = media_dict[t]
        data[t] = [
            float(m.rtp_lost_packets),
            m.decoded_fps_avg,
            m.total_freeze_duration_sec,
            float(m.decode_errors),
        ]

    fig, axes = plt.subplots(1, len(metrics), figsize=(12, 4))
    try:
        colors = ["#4A90D9", "#E67E22"]

        for i, metric in enumerate(metrics):
            ax = axes[i]
            vals = [data[t][i] for t in transports]
            bars = ax.bar(transports, vals, color=colors[:len(transports)], alpha=0.8)
            ax.set_title(metric, fontsize=10)
            ax.grid(True, alpha=0.3, axis="y")
            for bar, val in zip(bars, vals):
                ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height(),
                        f"{val:.1f}", ha="center", va="bottom", fontsize=8)

        suptitle = "TCP vs UDP Comparison"
        if stream_label:
            suptitle += f" \u2014 {stream_label}"
        fig.suptitle(suptitle, fontsize=12, fontweight="bold")
        fig.tight_layout()
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


def _chart_stream_comparison(streams: dict[str, StreamTestResult]) -> str:
    """Bar chart comparing key metrics across streams."""
    labels = list(streams.keys())
    if len(labels) < 2:
        return ""

    metrics = ["FPS Avg", "Bitrate (kbps)", "Freeze (s)", "Score"]
    data: dict[str, list[float]] = {}
    for label in labels:
        sr = streams[label]
        media = next(iter(sr.media.values()), None)
        if media:
            data[label] = [
                media.decoded_fps_avg,
                media.bitrate_avg_kbps,
                media.total_freeze_duration_sec,
                float(sr.quality_score),
            ]
        else:
            data[label] = [0.0, 0.0, 0.0, 0.0]

    fig, axes = plt.subplots(1, len(metrics), figsize=(12, 4))
    try:
        colors = ["#27AE60", "#8E44AD", "#E67E22", "#4A90D9"]

        for i, metric in enumerate(metrics):
            ax = axes[i]
            vals = [data[lbl][i] for lbl in labels]
            bars = ax.bar(labels, vals, color=[colors[i % len(colors)]] * len(labels),
                          alpha=0.8)
            ax.set_title(metric, fontsize=10)
            ax.grid(True, alpha=0.3, axis="y")
            for bar, val in zip(bars, vals):
                ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height(),
                        f"{val:.1f}", ha="center", va="bottom", fontsize=8)

        fig.suptitle("Stream Comparison", fontsize=12, fontweight="bold")
        fig.tight_layout()
        return _fig_to_base64(fig)
    except Exception:
        plt.close(fig)
        raise


_jinja_env = Environment(loader=BaseLoader(), autoescape=True)
_jinja_env.filters["format_codec"] = lambda c, r="": format_codec(c, r)
HTML_TEMPLATE = _jinja_env.from_string("""\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RTSP Test Report \u2014 {{ camera_name }}</title>
<style>
  *, *::before, *::after { margin: 0; padding: 0; -webkit-box-sizing: border-box; -moz-box-sizing: border-box; box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; -ms-text-size-adjust: 100%; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Oxygen-Sans, Ubuntu, Cantarell, "Helvetica Neue", Arial, sans-serif;
    background: #f5f7fa; color: #2c3e50; line-height: 1.6; padding: 20px;
    -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
  }
  img, svg { max-width: 100%; height: auto; vertical-align: middle; }
  .container { max-width: 1100px; margin: 0 auto; }
  h1 { font-size: 1.8em; margin-bottom: 5px; color: #2c3e50; }
  .header-row {
    display: -webkit-box; display: -webkit-flex; display: -ms-flexbox; display: flex;
    -webkit-box-align: end; -webkit-align-items: flex-end; -ms-flex-align: end; align-items: flex-end;
    margin-bottom: 5px;
  }
  .header-logo {
    -webkit-flex-shrink: 0; -ms-flex-negative: 0; flex-shrink: 0;
    margin-left: -6px; margin-right: 12px; margin-bottom: -12px;
    line-height: 0;
  }
  .header-logo svg { display: block; }
  .header-title { margin: 0; line-height: 1; padding-bottom: 2px; }
  .subtitle { color: #7f8c8d; margin-bottom: 20px; font-size: 0.95em; }
  .score-banner {
    background: {{ score_bg }}; color: white; padding: 20px 30px;
    border-radius: 12px; margin-bottom: 25px;
    display: -webkit-box; display: -webkit-flex; display: -ms-flexbox; display: flex;
    -webkit-box-pack: justify; -webkit-justify-content: space-between; -ms-flex-pack: justify; justify-content: space-between;
    -webkit-box-align: center; -webkit-align-items: center; -ms-flex-align: center; align-items: center;
  }
  .score-banner .score { font-size: 3em; font-weight: bold; }
  .score-banner .label { font-size: 1.1em; opacity: 0.9; }
  .card {
    background: white; border-radius: 10px; padding: 20px;
    margin-bottom: 20px;
    -webkit-box-shadow: 0 2px 8px rgba(0,0,0,0.08); -moz-box-shadow: 0 2px 8px rgba(0,0,0,0.08); box-shadow: 0 2px 8px rgba(0,0,0,0.08);
  }
  .card h2 { font-size: 1.2em; margin-bottom: 15px; color: #34495e;
             border-bottom: 2px solid #ecf0f1; padding-bottom: 8px; }
  .card h3 { font-size: 1.05em; margin: 15px 0 10px; color: #5b6b7a; }
  .metrics-grid {
    display: -ms-grid; display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
  }
  /* Flexbox fallback for older browsers without CSS Grid */
  @supports not (display: grid) {
    .metrics-grid {
      display: -webkit-box; display: -webkit-flex; display: -ms-flexbox; display: flex;
      -webkit-flex-wrap: wrap; -ms-flex-wrap: wrap; flex-wrap: wrap;
      margin: -6px;
    }
    .metrics-grid > .metric {
      -webkit-box-flex: 1; -webkit-flex: 1 1 200px; -ms-flex: 1 1 200px; flex: 1 1 200px;
      margin: 6px;
    }
  }
  .metric { background: #f8f9fa; border-radius: 8px; padding: 12px; }
  .metric .label { font-size: 0.8em; color: #7f8c8d; text-transform: uppercase; }
  .metric .value { font-size: 1.3em; font-weight: 600; color: #2c3e50; word-break: break-word; }
  .chart-img { width: 100%; max-width: 100%; height: auto; margin: 10px 0; display: block; }
  .flag { background: #fdedec; color: #e74c3c; padding: 8px 15px; border-radius: 6px;
          margin-bottom: 10px; font-weight: 600; }
  .note { background: #fef9e7; color: #7d6608; padding: 8px 15px; border-radius: 6px;
          margin-bottom: 10px; font-size: 0.9em; }
  .stream-score { display: inline-block; background: #ecf0f1; padding: 4px 12px;
                  border-radius: 6px; font-weight: 600; margin-top: 8px; }
  table { width: 100%; border-collapse: collapse; margin: 10px 0; }
  th, td { padding: 8px 12px; text-align: left; border-bottom: 1px solid #ecf0f1; }
  th { background: #f8f9fa; font-size: 0.85em; color: #7f8c8d; text-transform: uppercase; }
  .footer { text-align: center; color: #bdc3c7; margin-top: 30px; font-size: 0.85em; }
  @media print {
    body { background: white; padding: 0; }
    .card { box-shadow: none; border: 1px solid #ecf0f1; break-inside: avoid; }
    .score-banner { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  }
</style>
</head>
<body>
<div class="container">

<div class="header-row">
  {% if logo %}<div class="header-logo">{{ logo }}</div>{% endif %}
  <h1 class="header-title">{% if not logo %}TestRTSP \u2014 {% endif %}Quality Report</h1>
</div>
<p class="subtitle">{{ camera_name }} ({{ camera_ip }}) \u2014 {{ test_start }}</p>

<div class="score-banner">
  <div>
    <div class="label">Overall Quality Score{% if stream_count > 1 %} (weakest stream){% endif %}</div>
    <div>{{ camera_name }}</div>
  </div>
  <div class="score">{{ score }}/100</div>
</div>

{% for flag in flags %}
<div class="flag">{{ flag }}</div>
{% endfor %}

{% if ping_downgraded %}
<div class="note">Ping interval downgraded to 1.0s (root required for &lt;1s intervals)</div>
{% endif %}

<div class="card">
  <h2>Network</h2>
  {% if ping_unavailable %}
  <p style="color:#e67e22;font-weight:600;margin-bottom:10px;">Ping unavailable \u2014 network metrics not measured. Score capped at 95.</p>
  {% endif %}
  <div class="metrics-grid">
    <div class="metric"><div class="label">RTT Average</div><div class="value">{% if ping_unavailable %}N/A{% else %}{{ "%.1f"|format(net.rtt_avg_ms) }} ms{% endif %}</div></div>
    <div class="metric"><div class="label">RTT p95</div><div class="value">{% if ping_unavailable %}N/A{% else %}{{ "%.1f"|format(net.rtt_p95_ms) }} ms{% endif %}</div></div>
    <div class="metric"><div class="label">RTT p99</div><div class="value">{% if ping_unavailable %}N/A{% else %}{{ "%.1f"|format(net.rtt_p99_ms) }} ms{% endif %}</div></div>
    <div class="metric"><div class="label">Packet Loss</div><div class="value">{% if ping_unavailable %}N/A{% else %}{{ "%.1f"|format(net.packet_loss_pct) }}%{% endif %}</div></div>
    <div class="metric"><div class="label">Jitter</div><div class="value">{% if ping_unavailable %}N/A{% else %}{{ "%.1f"|format(net.jitter_ms) }} ms{% endif %}</div></div>
    {% if net.wifi %}
    <div class="metric"><div class="label">WiFi Signal</div><div class="value">{{ net.wifi.signal_dbm }} dBm</div></div>
    <div class="metric"><div class="label">WiFi RX Rate</div><div class="value">{{ "%.0f"|format(net.wifi.rx_bitrate_mbps) }} Mbps</div></div>
    <div class="metric"><div class="label">Frequency</div><div class="value">{{ net.wifi.frequency_ghz }} GHz</div></div>
    {% if net.wifi.retry_count is not none %}
    <div class="metric"><div class="label">Retry (heuristic)</div><div class="value">{{ net.wifi.retry_count }}</div></div>
    {% endif %}
    {% if net.wifi.bandwidth_headroom_approx_mbps is not none %}
    <div class="metric"><div class="label">Headroom (approx)</div><div class="value">{{ "%.1f"|format(net.wifi.bandwidth_headroom_approx_mbps) }} Mbps</div></div>
    {% endif %}
    {% endif %}
  </div>
</div>

{% if rtt_chart %}
<div class="card">
  <h2>RTT Distribution</h2>
  <img class="chart-img" src="data:image/png;base64,{{ rtt_chart }}" alt="RTT Distribution">
</div>
{% endif %}

{% for label, sr in streams.items() %}
<div class="card">
  <h2>Stream: {{ label }}</h2>
  <p style="color:#7f8c8d;font-size:0.9em;margin-bottom:12px;">{{ sr.stream_url_redacted }}</p>

  {% for tk, rtsp in sr.rtsp_control.items() %}
  {% if rtsp.available %}
  <h3>RTSP Handshake ({{ tk|upper }})</h3>
  <div class="metrics-grid" style="margin-bottom:12px;">
    <div class="metric"><div class="label">DESCRIBE</div><div class="value">{{ "%.1f"|format(rtsp.describe_time_ms) }} ms</div></div>
    <div class="metric"><div class="label">SETUP</div><div class="value">{{ "%.1f"|format(rtsp.setup_time_ms) }} ms</div></div>
    <div class="metric"><div class="label">PLAY</div><div class="value">{{ "%.1f"|format(rtsp.play_time_ms) }} ms</div></div>
    <div class="metric"><div class="label">Total</div><div class="value">{{ "%.1f"|format(rtsp.total_handshake_ms) }} ms</div></div>
    {% if rtsp.sdp_info %}
    {% if rtsp.sdp_info.get('codec') %}<div class="metric"><div class="label">Codec (SDP)</div><div class="value">{{ rtsp.sdp_info.codec }}</div></div>{% endif %}
    {% if rtsp.sdp_info.get('fps') %}<div class="metric"><div class="label">FPS (SDP)</div><div class="value">{{ rtsp.sdp_info.fps }}</div></div>{% endif %}
    {% if rtsp.sdp_info.get('clock_rate') %}<div class="metric"><div class="label">Clock</div><div class="value">{{ rtsp.sdp_info.clock_rate }} Hz</div></div>{% endif %}
    {% if rtsp.sdp_info.get('bitrate_kbps') %}<div class="metric"><div class="label">Bitrate (SDP)</div><div class="value">{{ rtsp.sdp_info.bitrate_kbps }} kbps</div></div>{% endif %}
    {% endif %}
  </div>
  {% else %}
  <h3>RTSP Handshake ({{ tk|upper }})</h3>
  <p style="color:#e74c3c;margin-bottom:12px;">Handshake failed: {{ rtsp.error_message or "Unknown error" }}</p>
  {% endif %}
  {% endfor %}

  {% for tk, media in sr.media.items() %}
  <h3>Media Analysis ({{ tk|upper }})</h3>
  <div class="metrics-grid" style="margin-bottom:12px;">
    <div class="metric"><div class="label">Duration</div><div class="value">{{ "%.1f"|format(media.duration_actual_sec) }}s</div></div>
    <div class="metric"><div class="label">Codec</div><div class="value">{{ media.codec|format_codec(media.resolution) }}</div></div>
    <div class="metric"><div class="label">FPS</div><div class="value">{{ "%.1f"|format(media.decoded_fps_avg) }}{% if media.expected_fps is not none %} / {{ "%.0f"|format(media.expected_fps) }}{% endif %}</div></div>
    {% if media.declared_bitrate_kbps is not none %}
    <div class="metric"><div class="label">Bitrate (declared)</div><div class="value">{{ "%.0f"|format(media.declared_bitrate_kbps) }} kbps</div></div>
    {% endif %}
    {% if media.bitrate_available %}
    <div class="metric"><div class="label">Bitrate (measured{% if media.bitrate_source %}, {{ media.bitrate_source }}{% endif %})</div><div class="value">{{ "%.0f"|format(media.bitrate_avg_kbps) }} kbps</div></div>
    {% else %}
    <div class="metric"><div class="label">Bitrate (measured)</div><div class="value">N/A</div></div>
    {% endif %}
    <div class="metric"><div class="label">Freezes (PTS)</div><div class="value">{{ media.freeze_pts_events|length }} ({{ "%.2f"|format(media.total_freeze_duration_sec) }}s)</div></div>
    <div class="metric"><div class="label">Delivery Stalls</div><div class="value">{{ media.freeze_wall_events|length }}</div></div>
    <div class="metric"><div class="label">Black Frames</div><div class="value">{{ media.black_event_count }} ({{ "%.2f"|format(media.black_total_sec) }}s)</div></div>
    <div class="metric"><div class="label">Content Freeze</div><div class="value">{{ media.content_freeze_event_count }} ({{ "%.2f"|format(media.content_freeze_total_sec) }}s)</div></div>
    <div class="metric"><div class="label">GOP Avg</div><div class="value">{% if media.gop_avg > 0 %}{{ "%.0f"|format(media.gop_avg) }} frames{% if media.expected_fps is not none and media.expected_fps > 0 %} ({{ "%.1f"|format(media.gop_avg / media.expected_fps) }}s){% endif %}{% else %}N/A{% endif %}</div></div>
    <div class="metric"><div class="label">RTP Lost</div><div class="value">{{ media.rtp_lost_packets if media.rtp_metrics_observed else "N/A" }}</div></div>
    <div class="metric"><div class="label">Decode Errors</div><div class="value">{{ media.decode_errors }}</div></div>
    <div class="metric"><div class="label">PTS Violations</div><div class="value">{{ media.pts_violations }}</div></div>
    <div class="metric"><div class="label">FFmpeg Crashes</div><div class="value">{{ media.ffmpeg_crash_count }}</div></div>
    <div class="metric"><div class="label">Warmup Excluded</div><div class="value">{{ media.warmup_frames_excluded }} frames</div></div>
  </div>
  {% if media.ffmpeg_crash_tail %}
  <details style="margin-top:6px;margin-bottom:12px;">
    <summary style="cursor:pointer;font-weight:600;color:#c0392b">First Crash Log ({{ media.ffmpeg_crash_tail|length }} lines)</summary>
    <pre style="background:#2d2d2d;color:#eee;padding:10px;border-radius:6px;overflow-x:auto;font-size:12px;margin-top:6px">{% for line in media.ffmpeg_crash_tail %}{{ line }}
{% endfor %}</pre>
  </details>
  {% endif %}

  {% if media.freeze_pts_events %}
  <details style="margin-bottom:12px;">
    <summary style="cursor:pointer;font-weight:600;">Freeze Events Detail ({{ tk|upper }}, {{ media.freeze_pts_events|length }} events)</summary>
    <table>
      <tr><th>#</th><th>PTS</th><th>Duration (s)</th></tr>
      {% for ev in media.freeze_pts_events %}
      <tr>
        <td>{{ loop.index }}</td>
        <td>{{ "%.3f"|format(ev.pts_time) }}</td>
        <td>{{ "%.3f"|format(ev.duration_sec) }}</td>
      </tr>
      {% endfor %}
    </table>
  </details>
  {% endif %}
  {% endfor %}

  <div class="stream-score">Stream Score: {{ sr.quality_score }}/100</div>
</div>

{% if stream_charts.get(label) %}
{% for chart_title, b64 in stream_charts[label] %}
{% if b64 %}
<div class="card">
  <h2>{{ chart_title }}</h2>
  <img class="chart-img" src="data:image/png;base64,{{ b64 }}" alt="{{ chart_title }}">
</div>
{% endif %}
{% endfor %}
{% endif %}
{% endfor %}

{% if stream_comparison %}
<div class="card">
  <h2>Stream Comparison</h2>
  <img class="chart-img" src="data:image/png;base64,{{ stream_comparison }}" alt="Stream Comparison">
</div>
{% endif %}

<div class="footer">
  Generated by <a href="https://github.com/tweenietomatoes/TestRTSP">TestRTSP</a> v{{ version }} \u2014 {{ test_start }}
</div>

</div>
</body>
</html>
""")


def _render_template(result: CameraTestResult, camera_ip: str,
                     rtt_chart: str,
                     stream_charts: dict[str, list[tuple[str, str]]],
                     stream_comparison: str) -> str:
    score = result.quality_score
    if score >= 80:
        score_bg = "#27ae60"
    elif score >= 60:
        score_bg = "#f39c12"
    else:
        score_bg = "#e74c3c"

    # Collect flags from all streams
    flags: list[str] = []
    for label, sr in result.streams.items():
        for tk, media in sr.media.items():
            prefix = f"[{label}/{tk.upper()}] "
            if media.dropped_lines > 0:
                flags.append(f"{prefix}UNRELIABLE: {media.dropped_lines} lines dropped (queue overflow)")
            if media.cpu_overload_detected:
                flags.append(f"{prefix}INCONCLUSIVE: CPU overload detected during test")
            if media.probe_error:
                flags.append(f"{prefix}TOOL ERROR: {media.probe_error}")
    if result.network.ping_unavailable:
        flags.append("INCONCLUSIVE: Ping unavailable \u2014 network quality unknown (score capped at 95)")

    return HTML_TEMPLATE.render(
        camera_name=result.camera_name,
        camera_ip=camera_ip,
        test_start=result.test_start,
        score=score,
        score_bg=score_bg,
        stream_count=len(result.streams),
        net=result.network,
        streams=result.streams,
        rtt_chart=rtt_chart,
        stream_charts=stream_charts,
        stream_comparison=stream_comparison,
        flags=flags,
        ping_downgraded=result.network.ping_interval_downgraded,
        ping_unavailable=result.network.ping_unavailable,
        version=VERSION,
        logo=Markup(_LOGO_SVG),
    )
