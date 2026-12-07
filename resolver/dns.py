#!/usr/bin/env python3
"""Health-aware DNS resolver for the meta-proxy network.
Hijacks the 6 metadata hostnames -> primary/backup meta-tronome (transparent 443),
failing over primary->backup, and only falling back to the real upstream (direct)
when BOTH are down. Non-metadata queries are forwarded to Docker's embedded DNS (127.0.0.11).

Serves a /health HTTP endpoint on 127.0.0.1:8090 (HEALTH_PORT) so it satisfies the
image's HEALTHCHECK (which probes the app's /health on 8090). The DNS server itself
is UDP 53; the HTTP endpoint is only for the container healthcheck.
"""
import os
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_IP = os.environ.get("BIND_IP", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("BIND_PORT", "53"))
UPSTREAM = os.environ.get("UPSTREAM", "127.0.0.11")
PRIMARY_IP = os.environ.get("PRIMARY_IP", "").strip()
BACKUP_IP = os.environ.get("BACKUP_IP", "").strip()
TRANSPARENT_PORT = int(os.environ.get("TRANSPARENT_PORT", "443"))
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "8090"))
META_HOSTS = {
    h.strip().lower().rstrip(".")
    for h in os.environ.get(
        "META_HOSTS", "musicbrainz.org,api.discogs.com,api.acoustid.org,itunes.apple.com,lrclib.net,api.shazam.com"
    ).split(",")
    if h.strip()
}

_health_lock = threading.Lock()
_health_cache = {}  # ip -> (up, monotonic_ts)

def proxy_up(ip, timeout=0.3, cache_ttl=1.0):
    if not ip:
        return False
    now = time.monotonic()
    with _health_lock:
        up, ts = _health_cache.get(ip, (False, 0))
        if now - ts < cache_ttl:
            return up
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((ip, TRANSPARENT_PORT))
        s.close()
        up = True
    except OSError:
        up = False
    with _health_lock:
        _health_cache[ip] = (up, now)
    return up

def parse_qname(data, off):
    labels = []
    while True:
        l = data[off]
        if l == 0:
            off += 1
            break
        if l & 0xC0 == 0xC0:
            off += 2
            break
        labels.append(data[off+1:off+1+l].decode("ascii", "replace"))
        off += 1 + l
    return ".".join(labels).lower(), off

def serve(data, addr, sock):
    try:
        if len(data) < 12:
            return
        qid, flags, qd, _, _, _ = struct.unpack("!HHHHHH", data[:12])
        if qd < 1:
            return
        off = 12
        qname, off = parse_qname(data, off)
        if off + 4 > len(data):
            return
        qtype, _qclass = struct.unpack("!HH", data[off:off+4])
        off += 4
        question = data[12:off]
        rd = flags & 0x0100
        qname = qname.rstrip(".")

        if qname in META_HOSTS and qtype == 1:  # A
            if proxy_up(PRIMARY_IP):
                ip = PRIMARY_IP
            elif proxy_up(BACKUP_IP):
                ip = BACKUP_IP
            else:
                ip = None
            if ip:
                answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton(ip)
                header = struct.pack("!HHHHHH", qid, 0x8400 | rd, 1, 1, 0, 0)
                sock.sendto(header + question + answer, addr)
                return
            # both proxies down -> fall through to forward (real IPs => direct)
        elif qname in META_HOSTS and qtype == 28:  # AAAA -> NODATA (force A -> proxy)
            header = struct.pack("!HHHHHH", qid, 0x8400 | rd, 1, 0, 0, 0)
            sock.sendto(header + question, addr)
            return

        # forward to upstream (non-metadata, or metadata both-down A)
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.settimeout(3)
        try:
            u.sendto(data, (UPSTREAM, 53))
            resp, _ = u.recvfrom(4096)
            sock.sendto(resp, addr)
        except TimeoutError:
            header = struct.pack("!HHHHHH", qid, 0x8400 | rd | 0x0002, 1, 0, 0, 0)
            sock.sendto(header + question, addr)
        finally:
            u.close()
    except Exception:  # noqa: BLE001 - never let one bad query kill the handler thread
        return

class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args, **kwargs):
        pass

def start_health_server():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", HEALTH_PORT), _HealthHandler)
    except OSError as exc:
        print(f"warning: health endpoint on 127.0.0.1:{HEALTH_PORT} not started: {exc}", flush=True)
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"meta-resolver health endpoint on 127.0.0.1:{HEALTH_PORT}/health", flush=True)

def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((LISTEN_IP, LISTEN_PORT))
    print(f"meta-resolver listening {LISTEN_IP}:{LISTEN_PORT} primary={PRIMARY_IP}:{TRANSPARENT_PORT} "
          f"backup={BACKUP_IP}:{TRANSPARENT_PORT} upstream={UPSTREAM} hijack={sorted(META_HOSTS)}", flush=True)
    start_health_server()
    while True:
        data, addr = sock.recvfrom(4096)
        threading.Thread(target=serve, args=(data, addr, sock), daemon=True).start()

if __name__ == "__main__":
    main()