#!/usr/bin/env python3
"""TestRTSP — main entry point and orchestration.

Usage:
  python3 testrtsp.py -c config.yaml [--duration 60] [--transport tcp,udp]
                        [--output-dir ./reports] [--no-live] [--json-only]
"""

from __future__ import annotations

# Force C locale so ffmpeg uses '.' as decimal separator
import os
os.environ["LC_ALL"] = "C"
os.environ["LANG"] = "C"

import argparse
import shutil
import signal
import sys
import threading
import time
from datetime import datetime
from models import (CameraTestResult, StreamTestResult, MediaResult,
                    StreamConfig, VERSION)
from config import load_config, ensure_output_dir
from utils import parse_rtsp_url, redact_url, detect_net_iface, resolve_to_ip
from net_probe import PingRunner, NftCounter, detect_wifi
from rtsp_probe import RtspHandshake
from media_probe import MediaProbe
from aggregator import compute_quality_score
from report_terminal import LiveDashboard, print_test_summary, print_stage
from report_json import write_json_report


_shutdown_event = threading.Event()

def print_banner(version: str) -> None:
    B, D, R = "\x1b[1m", "\x1b[2m", "\x1b[0m"
    art = (
        "░▀█▀░█▀▀░█▀▀░▀█▀░░░█░█▀▄░▀█▀░█▀▀░█▀█░░░\n"
        "░░█░░█▀▀░▀▀█░░█░░▄▀░░█▀▄░░█░░▀▀█░█▀▀░░░\n"
        "░░▀░░▀▀▀░▀▀▀░░▀░░▀░░░▀░▀░░▀░░▀▀▀░▀░░░▀░"
    )
    print(f"{B}{art}{R}\n{D}{f'v{version}':>42}{R}")


