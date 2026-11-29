#!/usr/bin/env python3
"""Live-device audio regression. Replays/seeks CURRENT media; never flashes firmware.

Example: python3 sim/test_device_audio.py --board http://192.168.31.106 \
  --restart --seek 90 --seek 180 --observe 30 --output /tmp/device-audio.json
Requires a currently cast, unexpired URL. Leave the amplifier connected for listening.
QEMU cannot verify the hardware interrupt deadline: run this on the real board.
"""
import argparse
import html
import json
from pathlib import Path
import subprocess
import time
import xml.etree.ElementTree as ET


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--board', required=True)
    p.add_argument('--restart', action='store_true', help='explicitly replay current media from the start')
    p.add_argument('--seek', type=float, action='append', default=[])
    p.add_argument('--observe', type=float, default=30)
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    assert args.restart or args.seek, 'select --restart and/or --seek'
    assert args.observe >= 10, 'observe at least ten seconds after each operation'
    base = args.board.rstrip('/')
    results = []

    def request(url, body=None, headers=()):
        cmd = ['curl', '--noproxy', '*', '--http1.1', '--fail', '-sS',
               '--connect-timeout', '3', '--max-time', '6', '-H', 'Connection: close']
        for header in headers:
            cmd += ['-H', header]
        if body is not None:
            cmd += ['--data-binary', '@-']
        r = subprocess.run(cmd + [url], input=body, capture_output=True, timeout=8)
        if r.returncode:
            raise RuntimeError(f'device request failed (curl exit {r.returncode})')
        return r.stdout

    def status():
        return json.loads(request(base + '/api/ll/status'))

    def soap(action, values):
        e = ET.Element('s:Envelope', {'xmlns:s': 'http://schemas.xmlsoap.org/soap/envelope/'})
        b = ET.SubElement(e, 's:Body')
        a = ET.SubElement(b, 'u:' + action, {'xmlns:u': 'urn:schemas-upnp-org:service:AVTransport:1'})
        for k, v in values.items():
            ET.SubElement(a, k).text = str(v)
        # Current board exposes its DLNA listener on 49152.
        from urllib.parse import urlsplit
        host = urlsplit(base).hostname
        response = request(f'http://{host}:49152/AVTransport/control', ET.tostring(e),
                           ['Content-Type: text/xml; charset="utf-8"',
                            f'SOAPACTION: "urn:schemas-upnp-org:service:AVTransport:1#{action}"'])
        root = ET.fromstring(response)
        assert not any(x.tag.split('}')[-1] == 'Fault' for x in root.iter()), 'SOAP fault'
        return root

    try:
        before = status()
        assert before['source'] in ['dlna', 'none'], 'requires current DLNA media'
        operations = []
        if args.restart:
            media = soap('GetMediaInfo', {'InstanceID': 0})
            values = {x.tag.split('}')[-1]: x.text or '' for x in media.iter()}
            assert values.get('CurrentURI'), 'cast a track first'
            operations.append(('restart', values))
        operations.extend(('seek', target) for target in args.seek)
        for operation, value in operations:
            initial = status()
            rows = []
            record = {'operation': operation, 'target': value if operation == 'seek' else None,
                      'initialTitle': initial['title'], 'samples': rows, 'passed': False}
            results.append(record)
            if operation == 'restart':
                soap('SetAVTransportURI', {'InstanceID': 0, 'CurrentURI': value['CurrentURI'],
                                          'CurrentURIMetaData': value.get('CurrentURIMetaData', '')})
                soap('Play', {'InstanceID': 0, 'Speed': 1})
            else:
                assert initial['state'] == 'PLAYING', 'seek requires PLAYING'
                assert 0 <= value < initial['duration'] - args.observe - 3, 'target too near EOF'
                request(base + '/api/ll/control', f'seek:{value}'.encode())
            started = time.monotonic()
            while time.monotonic() - started < args.observe:
                d = status()
                fields = ['state', 'title', 'rate', 'bits', 'position', 'startMs', 'pcmMs',
                          'underruns', 'dmaUnderruns', 'stalls', 'missedMs', 'error',
                          'renderMaxUs', 'writeMaxUs', 'isrGapMaxUs']
                rows.append({'elapsed': round(time.monotonic() - started, 3),
                             **{k: d.get(k) for k in fields}})
                assert not d['error'], f'playback failed: {d["error"]}'
                time.sleep(1)
            last = rows[-1]
            assert last['state'] == 'PLAYING' and html.unescape(last['title']) == html.unescape(initial['title']), 'unexpected track/state change'
            for counter in ['underruns', 'dmaUnderruns', 'stalls', 'missedMs']:
                reference = initial[counter] if operation == 'seek' else 0
                assert last[counter] == reference, f'{counter} increased: {reference} -> {last[counter]}'
            if operation == 'seek':
                assert last['position'] > value + 1, 'seek did not reach target and resume'
                # Check from request time, including silent positioning, not only PLAYING.
                # The old reset bug produced ~172 ms while DMA overflow stayed at zero.
                limit = max(8000, 2 * 192 * 1000000 / last['rate'])
                gap = max(r['isrGapMaxUs'] for r in rows)
                assert 0 < gap <= limit, f'ISR gap {gap} us exceeds deadline limit {limit:.0f} us'
                record['isr_limit_us'] = limit
            record['passed'] = True
            print(f'PASS {operation}: start {last["startMs"]} ms; ISR max {last["isrGapMaxUs"]} us; DMA {last["dmaUnderruns"]}', flush=True)
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
