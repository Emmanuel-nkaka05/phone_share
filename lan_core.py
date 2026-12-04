"""
LAN Transfer Hub - networking core (no GUI code in here).

* UDP broadcast discovery (port 50505)
* TCP transfers: [4-byte big-endian length][JSON header] -> accept byte -> raw files -> ack byte
* Tiny web page so phones without the app can upload/download in a browser
"""
import html
import json
import queue
import socket
import struct
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

DISCOVERY_PORT = 50505
WEB_PORT = 50507
MAGIC = "LANHUB1"
CHUNK = 2 * 1024 * 1024          # read/write block size
SOCK_BUF = 4 * 1024 * 1024       # socket buffers (big buffers = faster on Wi-Fi/LAN)
PEER_TIMEOUT = 8.0
BROADCAST_EVERY = 2.0


# ------------------------------------------------------------------ helpers
def local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is actually sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        k = sock.recv_into(view[got:], n - got)
        if not k:
            raise ConnectionError("connection closed")
        got += k
    return bytes(buf)


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    i = 1
    while True:
        cand = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not cand.exists():
            return cand
        i += 1


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def tune(sock: socket.socket) -> None:
    for level, opt, val in (
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        (socket.SOL_SOCKET, socket.SO_SNDBUF, SOCK_BUF),
        (socket.SOL_SOCKET, socket.SO_RCVBUF, SOCK_BUF),
    ):
        try:
            sock.setsockopt(level, opt, val)
        except OSError:
            pass


class Transfer:
    """One file moving in or out. States: waiting, active, done, failed, declined."""
    _n = 0

    def __init__(self, peer_id, incoming, name, size, path=None):
        Transfer._n += 1
        self.id = Transfer._n
        self.peer_id = peer_id
        self.incoming = incoming
        self.name = name
        self.size = size
        self.path = path
        self.done = 0
        self.speed = 0.0
        self.state = "waiting"
        self.error = ""
        self.created = time.time()


