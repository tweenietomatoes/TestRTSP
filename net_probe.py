"""Network probe: background ping thread + Wi-Fi detection + nftables counter.

Ping runs alongside the media test. Each reply gets a wallclock timestamp
so we can correlate latency spikes with freeze events on the chart.

Wi-Fi detection:
  ip route get {host} -> outgoing interface
  iw dev {iface} link -> SSID, signal, bitrate, freq
  /proc/net/wireless  -> link quality, retry count

NftCounter (optional, requires root):
  Temporary nftables table with a named counter matching only packets
  from the camera's IP.  Gives clean per-stream byte count when the
  interface carries other traffic.  Falls back to rx_bytes if unavailable.
"""

from __future__ import annotations
import atexit
import json
import os
import re
import signal
import subprocess
import threading
import time

from models import NetworkResult, PingSample, WifiInfo
from utils import percentile, compute_jitter


# "64 bytes from 192.168.1.100: icmp_seq=1 ttl=64 time=2.34 ms"
PING_RTT_RE = re.compile(r"icmp_seq=(\d+)\s+.*?time=([\d.]+)\s*ms")
# Catches icmp_seq from error lines too (e.g. "Destination Net Unreachable")
PING_SEQ_RE = re.compile(r"icmp_seq=(\d+)")


class PingRunner:
    """Runs continuous ping in a background thread.

    Usage:
        runner = PingRunner("192.168.1.100", interval=0.2)
        runner.start()
        # ... media test ...
        result = runner.stop()   # returns NetworkResult
    """

    def __init__(self, host: str, interval: float = 0.2,
                 stream_bitrate_kbps: float | None = None):
        self.host = host
        self.requested_interval = interval
        self.actual_interval = interval
        self.stream_bitrate_kbps = stream_bitrate_kbps
        self._lock = threading.Lock()  # guards _samples, _max_seq, _received_count, _rtt_sum
        self._samples: list[PingSample] = []
        self._max_seq: int = 0
        self._received_count: int = 0
        self._rtt_sum: float = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._interval_downgraded = False
        self._ping_failed = False
        # NTP-safe time base
        self._t0_wall: float = 0.0
        self._t0_mono: float = 0.0

    def _stable_wallclock(self) -> float:
        return self._t0_wall + (time.monotonic() - self._t0_mono)

    def start(self) -> None:
        """Start the ping thread."""
        self._t0_wall = time.time()
        self._t0_mono = time.monotonic()

        # Intervals below 200ms need root; verify before starting
        if self.requested_interval < 1.0:
            if not self._test_interval(self.requested_interval):
                self.actual_interval = 1.0
                self._interval_downgraded = True

        self._thread = threading.Thread(
            target=self._run, daemon=True, name="ping-runner"
        )
        self._thread.start()

    def _test_interval(self, interval: float) -> bool:
        """Quick dry-run to see if the interval is allowed.

        Only downgrades on ping error (returncode 2 = permission/argument error).
        Network errors (returncode 1 = host unreachable) don't trigger downgrade.
        """
        try:
            proc = subprocess.run(
                ["ping", "-c", "1", "-i", str(interval), "-W", "2", self.host],
                capture_output=True, text=True, timeout=3
            )
            # returncode 0 = success, 1 = no reply (network), 2 = error (permission)
            return proc.returncode != 2
        except Exception:
            return False

    def _run(self) -> None:
        """Spawn ping and parse each line as it comes."""
        cmd = ["ping", "-i", str(self.actual_interval), "-W", "2", self.host]
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, errors="replace"
            )
        except Exception:
            self._ping_failed = True
            return

        try:
            if self._proc.stdout is None:
                return
            for line in self._proc.stdout:
                if self._stop_event.is_set():
                    break
                m = PING_RTT_RE.search(line)
                if m:
                    seq = int(m.group(1))
                    rtt = float(m.group(2))
                    wc = self._stable_wallclock()
                    with self._lock:
                        self._max_seq = max(self._max_seq, seq)
                        self._received_count += 1
                        self._rtt_sum += rtt
                        self._samples.append(PingSample(wallclock=wc, rtt_ms=rtt))
                else:
                    m2 = PING_SEQ_RE.search(line)
                    if m2:
                        seq = int(m2.group(1))
                        with self._lock:
                            self._max_seq = max(self._max_seq, seq)
        except Exception:
            pass

    def get_live_stats(self) -> dict:
        """Snapshot of live metrics for the dashboard (~1Hz).

        Uses running sum for O(1) average — no list copy needed.
        Skips percentile/jitter (too expensive for live display).
        """
        with self._lock:
            rtt_avg = self._rtt_sum / self._received_count if self._received_count > 0 else 0.0
            loss_pct = self._estimate_loss_pct()
        return {
            "rtt_avg": rtt_avg,
            "loss_pct": loss_pct,
        }

    def _estimate_loss_pct(self) -> float:
        """Estimate current packet loss percentage.

        Uses both seq-based and time-based estimates to catch silent
        timeouts where ping gets no reply AND no error line.
        """
        if self._ping_failed:
            return 0.0
        if self._max_seq > 0:
            # Combine seq-based count with time-based estimate to catch
            # silent losses that never produce an icmp_seq line
            elapsed = time.monotonic() - self._t0_mono if self._t0_mono > 0 else 0
            time_based = int(elapsed / self.actual_interval) if self.actual_interval > 0 else 0
            estimated_sent = max(self._max_seq, time_based)
            if estimated_sent > 0:
                return max(0.0, (1.0 - self._received_count / estimated_sent) * 100.0)
        else:
            elapsed = time.monotonic() - self._t0_mono if self._t0_mono > 0 else 0
            expected = elapsed / self.actual_interval if self.actual_interval > 0 else 0
            if expected >= 2.0 and self._received_count == 0:
                return 100.0
        return 0.0

    def stop(self) -> NetworkResult:
        """Stop ping, return collected network stats."""
        self._stop_event.set()

        if self._proc and self._proc.poll() is None:
            try:
                self._proc.send_signal(signal.SIGINT)
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass

        if self._thread:
            self._thread.join(timeout=3)

        return self._build_result()

    def _build_result(self) -> NetworkResult:
        # Snapshot under lock: the ping thread may still be running
        # if join(timeout=3) returned early.
        with self._lock:
            samples = list(self._samples)
            max_seq = self._max_seq
            received = self._received_count

        rtt_values = [s.rtt_ms for s in samples]

        # Final loss uses seq-based count only (not time-based).
        # _estimate_loss_pct() mixes in time.monotonic() which includes
        # shutdown delay (SIGINT + wait + join = up to 7s), inflating
        # the denominator and producing false packet loss.
        if self._ping_failed or max_seq == 0:
            loss_pct = 0.0
        else:
            loss_pct = max(0.0, (1.0 - received / max_seq) * 100.0)

        return NetworkResult(
            target_host=self.host,
            ping_samples=samples,
            rtt_avg_ms=sum(rtt_values) / len(rtt_values) if rtt_values else 0.0,
            rtt_p95_ms=percentile(rtt_values, 95),
            rtt_p99_ms=percentile(rtt_values, 99),
            packet_loss_pct=round(loss_pct, 2),
            jitter_ms=round(compute_jitter(rtt_values), 3),
            wifi=None,   # filled in separately
            ping_interval_downgraded=self._interval_downgraded,
            ping_unavailable=self._ping_failed,
        )


