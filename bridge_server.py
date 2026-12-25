#!/usr/bin/env python3
"""Jembatan camera_ui.html -> veett_pc_control.py. Tidak ada shell, hanya allowlist.

Default: dry-run di 127.0.0.1:8765. Tambahkan --live untuk benar-benar mengeksekusi.
Scroll/tab mati di mode loopback kecuali --loopback-keys, dan selalu ditolak bila jendela
aktif di PC adalah camera UI (atau judul jendela tidak bisa dibaca).
VEETT_BRIDGE_TOKEN wajib (min. 20 karakter). Pengecualian hanya untuk uji dry-run di
127.0.0.1 dengan --dev-insecure-no-token.
Hotkey darurat di PC harus berdiri sendiri; server ini bukan penggantinya.
Mode LAN (iPhone): lihat --host, --cert, --key dan variabel VEETT_BRIDGE_TOKEN.
"""
import argparse
import hmac
import importlib
import inspect
import ipaddress
import json
import logging
import os
import ssl
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8765
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
MAX_BYTES = 16_384
COOLDOWN = 1.5  # detik; satu cooldown global untuk aksi, terpisah untuk motion_detected
APPS = {"browser", "obs", "notepad", "youtube"}  # hanya ID; path program ditentukan di PC
UI_TITLE = "kamera interaktif"  # <title> camera_ui.html
STATE_FILE = Path(__file__).resolve().with_name(".veett_killed")
log = logging.getLogger("veett-bridge")


# Pemeriksa parameter: kembalikan parameter aman, atau None jika ditolak.
def no_params(payload):
    return {}


def stepped(payload):
    steps = payload.get("steps", 1)
    return {"steps": steps} if type(steps) is int and 1 <= steps <= 10 else None


def app_id(payload):
    app = payload.get("app")
    return {"app": app} if isinstance(app, str) and app in APPS else None


def confirmed(payload):
    return {} if payload.get("confirmed") is True else None


def scroll(payload):
    params, direction = stepped(payload), payload.get("direction")
    return {**params, "direction": direction} if params and direction in ("up", "down") else None


# ALLOWLIST: nama event -> pemeriksa parameter. Hapus baris untuk melarang aksi.
ACTIONS = {
    "screenshot": no_params,
    "media_toggle": no_params, "media_next": no_params, "media_prev": no_params,
    "mute": no_params, "unmute": no_params,
    "volume_up": stepped, "volume_down": stepped,
    "app_open": app_id, "app_focus": app_id,
    "scroll": scroll, "tab_next": no_params, "tab_prev": no_params,
    "tab_close": confirmed,
}
KEY_ACTIONS = {"scroll", "tab_next", "tab_prev", "tab_close"}  # mengenai jendela aktif
NAMES = set(ACTIONS) | {"ping", "kill_switch", "pause", "resume", "motion_detected", "clear"}


