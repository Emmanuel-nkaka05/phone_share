#!/usr/bin/env python3
"""
LAN Transfer Hub (desktop) - AirDrop-style file sharing on your local network.

Home screen: radar scanner. Click a device to open its transfer page, where every file
you send or receive with that device is listed with progress and speed.
Needs lan_core.py and the assets/ folder next to this file.
"""
import hashlib
import json
import math
import os
import queue
import socket
import subprocess
import sys
import time
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image, ImageTk

from lan_core import WEB_PORT, Core, human

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

try:
    import qrcode
    HAS_QR = True
except ImportError:
    HAS_QR = False

ASSETS = Path(__file__).resolve().parent / "assets"
SETTINGS_FILE = Path.home() / ".lan_hub_settings.json"
FONT = "Segoe UI"

THEMES = {
    "light": dict(bg="#E4E8EF", panel="#F2F4F8", card="#FFFFFF", text="#0B1220",
                  muted="#4B5563", ring="#7C879A", line="#C3CAD6", border="#1F2937",
                  ok="#15803D", bad="#B91C1C"),
    "dark": dict(bg="#0B1220", panel="#121C30", card="#162238", text="#E5EDF7",
                 muted="#8A9BB5", ring="#22324F", line="#22324F", border="#2B3E60",
                 ok="#34D399", bad="#F87171"),
}
ACCENTS = {"Teal": "#0EA5A4", "Blue": "#2563EB", "Purple": "#7C3AED",
           "Orange": "#F97316", "Pink": "#DB2777", "Green": "#16A34A"}


# ------------------------------------------------------------------ helpers
def mix(a, b, t):
    pa = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    pb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * t) for x, y in zip(pa, pb))


def load_settings():
    s = {"theme": "light", "accent": "Teal", "name": socket.gethostname(),
         "save_dir": str(Path.home() / "Downloads" / "LANHub"), "paired": {}}
    try:
        s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    if not isinstance(s.get("paired"), dict):
        s["paired"] = {}
    if s["theme"] not in THEMES:
        s["theme"] = "light"
    if s["accent"] not in ACCENTS:
        s["accent"] = "Teal"
    return s


def save_settings(s):
    try:
        SETTINGS_FILE.write_text(json.dumps(s, indent=2), encoding="utf-8")
    except OSError:
        pass


def open_path(p):
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(p))  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception as e:  # noqa: BLE001
        messagebox.showerror("Open", str(e))


def detect_device_kind():
    """'laptop' if this machine has a battery, otherwise 'desktop'. Never 'phone' on a PC."""
    try:
        if sys.platform.startswith("win"):
            import ctypes

            class PowerStatus(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                            ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                            ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            st = PowerStatus()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
                return "desktop" if st.BatteryFlag in (128, 255) else "laptop"   # 128 = no battery
        elif sys.platform == "darwin":
            out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3).stdout
            return "laptop" if "InternalBattery" in out else "desktop"
        else:
            return "laptop" if any(Path("/sys/class/power_supply").glob("BAT*")) else "desktop"
    except Exception:  # noqa: BLE001
        pass
    return "laptop"


KIND_LABEL = {"laptop": "Laptop", "desktop": "Desktop PC"}


def shorten(s, n=46):
    return s if len(s) <= n else s[: n - 1] + "…"


_pil_cache, _tk_cache, _ctk_cache = {}, {}, {}


def tinted(name, color, size):
    """PNG icon from assets/, recoloured to `color` (None keeps original colours)."""
    key = (name, color, size)
    if key not in _pil_cache:
        img = Image.open(ASSETS / f"{name}.png").convert("RGBA")
        if color:
            solid = Image.new("RGBA", img.size, color)
            solid.putalpha(img.getchannel("A"))
            img = solid
        _pil_cache[key] = img.resize((size, size), Image.LANCZOS)
    return _pil_cache[key]


def tk_icon(name, color, size):
    key = (name, color, size)
    if key not in _tk_cache:
        _tk_cache[key] = ImageTk.PhotoImage(tinted(name, color, size))
    return _tk_cache[key]


def ctk_icon(name, color, size):
    key = (name, color, size)
    if key not in _ctk_cache:
        img = tinted(name, color, size * 2)
        _ctk_cache[key] = ctk.CTkImage(light_image=img, dark_image=img, size=(size, size))
    return _ctk_cache[key]


def device_icon(kind):
    return {"phone": "phone", "desktop": "desktop"}.get(kind, "laptop")


