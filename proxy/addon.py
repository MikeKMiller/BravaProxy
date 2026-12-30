"""
BravaProxy capture addon for mitmproxy.

Run via the start scripts in the project root (they handle venv + flags).
All traffic is written to capture.db (SQLite) in the project root.
Brava-related requests are highlighted in the console.
WebSocket frames are captured separately — live cook status almost certainly
arrives over a WebSocket connection.

Three things keep DNS-redirect capture working:
  * Brava hosts are resolved over DNS-over-HTTPS, not the local DNS server,
    which points them back at this machine.
  * With LINK_SERVER=host:port, devicenet.brava.com goes to our own device link
    (server/link.py) instead of Brava's, which has shut down.
  * If a client keeps rejecting our certificate, its connections to that host
    are tunnelled untouched so the oven keeps working. Both outcomes are stored
    in tls_events; see `python proxy/viewer.py tls`.
"""

import asyncio
import ipaddress
import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from mitmproxy import ctx, http, tls
from mitmproxy.proxy import server_hooks

DB_PATH = Path(__file__).parent.parent / "capture.db"

# Seed list — will grow automatically as we see new domains
BRAVA_KEYWORDS = ["brava"]

DOH_URLS = [
    "https://cloudflare-dns.com/dns-query",
    "https://dns.google/resolve",
    "https://1.1.1.1/dns-query",  # in case a blocklist drops the DoH hostnames
]
DNS_TTL = 60  # Brava's records use a 60s TTL and do rotate

# Rejected handshakes (with no success) before we stop intercepting a client+host
TLS_FAILURE_LIMIT = 3

LINK_HOST = "devicenet.brava.com"
LINK_SERVER = os.environ.get("LINK_SERVER", "")


