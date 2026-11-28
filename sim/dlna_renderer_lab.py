#!/usr/bin/env python3
"""Advertise independent DLNA test renderers and log a real control point's actions."""

import argparse
import hashlib
import http.client
import http.server
import logging
import queue
import re
import socket
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, quoteattr

SSDP = ("239.255.255.250", 1900)
AVT = "urn:schemas-upnp-org:service:AVTransport:"
DEVICE = "urn:schemas-upnp-org:device:MediaRenderer:1"
SERVICES = ("AVTransport", "RenderingControl", "ConnectionManager")
VARIANTS = ((0, 1), (0, 3), (1, 1), (1, 3), (0, 2), (1, 2))
OTHER_SERVICES = {name: f"urn:schemas-upnp-org:service:{name}:1" for name in SERVICES[1:]}
SINK = "http-get:*:audio/mpeg:*,http-get:*:audio/flac:*,http-get:*:audio/x-flac:*,http-get:*:audio/mp4:*,http-get:*:audio/wav:*,http-get:*:audio/*:*"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
# (in arguments, out arguments), with state variable names where they differ.
AV_ACTIONS = {
    "SetAVTransportURI": ("CurrentURI=AVTransportURI CurrentURIMetaData=AVTransportURIMetaData", ""),
    "SetNextAVTransportURI": ("NextURI=NextAVTransportURI NextURIMetaData=NextAVTransportURIMetaData", ""),
    "GetMediaInfo": ("", "NrTracks=NumberOfTracks MediaDuration=CurrentMediaDuration CurrentURI=AVTransportURI "
                       "CurrentURIMetaData=AVTransportURIMetaData NextURI=NextAVTransportURI "
                       "NextURIMetaData=NextAVTransportURIMetaData PlayMedium=PlaybackStorageMedium "
                       "RecordMedium=RecordStorageMedium WriteStatus=RecordMediumWriteStatus"),
    "GetTransportInfo": ("", "CurrentTransportState=TransportState CurrentTransportStatus=TransportStatus CurrentSpeed=TransportPlaySpeed"),
    "GetPositionInfo": ("", "Track=CurrentTrack TrackDuration=CurrentTrackDuration TrackMetaData=CurrentTrackMetaData "
                          "TrackURI=CurrentTrackURI RelTime=RelativeTimePosition AbsTime=AbsoluteTimePosition "
                          "RelCount=RelativeCounterPosition AbsCount=AbsoluteCounterPosition"),
    "GetCurrentTransportActions": ("", "Actions=CurrentTransportActions"),
    "GetTransportSettings": ("", "PlayMode=CurrentPlayMode RecQualityMode=CurrentRecordQualityMode"),
    "GetDeviceCapabilities": ("", "PlayMedia=PossiblePlaybackStorageMedia RecMedia=PossibleRecordStorageMedia "
                                  "RecQualityModes=PossibleRecordQualityModes"),
    "Play": ("Speed=TransportPlaySpeed", ""), "Pause": ("", ""), "Stop": ("", ""),
    "Seek": ("Unit=A_ARG_TYPE_SeekMode Target=A_ARG_TYPE_SeekTarget", ""), "Next": ("", ""), "Previous": ("", ""),
}
RC_ACTIONS = {
    "GetVolume": ("Channel=A_ARG_TYPE_Channel", "CurrentVolume=Volume"),
    "SetVolume": ("Channel=A_ARG_TYPE_Channel DesiredVolume=Volume", ""),
    "GetMute": ("Channel=A_ARG_TYPE_Channel", "CurrentMute=Mute"),
    "SetMute": ("Channel=A_ARG_TYPE_Channel DesiredMute=Mute", ""),
}
CM_ACTIONS = {
    "GetProtocolInfo": ("", "Source=SourceProtocolInfo Sink=SinkProtocolInfo"),
    "GetCurrentConnectionIDs": ("", "ConnectionIDs=CurrentConnectionIDs"),
    "GetCurrentConnectionInfo": ("ConnectionID=A_ARG_TYPE_ConnectionID",
        "RcsID=A_ARG_TYPE_RcsID AVTransportID=A_ARG_TYPE_AVTransportID ProtocolInfo=A_ARG_TYPE_ProtocolInfo "
        "PeerConnectionManager=A_ARG_TYPE_ConnectionManager PeerConnectionID=A_ARG_TYPE_ConnectionID "
        "Direction=A_ARG_TYPE_Direction Status=A_ARG_TYPE_ConnectionStatus"),
}


