#!/usr/bin/env python3
"""ESP32 LiveLab (AirPlay + DLNA + Bluetooth) simulator tests: run the simulator firmware in QEMU, playing the roles of NetEase + audio source server + audio sink.

Usage:
  python3 sim/test_sim.py            # run all scenarios
  python3 sim/test_sim.py --fast     # run the fast DLNA and audio transition checks
  python3 sim/test_sim.py basic seek # run only the given scenarios
  python3 sim/test_sim.py transition # repeated same-rate natural-EOF benchmark
  # With the previous firmware built: LIVELAB_TRANSITION_BASELINE=1 python3 sim/test_sim.py transition
Prerequisites: build_sim built (see "Build, flash, test" in README.md), sim/media generated (sim/make_media.sh).
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import http.server
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEDIA = os.path.join(ROOT, "sim", "media")
SERIAL_LOG = os.path.join(ROOT, "build_sim", "qemu_serial.log")
BOARD = "http://127.0.0.1:18080"   # web page (board port 80)
DLNA = "http://127.0.0.1:19152"    # separate DLNA HTTP server (board port 49152)
MEDIA_PORT, SINK_PORT, EVENT_PORT = 8000, 9000, 8001  # the analog-output sink is on SINK_PORT + 1
GUEST_HOST = "10.0.2.2"  # the host's address as seen by the simulated board in QEMU user networking
SHARD = 0  # shard index (set by --shard): ports and flash/serial files are offset by 100 per shard, so several QEMU instances can run in parallel


def host_port(url):
    """Host port of a BOARD/DLNA-style URL"""
    return int(url.rsplit(":", 1)[1])


def apply_shard(shard):
    """Offset every host-side port and the serial log file for this shard (qemu_run.sh gets SIM_PORT_OFFSET)"""
    global SHARD, BOARD, DLNA, MEDIA_PORT, SINK_PORT, EVENT_PORT, SERIAL_LOG
    SHARD = shard
    off = shard * 100
    BOARD, DLNA = f"http://127.0.0.1:{18080 + off}", f"http://127.0.0.1:{19152 + off}"
    MEDIA_PORT, SINK_PORT, EVENT_PORT = 8000 + off, 9000 + off, 8001 + off
    SERIAL_LOG = os.path.join(ROOT, "build_sim", "qemu_serial.log" if not off else f"qemu_serial{off}.log")


# ---------------------------------------------------------------- Audio source server (supports Range)
NET_DELAY_S, NET_RATE = 0.08, 2 * 1024 * 1024  # simulate CDN + WiFi: 80 ms time to first byte, 2 MB/s


class MediaHandler(http.server.BaseHTTPRequestHandler):
    # file name (with query) -> disconnect after this many bytes on the first request (simulates a network drop)
    drop_once = {}
    requests = []          # (full path with query, Range header) per request
    if_ranges = []         # If-Range header per request (None when absent)
    serve_count = {}       # full path -> how many times served (for the change behaviour)

    def log_message(self, *a):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        path = path.lstrip("/")
        q = dict(kv.split("=", 1) for kv in query.split("&") if "=" in kv)
        full = path + (("?" + query) if query else "")
        MediaHandler.requests.append((full, self.headers.get("Range")))
        MediaHandler.if_ranges.append(self.headers.get("If-Range"))
        f = os.path.join(MEDIA, path)
        if not os.path.isfile(f):
            self.send_error(404)
            return
        data = open(f, "rb").read()
        nth = MediaHandler.serve_count.get(full, 0)
        MediaHandler.serve_count[full] = nth + 1
        # Resource changed after the first fetch: the old ETag no longer matches, so a correct
        # server answers the resume with a full 200 body of the new bytes and no Content-Range.
        # The firmware must refuse to splice it (it cannot detect same-size same-range changes
        # without a checksum; that accepted risk is documented).
        changed_resume = q.get("change") == "1" and nth > 0
        if changed_resume:
            data = (b"\x55\xaa" * (len(data) // 2 + 1))[: len(data)]
        if q.get("hang") == "1":  # accept the connection but never answer: no first byte at all
            time.sleep(60)  # daemon thread: the socket stays open until the device gives up
            return
        chunktrunc = q.get("chunktrunc") == "1"  # chunked body that is cut off before the final chunk
        etagflip = q.get("etagflip") == "1"  # correct range on resume, but a different strong ETag
        badlen = q.get("badlen") == "1"  # Content-Length disagrees with the declared range
        nocl = q.get("nocl") == "1"  # neither Content-Length nor chunked: the body ends at the connection close
        etagmid = q.get("etagmid") == "1"  # strong ETag of 80 bytes: fully storable, must be used
        etaglong = q.get("etaglong") == "1"  # strong ETag of 120 bytes: too long to store, unusable
        rate = float(q.get("rate", NET_RATE))  # throttle this response to N bytes/s (CDN-like)
        chunked = q.get("chunked") == "1"
        stall_ms = int(q["stall"]) if "stall" in q else 0
        stall_reqs = int(q.get("stallreqs", 1))  # how many consecutive requests stall
        start, end = 0, len(data) - 1
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if m and q.get("no206") != "1" and not changed_resume:
            start = int(m.group(1))
            if m.group(2):
                end = min(end, int(m.group(2)))
            if q.get("badrange") == "1":
                start = max(start - 1000, 0)  # lie about the start: the firmware must refuse, not splice
                body_from = start
            else:
                body_from = start
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        else:
            body_from = 0
            self.send_response(200)
        ctype = q.get("ctype", "audio/flac" if path.endswith(".flac") else "audio/mpeg").replace("%2F", "/")
        self.send_header("Content-Type", ctype)
        if nocl:
            pass  # neither Content-Length nor chunked: close-delimited body (HTTP/1.0 style)
        elif chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(end - start + 1 + (500 if badlen and start > 0 else 0)))
        if q.get("change") == "1" and nth == 0:
            self.send_header("ETag", '"ll-change-v1"')  # strong ETag: the resume may carry If-Range
        if etagflip:
            self.send_header("ETag", '"ll-flip-a"' if nth == 0 else '"ll-flip-b"')  # same size, different resource
        if etagmid:
            self.send_header("ETag", '"' + "m" * 78 + '"')  # 80 bytes with quotes: fits the session validator
        if etaglong:
            self.send_header("ETag", '"' + "L" * 118 + '"')  # 120 bytes with quotes: over the validator buffer
        self.end_headers()
        body = data[body_from:end + 1]  # in badrange mode this starts where the (wrong) header claims
        if chunktrunc:
            # keep 90% of the remaining range each time: the resumes converge towards the end and
            # the per-failure progress shrinks below the 64 KiB budget, so the retries run out
            body = body[: len(body) * 9 // 10]
        drop = MediaHandler.drop_once.pop(full, None)
        if drop is not None and drop < len(body):
            body = body[:drop]
        try:
            time.sleep(NET_DELAY_S)
            t0, chunk = time.time(), 16384
            for i in range(0, len(body), chunk):
                piece = body[i:i + chunk]
                if stall_ms and nth < stall_reqs and start + i >= len(data) // 4:
                    # stall at an absolute file position: the first request reaches it a quarter in,
                    # every stalled resume is already past it and stalls immediately, so consecutive
                    # stalled requests add up to one long outage instead of a sawtooth
                    time.sleep(stall_ms / 1000)  # the source stops delivering (stallreqs requests)
                if chunked:
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                else:
                    self.wfile.write(piece)
                ahead = (i + len(piece)) / rate - (time.time() - t0)
                if ahead > 0:
                    time.sleep(ahead)
            if chunked and not chunktrunc:
                self.wfile.write(b"0\r\n\r\n")  # the terminating chunk the firmware must require
            if drop is not None or chunktrunc:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)  # disconnect midway (or: unterminated body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- UPnP event receiver (plays NetEase receiving NOTIFY)
class EventHandler(http.server.BaseHTTPRequestHandler):
    events = []  # (time, SID, SEQ, service path, body)
    received = threading.Condition()

    def log_message(self, *a):
        pass

    def do_NOTIFY(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf8", "replace")
        self.send_response(200)
        self.end_headers()
        with self.received:
            self.events.append((time.time(), self.headers.get("SID"), int(self.headers.get("SEQ", -1)), self.path, body))
            self.received.notify_all()


def transport_state(body):
    match = re.search(r"TransportState val=&quot;(\w+)&quot;", body) or re.search(r'TransportState val="(\w+)"', body)
    return match[1] if match else None


def event_state(path="/avt", *, sid=None):
    """Get TransportState from the last AVTransport event received (LastChange holds escaped XML)"""
    for _, event_sid, _, p, body in reversed(EventHandler.events):
        if p == path and (sid is None or sid == event_sid):
            state = transport_state(body)
            if state:
                return state
    return None


def wait_event(sid, since=0, *, state=None, seq=None, contains=None, timeout=5):
    """Return the matching NOTIFY, including one already recorded after the action cursor."""
    def find():
        return next((e for e in EventHandler.events[since:]
                     if e[1] == sid and (state is None or transport_state(e[4]) == state)
                     and (seq is None or e[2] == seq) and (contains is None or contains in e[4])), None)

    with EventHandler.received:
        return EventHandler.received.wait_for(find, timeout)


def subscribe(svc, path):
    req = urllib.request.Request(f"{DLNA}/{svc}/event", method="SUBSCRIBE", headers={
        "CALLBACK": f"<http://{GUEST_HOST}:{EVENT_PORT}{path}>", "NT": "upnp:event", "TIMEOUT": "Second-1800"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, r.headers.get("SID"), r.headers.get("TIMEOUT")


# ---------------------------------------------------------------- Audio sink (receives the S/PDIF bitstream, or raw I2S data from the analog output)
class Sink:
    analog = None  # analog-output sink

    def __init__(self, port=SINK_PORT):
        self.buf = bytearray()
        self.changed = threading.Condition()
        self.connected = threading.Event()
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen(1)
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    def _accept(self, s):
        while True:
            c, _ = s.accept()
            self.connected.set()
            while True:
                d = c.recv(65536)
                if not d:
                    break
                with self.changed:
                    self.buf += d
                    self.changed.notify_all()

    def mark(self):
        with self.changed:
            return len(self.buf) // 16 * 16  # align to S/PDIF frames (4 32-bit words)

    def since(self, mark):
        with self.changed:
            n = (len(self.buf) - mark) // 16 * 16
            return bytes(self.buf[mark:mark + n])

    def wait_for_bytes(self, end, timeout):
        with self.changed:
            return self.changed.wait_for(lambda: len(self.buf) >= end, timeout)


def decode_spdif(raw):
    """Decode the S/PDIF bitstream (4 little-endian uint32 per frame, MSB is the first level cell).
    Returns (samples int32[N,2], list of channel-status blocks, number of structural errors)"""
    w = np.frombuffer(raw, dtype="<u4").astype(">u4")
    bits = np.unpackbits(w.view(np.uint8)).reshape(-1, 64)  # one subframe per row
    errors = 0
    # Every subframe should start at level 0 (encoder invariant), preambles B/M/W
    pre = np.packbits(bits[:, :8], axis=1)[:, 0]
    errors += int(np.sum(~np.isin(pre, [0xE8, 0xE2, 0xE4])))
    cells = bits[:, 8:].reshape(-1, 28, 2)
    data = cells[:, :, 0] != cells[:, :, 1]  # data bits of the 28 slots
    # Every slot must toggle at its start
    errors += np.count_nonzero(cells[:, 0, 0] == bits[:, 7])
    errors += np.count_nonzero(cells[:, 1:, 0] == cells[:, :-1, 1])
    errors += np.count_nonzero(data.sum(axis=1, dtype=np.uint8) & 1)  # even parity
    packed = np.packbits(data[:, :24], axis=1, bitorder="little").astype(np.int32)
    v = packed[:, 0] | (packed[:, 1] << 8) | (packed[:, 2] << 16)
    v = (v ^ (1 << 23)) - (1 << 23)
    n = len(v) // 2
    samples = v[:2 * n].reshape(n, 2)
    # Channel status: C bits of 192 frames starting at each B preamble (left channel)
    left_pre = pre[0:2 * n:2]
    cbits = data[0:2 * n:2, 26]
    starts = np.flatnonzero(left_pre[:max(0, n - 191)] == 0xE8)
    blocks = np.packbits(cbits[starts[:, None] + np.arange(192)], axis=1, bitorder="little")
    blocks = [bytes(block) for block in blocks]
    decode_spdif.block_starts = starts.tolist()
    return samples, blocks, errors


@lru_cache(maxsize=8)
def reference_pcm(name):
    """Decode reference PCM with ffmpeg and convert to the same 24-bit representation as the firmware"""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", os.path.join(MEDIA, name), "-f", "s32le", "-ac", "2", "-"],
                         capture_output=True, check=True).stdout
    return (np.frombuffer(raw, dtype="<i4") >> 8).reshape(-1, 2)


def strip_silence(x):
    return x[np.any(x != 0, axis=1)]


# ---------------------------------------------------------------- Playing NetEase (UPnP controller)
SVC = {"AVTransport": "urn:schemas-upnp-org:service:AVTransport:1",
       "RenderingControl": "urn:schemas-upnp-org:service:RenderingControl:1",
       "ConnectionManager": "urn:schemas-upnp-org:service:ConnectionManager:1"}


def soap(svc, action, *, service_type=None, timeout=10, **args):
    service_type = service_type or SVC[svc]
    body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args.items())
    xml = (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
           f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
           f'<u:{action} xmlns:u="{service_type}">{body}</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(f"{DLNA}/{svc}/control", data=xml.encode(), method="POST", headers={
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{service_type}#{action}"'})
    t = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode()
    if f'xmlns:u="{service_type}"' not in text:
        raise Fail(f"{action} response namespace does not match {service_type}")
    Stats.soap_lat.append(time.time() - t)
    return dict(re.findall(r"<(\w+)>([^<]*)</\1>", text))


def soap_raw(svc, action, *, service_type=None, timeout=10, **args):
    """Like soap(), but returns (http status, body) instead of raising: for asserting fault codes"""
    service_type = service_type or SVC[svc]
    body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args.items())
    xml = (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
           f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
           f'<u:{action} xmlns:u="{service_type}">{body}</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(f"{DLNA}/{svc}/control", data=xml.encode(), method="POST", headers={
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{service_type}#{action}"'})
    return _soap_post(req, timeout)


def _soap_post(req, timeout):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf8", "replace")


def status():
    t = time.time()
    with urllib.request.urlopen(f"{BOARD}/api/ll/status", timeout=10) as r:
        import json
        d = json.loads(r.read())
    Stats.web_lat.append(time.time() - t)
    return d


def didl(title, artist="Test Artist", album="Test Album"):
    # Same format as measured from NetEase: no duration/size in res
    return (f'<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            f'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="f-0" parentID="0" restricted="0">'
            f'<dc:title>{escape(title)}</dc:title><upnp:artist>{escape(artist)}</upnp:artist><upnp:album>{escape(album)}</upnp:album>'
            f'<upnp:class>object.item.audioItem</upnp:class>'
            f'<res protocolInfo="http-get:*:audio/*:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000">x</res>'
            f'</item></DIDL-Lite>')


def netease_push(name, title=None, timeout=10):
    """In the measured NetEase order: Seek(0) -> SetAVTransportURI -> Play -> Play"""
    soap("AVTransport", "Seek", InstanceID=0, Unit="REL_TIME", Target="00:00:00", timeout=timeout)
    soap("AVTransport", "SetAVTransportURI", InstanceID=0, CurrentURI=f"http://{GUEST_HOST}:{MEDIA_PORT}/{name}",
         CurrentURIMetaData=didl(title or name), timeout=timeout)
    soap("AVTransport", "Play", InstanceID=0, Speed=1, timeout=timeout)
    soap("AVTransport", "Play", InstanceID=0, Speed=1, timeout=timeout)


def poll(seconds, until=None):
    """Poll position and state every second like NetEase, also requesting the web API; returns the last (transport state, web status)"""
    end = time.time() + seconds
    last = None
    while time.time() < end:
        ti = soap("AVTransport", "GetTransportInfo", InstanceID=0)
        soap("AVTransport", "GetPositionInfo", InstanceID=0)
        st = status()
        last = (ti["CurrentTransportState"], st)
        if until and until(*last):
            break
        time.sleep(1)
    return last


# ---------------------------------------------------------------- Test framework
class Stats:
    soap_lat, web_lat = [], []


class Fail(Exception):
    pass


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        raise Fail(msg)


def serial_errors(since):
    log = open(SERIAL_LOG, "rb").read()
    log = log[since if since <= len(log) else 0:].decode("utf8", "replace")  # the reboot scenario switches to a new log file
    bad = [l for l in log.splitlines() if re.search(r"task_wdt|Guru Meditation|abort\(\)|assert failed|Backtrace|stack overflow", l)]
    return bad, log


def verify_audio(sink, mark, name, bits, rate, offset_s=None, lead_s=0):
    """lead_s: allowed tail of the previous track at the start (the old track keeps playing until the track-change command takes effect)"""
    samples, blocks, errs = decode_spdif(sink.since(mark))
    check(errs == 0, f"S/PDIF bitstream well-formed (preamble/transition/parity errors {errs})")
    rate_code = {44100: 0x0, 48000: 0x2, 88200: 0x8, 96000: 0xA}[rate]
    cs = [b for b in blocks if b[3] == rate_code]
    check(len(cs) > 0, f"channel status says {rate} Hz")
    check(all(b[4] == (0x0B if bits >= 24 else 0x02) for b in cs), f"channel status says {24 if bits >= 24 else 16} bit")
    got = strip_silence(samples)
    ref = strip_silence(reference_pcm(name))
    if offset_s is None:
        extra = len(got) - len(ref)
        if 0 < extra <= lead_s * rate:
            print(f"  · first {extra} frames ({extra / rate * 1000:.0f} ms) are the tail of the previous track, ignored")
            got = got[extra:]
        if lead_s:
            check(extra <= 0.05 * rate, f"previous track left over on track change {max(extra, 0) / rate * 1000:.0f} ms (must be < 50 ms)")
        same = len(got) == len(ref) and np.array_equal(got, ref)
        detail = f"received {len(got)} frames, reference {len(ref)} frames"
        if not same and len(got) and len(ref):
            k = min(len(got), len(ref))
            diff = np.nonzero(np.any(got[:k] != ref[:k], axis=1))[0]
            detail += f", first differing frame {diff[0] if len(diff) else k}"
        check(same, f"bit-perfect: whole track identical sample by sample ({detail})")
    else:
        # After a seek: the end of what was received should match the end of the reference from offset
        k = len(ref) - int(offset_s * rate) - int(0.5 * rate)
        check(k > 0 and len(got) >= k and np.array_equal(got[-k:], ref[-k:]), f"after seek, last {k} frames identical sample by sample")
    return got


# ---------------------------------------------------------------- Scenarios
def sc_basic(sink):
    """44.1k/16bit full playback: start, progress, automatic STOPPED at the end, bit-perfect"""
    with urllib.request.urlopen(f"{DLNA}/description.xml", timeout=10) as response:
        description = response.read().decode()
        check("UPnP/1.1" in response.headers["SERVER"] and "<minor>1</minor>" in description
              and f"<serviceType>{SVC['AVTransport']}</serviceType>" in description,
              "device description advertises UPnP 1.1 and AVTransport:1")
    code, sid, _ = subscribe("AVTransport", "/basic-eof")
    check(code == 200 and sid, "subscribed to AVTransport for end of track")
    mark = sink.mark()
    t0 = time.time()
    netease_push("t44_16.flac", "Basic test")
    state, st = poll(6, until=lambda s, w: w["startMs"] >= 0)
    check(state == "PLAYING", f"transport state PLAYING ({state})")
    check(st["codec"] == "FLAC" and st["rate"] == 44100 and st["bits"] == 16, f"detected as FLAC 44.1k/16 ({st['codec']} {st['rate']} {st['bits']})")
    check(abs(st["duration"] - 20) < 0.5, f"duration 20 s ({st['duration']})")
    check(st["title"] == "Basic test" and st["artist"] == "Test Artist", "web page shows metadata")
    check(0 <= st["startMs"] < 3000, f"start-up latency {st['startMs']} ms (slow in the simulator, for reference only)")
    check(event_state("/basic-eof") == "PLAYING", "sent PLAYING event before natural end")
    state, st = poll(40, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", f"automatically STOPPED after finishing (took {time.time() - t0:.1f} s)")
    check(st["underruns"] == 0, f"underruns {st['underruns']}")
    verify_audio(sink, mark, "t44_16.flac", 16, 44100)

    check(event_state("/basic-eof") == "STOPPED", "sent STOPPED event after natural end")
    with open(SERIAL_LOG, errors="replace") as log:
        check(re.search(rf"AVTransport NOTIFY STOPPED .*SID {sid}, SEQ [1-9]\d*\): 200", log.read()),
              "logged successful delivery of the STOPPED notification")
    requests = len(MediaHandler.requests)
    soap("AVTransport", "Play", InstanceID=0, Speed=1)
    soap("AVTransport", "Play", InstanceID=0, Speed=1)
    state, st = poll(2)
    check(state == "STOPPED" and st["title"] == "Basic test", "early Play keeps the finished track stopped")
    check(len(MediaHandler.requests) == requests, "early Play does not fetch the finished URI")

    netease_push("t44_16.flac", "Same URI submitted again")
    state, st = poll(6, until=lambda s, w: w["startMs"] >= 0)
    check(state == "PLAYING" and st["startMs"] >= 0, "explicitly submitting the same URI allows replay")
    req = urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE", headers={"SID": sid})
    with urllib.request.urlopen(req, timeout=10):
        pass


def sc_wav(sink):
    """WAV (some NetEase tracks are WAV, labelled audio/mpeg by the server): detected by file content, 16bit/24bit bit-perfect"""
    for name, rate, bits in (("t44_16s.wav", 44100, 16), ("t48_24s.wav", 48000, 24)):
        print(f"  — {name}")
        mark = sink.mark()
        netease_push(name)
        state, st = poll(40, until=lambda s, w: s == "STOPPED" and w["codec"])
        check(state == "STOPPED" and not st["error"],
              f"WAV reached EOF (state {state}, position {st['position']:.1f}/{st['duration']:.1f} s, "
              f"error {st['error'] or 'none'})")
        check(st["codec"] == "WAV" and st["lossless"], f"detected as lossless WAV ({st['codec']}, {st['error'] or 'no error'})")
        check(st["rate"] == rate and st["bits"] == bits, f"{rate}/{bits} ({st['rate']}/{st['bits']})")
        verify_audio(sink, mark, name, bits, rate)


def sc_hires(sink):
    """48k/24bit (with 896KB cover art) and 96k/24bit: sample-rate switching, 24bit bit-perfect"""
    for name, rate in (("t48_24s.flac", 48000), ("t96_24s.flac", 96000)):
        print(f"  — {name}")
        mark = sink.mark()
        netease_push(name)
        state, st = poll(60, until=lambda s, w: s == "STOPPED" and w["codec"])
        check(st["rate"] == rate and st["bits"] == 24, f"detected as {rate}/24 ({st['rate']}/{st['bits']})")
        check(state == "STOPPED" and not st["error"], f"finished without error ({st['error'] or 'none'})")
        verify_audio(sink, mark, name, 24, rate)


def sc_seek(sink):
    """Pause / resume / seek: progress freezes, resumes, data correct after the jump (the seek target leaves ~5 s to the end)"""
    mark = sink.mark()
    netease_push("t44_30s.flac", "Seek test")
    poll(8, until=lambda s, w: w["position"] > 3)
    soap("AVTransport", "Pause", InstanceID=0)
    p1 = status()["position"]
    time.sleep(3)
    st = status()
    check(st["state"] == "PAUSED_PLAYBACK", f"paused ({st['state']})")
    check(abs(st["position"] - p1) < 0.3, f"progress frozen while paused ({p1:.1f} -> {st['position']:.1f})")
    soap("AVTransport", "Play", InstanceID=0, Speed=1)
    time.sleep(2)
    st = status()
    check(st["state"] == "PLAYING" and st["position"] > p1 + 1, f"resumed, progress advancing ({st['position']:.1f})")
    pos = os.path.getsize(SERIAL_LOG)
    smark = sink.mark()
    t = time.time()
    soap("AVTransport", "Seek", InstanceID=0, Unit="REL_TIME", Target="00:00:25")
    poll(5, until=lambda s, w: w["position"] >= 25)
    print(f"  · seek command to position jump {time.time() - t:.2f} s")
    time.sleep(1)
    for l in open(SERIAL_LOG, "rb").read()[pos:].decode("utf8", "replace").splitlines():
        if "Seek to" in l:
            print("  · serial: " + l.split(": ", 1)[-1])
    seg, _, _ = decode_spdif(sink.since(smark))
    z = np.nonzero(np.all(seg == 0, axis=1))[0]
    tail = (z[0] if len(z) else len(seg)) / 44100
    check(tail < 0.05, f"old audio left over after seek {tail * 1000:.0f} ms (must be < 50 ms, should mute immediately)")
    st = status()
    check(25 <= st["position"] < 29, f"position after seeking to 25 s: {st['position']:.1f}")
    pi = soap("AVTransport", "GetPositionInfo", InstanceID=0)
    check(pi["RelTime"].startswith("0:00:2"), f"position seen by NetEase {pi['RelTime']}")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "automatically STOPPED at the end after seeking")
    verify_audio(sink, mark, "t44_30s.flac", 16, 44100, offset_s=25)


def sc_switch(sink):
    """Change track mid-playback: old one stops, new one plays, no hang"""
    netease_push("t44_30s.flac", "First track")
    poll(8, until=lambda s, w: w["position"] > 2)
    mark = sink.mark()
    t = time.time()
    netease_push("t48_24s.flac", "Second track")
    check(time.time() - t < 3, f"track-change commands all returned within {time.time() - t:.2f} s")
    state, st = poll(40, until=lambda s, w: s == "STOPPED")
    check(st["title"] == "Second track" and st["rate"] == 48000, "switched to the second track at 48k")
    verify_audio(sink, mark, "t48_24s.flac", 24, 48000, lead_s=0.2)


def sc_mp3(sink):
    """MP3: plays, duration estimate, marked as lossy (the estimate is checked on the 20 s file, full playback on the short one)"""
    netease_push("t44.mp3", "MP3 duration")
    state, st = poll(10, until=lambda s, w: w["position"] > 6)
    check(st["codec"] == "MP3" and not st["lossless"], f"detected as lossy MP3 ({st['codec']})")
    check(abs(st["duration"] - 20) < 2, f"estimated duration {st['duration']:.1f} s (actual 20)")
    soap("AVTransport", "Stop", InstanceID=0)
    mark = sink.mark()
    netease_push("t44s.mp3", "MP3 test")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    samples, _, errs = decode_spdif(sink.since(mark))
    got = strip_silence(samples)
    check(errs == 0 and abs(len(got) / 44100 - 6) < 0.2, f"output {len(got) / 44100:.2f} s of audio, bitstream error-free")


def sc_errors(sink):
    """192kHz (beyond the optical module limit), 404, reconnect after a mid-download disconnect"""
    netease_push("t192_24.flac")
    state, st = poll(15, until=lambda s, w: w["error"] != "")
    check("Unsupported" in st["error"], f"192k error: {st['error']}")
    state, st = poll(10, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "state STOPPED after the 192k error, no hang")
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/avt")
    netease_push("not_exist.flac")
    state, st = poll(15, until=lambda s, w: w["error"] != "")
    check("404" in st["error"], f"404 error: {st['error']}")
    time.sleep(1)
    body = next((e[4] for e in reversed(EventHandler.events) if e[1] == sid), "")
    check("ERROR_OCCURRED" in body, "event TransportStatus=ERROR_OCCURRED on error")
    ti = soap("AVTransport", "GetTransportInfo", InstanceID=0)
    check(ti.get("CurrentTransportStatus") == "ERROR_OCCURRED", f"GetTransportInfo also reports the error ({ti.get('CurrentTransportStatus')})")
    urllib.request.urlopen(urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE", headers={"SID": sid}), timeout=10)
    print("  — disconnect at 200KB of download")
    MediaHandler.drop_once["t44_16s.flac"] = 200_000
    MediaHandler.requests.clear()
    mark = sink.mark()
    netease_push("t44_16s.flac", "Disconnect test")
    state, st = poll(45, until=lambda s, w: s == "STOPPED")
    ranges = [r for p, r in MediaHandler.requests if p == "t44_16s.flac"]
    check(len(ranges) >= 2, f"automatically reconnected after disconnect (Range requests: {ranges})")
    verify_audio(sink, mark, "t44_16s.flac", 16, 44100)


def sc_events(sink):
    """Event subscription: the board pushes state; after pausing NetEase-style (Play or Pause chosen from the state in events) it can resume"""
    EventHandler.events.clear()
    code, sid, timeout = subscribe("AVTransport", "/avt")
    check(code == 200 and sid and sid.startswith("uuid:"), f"subscribed to AVTransport (SID {sid}, {timeout})")
    code2, sid2, _ = subscribe("RenderingControl", "/rc")
    check(code2 == 200 and sid2, "subscribed to RenderingControl")
    check(wait_event(sid, seq=0), "received AVTransport initial event (SEQ=0)")
    check(wait_event(sid2), "received RenderingControl initial event")

    def toggle():
        # NetEase's play/pause button: looks at the device state it recorded (from events); sends Pause while playing, otherwise Play
        st = event_state(sid=sid)
        act = "Pause" if st == "PLAYING" else "Play"
        soap("AVTransport", act, InstanceID=0, **({"Speed": 1} if act == "Play" else {}))
        return st, act

    cursor = len(EventHandler.events)
    netease_push("t44_30s.flac", "Event test")
    poll(8, until=lambda s, w: w["position"] > 2)
    check(wait_event(sid, cursor, state="PLAYING"), "event reports PLAYING")
    cursor = len(EventHandler.events)
    st, act = toggle()
    check(act == "Pause", f"button: device state {st} → sends {act}")
    check(wait_event(sid, cursor, state="PAUSED_PLAYBACK"), "event reports PAUSED_PLAYBACK")
    p1 = status()["position"]
    cursor = len(EventHandler.events)
    st, act = toggle()
    check(act == "Play", f"button again: device state {st} → sends {act}")
    check(wait_event(sid, cursor, state="PLAYING"), "resume event reports PLAYING")
    _, w = poll(5, until=lambda s, w: w["position"] > p1 + 1)
    check(w["state"] == "PLAYING" and w["position"] > p1 + 1, f"resumed, position {p1:.1f} → {w['position']:.1f}")
    seqs = [e[2] for e in EventHandler.events if e[1] == sid]
    check(seqs == list(range(len(seqs))), f"event SEQ increments contiguously ({seqs})")
    cursor = len(EventHandler.events)
    soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=37)
    check(wait_event(sid2, cursor, contains="37"), "volume change pushed a RenderingControl event")
    req = urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE", headers={"SID": sid})
    with urllib.request.urlopen(req, timeout=10) as r:
        check(r.status == 200, "unsubscribed")


def sc_sockets(sink):
    """Connections: hold 12 idle TCP connections first (phone, web page and PC may all keep connections alive), then control commands must still respond"""
    held = []
    for i in range(12):
        c = socket.create_connection(("127.0.0.1", host_port(BOARD) if i % 2 else host_port(DLNA)), timeout=5)  # 6 each on the web page and DLNA
        c.sendall(b"GET /api/ll/status HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\n\r\n")
        held.append(c)
    time.sleep(2)
    ok, err = 0, ""
    for _ in range(3):
        try:
            status()
            soap("AVTransport", "GetTransportInfo", InstanceID=0)
            ok += 1
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(1)
    for c in held:
        c.close()
    check(ok == 3, f"with connections exhausted, {ok} of 3 requests succeeded{(' (' + err + ')') if err else ''}")
    bad, _ = serial_errors(0)
    acc = sum("error in accept" in l for l in open(SERIAL_LOG, errors="replace"))
    check(acc == 0, f"no accept failures on serial ({acc})")


def sc_mislabel(sink):
    """Server mislabels the type (NetEase's old storage labels FLAC as audio/mpeg, as measured): detect by file content and stop once detected (bit-perfect playback is covered by basic); unrecognisable data must fail quickly"""
    netease_push("t44_16s.flac?ctype=audio%2Fmpeg", "Wrong type")
    state, st = poll(15, until=lambda s, w: w["codec"] != "" or w["error"] != "")
    check(st["codec"] == "FLAC", f"FLAC with Content-Type audio/mpeg detected as {st['codec'] or '(unrecognised)'}{(', error: ' + st['error']) if st['error'] else ''}")
    soap("AVTransport", "Stop", InstanceID=0)
    state, st = poll(10, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "stopped once detected, without playing to the end")
    t = time.time()
    netease_push("garbage.bin?ctype=audio%2Fmpeg", "Garbage")
    state, st = poll(20, until=lambda s, w: w["error"] != "")
    check(st["error"] != "", f"unrecognisable data reported an error within {time.time() - t:.1f} s: {st['error'] or '(none)'}")
    state, st = poll(10, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "state STOPPED after the error")


def sc_startup(sink):
    """Track-change start-up (simulated 80 ms latency, 2 MB/s network): start-up time with a 400KB cover; bit-depth-only change doesn't restart I2S; sample-rate change outputs silence first for the speaker to lock"""
    netease_push("t44_16.flac", "16bit")
    poll(10, until=lambda s, w: w["position"] > 2)
    pos = os.path.getsize(SERIAL_LOG)
    netease_push("t44_cover24.flac", "24bit with 400KB cover")
    state, st = poll(10, until=lambda s, w: w["startMs"] >= 0)
    print(f"  · start-up latency {st['startMs']} ms, {st['restarts']} HTTP re-requests")
    # The adaptive startup prebuffer adds the time to fill ~3 s of audio on top of connect + parse
    # (135 KB for this track, ~70 ms at the simulator's 2 MB/s)
    check(0 <= st["startMs"] < 2000, f"start-up latency with a 400KB cover {st['startMs']} ms (must be < 2000 ms incl. prebuffer)")
    log = open(SERIAL_LOG, "rb").read()[pos:].decode("utf8", "replace")
    for l in log.splitlines():
        if "Start-up phases" in l or "Output format" in l or "Channel status" in l:
            print("  · serial: " + l.split(": ", 1)[-1])
    check("I2S not restarted" in log, "bit-depth-only change (16→24bit) doesn't restart I2S (stated explicitly in the serial log)")
    poll(5, until=lambda s, w: w["position"] > 2)
    mark = sink.mark()
    netease_push("t48_24.flac", "48k")
    poll(10, until=lambda s, w: w["position"] > 2)
    samples, blocks, _ = decode_spdif(sink.since(mark))
    starts = decode_spdif.block_starts
    sw = next((starts[i] for i, b in enumerate(blocks) if b[3] == 0x2), None)
    check(sw is not None, "bitstream switched to 48kHz")
    nz = np.nonzero(np.any(samples[sw:] != 0, axis=1))[0]
    lead = (nz[0] if len(nz) else 0) / 48000
    check(lead >= 0.25, f"after switching to 48kHz, {lead * 1000:.0f} ms of silence before audio (must be >= 250 ms, for the speaker to relock)")


def sc_rebuffer(sink):
    """Adaptive prebuffering: a marginal source starts only after the playable-seconds target
    (TRANSITIONING meanwhile, no stalls), a mid-download source stall is counted and recovered,
    Pause/Seek/Stop during buffering are honoured promptly, and a file shorter than the target
    plays out instead of waiting forever"""
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/rebuffer")
    check(code == 200 and sid, "subscribed to AVTransport for the buffering states")
    size = os.path.getsize(os.path.join(MEDIA, "t44_16.flac"))
    rate = int(size / 20 * 1.05)  # source delivers just 5% faster than real time
    # -- marginal source: start only after the target, then play without stalls
    mark = sink.mark()
    netease_push(f"t44_16.flac?rate={rate}", "Slow source")
    check(wait_event(sid, 0, state="TRANSITIONING", timeout=15) is not None,
          "TRANSITIONING while the startup buffer fills, not a fake PLAYING")
    state, st = poll(20, until=lambda s, w: w["startMs"] >= 0)
    check(state == "PLAYING", f"PLAYING once buffered ({state})")
    check(st["startMs"] >= 1500, f"started after prebuffering, not immediately ({st['startMs']} ms)")
    check(st["stalls"] == 0 and st["underruns"] == 0,
          f"no stalls on the marginal source (stalls {st['stalls']}, underrun blocks {st['underruns']})")
    state, st = poll(45, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "slow-source track played to the end")
    verify_audio(sink, mark, "t44_16.flac", 16, 44100)
    # -- a short source stall: with the 3 s read timeout the download reconnects and refills
    #    long before the ~13 s buffer runway, so playback continues without an audible gap
    mark = sink.mark()
    netease_push(f"t44_16.flac?rate={rate}&stall=4000", "Stall recovery")
    state, st = poll(60, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "recovered from a 4 s source stall and finished")
    check(st["stalls"] == 0 and st["missedMs"] == 0,
          f"short stall recovered invisibly (stalls {st['stalls']}, {st['missedMs']} ms missed)")
    verify_audio(sink, mark, "t44_16.flac", 16, 44100)
    # -- a stall that outlasts the buffer runway (five consecutive 4 s stalled requests): the
    #    buffer runs dry, the audible gap is counted, and the track still finishes bit-perfect
    poll(5, until=lambda s, w: w["pcmMs"] == 0)  # let the previous track drain before the mark
    mark = sink.mark()
    netease_push(f"t44_16.flac?rate={rate}&stall=4000&stallreqs=5", "Long stall")
    state, st = poll(90, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "recovered from a stall longer than the buffer and finished")
    check(st["stalls"] >= 1, f"stall counted ({st['stalls']} stalls, {st['missedMs']} ms missed, max {st['maxMissedMs']} ms)")
    check(st["missedMs"] > 0, f"missing-audio time counted ({st['missedMs']} ms)")
    # gap structure: no audible run shorter than 0.3 s — a block that leaked between the underrun
    # and the rebuffer gate would show up as a ~4 ms audible blip inside the silence. (The sink
    # stream is the device's real S/PDIF output; long runs may be split by sink reconnects, but a
    # blip is always short.) Also require a real silence of >= 1 s: the gap must have existed.
    samples, _, _ = decode_spdif(sink.since(mark))
    aud = np.any(samples != 0, axis=1)  # distinguish padding from quiet, valid audio samples
    d = np.diff(aud.astype(np.int8))
    a_starts = ([0] if len(aud) and aud[0] else []) + list(np.flatnonzero(d == 1) + 1)
    a_ends = list(np.flatnonzero(d == -1) + 1) + ([len(aud)] if len(aud) and aud[-1] else [])
    run_ms = sorted((e - s) * 1000 // 44100 for s, e in zip(a_starts, a_ends))
    s_starts = ([0] if len(aud) and not aud[0] else []) + list(np.flatnonzero(d == -1) + 1)
    s_ends = list(np.flatnonzero(d == 1) + 1) + ([len(aud)] if len(aud) and not aud[-1] else [])
    max_silent_ms = max((e - s) * 1000 // 44100 for s, e in zip(s_starts, s_ends)) if s_starts else 0
    check(bool(run_ms) and min(run_ms) >= 300,
          f"no audible blip before the gate (audible run lengths ms: {run_ms})")
    check(max_silent_ms >= 1000, f"the stall produced a real audible gap (longest silence {max_silent_ms} ms)")
    verify_audio(sink, mark, "t44_16.flac", 16, 44100)
    # -- Seek while the underrun gate is waiting: cancel that wait, restore active feeding,
    #    and play the requested tail rather than stopping the track or retaining a stale gate.
    mark = sink.mark()
    netease_push(f"t44_16.flac?rate={rate}&stall=4000&stallreqs=5&seekcase=1", "Seek out of rebuffer")
    state, st = poll(45, until=lambda s, w: w["position"] > 1 and w["bufTargetMs"] == 2000)
    check(st["position"] > 1 and st["bufTargetMs"] == 2000,
          f"reached the underrun recovery gate ({state}, position {st['position']:.1f}, target {st['bufTargetMs']} ms)")
    soap("AVTransport", "Seek", InstanceID=0, Unit="REL_TIME", Target="00:00:10")
    state, st = poll(30, until=lambda s, w: w["position"] >= 10.5 or bool(w["error"]))
    check(state == "PLAYING" and not st["error"] and st["position"] >= 10.5,
          f"Seek cancels recovery and resumes playback ({state}, {st['position']:.1f}, {st['error']})")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], "seeked track finishes normally")
    verify_audio(sink, mark, "t44_16.flac", 16, 44100, offset_s=10)
    # -- controls during buffering: Pause, Seek, Stop must act, not block
    EventHandler.events.clear()
    rate = size // 20  # exactly real time: the startup wait lasts ~3 s
    netease_push(f"t44_16.flac?rate={rate}", "Cancel test")
    check(wait_event(sid, 0, state="TRANSITIONING", timeout=15) is not None, "buffering again")
    ti = soap("AVTransport", "GetTransportInfo", InstanceID=0)
    check(ti["CurrentTransportState"] == "TRANSITIONING", f"polling sees TRANSITIONING ({ti['CurrentTransportState']})")
    soap("AVTransport", "Pause", InstanceID=0)
    check(wait_event(sid, 0, state="PAUSED_PLAYBACK", timeout=5) is not None, "Pause during buffering takes effect")
    soap("AVTransport", "Play", InstanceID=0, Speed=1)  # resume the buffering wait, no seek yet
    state, st = poll(25, until=lambda s, w: s == "PLAYING")
    check(state == "PLAYING", f"Play resumes the buffering wait ({state})")
    check(st["stalls"] == 0 and st["missedMs"] == 0,
          f"the pause added no missing audio (stalls {st['stalls']}, {st['missedMs']} ms)")
    t0 = time.time()
    soap("AVTransport", "Seek", InstanceID=0, Unit="REL_TIME", Target="00:00:02")
    check(time.time() - t0 < 3, "Seek during buffering is honoured promptly")
    state, st = poll(25, until=lambda s, w: w["position"] >= 2.5)
    check(state == "PLAYING" and st["position"] >= 2.5, f"playing past the seek point ({st['position']:.1f})")
    t0 = time.time()
    soap("AVTransport", "Stop", InstanceID=0)
    check(time.time() - t0 < 3, "Stop during buffering returns promptly")
    state, st = poll(5, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "stopped cleanly out of buffering")
    # -- a file shorter than the target: EOF ends the wait, the track plays out
    mark = sink.mark()
    netease_push("t44_tiny.flac", "Tiny file")
    state, st = poll(15, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"short file played out at EOF ({st['error']})")
    verify_audio(sink, mark, "t44_tiny.flac", 16, 44100)
    # -- a source that never sends the first byte: SetURI/Play/Stop and consecutive track changes
    #    all stay bounded (the handshake waits at most one HTTP read timeout, never forever)
    t0 = time.time()
    netease_push("t44_16.flac?hang=1", "No first byte", timeout=20)
    check(time.time() - t0 < 15, f"SetURI+Play accepted while the source hangs ({time.time() - t0:.1f} s)")
    state, st = poll(10, until=lambda s, w: s == "TRANSITIONING")
    check(state == "TRANSITIONING", f"buffering while the source is silent ({state})")
    t0 = time.time()
    soap("AVTransport", "Stop", InstanceID=0, timeout=20)
    stop_s = time.time() - t0
    check(stop_s < 15, f"Stop with a hung source returns in bounded time ({stop_s:.1f} s)")
    state, st = poll(5, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "STOPPED after the hung source")
    check(not st["error"], f"no phantom error after cancelling a hung source ({st['error']})")
    netease_push("t44_16.flac?hang=1", "Hang 2", timeout=20)
    time.sleep(1)
    t0 = time.time()
    netease_push("t44_16.flac?hang=1", "Hang 3", timeout=20)  # replace one hung track with another
    check(time.time() - t0 < 20, f"track change while another hung source is loaded ({time.time() - t0:.1f} s)")
    t0 = time.time()
    soap("AVTransport", "Stop", InstanceID=0, timeout=20)
    check(time.time() - t0 < 15, f"Stop after consecutive hung tracks ({time.time() - t0:.1f} s)")
    # -- and the pipeline still works after all the hanging
    mark = sink.mark()
    netease_push("t44_16.flac", "After the hangs")
    state, st = poll(20, until=lambda s, w: w["startMs"] >= 0)
    check(state == "PLAYING" and not st["error"], f"plays normally after hung sources ({state}, {st['error']})")
    state, st = poll(60, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "finished the track after the hung sources")
    verify_audio(sink, mark, "t44_16.flac", 16, 44100)


def sc_http_proto(sink):
    """HTTP download semantics: a chunked body ends cleanly, a lying Content-Range, a server that
    ignores Range and a resource that changed under the resume are all refused, never spliced"""
    # -- chunked transfer: a legitimate end of body without Content-Length (206 + chunked)
    mark = sink.mark()
    netease_push("t44_16s.flac?chunked=1", "Chunked")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"chunked body played to the end ({st['error']})")
    verify_audio(sink, mark, "t44_16s.flac", 16, 44100)
    # -- chunked on a 200 full-body response: same completion rule, no Content-Range involved
    mark = sink.mark()
    netease_push("t44_16s.flac?chunked=1&no206=1", "Chunked 200")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"200 chunked body played to the end ({st['error']})")
    verify_audio(sink, mark, "t44_16s.flac", 16, 44100)

    def broken(name, expect):
        """Disconnect mid-download; the resume response is broken in a specific way"""
        EventHandler.events.clear()
        code, sid, _ = subscribe("AVTransport", "/http-proto")
        MediaHandler.drop_once[name] = 200_000
        netease_push(name, "Broken resume")
        state, st = poll(20, until=lambda s, w: w["error"] != "")
        check(expect in st["error"], f"{name}: refused with {st['error']}")
        time.sleep(0.5)
        body = next((e[4] for e in reversed(EventHandler.events) if e[1] == sid), "")
        check("ERROR_OCCURRED" in body, "controller told about the failure (ERROR_OCCURRED)")
        state, st = poll(10, until=lambda s, w: s == "STOPPED")
        check(state == "STOPPED", "state STOPPED after the download error")
        urllib.request.urlopen(urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE",
                                                      headers={"SID": sid}), timeout=10)

    broken("t44_16s.flac?badrange=1", "Content-Range")
    broken("t44_16s.flac?no206=1", "full body")
    n_ir = len(MediaHandler.if_ranges)
    broken("t44_16s.flac?change=1", "full body")
    check(any(MediaHandler.if_ranges[n_ir:]), "the resume carried If-Range from the saved ETag")
    # -- same range, different strong ETag on resume: the two responses are different resources,
    #    so the resume must be refused even though the sizes match (If-Range comparison)
    broken("t44_16s.flac?etagflip=1", "ETag")
    # -- Content-Length that disagrees with the declared range: refuse, never trust either alone
    broken("t44_16s.flac?badlen=1", "Content-Length")
    # -- a 200 body with neither Content-Length nor chunked (close-delimited): a legitimate form,
    #    must play to the end and stop at the connection close
    mark = sink.mark()
    netease_push("t44_16s.flac?nocl=1", "No length")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"close-delimited body played to the end ({st['error']})")
    verify_audio(sink, mark, "t44_16s.flac", 16, 44100)
    # -- an 80-byte strong ETag fits the session validator: stored whole, sent as If-Range on the
    #    resume, and the resumed download (same ETag, correct range) completes bit-perfect
    n_ir = len(MediaHandler.if_ranges)
    mark = sink.mark()
    MediaHandler.drop_once["t44_16s.flac?etagmid=1"] = 200_000  # force one resume mid-download
    netease_push("t44_16s.flac?etagmid=1", "Mid-size ETag")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"mid-size ETag resume completed ({st['error']})")
    check(any(MediaHandler.if_ranges[n_ir:]) and all("m" * 78 in r for r in MediaHandler.if_ranges[n_ir:] if r),
          "the resume carried the full 80-byte If-Range validator")
    verify_audio(sink, mark, "t44_16s.flac", 16, 44100)
    # -- a 120-byte strong ETag cannot be stored: no If-Range may be sent (never a truncated one)
    n_ir = len(MediaHandler.if_ranges)
    mark = sink.mark()
    netease_push("t44_16s.flac?etaglong=1", "Over-long ETag")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"over-long ETag track played bit-perfect ({st['error']})")
    check(not any(MediaHandler.if_ranges[n_ir:]), "no truncated If-Range was sent for an over-long ETag")
    verify_audio(sink, mark, "t44_16s.flac", 16, 44100)
    # -- a chunked body that is cut off before its terminating chunk: not a clean EOF, the retry
    #    budget must run out in bounded time (each resume is truncated again), never a splice or a hang
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/chunk-trunc")
    netease_push("t44_16.flac?chunktrunc=1", "Truncated chunked")
    state, st = poll(45, until=lambda s, w: w["error"] != "")
    check(st["error"] != "", f"unterminated chunked body failed in bounded time ({st['error']})")
    state, st = poll(30, until=lambda s, w: s == "STOPPED")  # the decoder may drain the buffer first
    check(state == "STOPPED", "state STOPPED after the unterminated chunked body")
    urllib.request.urlopen(urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE",
                                                  headers={"SID": sid}), timeout=10)