def resolve_public(host: str) -> str:
    """Look up an A record without using this machine's DNS server."""
    last_error = None
    for base in DOH_URLS:
        req = urllib.request.Request(f"{base}?name={host}&type=A",
                                     headers={"accept": "application/dns-json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                for answer in json.load(r).get("Answer", []):
                    if answer["type"] == 1:
                        return answer["data"]
            last_error = "no A record"
        except (OSError, ValueError) as e:
            last_error = e
    raise LookupError(f"cannot resolve {host}: {last_error}")


class BravaCapture:
    def __init__(self):
        self.db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self._init_db()
        self._dns: dict[str, tuple[float, str]] = {}
        self._tls_failures: dict[tuple[str, str], int] = {}
        self._tls_ok: set[tuple[str, str]] = set()
        ctx.log.info(f"BravaProxy: writing captures to {DB_PATH}")

    def _init_db(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS captures (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           TEXT    NOT NULL,
                host         TEXT    NOT NULL,
                method       TEXT    NOT NULL,
                url          TEXT    NOT NULL,
                status       INTEGER,
                req_headers  TEXT,
                req_body     BLOB,
                res_headers  TEXT,
                res_body     BLOB,
                content_type TEXT,
                is_brava     INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS ws_frames (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                ts        TEXT    NOT NULL,
                host      TEXT    NOT NULL,
                url       TEXT    NOT NULL,
                direction TEXT    NOT NULL,  -- 'client' or 'server'
                content   BLOB,
                is_brava  INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS domains (
                domain        TEXT PRIMARY KEY,
                first_seen    TEXT,
                request_count INTEGER DEFAULT 1,
                is_brava      INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS tls_events (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                ts      TEXT NOT NULL,
                client  TEXT NOT NULL,
                sni     TEXT NOT NULL,
                event   TEXT NOT NULL,  -- 'intercepted', 'rejected' or 'passthrough'
                detail  TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_captures_host     ON captures(host);
            CREATE INDEX IF NOT EXISTS idx_captures_is_brava ON captures(is_brava);
            CREATE INDEX IF NOT EXISTS idx_captures_ts       ON captures(ts);
            CREATE INDEX IF NOT EXISTS idx_ws_host           ON ws_frames(host);
            CREATE INDEX IF NOT EXISTS idx_ws_is_brava       ON ws_frames(is_brava);
        """)
        self.db.commit()

    def _is_brava(self, host: str) -> bool:
        h = host.lower()
        return any(kw in h for kw in BRAVA_KEYWORDS)

    def _track_domain(self, host: str, ts: str, is_brava: bool):
        self.db.execute("""
            INSERT INTO domains (domain, first_seen, is_brava)
                VALUES (?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                request_count = request_count + 1
        """, (host, ts, 1 if is_brava else 0))

    # ── Upstream DNS ──────────────────────────────────────────────────────────

    async def server_connect(self, data: server_hooks.ServerConnectionHookData):
        host, port = data.server.address[:2]
        if not self._is_brava(host):
            return
        try:
            ipaddress.ip_address(host)
            return
        except ValueError:
            pass
        cached = self._dns.get(host)
        if not cached or time.monotonic() - cached[0] > DNS_TTL:
            try:
                cached = (time.monotonic(), await asyncio.to_thread(resolve_public, host))
                self._dns[host] = cached
            except LookupError as e:
                if not cached:
                    # Falling back to local DNS could loop straight back to us
                    ctx.log.error(f"[BRAVA DNS] {e}")
                    data.server.error = str(e)
                    return
        data.server.address = (cached[1], port)

    # ── TLS ───────────────────────────────────────────────────────────────────

    def _tls_event(self, key: tuple[str, str], event: str, detail: str = ""):
        self.db.execute(
            "INSERT INTO tls_events (ts, client, sni, event, detail) VALUES (?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), *key, event, detail))
        self.db.commit()

    def tls_clienthello(self, data: tls.ClientHelloData):
        sni = data.client_hello.sni or ""
        key = (data.context.client.peername[0], sni)
        if not sni or self._tls_failures.get(key, 0) < TLS_FAILURE_LIMIT:
            return
        if data.context.server.address is None:  # DNS-redirected, not via CONNECT
            data.context.server.address = (sni, 443)
        data.ignore_connection = True
        self._tls_event(key, "passthrough")

    def tls_established_client(self, data: tls.TlsData):
        key = (data.context.client.peername[0], data.conn.sni or "")
        self._tls_failures.pop(key, None)
        if key not in self._tls_ok:
            self._tls_ok.add(key)
            self._tls_event(key, "intercepted")
            if self._is_brava(key[1]):
                ctx.log.info(f"[BRAVA TLS] {key[0]} ACCEPTED our certificate for {key[1]}")

    def tls_failed_client(self, data: tls.TlsData):
        key = (data.context.client.peername[0], data.conn.sni or "")
        self._tls_event(key, "rejected", data.conn.error or "")
        if key in self._tls_ok:
            return
        self._tls_failures[key] = n = self._tls_failures.get(key, 0) + 1
        ctx.log.warn(f"[TLS] {key[0]} rejected our certificate for {key[1] or '(no SNI)'}"
                     f" ({n}x): {data.conn.error}")
        if n == TLS_FAILURE_LIMIT:
            ctx.log.warn(f"[TLS] passing {key[1]} through unread for {key[0]} until restart")

    # ── Our own device link ───────────────────────────────────────────────────

    def request(self, flow: http.HTTPFlow):
        if LINK_SERVER and flow.request.pretty_host == LINK_HOST:
            host, _, port = LINK_SERVER.rpartition(":")
            original = flow.request.host_header
            flow.request.scheme, flow.request.host, flow.request.port = "http", host, int(port)
            flow.request.host_header = original

    # ── HTTP ──────────────────────────────────────────────────────────────────

    def response(self, flow: http.HTTPFlow):
        host = flow.request.pretty_host
        is_brava = self._is_brava(host)
        ts = datetime.now(timezone.utc).isoformat()

        self._track_domain(host, ts, is_brava)

        if is_brava:
            ct = flow.response.headers.get("content-type", "")
            size = len(flow.response.content)
            ctx.log.info(
                f"[BRAVA HTTP] {flow.request.method:6s} {flow.response.status_code} "
                f"{flow.request.pretty_url}  [{ct}  {size}B]"
            )

        self.db.execute("""
            INSERT INTO captures
                (ts, host, method, url, status,
                 req_headers, req_body,
                 res_headers, res_body,
                 content_type, is_brava)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            ts,
            host,
            flow.request.method,
            flow.request.pretty_url,
            flow.response.status_code,
            json.dumps(dict(flow.request.headers)),
            flow.request.get_content(),
            json.dumps(dict(flow.response.headers)),
            flow.response.get_content(),
            flow.response.headers.get("content-type", ""),
            1 if is_brava else 0,
        ))
        self.db.commit()

    # ── WebSocket ─────────────────────────────────────────────────────────────

    def websocket_start(self, flow: http.HTTPFlow):
        host = flow.request.pretty_host
        is_brava = self._is_brava(host)
        if is_brava:
            ctx.log.info(f"[BRAVA WS ] OPEN  {flow.request.pretty_url}")

    def websocket_message(self, flow: http.HTTPFlow):
        host = flow.request.pretty_host
        is_brava = self._is_brava(host)
        ts = datetime.now(timezone.utc).isoformat()
        msg = flow.websocket.messages[-1]
        direction = "client" if msg.from_client else "server"

        self._track_domain(host, ts, is_brava)

        if is_brava:
            preview = _ws_preview(msg.content)
            ctx.log.info(f"[BRAVA WS ] {direction.upper():6s}  {flow.request.pretty_url}  {preview}")

        self.db.execute("""
            INSERT INTO ws_frames (ts, host, url, direction, content, is_brava)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            ts,
            host,
            flow.request.pretty_url,
            direction,
            msg.content,
            1 if is_brava else 0,
        ))
        self.db.commit()

    def websocket_end(self, flow: http.HTTPFlow):
        host = flow.request.pretty_host
        if self._is_brava(host):
            ctx.log.info(f"[BRAVA WS ] CLOSE {flow.request.pretty_url}")


def _ws_preview(content: bytes | str, max_len: int = 120) -> str:
    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8")
        except Exception:
            return f"<binary {len(content)}B>"
    try:
        parsed = json.loads(content)
        text = json.dumps(parsed)
    except Exception:
        text = content
    return text[:max_len] + ("…" if len(text) > max_len else "")


addons = [BravaCapture()]