def _shutdown_handler(signum, frame):
    print("\nShutting down gracefully...")
    _shutdown_event.set()
    # Restore default handler so a second Ctrl+C forces immediate exit
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def main() -> None:
    signal.signal(signal.SIGINT, _shutdown_handler)
    signal.signal(signal.SIGTERM, _shutdown_handler)

    args = parse_args()

    if not shutil.which("ffmpeg"):
        print("ERROR: ffmpeg not found in PATH. Install ffmpeg 7.x and try again.",
              file=sys.stderr)
        sys.exit(1)

    config = load_config(args.config)
    output_dir = ensure_output_dir(args.output_dir or config.settings.output_dir)
    duration = args.duration if args.duration is not None else config.settings.duration
    if duration < 5:
        print("ERROR: --duration must be at least 5 seconds.", file=sys.stderr)
        sys.exit(1)

    # Bump process priority if we have permission
    try:
        os.nice(-10)
    except OSError:
        pass

    # CLI --transport override (parsed to list, validated)
    cli_transports = None
    if args.transport:
        valid = {"tcp", "udp"}
        cli_transports = [t.strip().lower() for t in args.transport.split(",") if t.strip()]
        for t in cli_transports:
            if t not in valid:
                print(f"ERROR: --transport '{t}' invalid. Valid: {valid}", file=sys.stderr)
                sys.exit(1)
        if not cli_transports:
            print("ERROR: --transport must not be empty.", file=sys.stderr)
            sys.exit(1)

    print()
    print_banner(VERSION)
    if os.geteuid() != 0:
        print(f"\033[33mWARNING: Not running as root. "
              f"nftables counters and sub-second ping need sudo.\033[0m")
        print()

    print(f"Config: {args.config}")
    print(f"Duration: {duration}s per stream")
    print(f"Output: {output_dir}")
    print(f"Cameras: {len(config.cameras)}")
    total_streams = sum(len(c.streams) for c in config.cameras)
    print(f"Streams: {total_streams}")
    print()

    all_results: list[CameraTestResult] = []

    for cam in config.cameras:
        if _shutdown_event.is_set():
            break

        transports = cli_transports or cam.transports

        # Resolve host from first stream's URL
        first_stream = cam.streams[0]
        url_info = parse_rtsp_url(first_stream.url)
        camera_host = url_info["host"]
        camera_ip = resolve_to_ip(camera_host)

        # Runtime estimate
        per_stream_sec = duration + config.settings.warmup_sec
        total_est = len(cam.streams) * len(transports) * per_stream_sec
        print(f"--- Camera: {cam.name} ({camera_ip}) — "
              f"{len(cam.streams)} stream(s) x {len(transports)} transport(s) "
              f"x {per_stream_sec}s = ~{total_est}s (+overhead) ---")

        camera_result = CameraTestResult(
            camera_name=cam.name,
            camera_host=camera_host,
            camera_ip=camera_ip,
            test_start=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
            test_duration_sec=duration,
        )

        # Wi-Fi (once per camera)
        print_stage(1, 4, "Pi Wi-Fi detection...")
        known_bitrates = [s.expected_bitrate_kbps for s in cam.streams
                          if s.expected_bitrate_kbps is not None]
        max_bitrate = max(known_bitrates) if known_bitrates else None
        wifi = detect_wifi(camera_ip, max_bitrate)
        if wifi:
            print(f"         {wifi.interface}: {wifi.ssid} "
                  f"{wifi.signal_dbm}dBm {wifi.rx_bitrate_mbps:.0f}Mbps")
            if max_bitrate is None:
                print(f"         (expected bitrate unknown; skipping headroom estimate)")
        else:
            print(f"         Ethernet or Wi-Fi detection failed")

        net_iface = wifi.interface if wifi else detect_net_iface(camera_ip)

        # Network probes
        nft = NftCounter(camera_ip)
        if nft.start():
            print(f"         nftables counter active (per-IP bitrate isolation)")
        else:
            nft = None

        ping = PingRunner(camera_ip, interval=config.settings.ping_interval,
                          stream_bitrate_kbps=max_bitrate)

        if _shutdown_event.is_set():
            if nft:
                nft.stop()
            all_results.append(camera_result)
            continue

        ping.start()

        # Test streams
        try:
            for stream in cam.streams:
                if _shutdown_event.is_set():
                    break

                # Initialize stream result
                stream_result = StreamTestResult(
                    stream_label=stream.label,
                    stream_url_redacted=redact_url(stream.url),
                )
                camera_result.streams[stream.label] = stream_result

                for transport in transports:
                    if _shutdown_event.is_set():
                        break

                    display = f"{cam.name}/{stream.label}"
                    print(f"\n  --- {display} — {transport.upper()} ---")

                    # RTSP handshake (per stream per transport)
                    print_stage(2, 4, f"RTSP handshake ({stream.label}, {transport})...")
                    handshake = RtspHandshake(stream.url, transport, timeout=10.0)
                    rtsp_result = handshake.run()
                    stream_result.rtsp_control[transport] = rtsp_result
                    if rtsp_result.available:
                        print(f"         OK ({rtsp_result.total_handshake_ms:.0f}ms)")
                    else:
                        print(f"         FAILED: {rtsp_result.error_message or 'unknown'}")
                        print(f"         Continuing anyway (best-effort)...")

                    if _shutdown_event.is_set():
                        break

                    # Media test (per stream per transport)
                    total_time = duration + config.settings.warmup_sec
                    print_stage(3, 4,
                                f"Media test ({config.settings.warmup_sec}s warmup + "
                                f"{duration}s measurement = {total_time}s)...")

                    try:
                        media_result = run_stream_test(
                            cam_name=cam.name,
                            stream=stream,
                            camera_ip=camera_ip,
                            transport=transport,
                            duration=duration,
                            settings=config.settings,
                            no_live=args.no_live,
                            net_iface=net_iface,
                            nft_counter=nft,
                            ping=ping,
                        )
                    except Exception as e:
                        print(f"\n  Media probe error: {e}", file=sys.stderr)
                        media_result = MediaResult(
                            transport=transport,
                            probe_error="Internal tool error (media probe failed)",
                        )

                    stream_result.media[transport] = media_result

        finally:
            # Stop probes
            network_result = ping.stop()
            network_result.wifi = wifi
            camera_result.network = network_result
            if nft is not None:
                nft.stop()

        # Scores
        for label, sr in camera_result.streams.items():
            best_score = 0
            for tk, med in sr.media.items():
                s = compute_quality_score(network_result, med, med.duration_actual_sec)
                best_score = max(best_score, s)
            sr.quality_score = best_score

        stream_scores = [sr.quality_score for sr in camera_result.streams.values()]
        camera_result.quality_score = min(stream_scores) if stream_scores else 0

        # Reports
        print_stage(4, 4, "Generating reports...")

        # Terminal summaries (per stream per transport)
        for label, sr in camera_result.streams.items():
            for tk, med in sr.media.items():
                transport_score = compute_quality_score(
                    network_result, med, med.duration_actual_sec)
                print_test_summary(cam.name, label, camera_ip, tk,
                                   network_result, med, transport_score)

        # JSON report (one per camera)
        try:
            json_path = write_json_report(camera_result, str(output_dir), camera_ip, cam.name)
            print(f"  JSON: {json_path}")
        except Exception as e:
            print(f"  JSON write error: {e}", file=sys.stderr)

        # HTML report (one per camera)
        if not args.json_only:
            from report_html import write_html_report
            try:
                html_path = write_html_report(camera_result, str(output_dir), camera_ip, cam.name)
                print(f"  HTML: {html_path}")
            except Exception as e:
                print(f"  HTML write error: {e}", file=sys.stderr)

        all_results.append(camera_result)
        print()

    print(f"Done. {len(all_results)} camera(s) completed.")


