"""RTSP handshake timing: DESCRIBE -> SETUP -> PLAY -> TEARDOWN.

Raw TCP socket speaking RTSP/1.0. Quick test (~3-5s).
On 401, prefers Digest auth over Basic.
Handshake failure does NOT block the media probe (non-gating).
"""

from __future__ import annotations
import base64
import hashlib
import os
import re
import socket
import threading
import time
from urllib.parse import urlparse, urlunparse

from models import RtspControlResult, VERSION


class RtspHandshake:
    """RTSP handshake tester over raw TCP socket."""

    def __init__(self, url: str, transport: str, timeout: float = 10.0):
        self.url = url
        self.transport = transport
        self.timeout = timeout

        parsed = urlparse(url)
        self.host = parsed.hostname or ""
        self.port = parsed.port or 554
        self.username = parsed.username or ""
        self.password = parsed.password or ""
        # URL without credentials (used in RTSP request lines)
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += f"?{parsed.query}"
        host_part = f"[{self.host}]" if ":" in self.host else self.host
        self.request_url = f"rtsp://{host_part}:{self.port}{self.path}"

        self._sock: socket.socket | None = None
        self._cseq = 0
        self._session_id: str = ""
        self._auth_header: str = ""
        self._digest_params: dict = {}
        self._nc = 0
        self._error_codes: dict[int, int] = {}
        self._recv_buffer: bytes = b""  # persistent buffer for TCP stream reassembly
        self._track_url: str = ""       # video track URL from SDP

    def run(self) -> RtspControlResult:
        """Run the handshake sequence and return the result."""
        result = RtspControlResult()
        # Overall deadline: 2x the per-operation timeout covers connect +
        # DESCRIBE (with auth retry) + SETUP + PLAY + TEARDOWN
        overall_deadline = time.monotonic() + self.timeout * 2
        try:
            self._connect()
            # After connect, use a shorter per-operation timeout
            if self._sock is None:
                raise ConnectionError("Failed to establish connection")
            self._sock.settimeout(min(self.timeout, 5.0))
            t0 = time.monotonic()

            # DESCRIBE
            desc_code, desc_rtt, desc_body = self._describe()
            result.describe_time_ms = round(desc_rtt * 1000, 2)

            if desc_code != 200:
                result.error_message = f"DESCRIBE failed: {desc_code}"
                result.error_codes = self._error_codes
                return result

            if time.monotonic() > overall_deadline:
                result.error_message = "Handshake timed out (overall deadline)"
                return result

            result.sdp_info = self._parse_sdp(desc_body)

            # Get track URL from SDP a=control line
            self._track_url = self._extract_track_url(desc_body)

            # SETUP
            setup_code, setup_rtt = self._setup()
            result.setup_time_ms = round(setup_rtt * 1000, 2)

            if setup_code != 200:
                result.error_message = f"SETUP failed: {setup_code}"
                result.error_codes = self._error_codes
                return result

            if time.monotonic() > overall_deadline:
                result.error_message = "Handshake timed out (overall deadline)"
                return result

            # PLAY
            play_code, play_rtt = self._play()
            result.play_time_ms = round(play_rtt * 1000, 2)

            if play_code != 200:
                result.error_message = f"PLAY failed: {play_code}"
                result.error_codes = self._error_codes
                if self._session_id:
                    self._teardown()
                return result

            if self._session_id:
                self._teardown()

            total = time.monotonic() - t0
            result.total_handshake_ms = round(total * 1000, 2)
            result.available = True
            result.error_codes = self._error_codes

        except socket.timeout:
            result.error_message = "Connection timed out"
        except ConnectionRefusedError:
            result.error_message = "Connection refused"
        except Exception as e:
            result.error_message = str(e)[:200]
        finally:
            self._close()

        return result

    def _describe(self) -> tuple[int, float, str]:
        """Send DESCRIBE, return (status_code, rtt_sec, body)."""
        code, rtt, headers, body = self._request("DESCRIBE", extra_headers={
            "Accept": "application/sdp"
        })

        # 401 -> try auth
        if code == 401:
            auth_header = headers.get("www-authenticate", "")
            if self._setup_auth(auth_header, "DESCRIBE"):
                code, rtt, headers, body = self._request("DESCRIBE", extra_headers={
                    "Accept": "application/sdp"
                })

        return code, rtt, body

    def _setup(self) -> tuple[int, float]:
        """Send SETUP, return (status_code, rtt_sec)."""
        if self.transport == "tcp":
            transport_hdr = "RTP/AVP/TCP;unicast;interleaved=0-1"
        else:
            base_port = _get_dynamic_port()
            transport_hdr = f"RTP/AVP;unicast;client_port={base_port}-{base_port + 1}"

        # SETUP goes to the track URL if available, otherwise base URL
        setup_url = self._track_url or self.request_url

        code, rtt, headers, _ = self._request("SETUP", url_override=setup_url,
                                               extra_headers={
            "Transport": transport_hdr
        })

        # Save session ID
        session = headers.get("session", "")
        if session:
            self._session_id = session.split(";")[0].strip()

        return code, rtt

    def _play(self) -> tuple[int, float]:
        """Send PLAY, return (status_code, rtt_sec)."""
        extra: dict[str, str] = {"Range": "npt=0.000-"}
        if self._session_id:
            extra["Session"] = self._session_id
        code, rtt, _, _ = self._request("PLAY", extra_headers=extra)
        return code, rtt

    def _teardown(self) -> None:
        """Send TEARDOWN (best-effort, errors swallowed)."""
        try:
            extra: dict[str, str] = {}
            if self._session_id:
                extra["Session"] = self._session_id
            self._request("TEARDOWN", extra_headers=extra, track_errors=False)
        except Exception:
            pass

    def _connect(self) -> None:
        self._sock = socket.create_connection(
            (self.host, self.port), timeout=self.timeout
        )
        self._recv_buffer = b""

    def _close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self._recv_buffer = b""

    def _request(self, method: str,
                 url_override: str | None = None,
                 extra_headers: dict[str, str] | None = None,
                 track_errors: bool = True,
                 ) -> tuple[int, float, dict[str, str], str]:
        """Send an RTSP request and parse the response.

        Returns: (status_code, rtt_sec, headers_dict, body)
        track_errors=False skips error counting (for TEARDOWN etc.)
        """
        target_url = url_override or self.request_url
        self._cseq += 1
        lines = [f"{method} {target_url} RTSP/1.0"]
        lines.append(f"CSeq: {self._cseq}")
        lines.append(f"User-Agent: TestRTSP/{VERSION}")

        if self._auth_header:
            lines.append(f"Authorization: {self._make_auth_header(method, target_url)}")

        if extra_headers:
            for k, v in extra_headers.items():
                lines.append(f"{k}: {v}")

        lines.append("")
        lines.append("")
        raw = "\r\n".join(lines)

        if self._sock is None:
            return 0, 0.0, {}, ""
        t0 = time.monotonic()
        self._sock.sendall(raw.encode("utf-8"))
        response = self._recv_response()
        rtt = time.monotonic() - t0

        if not response:
            if track_errors:
                self._error_codes[0] = self._error_codes.get(0, 0) + 1
            return 0, rtt, {}, ""

        status_code, headers, body = self._parse_response(response)

        if track_errors and status_code != 200:
            self._error_codes[status_code] = self._error_codes.get(status_code, 0) + 1

        return status_code, rtt, headers, body

    _MAX_RECV_BYTES = 256 * 1024  # 256KB safety limit for response buffer

    def _recv_response(self) -> str:
        """Read a full RTSP response (header + body). Handles TCP framing."""
        if self._sock is None:
            return ""

        # Start with any leftover data from previous read
        data = self._recv_buffer
        self._recv_buffer = b""

        while True:
            if len(data) > self._MAX_RECV_BYTES:
                break

            if b"\r\n\r\n" in data:
                header_end = data.index(b"\r\n\r\n") + 4
                header_part = data[:header_end].decode("utf-8", errors="replace")

                # Check Content-Length for body
                m = re.search(r"Content-Length:\s*(\d+)", header_part, re.IGNORECASE)
                content_len = int(m.group(1)) if m else 0
                total_needed = header_end + content_len

                if total_needed > self._MAX_RECV_BYTES:
                    break

                while len(data) < total_needed:
                    try:
                        chunk = self._sock.recv(4096)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    data += chunk

                # Stash any extra bytes for the next response
                response_data = data[:total_needed]
                self._recv_buffer = data[total_needed:]
                return response_data.decode("utf-8", errors="replace")

            # Haven't seen end of headers yet, keep reading
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk

        # Timeout, connection dropped, or buffer overflow — return whatever we have
        result = data[:self._MAX_RECV_BYTES].decode("utf-8", errors="replace")
        return result

    def _parse_response(self, raw: str) -> tuple[int, dict[str, str], str]:
        """Parse RTSP response into (status_code, headers, body)."""
        if not raw.strip():
            return 0, {}, ""

        parts = raw.split("\r\n\r\n", 1)
        header_section = parts[0]
        body = parts[1] if len(parts) > 1 else ""

        lines = header_section.split("\r\n")
        status_code = 0
        if lines:
            # "RTSP/1.0 200 OK"
            m = re.match(r"RTSP/\d\.\d\s+(\d+)", lines[0])
            if m:
                status_code = int(m.group(1))

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                key, _, val = line.partition(":")
                lk = key.strip().lower()
                vs = val.strip()
                # Merge duplicate headers (e.g. multiple WWW-Authenticate)
                if lk in headers:
                    headers[lk] = headers[lk] + ", " + vs
                else:
                    headers[lk] = vs

        return status_code, headers, body

    def _setup_auth(self, www_auth: str, method: str) -> bool:
        """Parse WWW-Authenticate and pick an auth strategy."""
        if not self.username:
            return False

        www_auth_lower = www_auth.lower()
        if "digest" in www_auth_lower:
            if self._setup_digest_auth(www_auth):
                return True
        if "basic" in www_auth_lower:
            self._auth_header = "basic"
            return True
        return False

    def _setup_digest_auth(self, www_auth: str) -> bool:
        """Extract Digest auth parameters from the header."""
        # Multiple schemes may be concatenated — grab just the Digest part
        digest_match = re.search(r'Digest\s+(.+?)(?:,\s*(?:Basic|Digest)\s|$)', www_auth, re.IGNORECASE)
        digest_part = digest_match.group(1) if digest_match else www_auth
        params: dict[str, str] = {}
        for m in re.finditer(r'(\w+)="?([^",]+)"?', digest_part):
            params[m.group(1).lower()] = m.group(2)

        realm = params.get("realm", "")
        nonce = params.get("nonce", "")
        if not realm or not nonce:
            return False

        algorithm = params.get("algorithm", "MD5").upper()
        if algorithm not in ("MD5", ""):
            return False

        qop = params.get("qop", "")
        if qop and "auth" not in qop:
            return False

        self._digest_params = {
            "realm": realm,
            "nonce": nonce,
            "qop": "auth" if qop else "",
        }
        self._auth_header = "digest"
        self._nc = 0
        return True

    def _make_auth_header(self, method: str, uri: str = "") -> str:
        """Build the Authorization header value."""
        if self._auth_header == "basic":
            cred = f"{self.username}:{self.password}"
            encoded = base64.b64encode(cred.encode()).decode()
            return f"Basic {encoded}"

        if self._auth_header == "digest":
            return self._make_digest_header(method, uri or self.request_url)

        return ""

    def _make_digest_header(self, method: str, uri: str) -> str:
        """Compute Digest Authorization header value."""
        realm = self._digest_params["realm"]
        nonce = self._digest_params["nonce"]
        qop = self._digest_params.get("qop", "")

        ha1 = _md5(f"{self.username}:{realm}:{self.password}")
        ha2 = _md5(f"{method}:{uri}")

        if qop == "auth":
            self._nc += 1
            nc_str = f"{self._nc:08x}"
            cnonce = os.urandom(8).hex()
            response = _md5(f"{ha1}:{nonce}:{nc_str}:{cnonce}:{qop}:{ha2}")
            return (
                f'Digest username="{self.username}", realm="{realm}", '
                f'nonce="{nonce}", uri="{uri}", response="{response}", '
                f'qop={qop}, nc={nc_str}, cnonce="{cnonce}"'
            )
        else:
            response = _md5(f"{ha1}:{nonce}:{ha2}")
            return (
                f'Digest username="{self.username}", realm="{realm}", '
                f'nonce="{nonce}", uri="{uri}", response="{response}"'
            )

    def _extract_track_url(self, sdp_body: str) -> str:
        """Find the video track control URL from SDP.

        Handles these a=control formats:
          rtsp://host/path   -> absolute URL, use as-is
          /trackID=1         -> absolute path, prepend host
          ?stream=0          -> query-only, keep base path
          trackID=0          -> relative, append to base path
        """
        in_video_section = False
        for line in sdp_body.splitlines():
            line = line.strip()
            if line.startswith("m=video"):
                in_video_section = True
                continue
            if line.startswith("m=") and not line.startswith("m=video"):
                in_video_section = False
                continue
            if in_video_section and line.startswith("a=control:"):
                control = line[len("a=control:"):].strip()
                if not control or control == "*":
                    continue
                if control.startswith("rtsp://"):
                    return control
                parsed = urlparse(self.request_url)
                if control.startswith("/"):
                    return urlunparse((parsed.scheme, parsed.netloc,
                                       control, "", "", ""))
                if control.startswith("?"):
                    # Merge with existing query if present
                    base_query = parsed.query
                    new_query = control[1:]
                    merged = f"{base_query}&{new_query}" if base_query else new_query
                    return urlunparse((parsed.scheme, parsed.netloc,
                                       parsed.path, "", merged, ""))
                # Relative path
                base_path = parsed.path.rstrip("/")
                track_path = f"{base_path}/{control}"
                return urlunparse((parsed.scheme, parsed.netloc,
                                   track_path, "", "", ""))
        return ""

    @staticmethod
    def _parse_sdp(sdp_body: str) -> dict:
        """Pull basic info from SDP: codec, fps, bitrate.

        Only parses attributes from the video media section to avoid
        picking up audio codec names.
        """
        info: dict = {}
        in_video_section = False
        for line in sdp_body.splitlines():
            line = line.strip()
            if line.startswith("m=video"):
                in_video_section = True
                continue
            if line.startswith("m=") and not line.startswith("m=video"):
                in_video_section = False
                continue
            # Accept session-level b=AS: (before any m= line) or video-level
            if not in_video_section and line.startswith("b=AS:") and "bitrate_kbps" not in info:
                try:
                    info["bitrate_kbps"] = int(line.split(":")[1])
                except (ValueError, IndexError):
                    pass
                continue
            if not in_video_section:
                continue
            if line.startswith("a=rtpmap:"):
                m = re.search(r"([\w-]+)/(\d+)", line)
                if m:
                    info["codec"] = m.group(1)
                    info["clock_rate"] = int(m.group(2))
            if line.startswith("a=framerate:"):
                try:
                    info["fps"] = float(line.split(":")[1])
                except (ValueError, IndexError):
                    pass
            if line.startswith("b=AS:"):
                try:
                    info["bitrate_kbps"] = int(line.split(":")[1])
                except (ValueError, IndexError):
                    pass
        return info


def _md5(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


_port_counter = 0
_port_lock = threading.Lock()

def _get_dynamic_port() -> int:
    """Pick a unique UDP port pair for each handshake."""
    global _port_counter
    with _port_lock:
        base = 30000 + (_port_counter * 2)
        _port_counter = (_port_counter + 1) % 10000
    return base