def sc_transition(sink):
    """Repeated natural EOF at 48kHz: compare Play-to-audio and decoder-ready-to-audio, verify PCM and idle clock continuity"""
    import json
    import wave
    baseline = os.environ.get("LIVELAB_TRANSITION_BASELINE") == "1"
    # Written into the shared media dir: the name carries the shard (--shard) so parallel instances don't collide
    name = "transition48" + (f"_{SHARD}" if SHARD else "") + ".wav"
    rate = 48000
    # A short deterministic stereo fixture without jointly zero samples.
    samples = ((np.arange(rate * 4, dtype=np.int64) * 7919) % 16000001 - 8000000).reshape(-1, 2)
    packed = ((samples.reshape(-1, 1) >> np.array([0, 8, 16])) & 255).astype(np.uint8).tobytes()
    path = os.path.join(MEDIA, name)
    with wave.open(path, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(3)
        wav.setframerate(rate)
        wav.writeframes(packed)
    results = []
    try:
        for attempt in range(4):
            mark, logmark = sink.mark(), os.path.getsize(SERIAL_LOG)
            netease_push(name, f"Transition {attempt}")
            state, st = poll(8, until=lambda s, w: s == "STOPPED" and w["codec"] == "WAV")
            check(state == "STOPPED" and not st["error"], "natural EOF reached without error")
            verify_audio(sink, mark, name, 24, rate)
            _, log = serial_errors(logmark)
            phases = re.search(r"buffer to audio (\d+) ms", log)
            check(phases is not None and st["startMs"] >= 0, "startup phase measurements available")
            if attempt:
                results.append({"play_ms": st["startMs"], "buffer_ms": int(phases[1])})
                check(("I2S restarted" in log) == baseline, "same-rate next track has expected clock restart behavior")
            idlemark = sink.mark()
            time.sleep(0.3)
            idle, blocks, errs = decode_spdif(sink.since(idlemark))
            check(len(idle) > 0 and not np.any(idle) and errs == 0, "idle outputs continuous valid silence")
            if not baseline:
                check(st["source"] == "none" and blocks and all(b[3] == 2 for b in blocks),
                      "natural EOF releases ownership and holds the 48kHz clock")
        soap("AVTransport", "Stop", InstanceID=0)
        check(status()["source"] == "none" or baseline, "explicit Stop has expected ownership")
        if not baseline:
            # Acquisition after retained 48kHz idle must restore AirPlay's own 44.1kHz format.
            mark = sink.mark()
            sim_cmd("airplay_play")
            time.sleep(1)
            check(status()["source"] == "airplay", "AirPlay takes idle output after EOF")
            audio, blocks, errs = decode_spdif(sink.since(mark))
            starts = decode_spdif.block_starts
            sw = next((starts[i] for i, b in enumerate(blocks) if b[3] == 0), None)
            check(sw is not None and errs == 0, "AirPlay restores its own 44.1kHz clock")
            nz = np.nonzero(np.any(audio[sw:] != 0, axis=1))[0]
            check(len(nz) and nz[0] / 44100 >= .25, "real source rate change retains speaker relock silence")
            sim_cmd("airplay_stop")
        print("  TRANSITION_METRICS " + json.dumps({"baseline": baseline, "runs": results}))
    finally:
        os.remove(path)


def set_output(oid):
    req = urllib.request.Request(f"{BOARD}/api/ll/output", data=oid.encode(), method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def decode_i2s(raw):
    """Analog output: 32-bit stereo I2S, 24-bit samples in the high bits"""
    return (np.frombuffer(raw[:len(raw) // 8 * 8], dtype="<i4") >> 8).reshape(-1, 2)


def wait_for_output_silence(optical):
    """Wait for new silent output after Stop, including any frames queued in transit."""
    analog = status()["output"] == "analog"
    sink = Sink.analog if analog else optical
    decode = decode_i2s if analog else lambda raw: decode_spdif(raw)[0]
    block_size = 4096 * (8 if analog else 16)
    mark = sink.mark()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and sink.wait_for_bytes(mark + block_size, deadline - time.monotonic()):
        raw = sink.since(mark)
        if not np.any(decode(raw[-block_size:])):
            return True
        mark += len(raw)
    return False


def sc_analog(sink):
    """3.5mm analog output: switching, bit-perfect I2S data, NetEase volume/mute only affect analog, switching back to optical while playing"""
    asink = Sink.analog
    try:
        soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=100)  # the events scenario changed the volume
        soap("RenderingControl", "SetMute", InstanceID=0, Channel="Master", DesiredMute=0)
        t = time.time()
        check(set_output("analog") == 200 and status()["output"] == "analog", f"switched to analog output ({time.time() - t:.2f} s)")
        mark, smark = asink.mark(), sink.mark()
        netease_push("t48_24s.flac", "Analog output")
        state, st = poll(40, until=lambda s, w: s == "STOPPED")
        check(state == "STOPPED" and not st["error"] and st["underruns"] == 0, f"playback finished (error {st['error'] or 'none'}, underruns {st['underruns']})")
        got, ref = strip_silence(decode_i2s(asink.since(mark))), strip_silence(reference_pcm("t48_24s.flac"))
        same = len(got) == len(ref) and np.array_equal(got, ref)
        detail = f"received {len(got)} frames, reference {len(ref)} frames"
        if not same and len(got) == len(ref):
            d = np.nonzero(np.any(got != ref, axis=1))[0]
            detail += f", {len(d)} frames differ, first at frame {d[0]}: {got[d[0]].tolist()} vs {ref[d[0]].tolist()}"
        check(same, f"I2S data bit-perfect at volume 100 ({detail})")
        check(len(sink.since(smark)) == 0, "no optical output while on analog")

        soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=50)
        mark = asink.mark()
        netease_push("t44_16s.flac", "Volume 50")
        poll(40, until=lambda s, w: s == "STOPPED")
        got, ref = decode_i2s(asink.since(mark)).astype(np.float64), reference_pcm("t44_16s.flac").astype(np.float64)
        ratio, want = np.sum(got ** 2) / np.sum(ref ** 2), 10 ** (-25 / 10)
        check(abs(ratio / want - 1) < 0.05, f"volume 50 → energy {10 * np.log10(ratio):.1f} dB (expected -25 dB)")

        soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=100)
        netease_push("t44_30s.flac", "Mute")
        poll(8, until=lambda s, w: w["position"] > 2)
        soap("RenderingControl", "SetMute", InstanceID=0, Channel="Master", DesiredMute=1)
        time.sleep(0.5)
        mark = asink.mark()
        time.sleep(2)
        x = decode_i2s(asink.since(mark))
        check(len(x) > 0.5 * 44100 and not np.any(x), f"all zeros after mute ({len(x)} frames)")
        soap("RenderingControl", "SetMute", InstanceID=0, Channel="Master", DesiredMute=0)
        time.sleep(0.5)
        mark = asink.mark()
        time.sleep(1)
        check(np.any(decode_i2s(asink.since(mark))), "audio comes back after unmute")

        smark = sink.mark()
        t = time.time()
        check(set_output("spdif") == 200, f"switched back to optical while playing ({time.time() - t:.2f} s)")
        mark = asink.mark()
        time.sleep(2)
        st = status()
        check(st["output"] == "spdif" and st["state"] == "PLAYING", f"still playing ({st['state']}), output {st['output']}")
        samples, _, errs = decode_spdif(sink.since(smark))
        check(errs == 0 and np.any(samples), f"optical bitstream correct and audible (structural errors {errs})")
        check(len(asink.since(mark)) == 0, "analog output stops after switching back to optical")
        soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=50)
        smark = sink.mark()
        time.sleep(1)
        samples, _, _ = decode_spdif(sink.since(smark))
        ref = reference_pcm("t44_30s.flac")
        check(np.abs(samples).max() >= np.abs(ref).max() * 0.5, "optical unaffected by volume (stays bit-perfect)")
    finally:
        soap("RenderingControl", "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=100)
        soap("RenderingControl", "SetMute", InstanceID=0, Channel="Master", DesiredMute=0)
        set_output("spdif")


QEMU = []  # the current QEMU process (the reboot scenario replaces it)


def start_qemu(keep_flash=False):
    """Start QEMU and wait until fully booted; keep_flash reuses the previous flash (keeps NVS)"""
    if os.path.exists(SERIAL_LOG):
        os.remove(SERIAL_LOG)
    env = dict(os.environ, KEEP_FLASH="1" if keep_flash else "0", SIM_PORT_OFFSET=str(SHARD * 100))
    QEMU[:] = [subprocess.Popen([os.path.join(ROOT, "sim", "qemu_run.sh"), SERIAL_LOG], env=env,
                                stdout=open(SERIAL_LOG + ".qemu", "w"), stderr=subprocess.STDOUT)]  # QEMU's own errors
    for _ in range(60):
        if os.path.exists(SERIAL_LOG) and all(k in open(SERIAL_LOG, errors="replace").read() for k in ("DLNA started", "AirPlay ready")):  # wait until fully booted (AirPlay RSA key generation is CPU-heavy)
            return
        time.sleep(1)
    raise SystemExit("simulator didn't boot within 60 s")


def log_count(text):
    if not os.path.exists(SERIAL_LOG):
        return 0
    return open(SERIAL_LOG, "rb").read().decode("utf8", "replace").count(text)


def wait_log(text, count, timeout=90):
    """Wait until text has appeared in the serial log at least count times"""
    end = time.time() + timeout
    while time.time() < end:
        if log_count(text) >= count:
            return True
        time.sleep(1)
    return False


def wait_serial(matches, *, since, timeout=10):
    """Wait for a condition in serial output produced after an action."""
    deadline = time.monotonic() + timeout
    with open(SERIAL_LOG, "rb") as serial:
        serial.seek(since)
        log = b""
        while time.monotonic() < deadline:
            log += serial.read()
            if matches(log.decode("utf8", "replace")):
                return True
            time.sleep(0.1)
    return False


def http_req(method, url, timeout=10):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=b"" if method == "POST" else None, method=method),
                                    timeout=timeout) as r:
            return r.status, r.read().decode("utf8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf8", "replace")
    except Exception as e:
        return 0, str(e)


