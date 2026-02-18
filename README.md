<p align="center">
  <img src="assets/testrtsp-logo.svg" alt="test/RTSP." width="500">
</p>

<p align="center">
  <a href="https://github.com/tweenietomatoes/TestRTSP/blob/main/LICENSE"><img src="https://img.shields.io/github/license/tweenietomatoes/TestRTSP?style=flat-square" alt="License"></a>
  <img src="https://img.shields.io/badge/python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/platform-linux-FCC624?style=flat-square&logo=linux&logoColor=black" alt="Platform">
  <img src="https://img.shields.io/badge/ffmpeg-7.x-007808?style=flat-square&logo=ffmpeg&logoColor=white" alt="ffmpeg">
</p>

<p align="center">
  RTSP stream quality tester.<br>
  Points ffmpeg at your cameras, measures everything, scores each stream <b>0–100</b>.
</p>

---

## Quick start

```bash
git clone https://github.com/tweenietomatoes/TestRTSP.git
cd TestRTSP
pip install -r requirements.txt
cp config.example.yaml config.yaml
sudo python3 testrtsp.py
```

## What it measures

| Category | Metrics |
|----------|---------|
| **Network** | RTT, jitter, packet loss, Wi-Fi signal & headroom |
| **Stream** | FPS, bitrate, codec, resolution |
| **Stability** | Freezes, black frames, decode errors, ffmpeg crashes |
| **RTSP** | Handshake timing (DESCRIBE → SETUP → PLAY) |

## Output

One **JSON** and one **HTML** report per camera in `./reports/`.

**HTML** — score card, per-stream metrics table, timeseries charts (FPS, bitrate, RTT, freezes), transport and stream comparisons.

**JSON** — same data, structured for scripts or CI.

## Config

```yaml
cameras:
  - name: "Front Door"
    streams:
      - label: "main"
        url: "rtsp://admin:password@192.168.1.100:554/cam/realmonitor?channel=1&subtype=0"
        expected_fps: 25
      - label: "sub"
        url: "rtsp://admin:password@192.168.1.100:554/cam/realmonitor?channel=1&subtype=1"
        expected_fps: 15
    transports: [tcp]

settings:
  duration: 60
```

See [`config.example.yaml`](config.example.yaml) for all options.

## Scoring

Each stream starts at **100** and loses points per problem. Rates are normalized per-minute so short and long tests are comparable.

| Penalty | Condition |
|:-------:|-----------|
| **−20** | Packet loss > 1% |
| **−10** | High latency (p95 > 50 ms) |
| **−20** | RTP loss |
| **−15** | FPS below expected |
| **−20** | Freezes |
| **−20** | Content issues (black frames, pixel freeze) |
| **−15** | Decode errors |
| **−20** | ffmpeg crashes |

## License

[MIT](LICENSE)

---

<p align="center">YES BANANA. 🍌🎈🎉🥳</p>
