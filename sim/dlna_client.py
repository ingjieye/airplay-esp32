#!/usr/bin/env python3
"""Replay the observed NetEase end-of-track command sequence against a renderer."""

import argparse
import http.server
import io
import queue
import threading
import time
import urllib.request
import wave
import xml.etree.ElementTree as ET
from urllib.parse import urljoin
from xml.sax.saxutils import escape


def silent_wav(seconds):
    data = io.BytesIO()
    with wave.open(data, "wb") as audio:
        audio.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(44100 * 4 * seconds))
    return data.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--renderer", default="http://127.0.0.1:19152", help="renderer URL with its DLNA port")
    parser.add_argument("--listen", default="127.0.0.1", help="local address for media and event callbacks")
    parser.add_argument("--callback-host", default="10.0.2.2", help="address the renderer uses to reach this client")
    parser.add_argument("--soap-version", choices=("1", "2", "3"), help="override the advertised AVTransport version")
    args = parser.parse_args()
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    events = queue.Queue()
    first_requests = []
    second_requested = threading.Event()
    first = silent_wav(4)
    second = silent_wav(8)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            media = {"/first.wav": first, "/second.wav": second}.get(self.path)
            if media is None:
                self.send_error(404)
                return
            if self.path == "/first.wav":
                first_requests.append(time.monotonic())
            else:
                second_requested.set()
            print(f"HTTP media GET {self.path}", flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(media)))
            self.end_headers()
            self.wfile.write(media)

        def do_NOTIFY(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            last_change = ET.fromstring(body).find(".//LastChange")
            state = ET.fromstring(last_change.text).find(".//{*}TransportState").get("val")
            self.send_response(200)
            self.end_headers()
            print(f"NOTIFY SEQ={self.headers['SEQ']} state={state} -> HTTP 200", flush=True)
            events.put(state)

    with client.open(urljoin(args.renderer, "/description.xml"), timeout=5) as response:
        description = ET.fromstring(response.read())
        print(f"Renderer SERVER: {response.headers.get('SERVER', '(missing)')}", flush=True)
    service = next((item for item in description.findall(".//{*}service")
                    if ":AVTransport:" in item.findtext("{*}serviceType", "")), None)
    if service is None:
        raise SystemExit("Renderer did not advertise AVTransport")
    declared = service.findtext("{*}serviceType")
    service_type = declared if args.soap_version is None else declared.rsplit(":", 1)[0] + ":" + args.soap_version
    control = urljoin(args.renderer, service.findtext("{*}controlURL"))
    event_url = urljoin(args.renderer, service.findtext("{*}eventSubURL"))
    print(f"AVTransport advertised={declared} SOAP={service_type}", flush=True)

    def soap(action, **arguments):
        fields = "".join(f"<{key}>{escape(str(value))}</{key}>" for key, value in {"InstanceID": 0, **arguments}.items())
        payload = (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                   f'<s:Body><u:{action} xmlns:u="{service_type}">{fields}</u:{action}></s:Body></s:Envelope>')
        request = urllib.request.Request(control, data=payload.encode(), headers={
            "SOAPACTION": f'"{service_type}#{action}"',
            "Content-Type": 'text/xml; charset="utf-8"',
        })
        with client.open(request, timeout=8) as response:
            root = ET.fromstring(response.read())
            print(f"SOAP {action} -> HTTP {response.status}", flush=True)
        result = root.find(f".//{{{service_type}}}{action}Response")
        if result is None:
            raise RuntimeError(f"{action} response used a different service namespace")
        return {element.tag: element.text for element in result}

    def wait_state(expected):
        deadline = time.monotonic() + 15
        while True:
            try:
                state = events.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise RuntimeError(f"No NOTIFY reported {expected}") from None
            if state == expected:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"No NOTIFY reported {expected}")

    with http.server.ThreadingHTTPServer((args.listen, 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://{args.callback_host}:{server.server_port}"
        subscribe = urllib.request.Request(event_url, method="SUBSCRIBE", headers={
            "CALLBACK": f"<{base}/events>", "NT": "upnp:event", "TIMEOUT": "Second-1800",
        })
        try:
            with client.open(subscribe, timeout=5) as response:
                sid = response.headers["SID"]
                print(f"SUBSCRIBE -> HTTP {response.status}, SID={sid}", flush=True)
            try:
                if service_type.endswith((":2", ":3")):
                    media = soap("GetMediaInfo_Ext")
                    print(f"Media category: {media['CurrentType']}", flush=True)
                soap("SetAVTransportURI", CurrentURI=f"{base}/first.wav", CurrentURIMetaData="")
                soap("Play", Speed=1)
                wait_state("PLAYING")
                wait_state("STOPPED")
                first_request_count = len(first_requests)
                soap("Play", Speed=1)
                soap("Play", Speed=1)
                state = soap("GetTransportInfo")["CurrentTransportState"]
                if state != "STOPPED" or len(first_requests) != first_request_count:
                    raise RuntimeError(f"Early Play restarted the first track (state={state})")
                soap("Seek", Unit="REL_TIME", Target="00:00:00")
                soap("SetAVTransportURI", CurrentURI=f"{base}/second.wav", CurrentURIMetaData="")
                soap("Play", Speed=1)
                wait_state("PLAYING")
                if not second_requested.wait(8):
                    raise RuntimeError("Renderer did not request the second media file")
                position = soap("GetPositionInfo")
                if position["TrackURI"] != f"{base}/second.wav":
                    raise RuntimeError("Renderer did not switch to the second URI")
                soap("Stop")
                print("PASS: early Play kept the first track stopped, then the second URI started", flush=True)
            finally:
                unsubscribe = urllib.request.Request(event_url, method="UNSUBSCRIBE", headers={"SID": sid})
                with client.open(unsubscribe, timeout=5):
                    pass
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