def foreground_title():
    """Judul jendela aktif di Windows; None bila tidak bisa dibaca."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        buffer = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(user32.GetForegroundWindow(), buffer, len(buffer))
        return buffer.value or None
    except (AttributeError, OSError):
        return None


def set_mute(muted: bool):
    """Mute/unmute eksplisit lewat pycaw (Windows). None bila pycaw tidak ada."""
    try:
        import comtypes
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    except (ImportError, OSError):
        return None
    comtypes.CoInitialize()  # tiap request berjalan di thread sendiri
    try:
        device = AudioUtilities.GetSpeakers()
        volume = getattr(device, "EndpointVolume", None)  # pycaw versi baru
        if volume is None:
            pointer = device.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
            volume = pointer.QueryInterface(IAudioEndpointVolume)
        volume.SetMute(int(muted), None)
        del volume, device
        return True
    finally:
        comtypes.CoUninitialize()


class Backend:
    """Satu-satunya bagian yang bergantung pada veett_pc_control.py.

    Kontrak yang diasumsikan (sesuaikan di sini bila berbeda):
        PluginManager()                  -> .set_paused_all(bool), .dispatch(event)
        SafeActionRunner()               -> .run(nama_aksi, **parameter) -> False jika ditolak
            screenshot, media_toggle, media_next, media_prev, mute, unmute, tab_next,
            tab_prev, tab_close; volume_up/volume_down/scroll_up/scroll_down (steps=1..10);
            app_open/app_focus (app="browser|obs|notepad")
        Opsional: PluginManager().local_kill_active() -> True bila hotkey darurat aktif
        ControlEvent(source=, name=, confidence=, timestamp=, payload=)
    """

    def __init__(self, live: bool):
        self.live = False
        self.reason = "tanpa --live"
        if not live:
            return
        try:
            importlib.import_module("pyautogui")
            module = importlib.import_module("veett_pc_control")
            self.event_class = module.ControlEvent
            self.manager = module.PluginManager()
            self.runner = module.SafeActionRunner()
            inspect.signature(self.manager.set_paused_all).bind(True)
            inspect.signature(self.manager.dispatch).bind(object())
            inspect.signature(self.runner.run).bind("screenshot")
            inspect.signature(self.event_class).bind(
                source="", name="", confidence=None, timestamp="", payload={})
        except (Exception, SystemExit) as exc:
            self.reason = f"{type(exc).__name__}: {exc}"
            return
        self.live, self.reason = True, ""

    def set_paused(self, paused: bool):
        if not self.live:
            log.info("[dry-run] set_paused_all(%s)", paused)
            return "dry_run"
        self.manager.set_paused_all(paused)
        return "PluginManager"

    def motion(self, event: dict):
        if not self.live:
            log.info("[dry-run] motion_guard: %s", event.get("payload"))
            return True, "dry_run"
        result_ = self.manager.dispatch(self.event_class(
            source=str(event.get("source", "camera")), name="motion_detected",
            confidence=event.get("confidence"), timestamp=str(event.get("timestamp", "")),
            payload=event.get("payload") or {}))
        return result_ is not False, "motion_guard"

    def local_kill(self) -> bool:
        check = getattr(self.manager, "local_kill_active", None) if self.live else None
        return bool(check()) if check else False

    def run(self, action: str, params: dict):
        if not self.live:
            log.info("[dry-run] aksi: %s %s", action, params)
            return True, "dry_run"
        if action == "app_open" and params["app"] == "youtube":
            # URL dikunci di sini; browser tidak bisa mengirim alamat lain
            return webbrowser.open("https://www.youtube.com"), "webbrowser"
        if action == "app_focus" and params["app"] == "youtube":
            return False, "bridge"
        if action == "scroll":
            action = "scroll_" + params["direction"]
            params = {"steps": params["steps"]}
        if action in ("mute", "unmute"):
            done = set_mute(action == "mute")
            if done is not None:  # tanpa pycaw: serahkan ke runner, tidak pernah toggle
                return done, "pycaw"
        try:
            inspect.signature(self.runner.run).bind(action, **params)
        except TypeError:
            return False, "SafeActionRunner"
        return self.runner.run(action, **params) is not False, "SafeActionRunner"


class Bridge:
    def __init__(self, backend: Backend, keys_allowed: bool):
        self.backend = backend
        self.keys_allowed = keys_allowed
        self.killed = STATE_FILE.exists()  # kill bertahan walau server di-restart
        self.paused = False
        self.applied = False  # status pause terakhir yang dikirim ke plugin
        self.state_lock = threading.Lock()
        self.pause_lock = threading.Lock()
        self.run_lock = threading.Lock()  # terpisah agar kill tidak menunggu aksi
        self.last = {"action": float("-inf"), "motion": float("-inf")}
        if self.killed:
            log.warning("Kill-switch masih aktif dari sesi sebelumnya")
            self.apply_pause(force=True)

    def handle(self, event: dict) -> dict:
        name = event["name"]
        if name == "ping":
            mode = "live" if self.backend.live else "dry_run"
            outcome = result(True, "bridge", f"{mode}; killed={self.killed}; paused={self.paused}")
        elif name == "clear":
            outcome = result(True, "bridge", "hanya berlaku di browser")
        elif name in ("kill_switch", "pause", "resume"):
            outcome = self.set_state(name, event)
        else:
            outcome = self.execute(name, event)
        # Browser memakai ini untuk mengunci dirinya bila server/PC sedang kill
        outcome["state"] = {"killed": self.killed or self.local_kill(), "paused": self.paused}
        return outcome

    def local_kill(self) -> bool:
        try:
            return self.backend.local_kill()
        except Exception:
            log.exception("local_kill_active gagal; dianggap aktif")
            return True

    def set_state(self, name: str, event: dict) -> dict:
        with self.state_lock:
            if name == "kill_switch":
                active = (event.get("payload") or {}).get("active")
                if not isinstance(active, bool):
                    return result(False, "bridge", "payload.active harus true/false")
                if not active and self.local_kill():
                    return result(False, "bridge", "hotkey darurat PC masih aktif")
                self.killed = active
                try:
                    STATE_FILE.touch() if active else STATE_FILE.unlink(missing_ok=True)
                except OSError:
                    log.exception("status kill tidak bisa disimpan")
            else:
                if name == "resume" and self.local_kill():
                    return result(False, "bridge", "hotkey darurat PC masih aktif")
                self.paused = name == "pause"
        return self.apply_pause(force=name == "kill_switch" and self.killed)

    def apply_pause(self, force=False) -> dict:
        with self.pause_lock:
            want = self.killed or self.paused
            # Hanya panggil saat berubah, agar tidak melepas pause lokal tanpa sebab
            if want == self.applied and not force:
                return result(True, "bridge", "tetap dijeda" if want else "status tidak berubah")
            try:
                handler = self.backend.set_paused(want)
            except Exception:
                log.exception("set_paused_all gagal")
                return result(False, "PluginManager", "set_paused_all gagal; bridge tetap memblokir")
            self.applied = want
        return result(True, handler, "dijeda" if want else "dilanjutkan")

    def blocked(self, name: str) -> str:
        if self.killed:
            return "killed"
        if self.local_kill():
            return "hotkey darurat PC aktif"
        if self.paused:
            return "paused"
        if name in KEY_ACTIONS:
            if not self.keys_allowed:
                return "scroll/tab dimatikan di mode loopback"
            if self.backend.live:
                title = foreground_title()
                if title is None or UI_TITLE in title.lower():
                    return "jendela target tidak aman"
        return ""

    def execute(self, name: str, event: dict) -> dict:
        kind = "motion" if name == "motion_detected" else "action"
        params = {}
        if kind == "action":
            if name not in ACTIONS:
                return result(False, "bridge", "tidak ada di allowlist")
            params = ACTIONS[name](event.get("payload") or {})
            if params is None:
                return result(False, "bridge", "parameter ditolak")
        if not self.run_lock.acquire(blocking=False):
            return result(False, "bridge", "sibuk")
        try:
            with self.state_lock:
                why = self.blocked(name)
                if why:
                    return result(False, "bridge", why)
                if time.monotonic() - self.last[kind] < COOLDOWN:
                    return result(False, "bridge", "cooldown")
                self.last[kind] = time.monotonic()
            try:
                if kind == "motion":
                    ok, handler = self.backend.motion(event)
                else:
                    ok, handler = self.backend.run(name, params)
            except Exception:
                log.exception("eksekusi %s gagal", name)
                return result(False, "backend", "error, lihat terminal")
            return result(ok, handler, "" if ok else "ditolak backend")
        finally:
            self.run_lock.release()


def result(ok, handled_by, reason=""):
    return {"ok": ok, "handled_by": handled_by, "reason": reason}


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    bridge: Bridge
    origins: set
    hosts: set
    token = ""
    lan = False
    ui: Path

    def reply(self, code, body=None, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body else b""
        self.send_response(code)
        origin = self.headers.get("Origin")
        if origin in self.origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Veett-Token")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def reject(self, code, reason):
        # Habiskan body yang kecil dulu; kalau tidak, koneksi ter-reset sebelum JSON terbaca
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if 0 < size <= MAX_BYTES:
                self.rfile.read(size)
        except (ValueError, OSError):
            pass
        self.reply(code, result(False, "bridge", reason))

    def refusal(self):
        if self.headers.get("Host") not in self.hosts:
            return "host ditolak"
        if self.headers.get("Origin") not in self.origins:
            return "origin ditolak"
        if self.path != "/event":
            return "path tidak dikenal"
        return ""

    def do_GET(self):
        # Hanya mode LAN: sajikan UI dari origin yang sama untuk iPhone
        if self.lan and self.headers.get("Host") in self.hosts and self.path in ("/", "/camera_ui.html"):
            if self.ui.is_file():
                return self.reply(200, self.ui.read_bytes(), "text/html; charset=utf-8")
        self.reply(404, result(False, "bridge", "tidak ditemukan"))

    def do_OPTIONS(self):
        why = self.refusal()
        if why:
            return self.reply(403, result(False, "bridge", why))
        self.reply(204)

    def do_POST(self):
        why = self.refusal()
        if why:
            return self.reject(403, why)
        if self.token:
            sent = self.headers.get("X-Veett-Token", "").encode()
            if not hmac.compare_digest(sent, self.token.encode()):
                return self.reject(401, "invalid_token")
        if self.headers.get_content_type() != "application/json":
            return self.reject(415, "harus application/json")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.reply(411, result(False, "bridge", "Content-Length wajib"))
        if not 0 < size <= MAX_BYTES:
            self.close_connection = True
            return self.reply(413, result(False, "bridge", "ukuran body ditolak"))
        try:
            event = json.loads(self.rfile.read(size))
            name = event["name"]
            if name not in NAMES or not isinstance(event.get("payload", {}), dict):
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.reply(400, result(False, "bridge", "event tidak valid / tidak diizinkan"))
        outcome = self.bridge.handle(event)
        log.info("%s -> %s", name, outcome)
        self.reply(200, outcome)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    tls = None

    def finish_request(self, request, client_address):
        # Handshake TLS di thread per koneksi agar tidak memblokir kill-switch
        if self.tls:
            request.settimeout(5)
            try:
                request = self.tls.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError):
                return
        super().finish_request(request, client_address)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--live", action="store_true", help="eksekusi lewat veett_pc_control.py")
    ap.add_argument("--origin", action="append", default=[], help="origin tambahan, mis. https://nama.github.io")
    ap.add_argument("--host", default="127.0.0.1", help="IP LAN laptop untuk mode iPhone")
    ap.add_argument("--cert", help="sertifikat TLS (wajib untuk mode LAN)")
    ap.add_argument("--key", help="kunci TLS (wajib untuk mode LAN)")
    ap.add_argument("--loopback-keys", action="store_true", help="izinkan scroll/tab di mode loopback")
    ap.add_argument("--dev-insecure-no-token", action="store_true",
                    help="tanpa token; hanya dry-run di 127.0.0.1")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
    origins = {"http://localhost:8000", "http://127.0.0.1:8000"}
    origins.update(o.rstrip("/") for o in args.origin)
    token = os.environ.get("VEETT_BRIDGE_TOKEN", "")
    if args.host == "localhost":
        args.host = "127.0.0.1"
    lan = args.host != "127.0.0.1"
    if args.dev_insecure_no_token:
        if args.live or lan:
            ap.error("--dev-insecure-no-token hanya untuk dry-run di 127.0.0.1")
        token = ""
    elif not token:
        ap.error("VEETT_BRIDGE_TOKEN wajib (atau --dev-insecure-no-token untuk dry-run lokal)")
    if token and (len(token) < 20 or not token.isascii()):
        ap.error("VEETT_BRIDGE_TOKEN minimal 20 karakter ASCII")
    if lan:
        try:
            address = ipaddress.IPv4Address(args.host)
        except ValueError:
            ap.error("--host harus alamat IPv4")
        if not any(address in ipaddress.ip_network(n) for n in PRIVATE):
            ap.error("--host harus IP LAN privat, bukan 0.0.0.0 atau IP publik")
        if not (args.cert and args.key):
            ap.error("mode LAN butuh --cert dan --key")
        hosts = {f"{args.host}:{PORT}"}
        origins = {f"https://{args.host}:{PORT}"}

    backend = Backend(args.live)
    Handler.bridge = Bridge(backend, lan or args.loopback_keys)
    Handler.lan = lan
    Handler.hosts, Handler.origins, Handler.token = hosts, origins, token
    Handler.ui = Path(__file__).resolve().with_name("camera_ui.html")

    server = Server((args.host, PORT), Handler)
    if lan:
        server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.tls.load_cert_chain(args.cert, args.key)

    log.info("Mode: %s", "LIVE" if backend.live else f"DRY-RUN ({backend.reason})")
    log.info("Token: %s | scroll/tab: %s", "wajib" if token else "TIDAK DIPAKAI (mode dev)",
             "diizinkan" if lan or args.loopback_keys else "mati")
    if backend.live and not hasattr(backend.manager, "local_kill_active"):
        log.warning("PluginManager tanpa local_kill_active(): lepas kill dari browser "
                    "bisa melepas jeda hotkey. Pastikan hotkey punya kunci terpisah.")
    log.info("%s://%s:%d/event | origin: %s", "https" if lan else "http",
             args.host, PORT, ", ".join(sorted(origins)))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