EXT = {
    "photo": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "heic", "svg"},
    "video": {"mp4", "mkv", "mov", "avi", "webm", "3gp", "m4v", "wmv"},
    "audio": {"mp3", "wav", "flac", "m4a", "aac", "ogg", "opus", "wma"},
    "zip": {"zip", "rar", "7z", "tar", "gz", "tgz", "bz2"},
}


def file_icon(name):
    """-> (icon file name, tint?)  video/audio/zip keep their own colours."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    for kind, exts in EXT.items():
        if ext in exts:
            return kind, kind == "photo"
    return "file", True


BaseTk = type("BaseTk", (ctk.CTk, TkinterDnD.DnDWrapper), {}) if HAS_DND else ctk.CTk



# ------------------------------------------------------- pairing / accept dialog
class RequestDialog(ctk.CTkToplevel):
    """Step 1 (unknown device only): Pair? Step 2: Accept these files?
    Calls on_result(accepted, paired, remember) exactly once."""

    def __init__(self, app, sender, ip, files, need_pair, on_result):
        super().__init__(app)
        self.app, self.sender, self.ip, self.files = app, sender, ip, files
        self.on_result, self.finished = on_result, False
        self.T, self.acc = app.T, app.accent
        self.remember = ctk.BooleanVar(value=True)
        self.paired_now = not need_pair
        self.title("Pairing request" if need_pair else "Incoming files")
        self.configure(fg_color=self.T["bg"])
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", lambda: self.finish(False))
        self.body = ctk.CTkFrame(self, fg_color=self.T["card"], corner_radius=14,
                                 border_width=2, border_color=self.T["border"])
        self.body.pack(fill="both", expand=True, padx=14, pady=14)
        self.show_pair() if need_pair else self.show_files()
        self.update_idletasks()
        w, h = 430, self.winfo_reqheight()
        x = app.winfo_rootx() + (app.winfo_width() - w) // 2
        y = app.winfo_rooty() + max(40, (app.winfo_height() - h) // 3)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.attributes("-topmost", True)
        self.after(150, self.focus_force)

    def clear(self):
        for w in self.body.winfo_children():
            w.destroy()

    def header(self, title, sub):
        T = self.T
        ctk.CTkLabel(self.body, image=ctk_icon("laptop", self.acc, 56), text=""
                     ).pack(pady=(22, 6))
        ctk.CTkLabel(self.body, text=title, font=(FONT, 17, "bold"), text_color=T["text"],
                     wraplength=380).pack()
        ctk.CTkLabel(self.body, text=sub, font=(FONT, 12), text_color=T["muted"],
                     wraplength=380, justify="center").pack(pady=(2, 10))

    def buttons(self, yes_text, on_yes, no_text, on_no):
        row = ctk.CTkFrame(self.body, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=(14, 22))
        row.columnconfigure((0, 1), weight=1, uniform="b")
        self.app.btn(row, no_text, on_no, "ghost").grid(row=0, column=0, padx=(0, 6), sticky="ew")
        self.app.btn(row, yes_text, on_yes, "primary").grid(row=0, column=1, padx=(6, 0), sticky="ew")

    def show_pair(self):
        T = self.T
        self.clear()
        self.header(f"{shorten(self.sender, 28)} wants to pair",
                    f"{self.ip}\nPairing lets this device connect to you and send files.")
        ctk.CTkCheckBox(self.body, text="Always trust this device", variable=self.remember,
                        fg_color=self.acc, hover_color=mix(self.acc, "#000000", 0.18),
                        text_color=T["text"], font=(FONT, 12)).pack(pady=(4, 0))
        self.buttons("Pair", self.do_pair, "Decline", lambda: self.finish(False))

    def do_pair(self):
        self.paired_now = True
        self.title("Incoming files")
        self.show_files()

    def show_files(self):
        T = self.T
        self.clear()
        total = sum(f["size"] for f in self.files)
        n = len(self.files)
        self.header(f"{shorten(self.sender, 28)} is connected",
                    f"Wants to send you {n} file{'s' if n != 1 else ''} · {human(total)}")
        box = ctk.CTkFrame(self.body, fg_color=T["panel"], corner_radius=10)
        box.pack(fill="x", padx=24)
        for f in self.files[:6]:
            r = ctk.CTkFrame(box, fg_color="transparent")
            r.pack(fill="x", padx=12, pady=3)
            ctk.CTkLabel(r, text=shorten(f["name"], 34), font=(FONT, 12), text_color=T["text"],
                         anchor="w").pack(side="left")
            ctk.CTkLabel(r, text=human(f["size"]), font=(FONT, 11), text_color=T["muted"]
                         ).pack(side="right")
        if n > 6:
            ctk.CTkLabel(box, text=f"…and {n - 6} more", font=(FONT, 11),
                         text_color=T["muted"]).pack(pady=(0, 6))
        self.buttons("Accept", lambda: self.finish(True), "Decline", lambda: self.finish(False))

    def finish(self, ok):
        if self.finished:
            return
        self.finished = True
        self.on_result(ok, self.paired_now, self.remember.get())
        self.destroy()

# --------------------------------------------------------------------- app
class App(BaseTk):
    def __init__(self):
        super().__init__()
        if HAS_DND:
            self.TkdndVersion = TkinterDnD._require(self)
        self.title("LAN Transfer Hub")
        self.geometry("1100x690")
        self.minsize(900, 600)

        self.s = load_settings()
        self.kind = detect_device_kind()
        self.core = Core(self.s["name"], self.kind, self.s["save_dir"])
        self.tab = "scan"
        self.core.start()

        self.paired = dict(self.s.get("paired", {}))   # trusted peers: id -> name
        self.session_paired = set()
        self.known = {}          # peer id -> last seen info (kept after the device goes offline)
        self.open_peer = None
        self.rows, self.row_order, self.empty = {}, [], None
        self.angle = 0.0
        self.hit = []
        self._status_text = None
        self._qr_img = None

        if HAS_DND:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<Drop>>", self.on_drop)

        self.build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(40, self.tick)

    # ---------------------------------------------------------------- theming
    def btn(self, parent, text, cmd, kind="primary", image=None, **kw):
        T, acc = self.T, self.accent
        if kind == "primary":
            opts = dict(fg_color=acc, hover_color=mix(acc, "#000000", 0.18), text_color="#FFFFFF")
        else:
            opts = dict(fg_color="transparent", hover_color=T["line"], text_color=T["text"],
                        border_width=2, border_color=T["border"])
        params = dict(text=text, command=cmd, image=image, font=(FONT, 13, "bold"),
                      corner_radius=10, height=36)
        params.update(opts)   # style colors
        params.update(kw)     # caller wins: width, height, ...
        return ctk.CTkButton(parent, **params)

    def set_theme(self, theme):
        self.s["theme"] = theme
        save_settings(self.s)
        self.after(10, lambda: self.build("settings"))

    def set_accent(self, name):
        self.s["accent"] = name
        save_settings(self.s)
        self.after(10, lambda: self.build("settings"))

    # ------------------------------------------------------------------ build
    def build(self, tab="scan"):
        self.T = THEMES[self.s["theme"]]
        self.accent = ACCENTS[self.s["accent"]]
        ctk.set_appearance_mode(self.s["theme"])
        for w in self.winfo_children():
            w.destroy()
        self.configure(fg_color=self.T["bg"])
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.home = ctk.CTkFrame(self, fg_color=self.T["bg"], corner_radius=0)
        self.peer_view = ctk.CTkFrame(self, fg_color=self.T["bg"], corner_radius=0)
        self.home.grid(row=0, column=0, sticky="nsew")
        self.peer_view.grid(row=0, column=0, sticky="nsew")
        self.open_peer = None
        self.rows, self.row_order, self.empty = {}, [], None
        self._build_home()
        self.show_tab(tab)
        self.home.tkraise()

    def _build_home(self):
        T = self.T
        h = self.home
        h.columnconfigure(0, weight=1)
        h.rowconfigure(2, weight=1)

        bar = ctk.CTkFrame(h, fg_color=T["panel"], corner_radius=0, height=58)
        bar.grid(row=0, column=0, sticky="ew")
        bar.pack_propagate(False)
        ctk.CTkLabel(bar, text="LAN Transfer Hub", font=(FONT, 19, "bold"),
                     text_color=T["text"]).pack(side="left", padx=(22, 28))
        self.tab_btns = {}
        for key, label in (("scan", "Scanner"), ("settings", "Settings")):
            b = ctk.CTkButton(bar, text=label, width=116, height=38, corner_radius=10,
                              font=(FONT, 13, "bold"), command=lambda k=key: self.show_tab(k))
            b.pack(side="left", padx=4)
            self.tab_btns[key] = b
        ctk.CTkFrame(h, height=2, fg_color=T["border"], corner_radius=0).grid(row=1, column=0, sticky="ew")

        body = ctk.CTkFrame(h, fg_color=T["bg"], corner_radius=0)
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.scan_frame = ctk.CTkFrame(body, fg_color=T["bg"], corner_radius=0)
        self.settings_frame = ctk.CTkFrame(body, fg_color=T["bg"], corner_radius=0)
        for f in (self.scan_frame, self.settings_frame):
            f.grid(row=0, column=0, sticky="nsew")
        self._build_scan(self.scan_frame)
        self._build_settings(self.settings_frame)

    def _build_scan(self, f):
        T = self.T
        f.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)
        self.canvas = ctk.CTkCanvas(f, bg=T["bg"], highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Button-1>", self.on_canvas_click)
        ctk.CTkFrame(f, width=2, fg_color=T["border"], corner_radius=0).grid(row=0, column=1, sticky="ns")

        side = ctk.CTkFrame(f, width=300, corner_radius=0, fg_color=T["panel"])
        side.grid(row=0, column=2, sticky="ns")
        side.grid_propagate(False)
        pad = dict(padx=20)

        ctk.CTkLabel(side, text="This device", font=(FONT, 12, "bold"),
                     text_color=T["muted"]).pack(anchor="w", pady=(22, 2), **pad)
        self.name_lbl = ctk.CTkLabel(side, text=shorten(self.core.name, 24), font=(FONT, 20, "bold"),
                                     text_color=T["text"])
        self.name_lbl.pack(anchor="w", **pad)
        self.ip_label = ctk.CTkLabel(side, text=f"{KIND_LABEL[self.kind]} · {self.core.ip}",
                                     text_color=T["muted"], font=(FONT, 12))
        self.ip_label.pack(anchor="w", **pad)
        ctk.CTkLabel(side, text="Click a device on the radar to connect and send files.",
                     text_color=T["muted"], font=(FONT, 12), wraplength=260, justify="left"
                     ).pack(anchor="w", pady=(14, 6), **pad)

        ctk.CTkLabel(side, text="Files", font=(FONT, 12, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(18, 4), **pad)
        self.btn(side, "  Open received folder", lambda: open_path(self.core.save_dir), "ghost",
                 image=ctk_icon("open-folder", T["text"], 18)).pack(fill="x", pady=3, **pad)

        ctk.CTkLabel(side, text="Phones without the app", font=(FONT, 12, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(18, 4), **pad)
        self.btn(side, "Browser link (QR)", self.show_qr, "ghost").pack(fill="x", pady=3, **pad)
        self.btn(side, "Share files to browsers…", self.share_to_web, "ghost").pack(fill="x", pady=3, **pad)

        self.msg = ctk.CTkLabel(side, text="", text_color=T["muted"], font=(FONT, 11),
                                wraplength=260, justify="left")
        self.msg.pack(anchor="w", pady=(12, 0), **pad)

    def _build_settings(self, f):
        T = self.T
        f.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)
        wrap = ctk.CTkScrollableFrame(f, fg_color=T["bg"], corner_radius=0)
        wrap.grid(row=0, column=0, sticky="nsew")

        def card(title):
            c = ctk.CTkFrame(wrap, fg_color=T["card"], corner_radius=14, border_width=2,
                             border_color=T["border"])
            c.pack(fill="x", padx=60, pady=(22, 0))
            ctk.CTkLabel(c, text=title, font=(FONT, 16, "bold"), text_color=T["text"]
                         ).pack(anchor="w", padx=24, pady=(18, 8))
            return c

        def label(c, text, muted=True, **kw):
            ctk.CTkLabel(c, text=text, font=(FONT, 12), text_color=T["muted"] if muted else T["text"],
                         anchor="w", justify="left", **kw).pack(anchor="w", padx=24, pady=(4, 2))

        # appearance
        c = card("Appearance")
        label(c, "Theme")
        row = ctk.CTkFrame(c, fg_color="transparent")
        row.pack(anchor="w", padx=24, pady=(2, 10))
        for i, (text, key) in enumerate((("Light", "light"), ("Dark", "dark"))):
            kind = "primary" if self.s["theme"] == key else "ghost"
            self.btn(row, text, lambda k=key: self.set_theme(k), kind, width=130).grid(
                row=0, column=i, padx=(0, 10))
        label(c, "Accent color")
        sw = ctk.CTkFrame(c, fg_color="transparent")
        sw.pack(anchor="w", padx=24, pady=(4, 20))
        for i, (name, color) in enumerate(ACCENTS.items()):
            selected = name == self.s["accent"]
            ctk.CTkButton(sw, text="", width=34, height=34, corner_radius=17, fg_color=color,
                          hover_color=mix(color, "#000000", 0.2),
                          border_width=3 if selected else 2,
                          border_color=T["text"] if selected else T["border"],
                          command=lambda n=name: self.set_accent(n)).grid(row=0, column=i, padx=(0, 10))

        # this device
        c = card("This device")
        label(c, "Device name (shown to other devices)")
        self.name_var = ctk.StringVar(value=self.core.name)
        entry = ctk.CTkEntry(c, textvariable=self.name_var, width=340, height=38, fg_color=T["panel"],
                             border_color=T["border"], border_width=2, text_color=T["text"])
        entry.pack(anchor="w", padx=24, pady=(2, 8))
        entry.bind("<KeyRelease>", self.on_name)
        label(c, f"Device type: {KIND_LABEL[self.kind]}  (detected automatically)", muted=False)
        label(c, f"Network address: {self.core.ip}")
        ctk.CTkFrame(c, height=14, fg_color="transparent").pack()

        # paired devices
        c = card("Paired devices")
        if not self.paired:
            label(c, "No trusted devices yet. Devices you pair with “Always trust” appear here.")
        for pid, nm in list(self.paired.items()):
            r = ctk.CTkFrame(c, fg_color="transparent")
            r.pack(fill="x", padx=24, pady=3)
            ctk.CTkLabel(r, text=shorten(nm, 36), font=(FONT, 13), text_color=T["text"]).pack(side="left")
            self.btn(r, "Unpair", lambda i=pid: self.unpair(i), "ghost", width=84, height=30).pack(side="right")
        ctk.CTkFrame(c, height=14, fg_color="transparent").pack()

        # files
        c = card("Received files")
        label(c, "Saved to:")
        self.folder_label = ctk.CTkLabel(c, text=str(self.core.save_dir), font=(FONT, 12, "bold"),
                                         text_color=T["text"], anchor="w", justify="left", wraplength=620)
        self.folder_label.pack(anchor="w", padx=24, pady=(0, 8))
        row = ctk.CTkFrame(c, fg_color="transparent")
        row.pack(anchor="w", padx=24, pady=(0, 20))
        self.btn(row, "  Change folder…", self.pick_folder, "ghost",
                 image=ctk_icon("folder", T["text"], 18)).grid(row=0, column=0, padx=(0, 10))
        self.btn(row, "  Open folder", lambda: open_path(self.core.save_dir), "ghost",
                 image=ctk_icon("open-folder", T["text"], 18)).grid(row=0, column=1)
        ctk.CTkFrame(wrap, height=24, fg_color="transparent").pack()

    def show_tab(self, key):
        self.tab = key
        (self.scan_frame if key == "scan" else self.settings_frame).tkraise()
        for k, b in self.tab_btns.items():
            if k == key:
                b.configure(fg_color=self.accent, hover_color=mix(self.accent, "#000000", 0.18),
                            text_color="#FFFFFF", border_width=0)
            else:
                b.configure(fg_color="transparent", hover_color=self.T["line"], text_color=self.T["text"],
                            border_width=2, border_color=self.T["border"])

    # ----------------------------------------------------------- home actions
    def on_name(self, _e=None):
        self.core.name = self.name_var.get().strip() or "Device"
        self.s["name"] = self.core.name
        save_settings(self.s)
        self.name_lbl.configure(text=shorten(self.core.name, 24))

    def pick_folder(self):
        d = filedialog.askdirectory(initialdir=self.core.save_dir)
        if d:
            self.core.save_dir = Path(d)
            self.s["save_dir"] = d
            save_settings(self.s)
            self.folder_label.configure(text=d)

    def unpair(self, pid):
        self.paired.pop(pid, None)
        self.session_paired.discard(pid)
        self.s["paired"] = self.paired
        save_settings(self.s)
        self.after(10, lambda: self.build("settings"))

    def share_to_web(self):
        paths = filedialog.askopenfilenames(title="Files to share with phone browsers")
        if paths:
            self.core.shared = [Path(p) for p in paths]
            self.msg.configure(text=f"Sharing {len(paths)} file(s) to browsers")
            self.show_qr()

    def show_qr(self):
        T = self.T
        url = f"http://{self.core.ip}:{WEB_PORT}"
        win = ctk.CTkToplevel(self)
        win.title("Open on your phone")
        win.geometry("340x430")
        win.configure(fg_color=T["panel"])
        ctk.CTkLabel(win, text="Same Wi-Fi? Scan to open", font=(FONT, 15, "bold"),
                     text_color=T["text"]).pack(pady=(18, 6))
        if HAS_QR:
            img = qrcode.make(url).convert("RGB").resize((250, 250))
            self._qr_img = ImageTk.PhotoImage(img)
            ctk.CTkLabel(win, image=self._qr_img, text="").pack(pady=6)
        else:
            ctk.CTkLabel(win, text="(pip install 'qrcode[pil]' for a QR code)",
                         text_color=T["muted"]).pack(pady=40)
        ctk.CTkLabel(win, text=url, text_color=self.accent, font=(FONT, 13, "bold")).pack(pady=6)
        ctk.CTkLabel(win, text="Send files from the phone, or download\nfiles you shared from this computer.",
                     text_color=T["muted"]).pack(pady=6)
        win.after(150, win.lift)

    def on_canvas_click(self, e):
        for peer, x, y in self.hit:
            if math.hypot(e.x - x, e.y - y) < 46:
                self.known[peer["id"]] = dict(peer)
                self.open_peer_page(peer["id"])
                return

    def on_drop(self, event):
        paths = [p for p in self.tk.splitlist(event.data) if os.path.isfile(p)]
        if not paths:
            return
        if self.open_peer is None:
            self.msg.configure(text="Open a device first, then drop files onto its page.")
            return
        self.send_to(self.open_peer, paths)

    # -------------------------------------------------------- peer (transfer) page
    def open_peer_page(self, pid):
        T, acc = self.T, self.accent
        self.open_peer = pid
        self.rows, self.row_order, self.empty = {}, [], None
        info = self.known.get(pid, {"name": "Device", "kind": "laptop", "ip": ""})
        v = self.peer_view
        for w in v.winfo_children():
            w.destroy()
        v.columnconfigure(0, weight=1)
        v.rowconfigure(1, weight=1)

        header = ctk.CTkFrame(v, fg_color=T["panel"], corner_radius=0, height=84)
        header.grid(row=0, column=0, sticky="ew")
        header.pack_propagate(False)
        ctk.CTkFrame(header, height=2, fg_color=T["border"], corner_radius=0).pack(side="bottom", fill="x")
        self.btn(header, "←  Back", self.close_peer_page, "ghost", width=92).pack(side="left", padx=18)
        ctk.CTkLabel(header, image=ctk_icon(device_icon(info["kind"]), acc, 44), text=""
                     ).pack(side="left", padx=(6, 12))
        txt = ctk.CTkFrame(header, fg_color="transparent")
        txt.pack(side="left")
        ctk.CTkLabel(txt, text=shorten(info["name"], 30), font=(FONT, 18, "bold"),
                     text_color=T["text"]).pack(anchor="w")
        self.status_lbl = ctk.CTkLabel(txt, text="", font=(FONT, 12), text_color=T["muted"])
        self.status_lbl.pack(anchor="w")
        self._status_text = None
        self.btn(header, "  Received folder", lambda: open_path(self.core.save_dir), "ghost",
                 image=ctk_icon("open-folder", T["text"], 18)).pack(side="right", padx=18)

        self.listf = ctk.CTkScrollableFrame(v, fg_color=T["bg"], corner_radius=0)
        self.listf.grid(row=1, column=0, sticky="nsew", padx=18, pady=(12, 0))

        bottom = ctk.CTkFrame(v, fg_color=T["panel"], corner_radius=0, height=76)
        bottom.grid(row=2, column=0, sticky="ew")
        bottom.pack_propagate(False)
        ctk.CTkFrame(bottom, height=2, fg_color=T["border"], corner_radius=0).pack(side="top", fill="x")
        self.btn(bottom, "  Send files", self.pick_and_send, "primary",
                 image=ctk_icon("open-folder", "#FFFFFF", 20), width=160, height=42
                 ).pack(side="left", padx=18, pady=16)
        hint = "Or drop files anywhere on this window." if HAS_DND else "Pick files to send them."
        ctk.CTkLabel(bottom, text=hint, text_color=T["muted"], font=(FONT, 12)).pack(side="left")

        mine = [t for t in self.core.transfers if t.peer_id == pid]
        if mine:
            for t in sorted(mine, key=lambda t: t.created):
                self.add_row(t)
        else:
            self.empty = ctk.CTkLabel(self.listf, text="No transfers yet.\nPress “Send files”, or wait for this device to send you something.",
                                      text_color=T["muted"], font=(FONT, 13), justify="center")
            self.empty.pack(pady=70)
        self.refresh_status()
        v.tkraise()

    def close_peer_page(self):
        self.open_peer = None
        self.home.tkraise()

    def refresh_status(self):
        if self.open_peer is None:
            return
        online = self.open_peer in self.core.peers
        info = self.known.get(self.open_peer, {})
        text = f"●  Connected · {info.get('ip', '')}" if online else "●  Offline - waiting for it to come back"
        if text != self._status_text:
            self._status_text = text
            self.status_lbl.configure(text=text, text_color=self.T["ok"] if online else self.T["muted"])

    def pick_and_send(self):
        paths = filedialog.askopenfilenames(title="Choose files to send")
        if paths and self.open_peer:
            self.send_to(self.open_peer, paths)

    def send_to(self, pid, paths):
        peer = self.core.peers.get(pid)
        if not peer:
            messagebox.showinfo("Offline", "That device isn't reachable right now.")
            return
        self.core.send(peer, paths)

    # ------------------------------------------------------------ transfer rows
    def add_row(self, t):
        T, acc = self.T, self.accent
        if self.empty is not None:
            self.empty.destroy()
            self.empty = None
        card = ctk.CTkFrame(self.listf, fg_color=T["card"], corner_radius=12,
                            border_width=2, border_color=T["border"])
        if self.row_order:
            card.pack(fill="x", pady=5, padx=2, before=self.row_order[0]["card"])
        else:
            card.pack(fill="x", pady=5, padx=2)
        card.columnconfigure(1, weight=1)
        icon, tint = file_icon(t.name)
        ctk.CTkLabel(card, image=ctk_icon(icon, acc if tint else None, 40), text=""
                     ).grid(row=0, column=0, rowspan=3, padx=16, pady=14)
        name = ctk.CTkLabel(card, text=shorten(t.name), anchor="w", font=(FONT, 14, "bold"),
                            text_color=T["text"])
        name.grid(row=0, column=1, sticky="ew", pady=(12, 0))
        sub = ctk.CTkLabel(card, text="", anchor="w", font=(FONT, 12), text_color=T["muted"])
        sub.grid(row=1, column=1, sticky="ew")
        bar = ctk.CTkProgressBar(card, height=6, progress_color=acc, fg_color=T["line"])
        bar.set(0)
        bar.grid(row=2, column=1, sticky="ew", pady=(4, 14), padx=(0, 16))
        open_btn = self.btn(card, "Open", lambda tr=t: open_path(tr.path), "ghost", width=72, height=32)
        open_btn.grid(row=0, column=2, rowspan=3, padx=(0, 16))
        open_btn.grid_remove()
        cancel_btn = self.btn(card, "Cancel", lambda tr=t: self.cancel_transfer(tr), "ghost",
                              width=80, height=32, text_color=T["bad"], border_color=T["bad"],
                              hover_color=mix(T["card"], T["bad"], 0.15))
        cancel_btn.grid(row=0, column=2, rowspan=3, padx=(0, 16))
        cancel_btn.grid_remove()
        row = dict(card=card, name=name, sub=sub, bar=bar, open=open_btn, cancel=cancel_btn)
        self.rows[t.id] = row
        self.row_order.insert(0, row)
        self.update_row(t)

    def update_row(self, t):
        row = self.rows.get(t.id)
        if not row:
            return
        T = self.T
        row["name"].configure(text=shorten(t.name))
        frac = (t.done / t.size) if t.size else (1.0 if t.state == "done" else 0.0)
        row["bar"].set(frac)
        arrow = "↓ Received" if t.incoming else "↑ Sent"
        color = T["muted"]
        if t.state == "waiting":
            text = "Starting…" if t.incoming else "Waiting for the other device to accept…"
        elif t.state == "active":
            text = f"{'↓ Receiving' if t.incoming else '↑ Sending'} · {human(t.done)} of {human(t.size)} · {human(t.speed)}/s"
        elif t.state == "done":
            text = f"{arrow} · {human(t.size)} · {human(t.speed)}/s"
            color = T["ok"]
        elif t.state == "declined":
            text, color = "Declined by the other device", T["bad"]
        else:
            text, color = f"Failed: {t.error}" if t.error else "Failed", T["bad"]
        cancelling = getattr(t, "cancelled", False) and t.state in ("waiting", "active")
        if t.state == "cancelled" or (t.state == "failed" and getattr(t, "cancelled", False)):
            text, color = "Cancelled", T["bad"]
        elif cancelling:
            text, color = "Cancelling…", T["muted"]
        row["sub"].configure(text=text, text_color=color)
        if t.state in ("waiting", "active"):
            row["cancel"].grid()
            row["cancel"].configure(state="disabled" if cancelling else "normal")
        else:
            row["cancel"].grid_remove()
        if t.state in ("failed", "declined", "cancelled"):
            row["bar"].grid_remove()
        if t.incoming and t.state == "done" and t.path:
            row["open"].grid()

    def cancel_transfer(self, t):
        """Stop ONE file. Other files in the same batch keep going."""
        t.cancelled = True                      # flag the core checks between chunks
        fn = getattr(self.core, "cancel", None)
        if callable(fn):
            try:
                fn(t)
            except Exception:
                import traceback; traceback.print_exc()
        self.update_row(t)

    # ----------------------------------------------------------------- main loop
    def handle_ask(self, ev):
        _, meta, ip, pid, holder, done = ev
        files = meta["files"]
        sender = str(meta.get("sender", ip))
        need_pair = pid not in self.paired and pid not in self.session_paired

        def finish(ok, paired, remember):
            if ok and paired and need_pair:
                if remember:
                    self.paired[pid] = sender
                    self.s["paired"] = self.paired
                    save_settings(self.s)
                else:
                    self.session_paired.add(pid)
            holder["ok"] = ok
            done.set()
            if ok:
                if pid not in self.known:
                    self.known[pid] = {"id": pid, "name": sender, "kind": "laptop", "ip": ip, "port": 0}
                if self.tab != "scan" or self.open_peer != pid:
                    self.show_tab("scan")
                    self.open_peer_page(pid)       # straight to the transfer page

        RequestDialog(self, sender, ip, files, need_pair, finish)

    def tick(self):
        try:
            latest = {}
            try:
                while True:
                    ev = self.core.events.get_nowait()
                    if ev[0] == "xfer":
                        latest[ev[1].id] = ev[1]
                    elif ev[0] == "log":
                        self.msg.configure(text=ev[1])
                    elif ev[0] == "ask":
                        self.handle_ask(ev)
            except queue.Empty:
                pass

            with self.core.lock:
                for p in self.core.peers.values():
                    self.known[p["id"]] = dict(p)

            for t in latest.values():
                if t.peer_id == self.open_peer:
                    if t.id in self.rows:
                        self.update_row(t)
                    else:
                        self.add_row(t)

            if self.open_peer is None and self.tab == "scan":
                self.ip_label.configure(text=f"{KIND_LABEL[self.kind]} · {self.core.ip}")
                self.draw_radar()
            else:
                self.refresh_status()
        except Exception:
            import traceback; traceback.print_exc()
        finally:
            self.after(40, self.tick)

    # --------------------------------------------------------------------- radar
    def draw_radar(self):
        c, T, acc = self.canvas, self.T, self.accent
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 80:
            return
        cx, cy = w / 2, h / 2
        R = max(70, (min(w, h) / 2 - 40) * 0.8)          # radar is 20% smaller than before

        for i in (1, 2, 3):
            r = R * i / 3
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=T["ring"], width=1)

        self.angle = (self.angle + 3) % 360
        for i in range(36):
            a = math.radians(self.angle - i * 1.6)
            k = 1 - i / 36
            c.create_line(cx, cy, cx + R * math.cos(a), cy - R * math.sin(a),
                          fill=mix(T["bg"], acc, (0.30 if self.s["theme"] == "dark" else 0.42) * k * k), width=4)

        with self.core.lock:
            peers = [dict(p) for p in self.core.peers.values()]
        self.hit = []
        for p in peers:
            hv = int(hashlib.md5(p["id"].encode()).hexdigest()[:8], 16)
            ang = math.radians(hv % 360)
            rad = R * (0.45 + 0.45 * (((hv >> 9) % 100) / 100))
            x, y = cx + rad * math.cos(ang), cy - rad * math.sin(ang)
            c.create_oval(x - 40, y - 40, x + 40, y + 40, fill=T["card"],
                          outline=T["border"] if self.s["theme"] == "light" else mix(T["bg"], acc, 0.6), width=2)
            c.create_image(x, y, image=tk_icon(device_icon(p["kind"]), acc, 44))
            c.create_text(x, y + 56, text=shorten(p["name"], 22), fill=T["text"], font=(FONT, 10, "bold"))
            c.create_text(x, y + 71, text=p["ip"], fill=T["muted"], font=(FONT, 8))
            self.hit.append((p, x, y))

        c.create_oval(cx - 36, cy - 36, cx + 36, cy + 36, fill=T["card"], outline=acc, width=3)
        c.create_image(cx, cy, image=tk_icon(device_icon(self.kind), T["text"], 44))
        c.create_text(cx, cy + 54, text=f"{self.core.name} (you)", fill=T["muted"], font=(FONT, 9))

        if not peers:
            c.create_text(cx, h - 30, fill=T["muted"], font=(FONT, 11),
                          text="Scanning… open the app on another device on the same Wi-Fi")

    def on_close(self):
        self.core.stop()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