def sc_recovery(sink):
    """Recovery app: with otadata empty the bootloader starts it; it serves the upload page and boots the existing
    image again; the main firmware's Recovery mode button gets there too. (The boot-loop counter itself is tested
    on real hardware: QEMU does not reset peripherals on a software reset, so firmware crashes right after one.)"""
    if not os.path.exists(os.path.join(ROOT, "build_recovery_sim", "recovery.bin")):
        raise Fail("build_recovery_sim/recovery.bin missing (see README)")
    check("Firmware marked valid" in open(SERIAL_LOG, errors="replace").read(), "main firmware marks itself valid once the network is up")
    check(status()["dev"]["part"] == "ota_0", "running from ota_0")

    def restart(expect):  # -no-reboot: a reset ends QEMU; start it again on the same flash
        QEMU[0].wait(timeout=30)
        sink.connected.clear()
        if expect == "recovery":
            if os.path.exists(SERIAL_LOG):
                os.remove(SERIAL_LOG)
            env = dict(os.environ, KEEP_FLASH="1", SIM_PORT_OFFSET=str(SHARD * 100))
            QEMU[:] = [subprocess.Popen([os.path.join(ROOT, "sim", "qemu_run.sh"), SERIAL_LOG], env=env,
                                        stdout=open(SERIAL_LOG + ".qemu", "w"), stderr=subprocess.STDOUT)]
            return wait_log("Recovery ready", 1, 60)
        start_qemu(keep_flash=True)
        return sink.connected.wait(10)

    code, _ = http_req("POST", f"{BOARD}/api/ll/recovery")
    check(code == 200 and restart("recovery"), "the Recovery mode button reboots into the recovery app")
    code, body = http_req("GET", f"{BOARD}/api/info")
    check(code == 200 and "Recovery mode" in body and "ota_0:" in body, f"recovery info: {' | '.join(body.split(chr(10))[:3])}")
    code, page = http_req("GET", f"{BOARD}/")
    check(code == 200 and "/api/ota/update" in page, "recovery page offers firmware upload at /api/ota/update")
    code, _ = http_req("POST", f"{BOARD}/api/boot?part=ota_1")
    check(code == 400, f"refuses to boot an empty slot ({code})")
    code, _ = http_req("POST", f"{BOARD}/api/boot?part=ota_0")
    check(code == 200 and restart("main"), "boots the existing image again from recovery")
    check(status()["dev"]["part"] == "ota_0", "back on ota_0")