def detect_wifi(host: str, stream_bitrate_kbps: float | None = None) -> WifiInfo | None:
    """Get Wi-Fi info for the interface reaching the target host.

    Returns None if wired or if commands fail.
    """
    iface = _get_route_interface(host)
    if not iface:
        return None

    # iw only works on wireless interfaces
    iw_data = _parse_iw_link(iface)
    if not iw_data:
        return None

    wireless_data = _parse_proc_wireless(iface)

    # Rough bandwidth headroom estimate
    headroom = None
    rx_rate = iw_data.get("rx_bitrate_mbps", 0.0)
    sig = iw_data.get("signal_dbm", -90)
    if rx_rate > 0 and stream_bitrate_kbps is not None:
        estimated = _estimate_throughput(rx_rate, sig)
        headroom = round(estimated - stream_bitrate_kbps / 1000.0, 1)

    return WifiInfo(
        interface=iface,
        ssid=iw_data.get("ssid", ""),
        signal_dbm=sig,
        frequency_ghz=iw_data.get("frequency_ghz", 0.0),
        rx_bitrate_mbps=rx_rate,
        tx_bitrate_mbps=iw_data.get("tx_bitrate_mbps", 0.0),
        link_quality=wireless_data.get("link_quality", ""),
        retry_count=wireless_data.get("retry_count"),
        bandwidth_headroom_approx_mbps=headroom,
    )


def _get_route_interface(host: str) -> str | None:
    """Use 'ip route get' to find which interface reaches the host."""
    try:
        out = subprocess.run(
            ["ip", "route", "get", host],
            capture_output=True, text=True, timeout=5
        )
        if out.returncode != 0:
            return None
        # "192.168.1.100 dev wlan0 src 192.168.1.50 ..."
        m = re.search(r"\bdev\s+(\S+)", out.stdout)
        return m.group(1) if m else None
    except Exception:
        return None


def _parse_iw_link(iface: str) -> dict | None:
    """Parse 'iw dev {iface} link' for Wi-Fi details.

    Returns None if not wireless or if the command fails.
    """
    try:
        out = subprocess.run(
            ["iw", "dev", iface, "link"],
            capture_output=True, text=True, timeout=5
        )
        if out.returncode != 0 or "Not connected" in out.stdout:
            return None
    except Exception:
        return None

    text = out.stdout
    result: dict = {}

    m = re.search(r"SSID:\s*(.+)", text)
    if m:
        result["ssid"] = m.group(1).strip()

    m = re.search(r"signal:\s*(-?\d+)\s*dBm", text)
    if m:
        result["signal_dbm"] = int(m.group(1))

    m = re.search(r"freq:\s*(\d+)", text)
    if m:
        result["frequency_ghz"] = round(int(m.group(1)) / 1000.0, 1)

    m = re.search(r"rx bitrate:\s*([\d.]+)\s*MBit/s", text)
    if m:
        result["rx_bitrate_mbps"] = float(m.group(1))

    m = re.search(r"tx bitrate:\s*([\d.]+)\s*MBit/s", text)
    if m:
        result["tx_bitrate_mbps"] = float(m.group(1))

    return result if result else None