def tags(values):
    return "".join(f"<{key}>{escape(str(value))}</{key}>" for key, value in values.items())


def hms(seconds):
    hours, seconds = divmod(int(seconds), 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class Renderer:
    def __init__(self, host, port, minor, version, seconds):
        self.key = f"u1{minor}-avt{version}"
        self.name = f"DLNA Lab 1.{minor} AVT{version}"
        self.minor, self.version, self.seconds = minor, version, seconds
        self.location = f"http://{host}:{port}/{self.key}"
        self.udn = "uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, self.location))
        self.services = {"AVTransport": AVT + str(version), **OTHER_SERVICES}
        self.server = f"macOS/1.0 UPnP/1.{minor} DLNALab/1.0"
        self.boot_id = int(time.time())
        self.config_id = 100 + minor * 10 + version
        self.config = f' configId="{self.config_id}"' if minor else ""
        self.spec = f"<specVersion><major>1</major><minor>{minor}</minor></specVersion>"
        self.state, self.uri, self.metadata = "NO_MEDIA_PRESENT", "", ""
        self.next_uri, self.next_metadata = "", ""
        self.position = 0.0
        self.started = None
        self.finished = False
        self.volume, self.mute = 50, 0
        self.lock = threading.RLock()
        self.subs = {}
        self.actions = {"AVTransport": dict(AV_ACTIONS), "RenderingControl": RC_ACTIONS, "ConnectionManager": CM_ACTIONS}
        if version >= 2:
            self.actions["AVTransport"]["GetMediaInfo_Ext"] = ("", "CurrentType=CurrentMediaCategory " + AV_ACTIONS["GetMediaInfo"][1])

    def log(self, message, *args):
        logging.info("[%s] " + message, self.key, *args)

    def description(self):
        services = "".join(
            f"<service><serviceType>{kind}</serviceType><serviceId>urn:upnp-org:serviceId:{name}</serviceId>"
            f"<SCPDURL>/{self.key}/{name}.xml</SCPDURL><controlURL>/{self.key}/{name}/control</controlURL>"
            f"<eventSubURL>/{self.key}/{name}/event</eventSubURL></service>"
            for name, kind in self.services.items()
        )
        return (f'<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0"{self.config}>'
                f"{self.spec}<device><deviceType>{DEVICE}</deviceType><friendlyName>{self.name}</friendlyName>"
                f"<manufacturer>DLNA Lab</manufacturer><modelName>Audio Renderer</modelName><UDN>{self.udn}</UDN>"
                f"<dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC><serviceList>{services}</serviceList></device></root>")

    def scpd(self, service):
        evented = {"SourceProtocolInfo", "SinkProtocolInfo", "CurrentConnectionIDs"} if service == "ConnectionManager" else {"LastChange"}
        variables = set(evented)
        actions = []
        for action, (incoming, outgoing) in self.actions[service].items():
            if service != "ConnectionManager":
                incoming = "InstanceID=A_ARG_TYPE_InstanceID " + incoming
            args = []
            for direction, names in (("in", incoming), ("out", outgoing)):
                for item in names.split():
                    name, _, variable = item.partition("=")
                    variable = variable or name
                    variables.add(variable)
                    args.append(f"<argument><name>{name}</name><direction>{direction}</direction>"
                                f"<relatedStateVariable>{variable}</relatedStateVariable></argument>")
            arguments = f"<argumentList>{''.join(args)}</argumentList>" if args else ""
            actions.append(f"<action><name>{action}</name>{arguments}</action>")
        types = {"A_ARG_TYPE_InstanceID": "ui4", "Volume": "ui2", "Mute": "boolean",
                 "CurrentTrack": "ui4", "NumberOfTracks": "ui4", "RelativeCounterPosition": "i4", "AbsoluteCounterPosition": "i4",
                 "A_ARG_TYPE_ConnectionID": "i4", "A_ARG_TYPE_AVTransportID": "i4", "A_ARG_TYPE_RcsID": "i4"}
        variables_xml = "".join(
            f'<stateVariable sendEvents="{"yes" if name in evented else "no"}"><name>{name}</name>'
            f"<dataType>{types.get(name, 'string')}</dataType></stateVariable>" for name in sorted(variables)
        )
        return (f'<scpd xmlns="urn:schemas-upnp-org:service-1-0"{self.config}>{self.spec}'
                f"<actionList>{''.join(actions)}</actionList><serviceStateTable>{variables_xml}</serviceStateTable></scpd>")

    def elapsed(self):
        return min(self.seconds, self.position + (time.monotonic() - self.started if self.started else 0))

    def set_track(self, uri, metadata):
        self.uri, self.metadata = uri, metadata
        self.position, self.started, self.finished = 0, None, False
        self.state = "STOPPED" if uri else "NO_MEDIA_PRESENT"

    def finish(self):
        with self.lock:
            if self.state != "PLAYING" or self.elapsed() < self.seconds:
                return
            if self.next_uri:
                self.set_track(self.next_uri, self.next_metadata)
                self.next_uri, self.next_metadata = "", ""
                self.state, self.started = "PLAYING", time.monotonic()
                self.log("END reached; automatically consumed NextURI")
            else:
                self.position, self.started, self.finished = self.seconds, None, True
                self.state = "STOPPED"
                self.log("END reached; state=STOPPED")
            self.notify("AVTransport")

    def values(self):
        return {
            "TransportState": self.state, "TransportStatus": "OK", "TransportPlaySpeed": "1",
            "AVTransportURI": self.uri, "AVTransportURIMetaData": self.metadata, "CurrentTrackURI": self.uri,
            "CurrentTrackMetaData": self.metadata, "NextAVTransportURI": self.next_uri, "NextAVTransportURIMetaData": self.next_metadata,
            "CurrentTrack": int(bool(self.uri)), "NumberOfTracks": int(bool(self.uri)),
            "CurrentTrackDuration": hms(self.seconds if self.uri else 0), "CurrentMediaDuration": hms(self.seconds if self.uri else 0),
            "CurrentTransportActions": "Play,Stop,Pause,Seek" if self.uri else "",
            "CurrentPlayMode": "NORMAL", "CurrentRecordQualityMode": "NOT_IMPLEMENTED",
            "PlaybackStorageMedium": "NETWORK" if self.uri else "NONE",
        }

    def call(self, service, action, fields):
        with self.lock:
            if action not in self.actions[service]:
                return None
            if service == "AVTransport":
                if action == "SetAVTransportURI":
                    self.next_uri, self.next_metadata = "", ""
                    self.set_track(fields.get("CurrentURI", ""), fields.get("CurrentURIMetaData", ""))
                    self.notify(service)
                elif action == "SetNextAVTransportURI":
                    self.next_uri, self.next_metadata = fields.get("NextURI", ""), fields.get("NextURIMetaData", "")
                    self.notify(service)
                elif action == "Play" and self.finished:
                    self.log("Play after END; waiting for a new CurrentURI")
                elif action == "Play" and self.uri and self.state != "PLAYING":
                    self.state, self.started = "PLAYING", time.monotonic()
                    self.notify(service)
                elif action == "Pause" and self.state == "PLAYING":
                    self.position, self.started, self.state = self.elapsed(), None, "PAUSED_PLAYBACK"
                    self.notify(service)
                elif action == "Stop":
                    self.position, self.started = self.elapsed(), None
                    self.state = "STOPPED" if self.uri else "NO_MEDIA_PRESENT"
                    self.notify(service)
                elif action == "Seek" and self.uri:
                    try:
                        h, m, s = fields["Target"].split(":")
                        self.position = min(self.seconds, int(h) * 3600 + int(m) * 60 + float(s))
                        self.started = time.monotonic() if self.state == "PLAYING" else None
                    except (KeyError, ValueError):
                        pass
                values = self.values()
                values.update(CurrentMediaCategory="TRACK_AWARE" if self.uri else "NO_MEDIA",
                              RecordStorageMedium="NOT_IMPLEMENTED", RecordMediumWriteStatus="NOT_IMPLEMENTED",
                              RelativeTimePosition=hms(self.elapsed()), AbsoluteTimePosition=hms(self.elapsed()),
                              RelativeCounterPosition=2147483647, AbsoluteCounterPosition=2147483647,
                              PossiblePlaybackStorageMedia="NETWORK", PossibleRecordStorageMedia="NOT_IMPLEMENTED",
                              PossibleRecordQualityModes="NOT_IMPLEMENTED")
            elif service == "RenderingControl":
                if action == "SetVolume":
                    self.volume = fields.get("DesiredVolume", self.volume)
                    self.notify(service)
                if action == "SetMute":
                    self.mute = fields.get("DesiredMute", self.mute)
                    self.notify(service)
                values = {"Volume": self.volume, "Mute": self.mute}
            else:
                values = dict(SourceProtocolInfo="", SinkProtocolInfo=SINK, CurrentConnectionIDs="0",
                              A_ARG_TYPE_RcsID=0, A_ARG_TYPE_AVTransportID=0, A_ARG_TYPE_ProtocolInfo="",
                              A_ARG_TYPE_ConnectionManager="", A_ARG_TYPE_ConnectionID=-1,
                              A_ARG_TYPE_Direction="Input", A_ARG_TYPE_ConnectionStatus="OK")
            output = {}
            for item in self.actions[service][action][1].split():
                key, _, variable = item.partition("=")
                output[key] = values[variable or key]
            return output

    def notify(self, service, only=None):
        if service == "ConnectionManager":
            inner = "".join(f"<e:property>{tags({key: value})}</e:property>" for key, value in {
                "SourceProtocolInfo": "", "SinkProtocolInfo": SINK, "CurrentConnectionIDs": "0",
            }.items())
        else:
            if service == "AVTransport":
                namespace = "AVT"
                values = "".join(f"<{key} val={quoteattr(str(value))}/>" for key, value in self.values().items())
            else:
                namespace = "RCS"
                values = f'<Volume channel="Master" val="{self.volume}"/><Mute channel="Master" val="{self.mute}"/>'
            change = f'<Event xmlns="urn:schemas-upnp-org:metadata-1-0/{namespace}/"><InstanceID val="0">{values}</InstanceID></Event>'
            inner = f"<e:property>{tags({'LastChange': change})}</e:property>"
        body = f'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">{inner}</e:propertyset>'.encode()
        for sid, sub in list(self.subs.items()):
            if sub["expiry"] <= time.monotonic():
                del self.subs[sid]
            elif sub["service"] == service and (only is None or only == sid):
                seq = sub["seq"]
                sub["seq"] = seq % 4294967295 + 1
                NOTIFICATIONS.put((self, sid, seq, sub["callback"], service, self.state, body))


NOTIFICATIONS = queue.Queue()


def send_notifications():
    while True:
        renderer, sid, seq, callback, service, state, body = NOTIFICATIONS.get()
        connection = http.client.HTTPConnection(callback.hostname, callback.port or 80, timeout=2)
        try:
            path = callback.path or "/"
            if callback.query:
                path += "?" + callback.query
            connection.request("NOTIFY", path, body, {"Content-Type": 'text/xml; charset="utf-8"',
                "NT": "upnp:event", "NTS": "upnp:propchange", "SID": sid, "SEQ": str(seq)})
            response = connection.getresponse()
            renderer.log("NOTIFY %s state=%s SEQ=%d to %s -> HTTP %d", service, state, seq, callback.hostname, response.status)
        except OSError as error:
            renderer.log("NOTIFY %s state=%s SEQ=%d to %s -> %s", service, state, seq, callback.hostname, error)
        finally:
            connection.close()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def endpoint(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        return self.server.renderers.get(parts[0]), parts[1:]

    def version_string(self):
        renderer, _ = self.endpoint()
        return renderer.server if renderer else super().version_string()

    def reply(self, status, body="", headers=None):
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        if payload:
            self.send_header("Content-Type", 'text/xml; charset="utf-8"')
        for header, value in (headers or {}).items():
            self.send_header(header, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        renderer, path = self.endpoint()
        if renderer and path == ["description.xml"]:
            renderer.log("GET description from %s UA=%s", self.client_address[0], self.headers.get("User-Agent", ""))
            self.reply(200, renderer.description())
        elif renderer and len(path) == 1 and path[0].endswith(".xml") and path[0][:-4] in SERVICES:
            service = path[0][:-4]
            renderer.log("GET SCPD %s from %s", service, self.client_address[0])
            self.reply(200, renderer.scpd(service))
        else:
            self.reply(404)

    def do_POST(self):
        renderer, path = self.endpoint()
        if not renderer or len(path) != 2 or path[0] not in SERVICES or path[1] != "control":
            self.reply(404)
            return
        service = path[0]
        header = self.headers.get("SOAPACTION", "").strip('"')
        kind, _, action = header.partition("#")
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 128 * 1024:
                raise ValueError
            root = ET.fromstring(self.rfile.read(length))
            command = root.find(f"{{{SOAP}}}Body")[0]
            fields = {child.tag.rsplit("}", 1)[-1]: child.text or "" for child in command}
        except (ValueError, ET.ParseError, TypeError, IndexError):
            self.reply(400)
            return
        with renderer.lock:
            detail = []
            for key in ("CurrentURI", "NextURI"):
                if key in fields:
                    uri = fields[key]
                    fingerprint = hashlib.sha256(uri.encode()).hexdigest()[:10] if uri else "-"
                    detail.append(f"{key} host={urlsplit(uri).hostname} id={fingerprint}")
            for key in ("CurrentURIMetaData", "NextURIMetaData"):
                if fields.get(key):
                    try:
                        title = ET.fromstring(fields[key]).findtext(".//{*}title")
                    except ET.ParseError:
                        title = None
                    if title:
                        detail.append(f"title={title!r}")
            if "Target" in fields:
                detail.append(f"{fields.get('Unit')}={fields['Target']}")
            renderer.log("SOAP from %s %s state=%s %s", self.client_address[0], header, renderer.state, " ".join(detail))
            allowed = kind == renderer.services[service] or (
                service == "AVTransport" and kind in {AVT + str(n) for n in range(1, renderer.version)}
            )
            result = renderer.call(service, action, fields) if allowed else None
        if result is None:
            response = ('<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring><detail>'
                        '<UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>401</errorCode>'
                        '<errorDescription>Invalid Action</errorDescription></UPnPError></detail></s:Fault>')
        else:
            response = f'<u:{action}Response xmlns:u="{kind}">{tags(result)}</u:{action}Response>'
        self.reply(500 if result is None else 200, f'<s:Envelope xmlns:s="{SOAP}"><s:Body>{response}</s:Body></s:Envelope>')

    def subscription(self, cancel=False):
        renderer, path = self.endpoint()
        if not renderer or len(path) != 2 or path[0] not in SERVICES or path[1] != "event":
            self.reply(404)
            return
        sid = self.headers.get("SID")
        with renderer.lock:
            sub = renderer.subs.get(sid)
            if cancel or sid:
                if not sub or sub["service"] != path[0]:
                    self.reply(412)
                elif cancel:
                    del renderer.subs[sid]
                    self.reply(200)
                else:
                    sub["expiry"] = time.monotonic() + 1800
                    self.reply(200, headers={"SID": sid, "TIMEOUT": "Second-1800"})
                return
            callback = urlsplit(self.headers.get("CALLBACK", "").strip("<>"))
            if callback.scheme != "http" or callback.hostname != self.client_address[0]:
                self.reply(412)
                return
            sid = "uuid:" + str(uuid.uuid4())
            renderer.subs[sid] = dict(callback=callback, service=path[0], seq=0, expiry=time.monotonic() + 1800)
            self.reply(200, headers={"SID": sid, "TIMEOUT": "Second-1800"})
            renderer.log("SUBSCRIBE %s from %s SID=%s", path[0], self.client_address[0], sid)
            renderer.notify(path[0], only=sid)

    def do_SUBSCRIBE(self):
        self.subscription()

    def do_UNSUBSCRIBE(self):
        self.subscription(cancel=True)


def discovery(sock, renderers):
    def send(renderer, target, address=SSDP):
        notify = address == SSDP
        usn = renderer.udn if target == renderer.udn else f"{renderer.udn}::{target}"
        common = (f"CACHE-CONTROL: max-age=1800\r\nLOCATION: {renderer.location}/description.xml\r\n"
                  f"SERVER: {renderer.server}\r\nUSN: {usn}\r\n")
        if renderer.minor:
            common += f"BOOTID.UPNP.ORG: {renderer.boot_id}\r\nCONFIGID.UPNP.ORG: {renderer.config_id}\r\n"
        lead = (f"NOTIFY * HTTP/1.1\r\nHOST: {SSDP[0]}:{SSDP[1]}\r\nNT: {target}\r\nNTS: ssdp:alive\r\n" if notify else
                f"HTTP/1.1 200 OK\r\nST: {target}\r\nEXT:\r\n")
        sock.sendto((lead + common + "\r\n").encode(), address)

    targets = {renderer: ("upnp:rootdevice", renderer.udn, DEVICE, *renderer.services.values()) for renderer in renderers}
    announce_at = 0
    while True:
        now = time.monotonic()
        if now >= announce_at:
            for renderer, kinds in targets.items():
                for target in kinds:
                    send(renderer, target)
            announce_at = now + 30
        try:
            data, address = sock.recvfrom(4096)
        except socket.timeout:
            continue
        message = data.decode(errors="replace")
        match = re.search(r"(?im)^ST:\s*([^\r\n]+)", message)
        if not message.startswith("M-SEARCH ") or not match:
            continue
        st = match[1].strip()
        reply_count = 0
        for renderer, kinds in targets.items():
            if st == "ssdp:all":
                response_types = kinds
            elif st in kinds or st in {AVT + str(n) for n in range(1, renderer.version)}:
                response_types = (st,)
            else:
                response_types = ()
            for target in response_types:
                send(renderer, target, address)
                reply_count += 1
        agent = re.search(r"(?im)^USER-AGENT:[ \t]*([^\r\n]+)", message)
        logging.info("SSDP %s ST=%s UA=%s -> %d replies", address[0], st,
                     agent[1].strip() if agent else "", reply_count)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Mac's LAN IPv4 address")
    parser.add_argument("--port", type=int, default=19153)
    parser.add_argument("--seconds", type=int, default=15, help="seconds of simulated playback per track")
    parser.add_argument("--variant", choices=tuple(f"u1{minor}-avt{version}" for minor, version in VARIANTS),
                        help="publish only one variant")
    args = parser.parse_args()
    if args.seconds < 2:
        parser.error("--seconds must be at least 2")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    renderers = [Renderer(args.host, args.port + index, minor, version, args.seconds)
                 for index, (minor, version) in enumerate(VARIANTS)
                 if args.variant is None or args.variant == f"u1{minor}-avt{version}"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", SSDP[1]))
        interface = socket.inet_aton(args.host)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(SSDP[0]) + interface)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, interface)
        sock.settimeout(0.5)
        for renderer in renderers:
            server = http.server.ThreadingHTTPServer((args.host, urlsplit(renderer.location).port), Handler)
            server.renderers = {renderer.key: renderer}
            threading.Thread(target=server.serve_forever, daemon=True).start()
        threading.Thread(target=send_notifications, daemon=True).start()
        worker = threading.Thread(target=discovery, args=(sock, renderers), daemon=True)
        worker.start()
        for renderer in renderers:
            renderer.log("ready as %s at %s/description.xml; virtual playback %ds", renderer.name, renderer.location, args.seconds)
        while worker.is_alive():
            for renderer in renderers:
                renderer.finish()
            time.sleep(0.1)
        raise SystemExit("SSDP worker exited")


if __name__ == "__main__":
    main()