def run_stream_test(cam_name: str, stream: StreamConfig, camera_ip: str,
                    transport: str, duration: int,
                    settings, no_live: bool,
                    net_iface: str,
                    nft_counter: NftCounter | None,
                    ping: PingRunner) -> MediaResult:
    """Run a single stream test with one transport. Returns MediaResult.

    Ping and NftCounter are managed by the caller (camera-level).
    """
    display_name = f"{cam_name}/{stream.label}"

    dashboard = LiveDashboard(
        display_name, camera_ip, transport, duration + settings.warmup_sec,
        stream.expected_fps, no_live=no_live
    )

    probe = MediaProbe(
        url=stream.url,
        transport=transport,
        duration=duration,
        expected_fps=stream.expected_fps,
        warmup_sec=settings.warmup_sec,
        freeze_threshold_sec=settings.freeze_threshold_sec,
        max_restarts=settings.max_restarts,
        stop_event=_shutdown_event,
        net_iface=net_iface,
        nft_counter=nft_counter,
    )

    dash_stop = threading.Event()
    dash_thread = None
    media_result = None

    try:
        dashboard.start()

        dash_thread = threading.Thread(
            target=_dashboard_updater,
            args=(dashboard, ping, probe, dash_stop),
            daemon=True,
        )
        dash_thread.start()

        # Block on the media probe
        media_result = probe.run()
    finally:
        dash_stop.set()
        if dash_thread is not None:
            try:
                dash_thread.join(timeout=2)
            except RuntimeError:
                pass  # thread may not have been started
        dashboard.stop()

    if media_result is None:
        media_result = MediaResult(
            transport=transport,
            probe_error="Internal tool error (media probe failed)",
        )

    return media_result


def _dashboard_updater(dashboard: LiveDashboard, ping: PingRunner,
                       probe: MediaProbe, stop_event: threading.Event) -> None:
    """Feed live metrics to the dashboard at 1Hz."""
    while not stop_event.is_set():
        ps = probe.get_live_stats()
        ns = ping.get_live_stats()

        # Sync dashboard duration with probe's actual deadline
        if ps["deadline"] > 0 and dashboard.start_time > 0:
            actual_total = ps["deadline"] - dashboard.start_time
            dashboard.set_duration(actual_total)

        # Determine phase: connecting -> warmup -> measuring
        warmup_end = ps["warmup_end"]
        if warmup_end == 0:
            phase = "connecting"
            fps = 0.0
            warmup_eta = 0.0
        elif ps["measurement_start"] == 0:
            phase = "warmup"
            fps = 0.0
            warmup_eta = max(0.0, warmup_end - time.monotonic())
        else:
            phase = "measuring"
            warmup_eta = 0.0
            elapsed = time.monotonic() - ps["measurement_start"]
            fps = ps["frame_count"] / elapsed if elapsed > 0.1 else 0.0

        dashboard.update(
            rtt_avg=ns["rtt_avg"],
            loss_pct=ns["loss_pct"],
            fps=fps,
            freezes=ps["freeze_count"],
            crashes=ps["crash_count"],
            phase=phase,
            warmup_eta=warmup_eta,
        )
        stop_event.wait(timeout=1.0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="TestRTSP — RTSP Quality & Stability Tester",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-c", "--config", default="config.yaml",
                        help="Path to YAML config file (default: config.yaml)")
    parser.add_argument("--duration", type=int, default=None,
                        help="Test duration in seconds (overrides config)")
    parser.add_argument("--transport", default=None,
                        help="Transport protocol(s), comma-separated: tcp, udp, tcp,udp (overrides config)")
    parser.add_argument("--output-dir", default=None,
                        help="Report output directory (overrides config)")
    parser.add_argument("--no-live", action="store_true",
                        help="Disable live terminal dashboard")
    parser.add_argument("--json-only", action="store_true",
                        help="Only produce JSON reports (skip HTML)")
    parser.add_argument("--version", action="version", version=f"TestRTSP v{VERSION}")
    return parser.parse_args()


if __name__ == "__main__":
    main()