def _parse_proc_wireless(iface: str) -> dict:
    """Read /proc/net/wireless for link quality and retry count."""
    result: dict = {}
    try:
        with open("/proc/net/wireless", "r") as f:
            for line in f:
                if line.lstrip().startswith(iface + ":"):
                    parts = line.split()
                    # Format: iface: status link level noise nwid crypt frag retry misc beacon
                    if len(parts) >= 4:
                        link = parts[2].rstrip(".")
                        # Raw value; max depends on driver (often 70)
                        result["link_quality"] = link
                        result["link_quality_raw"] = int(float(link))
                    if len(parts) >= 9:
                        try:
                            result["retry_count"] = int(parts[8].rstrip("."))
                        except ValueError:
                            pass
                    break
    except Exception:
        pass
    return result


def _estimate_throughput(phy_rate_mbps: float, signal_dbm: int) -> float:
    """Rough real-world throughput estimate based on signal strength."""
    if signal_dbm > -60:
        efficiency = 0.6
    elif signal_dbm > -75:
        efficiency = 0.4
    else:
        efficiency = 0.2
    return phy_rate_mbps * efficiency


def _is_valid_ipv4(addr: str) -> bool:
    """Validate IPv4 format (prevents nft command injection)."""
    parts = addr.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit() or not 0 <= int(part) <= 255:
            return False
        # Reject leading zeros (e.g. "01.02.03.04")
        if len(part) > 1 and part[0] == "0":
            return False
    return True


class NftCounter:
    """nftables byte counter scoped to a single camera IP (IPv4).

    Creates a temporary nftables table with a named counter that matches
    only packets from the camera's IP address.  Requires root.

    Usage:
        counter = NftCounter("192.168.1.100")
        if counter.start():
            bytes_now = counter.read_bytes()
            counter.stop()
    """

    _CHAIN = "measure"

    def __init__(self, camera_ip: str):
        self.camera_ip = camera_ip
        self.available: bool = False
        self._table = f"testrtsp_{os.getpid()}_{camera_ip.replace('.', '_')}"
        self._counter_name = f"cam_{camera_ip.replace('.', '_')}"
        self._setup_done: bool = False

    def start(self) -> bool:
        """Create nftables table + counter + chain + rule.

        Returns True on success, False if nft missing / no root / bad IP.
        """
        if not _is_valid_ipv4(self.camera_ip):
            return False

        # Clean up leftover table from a previous crash (PID reuse)
        self._cleanup_table()

        script = (
            f"add table inet {self._table}\n"
            f"add counter inet {self._table} {self._counter_name}\n"
            f"add chain inet {self._table} {self._CHAIN}"
            f" {{ type filter hook input priority 0 ; policy accept ; }}\n"
            f"add rule inet {self._table} {self._CHAIN}"
            f" ip saddr {self.camera_ip} counter name {self._counter_name}\n"
        )
        try:
            proc = subprocess.run(
                ["nft", "-f", "-"],
                input=script, capture_output=True, text=True, timeout=5,
            )
            if proc.returncode != 0:
                return False
        except (OSError, subprocess.TimeoutExpired):
            return False

        self._setup_done = True
        self.available = True
        atexit.register(self.stop)
        return True

    def read_bytes(self) -> int:
        """Read current byte count from the named counter.

        Returns 0 on any error (caller treats 0-delta as no sample).
        """
        if not self.available:
            return 0
        try:
            proc = subprocess.run(
                ["nft", "-j", "list", "counter", "inet",
                 self._table, self._counter_name],
                capture_output=True, text=True, timeout=2,
            )
            if proc.returncode != 0:
                return 0
            data = json.loads(proc.stdout)
            for item in data.get("nftables", []):
                if "counter" in item:
                    return item["counter"].get("bytes", 0)
        except (json.JSONDecodeError, subprocess.TimeoutExpired,
                OSError, KeyError):
            pass
        return 0

    def stop(self) -> None:
        """Delete the nftables table (idempotent)."""
        if not self._setup_done:
            return
        self._setup_done = False
        self.available = False
        self._cleanup_table()
        atexit.unregister(self.stop)

    def _cleanup_table(self) -> None:
        """Try to delete our nftables table, ignore errors."""
        try:
            subprocess.run(
                ["nft", "delete", "table", "inet", self._table],
                capture_output=True, text=True, timeout=5,
            )
        except Exception:
            pass