# --------------------------------------------------------------------- web
class _Web(BaseHTTPRequestHandler):
    core = None

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        core = self.core
        if self.path == "/":
            rows = "".join(
                f'<li><a href="/dl/{i}">{html.escape(p.name)}</a></li>'
                for i, p in enumerate(core.shared)
            ) or "<li>Nothing shared from the computer yet.</li>"
            self._send(200, PAGE.replace("{{NAME}}", html.escape(core.name)).replace("{{FILES}}", rows))
        elif self.path.startswith("/dl/"):
            try:
                p = core.shared[int(self.path[4:])]
                data = p.read_bytes()
            except (ValueError, IndexError, OSError):
                return self._send(404, "Not found")
            self._send(200, data, "application/octet-stream",
                       {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(p.name)}"})
        else:
            self._send(404, "Not found")

    def do_POST(self):
        if self.path != "/upload":
            return self._send(404, "Not found")
        core = self.core
        name = Path(unquote(self.headers.get("X-Filename", "file"))).name or "file"
        left = int(self.headers.get("Content-Length", 0))
        dest = unique_path(core.save_dir / name)
        with open(dest, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(CHUNK, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        core.events.put(("log", f"Received {dest.name} from a phone browser"))
        self._send(200, "ok", "text/plain")


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LAN Transfer Hub</title>
<style>
body{font-family:system-ui,sans-serif;background:#f4f6fa;color:#111827;margin:0;padding:24px;max-width:520px;margin:auto}
h1{font-size:20px} .card{background:#fff;border-radius:14px;padding:18px;margin:16px 0;box-shadow:0 1px 3px #0001}
button,input[type=file]{width:100%;padding:14px;border-radius:10px;border:0;font-size:16px}
button{background:#0ea5a4;color:#fff;font-weight:600;margin-top:10px}
a{color:#0ea5a4} progress{width:100%;margin-top:10px}
</style></head><body>
<h1>Send to {{NAME}}</h1>
<div class="card"><input id="f" type="file" multiple>
<button onclick="go()">Send files</button><progress id="p" value="0" max="1" hidden></progress>
<div id="s"></div></div>
<h1>Shared from the computer</h1><div class="card"><ul>{{FILES}}</ul></div>
<script>
async function go(){
  const files=document.getElementById('f').files, s=document.getElementById('s'), p=document.getElementById('p');
  if(!files.length){s.textContent='Pick a file first';return}
  p.hidden=false;
  for(const f of files){
    s.textContent='Sending '+f.name+'...';
    await new Promise((ok,bad)=>{
      const x=new XMLHttpRequest();
      x.open('POST','/upload');
      x.setRequestHeader('X-Filename',encodeURIComponent(f.name));
      x.upload.onprogress=e=>{p.max=e.total;p.value=e.loaded};
      x.onload=ok;x.onerror=bad;x.send(f);
    });
  }
  s.textContent='Done!';
}
</script></body></html>"""


# --------------------------------------------------------------------- core
class Core:
    """Owns discovery, the transfer server and every transfer. Talks to the GUI via `events`:
       ("xfer", Transfer) | ("ask", meta, ip, peer_id, holder, event) | ("log", text)"""

    def __init__(self, name: str, kind: str, save_dir):
        self.id = uuid.uuid4().hex
        self.name = name
        self.kind = kind
        self.ip = local_ip()
        self.port = 0
        self.save_dir = Path(save_dir)
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.events: "queue.Queue" = queue.Queue()
        self.peers: dict = {}
        self.lock = threading.Lock()
        self.transfers: list[Transfer] = []
        self.shared: list[Path] = []
        self.running = True
        self.web = None
        self._srv = None

    # ---- lifecycle
    def start(self, discovery=True, web=True):
        self.start_server()
        if discovery:
            threading.Thread(target=self._broadcast_loop, daemon=True).start()
            threading.Thread(target=self._listen_loop, daemon=True).start()
        if web:
            _Web.core = self
            try:
                self.web = ThreadingHTTPServer(("", WEB_PORT), _Web)
                threading.Thread(target=self.web.serve_forever, daemon=True).start()
            except OSError:
                self.web = None
                self._log(f"Web port {WEB_PORT} busy, browser mode off")

    def start_server(self):
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tune(self._srv)  # accepted sockets inherit the big receive buffer
        self._srv.bind(("", 0))
        self._srv.listen(8)
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def stop(self):
        self.running = False
        for closer in (lambda: self._srv.close(), lambda: self.web.shutdown()):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass

    # ---- small helpers
    def _log(self, text):
        self.events.put(("log", text))

    def _emit(self, t: Transfer):
        self.events.put(("xfer", t))

    def peer_id_by_ip(self, ip):
        with self.lock:
            for p in self.peers.values():
                if p["ip"] == ip:
                    return p["id"]
        return None

    # ---- discovery
    def _targets(self):
        targets = {"255.255.255.255"}
        parts = self.ip.split(".")
        if len(parts) == 4 and self.ip != "127.0.0.1":
            targets.add(".".join(parts[:3] + ["255"]))
        return targets

    def _broadcast_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        while self.running:
            self.ip = local_ip()
            msg = json.dumps({"magic": MAGIC, "id": self.id, "name": self.name,
                              "kind": self.kind, "port": self.port}).encode()
            for t in self._targets():
                try:
                    s.sendto(msg, (t, DISCOVERY_PORT))
                except OSError:
                    pass
            now = time.time()
            with self.lock:
                for pid in [k for k, v in self.peers.items() if now - v["seen"] > PEER_TIMEOUT]:
                    del self.peers[pid]
            time.sleep(BROADCAST_EVERY)

    def _listen_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        try:
            s.bind(("", DISCOVERY_PORT))
        except OSError as e:
            self._log(f"Discovery listen failed: {e}")
            return
        s.settimeout(1)
        while self.running:
            try:
                data, addr = s.recvfrom(2048)
                m = json.loads(data)
            except (socket.timeout, ValueError):
                continue
            except OSError:
                break
            if m.get("magic") != MAGIC or m.get("id") == self.id:
                continue
            with self.lock:
                self.peers[m["id"]] = {"id": m["id"], "name": str(m.get("name", "?"))[:40],
                                       "kind": m.get("kind", "laptop"), "ip": addr[0],
                                       "port": int(m["port"]), "seen": time.time()}

    # ---- receiving
    def _accept_loop(self):
        while self.running:
            try:
                conn, addr = self._srv.accept()
            except OSError:
                break
            threading.Thread(target=self._receive, args=(conn, addr), daemon=True).start()

    def _receive(self, conn, addr):
        ts: list[Transfer] = []
        try:
            tune(conn)
            conn.settimeout(30)
            n = struct.unpack("!I", recv_exact(conn, 4))[0]
            if n > 2_000_000:
                return
            meta = json.loads(recv_exact(conn, n))
            if meta.get("magic") != MAGIC:
                return
            peer_id = meta.get("sender_id") or self.peer_id_by_ip(addr[0]) or addr[0]
            holder, ev = {}, threading.Event()
            self.events.put(("ask", meta, addr[0], peer_id, holder, ev))
            if not ev.wait(60) or not holder.get("ok"):
                conn.sendall(b"\x00")
                return

            ts = [Transfer(peer_id, True, Path(f["name"]).name or "file", int(f["size"]))
                  for f in meta["files"]]
            with self.lock:
                self.transfers.extend(ts)
            for t in ts:
                self._emit(t)
            conn.sendall(b"\x01")
            conn.settimeout(60)

            buf = bytearray(CHUNK)
            view = memoryview(buf)
            for t in ts:
                dest = unique_path(self.save_dir / t.name)
                t.name, t.path, t.state = dest.name, dest, "active"
                self._emit(t)
                start, last, left = time.time(), 0.0, t.size
                with open(dest, "wb", buffering=CHUNK) as out:
                    while left > 0:
                        k = conn.recv_into(view, min(left, CHUNK))
                        if not k:
                            raise ConnectionError("connection lost")
                        out.write(view[:k])
                        left -= k
                        t.done += k
                        now = time.time()
                        if now - last > 0.1:
                            last = now
                            t.speed = t.done / max(now - start, 1e-3)
                            self._emit(t)
                t.speed = t.done / max(time.time() - start, 1e-3)
                t.state = "done"
                self._emit(t)
            conn.sendall(b"\x01")
        except Exception as e:  # noqa: BLE001
            for t in ts:
                if t.state in ("waiting", "active"):
                    t.state, t.error = "failed", str(e)
                    self._emit(t)
            self._log(f"Receive failed: {e}")
        finally:
            conn.close()

    # ---- sending
    def send(self, peer: dict, paths) -> list:
        ts = []
        for p in paths:
            p = Path(p)
            if p.is_file():
                ts.append(Transfer(peer["id"], False, p.name, p.stat().st_size, p))
        if not ts:
            return []
        with self.lock:
            self.transfers.extend(ts)
        for t in ts:
            self._emit(t)
        threading.Thread(target=self._send, args=(dict(peer), ts), daemon=True).start()
        return ts

    def _send(self, peer, ts):
        s = None
        try:
            s = socket.create_connection((peer["ip"], peer["port"]), timeout=10)
            tune(s)
            header = json.dumps({"magic": MAGIC, "sender": self.name, "sender_id": self.id,
                                 "files": [{"name": t.name, "size": t.size} for t in ts]}).encode()
            s.sendall(struct.pack("!I", len(header)) + header)
            s.settimeout(70)
            if recv_exact(s, 1) != b"\x01":
                for t in ts:
                    t.state = "declined"
                    self._emit(t)
                return
            s.settimeout(60)
            buf = bytearray(CHUNK)
            view = memoryview(buf)
            for t in ts:
                t.state = "active"
                self._emit(t)
                start, last = time.time(), 0.0
                with open(t.path, "rb", buffering=0) as fh:
                    while True:
                        k = fh.readinto(buf)
                        if not k:
                            break
                        s.sendall(view[:k])
                        t.done += k
                        now = time.time()
                        if now - last > 0.1:
                            last = now
                            t.speed = t.done / max(now - start, 1e-3)
                            self._emit(t)
                t.speed = t.done / max(time.time() - start, 1e-3)
                t.state = "done"
                self._emit(t)
            recv_exact(s, 1)
        except Exception as e:  # noqa: BLE001
            for t in ts:
                if t.state not in ("done", "declined"):
                    t.state, t.error = "failed", str(e)
                    self._emit(t)
            self._log(f"Send failed: {e}")
        finally:
            if s:
                s.close()