def sc_reboot(sink):
    """Restore after reboot: PAUSED pushed before reboot; subscriptions and track saved to NVS, restored as PAUSED at boot and pushed, controller resumes from the same position with just Play"""
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/avt")
    check(code == 200 and sid, f"subscribed to AVTransport ({sid})")
    netease_push("t44_30s.flac", "Reboot test")
    poll(10, until=lambda s, w: w["position"] > 4)
    check(wait_event(sid, state="PLAYING"), "event PLAYING before reboot")
    seq_before = max(e[2] for e in EventHandler.events if e[1] == sid)
    pos_before = status()["position"]
    try:
        urllib.request.urlopen(urllib.request.Request(f"{BOARD}/api/system/restart", data=b"", method="POST"), timeout=5).read()
    except Exception:
        pass  # the board may reboot before responding
    QEMU[0].wait(timeout=20)  # -no-reboot: QEMU exits after esp_restart
    check(event_state(sid=sid) == "PAUSED_PLAYBACK", f"PAUSED_PLAYBACK pushed before reboot ({event_state(sid=sid)})")
    n0 = len(EventHandler.events)
    sink.connected.clear()
    start_qemu(keep_flash=True)
    check(sink.connected.wait(10), "audio sink reconnected after reboot")
    check(wait_event(sid, n0, state="PAUSED_PLAYBACK"), "original SID received PAUSED_PLAYBACK after reboot")
    new = [e for e in EventHandler.events[n0:] if e[1] == sid]
    check(new, f"no resubscribe needed after reboot, original SID receives events ({len(new)})")
    check("t44_30s.flac" in new[-1][4] and "Reboot test" in new[-1][4], "event after reboot carries the original track URL and metadata")
    check(new[0][2] > seq_before, f"SEQ keeps counting up (before reboot {seq_before}, after {new[0][2]})")
    pi = soap("AVTransport", "GetPositionInfo", InstanceID=0)
    check("t44_30s.flac" in pi.get("TrackURI", ""), "GetPositionInfo returns the original track")
    # The controller sees STOPPED; pressing play only sends Play
    cursor = len(EventHandler.events)
    soap("AVTransport", "Play", InstanceID=0, Speed=1)
    _, w = poll(10, until=lambda s, w: w["state"] == "PLAYING" and w["position"] > pos_before + 0.5)
    check(w["state"] == "PLAYING" and w["position"] >= pos_before - 0.5,
          f"just Play resumes from the same position (before reboot {pos_before:.1f} s, now {w['position']:.1f} s)")
    check(wait_event(sid, cursor, state="PLAYING"), "event PLAYING after resuming")
    req = urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE", headers={"SID": sid})
    with urllib.request.urlopen(req, timeout=10) as r:
        check(r.status == 200, "unsubscribed")


