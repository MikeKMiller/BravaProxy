"""
Check whether the Brava oven exposes any way in.

The oven runs embedded Linux (BravaOS), so if it leaves a shell, debug or admin
port open on your network, you can likely install a certificate or change the
servers it calls on the oven itself, instead of relying on DNS redirection.

Run this from the machine on the same network as the oven (the capture PC):

    python tools/ovenscan.py              # scan BRAVA_OVEN_IP from .env, or 10.10.254.145
    python tools/ovenscan.py 10.10.254.145

It only connects and reads greetings; it changes nothing on the oven.
"""

import concurrent.futures
import os
import socket
import ssl
import sys

DEFAULT_IP = "10.10.254.145"
CONNECT_TIMEOUT = 1.5
READ_TIMEOUT = 2.0

# port -> (name, what it would mean)
PORTS = {
    22: ("ssh", "a shell: the best way in"),
    2222: ("ssh-alt", "a shell on an alternate port"),
    23: ("telnet", "an unauthenticated shell, common on ODM boards"),
    2323: ("telnet-alt", "a shell on an alternate port"),
    5555: ("adb", "Android Debug Bridge, a full shell"),
    7681: ("ttyd", "a shell in the browser"),
    80: ("http", "a web interface, maybe for service/debug"),
    8080: ("http-alt", "a web interface"),
    8000: ("http-dev", "a development or debug web server"),
    8081: ("http-alt2", "a web interface"),
    443: ("https", "a web interface over TLS"),
    8443: ("https-alt", "a web interface over TLS"),
    9222: ("devtools", "a Chrome/Qt remote debugger: full control of the UI"),
    1883: ("mqtt", "a message broker the oven may use internally"),
    8883: ("mqtt-tls", "a message broker over TLS"),
    5900: ("vnc", "remote view of the screen"),
    139: ("smb", "Windows file sharing"),
    445: ("smb", "Windows file sharing"),
    2049: ("nfs", "Unix file sharing: the filesystem over the network"),
    6000: ("x11", "the graphical display"),
    9100: ("adb-emu", "a debug port"),
    4028: ("cgminer-ish", "a JSON control port some boards expose"),
    3000: ("http-node", "a development web server"),
    5000: ("http-flask", "a development web server"),
}


def grab(ip: str, port: int) -> str:
    """A short, safe banner grab. Returns a one-line description or ''."""
    try:
        with socket.create_connection((ip, port), CONNECT_TIMEOUT) as s:
            s.settimeout(READ_TIMEOUT)
            name = PORTS.get(port, ("", ""))[0]
            if name.startswith("https") or name.endswith("tls"):
                try:
                    ctx = ssl._create_unverified_context()
                    with ctx.wrap_socket(s, server_hostname=ip) as ts:
                        cert = ts.getpeercert() or {}
                        return "TLS " + (ts.version() or "")
                except ssl.SSLError as e:
                    return f"TLS ({e.reason})"
            if name.startswith("http") or name in ("devtools", "ttyd"):
                s.sendall(b"GET / HTTP/1.0\r\nHost: oven\r\n\r\n")
                data = s.recv(256)
                line = data.decode("latin1").splitlines()[0] if data else ""
                server = next((l for l in data.decode("latin1").splitlines()
                               if l.lower().startswith("server:")), "")
                return " ".join(x for x in (line, server) if x).strip()
            # SSH/telnet and friends usually greet first
            try:
                data = s.recv(128)
                return data.decode("latin1").strip() or "(open, no banner)"
            except socket.timeout:
                return "(open, no banner)"
    except (socket.timeout, ConnectionRefusedError, OSError):
        return ""


def scan(ip: str) -> list[tuple[int, str, str, str]]:
    """Return (port, name, meaning, banner) for every open port."""
    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        for port, banner in zip(PORTS, pool.map(lambda p: grab(ip, p), PORTS)):
            if banner:
                name, meaning = PORTS[port]
                found.append((port, name, meaning, banner))
    return sorted(found)


def main(argv: list[str]) -> int:
    ip = argv[1] if len(argv) > 1 else os.environ.get("BRAVA_OVEN_IP") or DEFAULT_IP
    print(f"Scanning {ip} for a way in ...\n")
    try:
        socket.inet_aton(ip)
    except OSError:
        print(f"{ip} is not an IP address.")
        return 2
    open_ports = scan(ip)
    if not open_ports:
        print("No open ports found from this list.")
        print("The oven may be off, on another address, or closed to the network.")
        print("If it is reachable, DNS redirection (README step 3) stays the way in.")
        return 1
    for port, name, meaning, banner in open_ports:
        print(f"  {port:5d}  {name:12s}  {meaning}")
        print(f"         {banner[:120]}")
    print("\nAn open shell (ssh/telnet/adb) or debugger means we can probably install our")
    print("certificate on the oven or change the servers it calls. Send me this output.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
