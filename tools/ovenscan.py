"""
Check whether the Brava oven exposes any way in.

The oven runs embedded Linux (BravaOS), so if it leaves a shell, debug or admin
port open on your network, you can likely install a certificate or change the
servers it calls on the oven itself, instead of relying on DNS redirection.

Run this from the machine on the same network as the oven (the capture PC):

    python tools/ovenscan.py                 # the usual ports, on BRAVA_OVEN_IP (.env) or 10.10.254.145
    python tools/ovenscan.py 10.10.254.145   # the usual ports, on a given address
    python tools/ovenscan.py --all           # every TCP port, 1-65535 (slower)
    python tools/ovenscan.py 10.10.254.145 --ports 1-10000

It only connects and reads greetings; it changes nothing on the oven.
"""

import concurrent.futures
import os
import socket
import ssl
import sys

DEFAULT_IP = "10.10.254.145"
SWEEP_TIMEOUT = 0.5   # connect test: is the port open?
READ_TIMEOUT = 2.0    # banner grab, on open ports only
SWEEP_WORKERS = 400
GRAB_WORKERS = 32

# port -> (name, what it would mean). Ports not listed are still scanned and reported.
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
TLS_PORTS = {443, 8443, 8883, 9443, 6443}


def is_open(ip: str, port: int) -> bool:
    """A quick connect test, nothing read."""
    try:
        with socket.create_connection((ip, port), SWEEP_TIMEOUT):
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


def printable(data: bytes) -> str:
    text = data.decode("latin1").strip()
    if text and all(c.isprintable() or c.isspace() for c in text):
        return " ".join(text.split())[:120]
    return data[:24].hex() + " (binary)" if data else "(open, no banner)"


def grab(ip: str, port: int) -> str:
    """A short, safe banner grab on a port already known to be open."""
    name = PORTS.get(port, ("", ""))[0]
    tls = port in TLS_PORTS or name.startswith("https") or name.endswith("tls")
    try:
        with socket.create_connection((ip, port), READ_TIMEOUT) as s:
            s.settimeout(READ_TIMEOUT)
            if tls:
                try:
                    # server_hostname=None: an IP literal is not a valid SNI name.
                    with ssl._create_unverified_context().wrap_socket(s, server_hostname=None) as ts:
                        return "TLS " + (ts.version() or "")
                except ssl.SSLError as e:
                    return f"TLS ({e.reason})"
            # Shells and brokers greet first; web servers wait for a request.
            try:
                data = s.recv(160)
                if data:
                    return printable(data)
            except socket.timeout:
                pass
            try:
                s.sendall(b"GET / HTTP/1.0\r\nHost: oven\r\n\r\n")
                data = s.recv(256)
            except OSError:
                return "(open, no banner)"
            lines = data.decode("latin1").splitlines()
            status = lines[0] if lines else ""
            server = next((l for l in lines if l.lower().startswith("server:")), "")
            return " ".join(x for x in (status, server) if x).strip() or "(open, no banner)"
    except (socket.timeout, ConnectionRefusedError, OSError):
        return "(open, no banner)"


def scan(ip: str, ports=None, progress=None) -> list[tuple[int, str, str, str]]:
    """Find open ports, then grab a banner from each. Returns (port, name, meaning, banner)."""
    ports = list(PORTS if ports is None else ports)
    with concurrent.futures.ThreadPoolExecutor(max_workers=SWEEP_WORKERS) as pool:
        done = 0
        open_ports = []
        for port, ok in zip(ports, pool.map(lambda p: is_open(ip, p), ports)):
            done += 1
            if ok:
                open_ports.append(port)
            if progress and done % 2000 == 0:
                progress(done, len(ports), len(open_ports))
    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=GRAB_WORKERS) as pool:
        for port, banner in zip(open_ports, pool.map(lambda p: grab(ip, p), open_ports)):
            name, meaning = PORTS.get(port, ("open", "an open port"))
            found.append((port, name, meaning, banner))
    return sorted(found)


def parse(argv: list[str]) -> tuple[str, range | None]:
    ip, ports = None, None
    args = argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--all":
            ports = range(1, 65536)
        elif a == "--ports" and i + 1 < len(args):
            i += 1
            lo, _, hi = args[i].partition("-")
            ports = range(int(lo), int(hi or lo) + 1)
        elif not a.startswith("-"):
            ip = a
        i += 1
    return ip or os.environ.get("BRAVA_OVEN_IP") or DEFAULT_IP, ports


def main(argv: list[str]) -> int:
    try:
        ip, ports = parse(argv)
    except ValueError:
        print("Usage: python tools/ovenscan.py [ip] [--all | --ports LOW-HIGH]")
        return 2
    try:
        socket.inet_aton(ip)
    except OSError:
        print(f"{ip} is not an IP address.")
        return 2
    count = len(ports) if ports is not None else len(PORTS)
    print(f"Scanning {ip} ({count} ports) for a way in ...")
    if count > 2000:
        print("A full scan takes a few minutes. Each dot is 2000 ports.\n")

    def progress(done, total, hits):
        print(".", end="", flush=True)
    open_ports = scan(ip, ports, progress if count > 2000 else None)
    if count > 2000:
        print()
    if not open_ports:
        print("\nNo open ports found.")
        print("The oven may be off, on another address, or closed to the network.")
        print("If it is reachable, DNS redirection (README step 3) stays the way in.")
        return 1
    print()
    for port, name, meaning, banner in open_ports:
        print(f"  {port:5d}  {name:12s}  {meaning}")
        print(f"         {banner[:120]}")
    print("\nAn open shell (ssh/telnet/adb) or debugger means we can probably install our")
    print("certificate on the oven or change the servers it calls. Send me this output.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