def lossy_match(got, name, start_s=0.0, rate=44100):
    """Lossy formats can't be compared sample by sample: find the alignment in the reference and compute SNR (dB)"""
    ref = reference_pcm(name)[:, 0].astype(np.float64)
    g = got[:, 0].astype(np.float64)
    seg = g[rate // 2: rate // 2 + rate]  # take 0.5-1.5 s of what was received
    if len(seg) < rate:
        return -99, 0
    lo = max(0, int((start_s - 1.5) * rate))
    win = ref[lo: lo + int(4 * rate)]
    if len(win) < len(seg):
        return -99, 0
    # The valid lags do not wrap around the padded window. Use the same
    # correlation and SNR samples as the direct calculation.
    size = 1 << (len(win) - 1).bit_length()
    c = np.fft.irfft(np.fft.rfft(win, size) * np.fft.rfft(seg, size).conj(), size)[:len(win) - len(seg) + 1]
    k = int(np.argmax(c))
    m = win[k:k + len(seg)]
    snr = 10 * np.log10(np.sum(m ** 2) / max(np.sum((m - seg) ** 2), 1e-9))
    return snr, (lo + k - rate // 2) / rate  # which second of the reference the received start corresponds to


def sc_m4a(sink):
    """M4A (AAC): duration and format correct, audio matches the reference; the faststart file plays to the end, the moov-at-end file only gets detection + duration, then the seek test"""
    mark = sink.mark()
    netease_push("t44_10s_fast.m4a?ctype=audio%2Fmp4", "M4A faststart")
    state, w = poll(15, until=lambda s_, w: w["codec"] != "" or w["error"] != "")
    check(w["codec"] == "AAC" and w["rate"] == 44100, f"detected as AAC 44.1k ({w['codec']} {w['rate']} {w['error']})")
    check(abs(w["duration"] - 10) < 0.2, f"duration 10 s ({w['duration']:.2f})")
    state, w = poll(40, until=lambda s_, w: s_ == "STOPPED")
    check(state == "STOPPED" and w["underruns"] == 0 and not w["error"], f"played to the end, {w['underruns']} underruns")
    samples, _, errs = decode_spdif(sink.since(mark))
    got = strip_silence(samples)
    check(errs == 0 and abs(len(got) / 44100 - 10) < 0.2, f"received {len(got) / 44100:.2f} s of audio, {errs} bitstream errors")
    snr, at = lossy_match(got, "t44_10s_fast.m4a")
    check(snr > 30 and abs(at) < 0.1, f"aligned with reference (offset {at * 1000:.0f} ms), SNR {snr:.0f} dB")

    netease_push("t44_10s_tail.m4a?ctype=audio%2Fmp4", "M4A moov at the end")
    state, w = poll(15, until=lambda s_, w: w["codec"] != "" or w["error"] != "")
    check(w["codec"] == "AAC" and w["rate"] == 44100, f"moov at the end detected as AAC 44.1k ({w['codec']} {w['rate']} {w['error']})")
    check(abs(w["duration"] - 10) < 0.2, f"duration 10 s with moov at the end ({w['duration']:.2f})")
    print("  — seek (file with moov at the end)")
    poll(10, until=lambda s_, w: w["position"] > 2)
    soap("AVTransport", "Seek", InstanceID=0, Unit="REL_TIME", Target="00:00:05")  # ~5 s before the end
    _, w = poll(5, until=lambda s_, w: w["position"] >= 5)
    check(5 <= w["position"] < 6.5, f"seeked to 5 s ({w['position']:.1f})")
    time.sleep(0.5)
    mark = sink.mark()
    time.sleep(3)
    got = strip_silence(decode_spdif(sink.since(mark))[0])
    snr, at = lossy_match(got, "t44_10s_tail.m4a", start_s=w["position"] + 0.6)
    check(snr > 30, f"audio matches reference after seek (reference at {at:.2f} s, SNR {snr:.0f} dB)")
    soap("AVTransport", "Stop", InstanceID=0)


def sc_ota(sink):
    """OTA while playing: pause first (synced via events), free the buffer, receive the whole firmware image into PSRAM.
    QEMU hangs entirely at the flash-write step (also when idle; it's a simulator problem), so only verify up to receiving the firmware, then restart the simulator"""
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/avt")
    netease_push("t44_30s.flac", "OTA test")
    poll(10, until=lambda s_, w: w["position"] > 4)
    log0 = os.path.getsize(SERIAL_LOG)
    cursor = len(EventHandler.events)
    fw = open(os.path.join(ROOT, "build_sim", "airplay2-receiver.bin"), "rb").read()
    req = urllib.request.Request(f"{BOARD}/api/ota/update", data=fw, method="POST")

    def upload():
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                response.read()
        except OSError:
            pass  # QEMU stalls during flash writes, then the test closes the connection.

    with ThreadPoolExecutor(max_workers=1) as uploader:
        uploader.submit(upload)
        try:
            check(wait_serial(lambda log: "SHA-256 verified OK" in log, since=log0, timeout=20),
                  "whole firmware image verified")
            bad, log = serial_errors(log0)
            check("Stopped playback before OTA" in log, "DLNA playback stopped before OTA")
            check("Receiving firmware into PSRAM" in log, "firmware received into PSRAM before flash write")
            check(wait_event(sid, cursor, state="PAUSED_PLAYBACK"), "PAUSED_PLAYBACK pushed before OTA")
            check(not bad, "no watchdog/crash before OTA restart" + (": " + bad[0] if bad else ""))
        finally:
            QEMU[0].terminate()
            QEMU[0].wait()
    sink.connected.clear()
    start_qemu()  # rebuild flash; subsequent scenarios start from a clean state
    check(sink.connected.wait(10), "simulator restarted")


class Reject(http.server.BaseHTTPRequestHandler):
    hits = 0

    def log_message(self, *a):
        pass

    def do_NOTIFY(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Reject.hits += 1
        self.send_response(412)
        self.end_headers()


def sc_offline(sink):
    """Controller temporarily can't receive events (locked screen/background): subscription kept, notifications resume afterwards; Pause while stopped re-pushes state; duplicate subscribe from the same callback keeps the SID; lease as requested; 412 reply removes the subscription"""
    port = EVENT_PORT + 1  # not listening yet, simulating a phone that can't receive
    req = urllib.request.Request(f"{DLNA}/AVTransport/event", method="SUBSCRIBE", headers={
        "CALLBACK": f"<http://{GUEST_HOST}:{port}/off>", "NT": "upnp:event", "TIMEOUT": "Second-1800"})
    with urllib.request.urlopen(req, timeout=10) as rr:
        sid = rr.headers.get("SID")
    netease_push("t44_30s.flac", "Offline test")
    poll(8, until=lambda s_, w: w["position"] > 1)
    for act, state in (("Pause", "PAUSED_PLAYBACK"), ("Play", "PLAYING")) * 2:
        log0 = os.path.getsize(SERIAL_LOG)
        soap("AVTransport", act, InstanceID=0, **({"Speed": 1} if act == "Play" else {}))
        failed_notify = rf"AVTransport NOTIFY {state} to .* \(SID {re.escape(sid)}, SEQ \d+\): 0\b"
        check(wait_serial(lambda log: re.search(failed_notify, log), since=log0), f"{state} callback failed while offline")
    srv = ThreadingServer(("127.0.0.1", port), EventHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        n0 = len(EventHandler.events)
        soap("AVTransport", "Pause", InstanceID=0)
        check(wait_event(sid, n0, state="PAUSED_PLAYBACK"), "subscription kept after repeated push failures, event received after recovery")
        n0 = len(EventHandler.events)
        soap("AVTransport", "Stop", InstanceID=0)
        check(wait_event(sid, n0, state="STOPPED"), "Stop sent a STOPPED event")
        n1 = len(EventHandler.events)
        soap("AVTransport", "Pause", InstanceID=0)  # controller thinks we're still playing
        check(wait_event(sid, n1, state="STOPPED"), "Pause while stopped re-pushed STOPPED")
        with urllib.request.urlopen(req, timeout=10) as rr:  # subscribe again from the same callback
            sid2 = rr.headers.get("SID")
        renew = urllib.request.Request(f"{DLNA}/AVTransport/event", method="SUBSCRIBE", headers={"SID": sid, "TIMEOUT": "Second-300"})
        with urllib.request.urlopen(renew, timeout=10) as rr:
            code, tmo = rr.status, rr.headers.get("TIMEOUT")
        check(sid2 == sid and code == 200, f"duplicate subscribe from the same callback: keeps the SID, renewing the old SID still works ({code})")
        check(tmo == "Second-300", f"lease as requested ({tmo})")
        urllib.request.urlopen(urllib.request.Request(f"{DLNA}/AVTransport/event", method="UNSUBSCRIBE", headers={"SID": sid}), timeout=10)
        # Controller replies 412 (no longer recognises this SID): remove the subscription
        Reject.hits = 0
        rsrv = ThreadingServer(("127.0.0.1", port + 1), Reject)
        threading.Thread(target=rsrv.serve_forever, daemon=True).start()
        try:
            rq = urllib.request.Request(f"{DLNA}/AVTransport/event", method="SUBSCRIBE", headers={
                "CALLBACK": f"<http://{GUEST_HOST}:{port + 1}/rej>", "NT": "upnp:event", "TIMEOUT": "Second-1800"})
            log0 = os.path.getsize(SERIAL_LOG)
            with urllib.request.urlopen(rq, timeout=10) as rr:
                sid3 = rr.headers.get("SID")
            check(wait_serial(lambda log: f"returned 412, no longer recognises {sid3}" in log, since=log0),
                  "initial event got a 412")
            renew = urllib.request.Request(f"{DLNA}/AVTransport/event", method="SUBSCRIBE", headers={"SID": sid3})
            try:
                code = urllib.request.urlopen(renew, timeout=10).status
            except urllib.error.HTTPError as e:
                code = e.code
            check(Reject.hits >= 1 and code == 412, f"subscription removed after controller replied 412 ({Reject.hits} notifications received, renewal then returned {code})")
        finally:
            rsrv.shutdown()
            rsrv.server_close()
    finally:
        srv.shutdown()
        srv.server_close()


def sim_cmd(cmd):
    req = urllib.request.Request(f"{DLNA}/sim", data=cmd.encode(), method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def ramp_ok(samples):
    """Simulated AirPlay sawtooth: left channel +1 per frame (16 bit, in the high bits of 24 bit, i.e. +256), right channel negated. Returns (contiguous frames, number of breaks)"""
    left = samples[:, 0].astype(np.int64)
    d = np.diff(left) & 0xFFFFFF  # 24-bit wraparound
    good = (d == 256) | (d == (256 - 65536 * 256) & 0xFFFFFF)
    breaks = int(np.sum(~good))
    rs = np.all(samples[:, 1].astype(np.int64) == ((-(left >> 8)) & 0xFFFF).astype(np.int16).astype(np.int64) << 8)
    return len(left), breaks, bool(rs)


def sc_preempt(sink):
    """Source pre-emption (latest wins): AirPlay starts while DLNA plays → DLNA stops and notifies NetEase, output switches to AirPlay with no breaks; push DLNA again → takes the output back"""
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/avt")
    check(code == 200, "NetEase subscribed to events")
    try:
        netease_push("t44_30s.flac", "Pre-empt test")
        poll(8, until=lambda s, w: w["position"] > 2)
        check(status()["source"] == "dlna", "DLNA playing, source dlna")
        sim_cmd("airplay_play")
        time.sleep(2)
        st = status()
        check(st["source"] == "airplay", f"source switched to airplay after AirPlay started playing ({st['source']})")
        check(st["state"] == "STOPPED", f"DLNA stopped ({st['state']})")
        check(event_state() == "STOPPED", f"NetEase received STOPPED event ({event_state()})")
        mark = sink.mark()
        time.sleep(3)
        samples, _, errs = decode_spdif(sink.since(mark))
        check(errs == 0, f"S/PDIF bitstream well-formed (errors {errs})")
        n, breaks, rs = ramp_ok(samples)
        check(n > 2 * 44100 and breaks == 0, f"AirPlay pull path contiguous: {n} frames, {breaks} breaks")
        check(rs, "AirPlay left/right channels correct")
        mark = sink.mark()
        netease_push("t48_24.flac", "Take back")
        poll(10, until=lambda s, w: w["position"] > 1)
        st = status()
        check(st["source"] == "dlna" and st["state"] == "PLAYING", f"new DLNA push takes the output back ({st['source']} {st['state']})")
        time.sleep(2)
        samples, blocks, _ = decode_spdif(sink.since(mark))
        tail = samples[-48000:]
        n, breaks, _ = ramp_ok(tail)
        check(breaks > 1000, "no more AirPlay data after taking it back")
        check(any(b[3] == 0x2 for b in blocks), "output switched to DLNA's 48kHz")
        sim_cmd("airplay_repeat")  # the PLAYING events AirPlay sends repeatedly while playing
        time.sleep(1.5)
        st = status()
        check(st["source"] == "dlna" and st["state"] == "PLAYING", f"repeated AirPlay playing events don't grab the output back ({st['source']} {st['state']})")
    finally:
        sim_cmd("airplay_stop")
        soap("AVTransport", "Stop", InstanceID=0)


def web_control(cmd):
    req = urllib.request.Request(f"{BOARD}/api/ll/control", data=cmd.encode(), method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def sc_local(sink):
    """Local web control: play/pause/stop/seek, state synced to NetEase via UPnP events"""
    EventHandler.events.clear()
    code, sid, _ = subscribe("AVTransport", "/avt")
    check(code == 200, "NetEase subscribed to events")
    netease_push("t44_30s.flac", "Local control")
    poll(8, until=lambda s, w: w["position"] > 2)
    cursor = len(EventHandler.events)
    web_control("pause")
    check(wait_event(sid, cursor, state="PAUSED_PLAYBACK"), "NetEase received event PAUSED_PLAYBACK")
    check(status()["state"] == "PAUSED_PLAYBACK", "web pause → board paused")
    nxt = "Pause" if event_state(sid=sid) == "PLAYING" else "Play"
    check(nxt == "Play", f"NetEase's button would now send {nxt} (\"resume\" no longer sent as Pause)")
    cursor = len(EventHandler.events)
    web_control("play")
    check(wait_event(sid, cursor, state="PLAYING") and status()["state"] == "PLAYING",
          "web resume → playing, NetEase received PLAYING")
    web_control("seek:15")
    _, st = poll(5, until=lambda s, w: w["position"] >= 15)
    p = st["position"]
    check(15 <= p < 18, f"web seek to 15 s → position {p:.1f}")
    pi = soap("AVTransport", "GetPositionInfo", InstanceID=0)
    check(pi["RelTime"].startswith("0:00:1"), f"position seen by NetEase {pi['RelTime']}")
    cursor = len(EventHandler.events)
    web_control("stop")
    check(wait_event(sid, cursor, state="STOPPED") and status()["state"] == "STOPPED",
          "web stop → STOPPED, NetEase received STOPPED")
    web_control("play")
    time.sleep(2.5)
    st = status()
    check(st["state"] == "PLAYING" and st["position"] < 3, f"play after stop starts from the beginning (position {st['position']:.1f})")
    try:
        web_control("next")
        check(False, "unknown command should return 400")
    except urllib.error.HTTPError as e:
        check(e.code == 400, f"unknown command (next) returned {e.code}")


def sc_race(sink):
    """Rapid control races: Play immediately followed by Stop/SetURI while the decoder has not yet
    run — the stale notification must never start a ghost playback of a dead track"""
    # -- Play then instant Stop, repeatedly: no audio may reach the output
    for i, f in enumerate(("t44_16s.flac", "t48_24s.flac")):
        mark = sink.mark()
        soap("AVTransport", "SetAVTransportURI", InstanceID=0, CurrentURI=f"http://{GUEST_HOST}:{MEDIA_PORT}/{f}",
             CurrentURIMetaData=didl(f"race {i}"))
        soap("AVTransport", "Play", InstanceID=0, Speed=1)
        soap("AVTransport", "Stop", InstanceID=0)
        state, st = poll(5, until=lambda s, w: s == "STOPPED")
        check(state == "STOPPED" and not st["error"], f"Play->Stop {i}: settled STOPPED ({st['error']})")
        time.sleep(1)
        raw = sink.since(mark)
        if len(raw) >= 3072:  # the output legitimately drains silence padding after a Stop
            samples, _, _ = decode_spdif(raw)
            check(int(np.abs(samples).max()) == 0, f"Play->Stop {i}: only silence, no ghost audio ({len(raw)} bytes)")
    # -- Play then instant SetURI (replace before the decoder ran), then Play the new track
    mark = sink.mark()
    soap("AVTransport", "SetAVTransportURI", InstanceID=0, CurrentURI=f"http://{GUEST_HOST}:{MEDIA_PORT}/t44_16s.flac",
         CurrentURIMetaData=didl("race a"))
    soap("AVTransport", "Play", InstanceID=0, Speed=1)
    soap("AVTransport", "SetAVTransportURI", InstanceID=0, CurrentURI=f"http://{GUEST_HOST}:{MEDIA_PORT}/t48_24s.flac",
         CurrentURIMetaData=didl("race b"))
    soap("AVTransport", "Play", InstanceID=0, Speed=1)
    state, st = poll(20, until=lambda s, w: w["startMs"] >= 0)
    check(state == "PLAYING" and not st["error"], f"Play->SetURI->Play: the new track plays ({state}, {st['error']})")
    state, st = poll(40, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED", "Play->SetURI->Play: finished")
    verify_audio(sink, mark, "t48_24s.flac", 24, 48000)  # ONLY the new track's audio, nothing of the old
    # -- a burst of alternating Stop/Play must leave a consistent, controllable player behind
    mark = sink.mark()  # fresh: only the burst's own audio may follow
    for i in range(3):
        soap("AVTransport", "Play", InstanceID=0, Speed=1)
        soap("AVTransport", "Stop", InstanceID=0)
    netease_push("t44_tiny.flac", "After the race")
    state, st = poll(15, until=lambda s, w: s == "STOPPED")
    check(state == "STOPPED" and not st["error"], f"player still usable after the Stop/Play burst ({st['error']})")
    verify_audio(sink, mark, "t44_tiny.flac", 16, 44100)
    # -- Seek validation: out-of-range / non-numeric / trailing-garbage targets all answer 711,
    #    unsupported units 710, and a valid seek on a playing track still works
    netease_push("t44_16s.flac", "Seek validation")
    state, st = poll(20, until=lambda s, w: w["startMs"] >= 0)
    check(state == "PLAYING", f"playing for the seek checks ({state})")
    for unit, target, code in (("REL_TIME", "00:99:99", 711), ("REL_TIME", "00:00:nan", 711),
                               ("REL_TIME", "00:00:02x", 711), ("REL_TIME", "", 711),
                               ("TIMED_CLOCK", "00:00:01", 710)):
        code_, body = soap_raw("AVTransport", "Seek", InstanceID=0, Unit=unit, Target=target)
        check(f">{code}</" in body, f"Seek unit={unit} target={target!r}: fault {code}")
    soap("AVTransport", "Seek", InstanceID=0, Unit="REL_TIME", Target="00:00:02.5")  # fraction is legal
    state, st = poll(10, until=lambda s, w: s == "PLAYING" and 1.8 <= w["position"] < 4.2)
    check(state == "PLAYING" and 1.8 <= st["position"] < 4.2, f"valid fractional seek lands near 2.5 s ({st['position']:.1f})")
    soap("AVTransport", "Stop", InstanceID=0)


def sc_tail_race(sink):
    """Replace a track after decoding finishes but while its PCM tail is still playing."""
    for i in range(3):
        netease_push("t44_tiny.flac", f"Tail {i}")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            st = status()
            if st["state"] == "PLAYING" and 0.35 <= st["position"] < 0.9:
                break
            time.sleep(0.02)
        else:
            raise Fail("did not reach the decoded track's PCM tail")
        mark = sink.mark()
        soap("AVTransport", "SetAVTransportURI", InstanceID=0,
             CurrentURI=f"http://{GUEST_HOST}:{MEDIA_PORT}/t44_16s.flac",
             CurrentURIMetaData=didl(f"Replacement {i}"))
        soap("AVTransport", "Play", InstanceID=0, Speed=1)
        state, st = poll(10, until=lambda s, w: w["startMs"] >= 0)
        check(state == "PLAYING" and st["title"] == f"Replacement {i}",
              f"replacement {i} starts without the previous cycle stopping it")
        state, st = poll(15, until=lambda s, w: s == "STOPPED")
        check(state == "STOPPED" and not st["error"], f"replacement {i} completes")
        verify_audio(sink, mark, "t44_16s.flac", 16, 44100, lead_s=0.05)


SCENARIOS = {"basic": sc_basic, "hires": sc_hires, "seek": sc_seek, "switch": sc_switch, "mp3": sc_mp3, "errors": sc_errors,
             "rebuffer": sc_rebuffer, "http_proto": sc_http_proto, "race": sc_race, "tail_race": sc_tail_race,
             "events": sc_events, "sockets": sc_sockets, "mislabel": sc_mislabel, "startup": sc_startup, "transition": sc_transition, "local": sc_local,
             "analog": sc_analog, "preempt": sc_preempt, "wav": sc_wav, "reboot": sc_reboot, "offline": sc_offline, "ota": sc_ota, "m4a": sc_m4a, "recovery": sc_recovery}
FAST_SCENARIOS = ("basic", "events", "offline", "transition")

# Measured sequential wall time per scenario in seconds (including cleanup), used to balance the shards statically
WEIGHTS = {"basic": 25, "hires": 13, "seek": 16, "switch": 9, "mp3": 14, "errors": 10, "events": 4, "sockets": 5,
           "mislabel": 3, "startup": 8, "transition": 12, "local": 7, "analog": 24, "preempt": 14, "wav": 14,
           "reboot": 14, "offline": 4, "ota": 12, "m4a": 19, "recovery": 15, "rebuffer": 180,
           "http_proto": 100, "race": 20, "tail_race": 24}


def shard_names(shard, n):
    """This shard's scenario subset: greedy longest-first over WEIGHTS, reported back in SCENARIOS order (scenarios
    rely on the state earlier ones leave behind, e.g. analog resets the volume set by events)"""
    loads, shards = [0] * n, [[] for _ in range(n)]
    for name in sorted(SCENARIOS, key=lambda k: -WEIGHTS[k]):
        i = loads.index(min(loads))
        shards[i].append(name)
        loads[i] += WEIGHTS[name]
    return [name for name in SCENARIOS if name in shards[shard]]


def main():
    parser = argparse.ArgumentParser(description="Run the ESP32 LiveLab QEMU regression suite.",
                                     epilog="Scenarios: " + ", ".join(SCENARIOS))
    parser.add_argument("--fast", action="store_true", help="run " + ", ".join(FAST_SCENARIOS))
    parser.add_argument("--shard", metavar="I/N", help="run this shard's statically balanced subset of the scenarios (see sim/run_parallel.sh)")
    parser.add_argument("scenarios", nargs="*", metavar="SCENARIO", help="named scenarios (default: all)")
    args = parser.parse_args()
    if args.fast and args.scenarios:
        parser.error("--fast cannot be combined with named scenarios")
    if args.shard and (args.fast or args.scenarios):
        parser.error("--shard cannot be combined with --fast or named scenarios")
    unknown = set(args.scenarios) - SCENARIOS.keys()
    if unknown:
        parser.error("unknown scenarios: " + ", ".join(sorted(unknown)))
    names = FAST_SCENARIOS if args.fast else args.scenarios or list(SCENARIOS)
    if args.shard:
        shard, _, n = args.shard.partition("/")
        if not (n and shard.isdigit() and n.isdigit() and 0 <= int(shard) < int(n)):
            parser.error("--shard must be I/N with 0 <= I < N")
        shard, n = int(shard), int(n)
        apply_shard(shard)
        names = shard_names(shard, n)
        print(f"=== Shard {shard}/{n}: " + ", ".join(names))
    started = time.monotonic()
    srv = ThreadingServer(("127.0.0.1", MEDIA_PORT), MediaHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sink = Sink(SINK_PORT)  # explicit: the __init__ default was bound at import time, before --shard
    Sink.analog = Sink(SINK_PORT + 1)
    esrv = ThreadingServer(("127.0.0.1", EVENT_PORT), EventHandler)
    threading.Thread(target=esrv.serve_forever, daemon=True).start()
    results = {}
    try:
        start_qemu()
        check(sink.connected.wait(10), "audio sink connected")
        for n in names:
            scenario_started = time.monotonic()
            print(f"\n=== Scenario {n}: {SCENARIOS[n].__doc__}")
            pos = os.path.getsize(SERIAL_LOG)
            try:
                SCENARIOS[n](sink)
                bad, _ = serial_errors(pos)
                check(not bad, "no watchdog/crash on serial" + (": " + bad[0] if bad else ""))
                results[n] = "PASS"
            except Fail as e:
                results[n] = f"FAIL: {e}"
            except Exception as e:
                results[n] = f"ERROR: {type(e).__name__}: {e}"
                print("  ✗", results[n])
            try:
                soap("AVTransport", "Stop", InstanceID=0)
                check(wait_for_output_silence(sink), "output drained to silence after Stop")
            except (Fail, OSError) as e:
                print(f"  ✗ simulator cleanup failed after {n} ({e})")
                if results[n] == "PASS":
                    results[n] = f"FAIL: simulator cleanup ({e})"
                break
            print(f"  · {n} elapsed including cleanup: {time.monotonic() - scenario_started:.1f} s")
    finally:
        QEMU[0].terminate()
        QEMU[0].wait()
    print("\n=== Summary")
    for n, r in results.items():
        print(f"  {n:8s} {r}")
    print(f"  Total elapsed including boot and cleanup: {time.monotonic() - started:.1f} s")
    if Stats.web_lat:
        print(f"  web API latency: max {max(Stats.web_lat) * 1000:.0f} ms, mean {np.mean(Stats.web_lat) * 1000:.0f} ms")
        print(f"  SOAP latency: max {max(Stats.soap_lat) * 1000:.0f} ms, mean {np.mean(Stats.soap_lat) * 1000:.0f} ms")
    sys.exit(0 if all(r == "PASS" for r in results.values()) else 1)


if __name__ == "__main__":
    main()
