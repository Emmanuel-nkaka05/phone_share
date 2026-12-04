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
    "light": dict(bg="#F4F6FA", panel="#FFFFFF", card="#FFFFFF", text="#111827",
                  muted="#6B7280", ring="#D5DBE6", line="#E2E7EF", ok="#16A34A", bad="#DC2626"),
    "dark": dict(bg="#0B1220", panel="#121C30", card="#162238", text="#E5EDF7",
                 muted="#8A9BB5", ring="#22324F", line="#22324F", ok="#34D399", bad="#F87171"),
}
ACCENTS = {"Teal": "#0EA5A4", "Blue": "#2563EB", "Purple": "#7C3AED",
           "Orange": "#F97316", "Pink": "#DB2777", "Green": "#16A34A"}


# ------------------------------------------------------------------ helpers
def mix(a, b, t):
    pa = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    pb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * t) for x, y in zip(pa, pb))


def load_settings():
    s = {"theme": "light", "accent": "Teal", "name": socket.gethostname(), "kind": "laptop",
         "save_dir": str(Path.home() / "Downloads" / "LANHub")}
    try:
        s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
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
        self.core = Core(self.s["name"], self.s["kind"], self.s["save_dir"])
        self.core.start()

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
                        border_width=1, border_color=T["line"])
        return ctk.CTkButton(parent, text=text, command=cmd, image=image, font=(FONT, 13, "bold"),
                             corner_radius=10, height=36, **opts, **kw)

    def set_theme(self, theme):
        self.s["theme"] = theme
        save_settings(self.s)
        self.after(10, self.build)

    def set_accent(self, name):
        self.s["accent"] = name
        save_settings(self.s)
        self.after(10, self.build)

    # ------------------------------------------------------------------ build
    def build(self):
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
        self.home.tkraise()

    def _build_home(self):
        T, acc = self.T, self.accent
        h = self.home
        h.columnconfigure(0, weight=1)
        h.rowconfigure(0, weight=1)

        self.canvas = ctk.CTkCanvas(h, bg=T["bg"], highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.canvas.bind("<Button-1>", self.on_canvas_click)

        side = ctk.CTkFrame(h, width=320, corner_radius=0, fg_color=T["panel"])
        side.grid(row=0, column=1, sticky="ns")
        side.grid_propagate(False)
        pad = dict(padx=20)

        ctk.CTkLabel(side, text="LAN Transfer Hub", font=(FONT, 21, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(22, 0), **pad)
        self.ip_label = ctk.CTkLabel(side, text=self.core.ip, text_color=T["muted"], font=(FONT, 12))
        self.ip_label.pack(anchor="w", **pad)
        ctk.CTkLabel(side, text="Click a device on the radar to connect and send files.",
                     text_color=T["muted"], font=(FONT, 12), wraplength=270, justify="left"
                     ).pack(anchor="w", pady=(8, 10), **pad)

        ctk.CTkLabel(side, text="This device", font=(FONT, 12, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(8, 4), **pad)
        self.name_var = ctk.StringVar(value=self.core.name)
        entry = ctk.CTkEntry(side, textvariable=self.name_var, height=34)
        entry.pack(fill="x", pady=(0, 6), **pad)
        entry.bind("<KeyRelease>", self.on_name)
        self.type_menu = ctk.CTkOptionMenu(side, values=["laptop", "desktop", "phone"],
                                           command=self.on_kind, fg_color=acc,
                                           button_color=mix(acc, "#000000", 0.15),
                                           button_hover_color=mix(acc, "#000000", 0.3), height=34)
        self.type_menu.set(self.core.kind)
        self.type_menu.pack(fill="x", **pad)

        ctk.CTkLabel(side, text="Appearance", font=(FONT, 12, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(18, 4), **pad)
        row = ctk.CTkFrame(side, fg_color="transparent")
        row.pack(fill="x", **pad)
        for i, (label, key) in enumerate((("Light", "light"), ("Dark", "dark"))):
            kind = "primary" if self.s["theme"] == key else "ghost"
            b = self.btn(row, label, lambda k=key: self.set_theme(k), kind, width=120)
            b.grid(row=0, column=i, padx=(0, 8))
        sw = ctk.CTkFrame(side, fg_color="transparent")
        sw.pack(fill="x", pady=(10, 0), **pad)
        for i, (name, color) in enumerate(ACCENTS.items()):
            selected = name == self.s["accent"]
            ctk.CTkButton(sw, text="", width=30, height=30, corner_radius=15, fg_color=color,
                          hover_color=mix(color, "#000000", 0.2),
                          border_width=3 if selected else 0, border_color=T["text"],
                          command=lambda n=name: self.set_accent(n)).grid(row=0, column=i, padx=(0, 7))

        ctk.CTkLabel(side, text="Files", font=(FONT, 12, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(18, 4), **pad)
        self.btn(side, "  Open received folder", lambda: open_path(self.core.save_dir), "ghost",
                 image=ctk_icon("open-folder", T["text"], 18)).pack(fill="x", pady=3, **pad)
        self.btn(side, "  Change save folder…", self.pick_folder, "ghost",
                 image=ctk_icon("folder", T["text"], 18)).pack(fill="x", pady=3, **pad)
        self.folder_label = ctk.CTkLabel(side, text=str(self.core.save_dir), text_color=T["muted"],
                                         font=(FONT, 11), wraplength=270, justify="left")
        self.folder_label.pack(anchor="w", pady=(2, 0), **pad)

        ctk.CTkLabel(side, text="Phones without the app", font=(FONT, 12, "bold"),
                     text_color=T["text"]).pack(anchor="w", pady=(18, 4), **pad)
        self.btn(side, "Browser link (QR)", self.show_qr, "ghost").pack(fill="x", pady=3, **pad)
        self.btn(side, "Share files to browsers…", self.share_to_web, "ghost").pack(fill="x", pady=3, **pad)

        self.msg = ctk.CTkLabel(side, text="", text_color=T["muted"], font=(FONT, 11),
                                wraplength=270, justify="left")
        self.msg.pack(anchor="w", pady=(12, 0), **pad)

    # ----------------------------------------------------------- home actions
    def on_name(self, _e=None):
        self.core.name = self.name_var.get().strip() or "Device"
        self.s["name"] = self.core.name
        save_settings(self.s)

    def on_kind(self, v):
        self.core.kind = v
        self.s["kind"] = v
        save_settings(self.s)

    def pick_folder(self):
        d = filedialog.askdirectory(initialdir=self.core.save_dir)
        if d:
            self.core.save_dir = Path(d)
            self.s["save_dir"] = d
            save_settings(self.s)
            self.folder_label.configure(text=d)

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
                            border_width=1, border_color=T["line"])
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
        row = dict(card=card, name=name, sub=sub, bar=bar, open=open_btn)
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
        row["sub"].configure(text=text, text_color=color)
        if t.state in ("failed", "declined"):
            row["bar"].grid_remove()
        if t.incoming and t.state == "done" and t.path:
            row["open"].grid()

    # ----------------------------------------------------------------- main loop
    def handle_ask(self, ev):
        _, meta, ip, pid, holder, done = ev
        files = meta["files"]
        names = "\n".join(f"  {f['name']} ({human(f['size'])})" for f in files[:8])
        if len(files) > 8:
            names += f"\n  …and {len(files) - 8} more"
        ok = messagebox.askyesno("Incoming files",
                                 f"{meta.get('sender', ip)} wants to send:\n\n{names}\n\nAccept?")
        holder["ok"] = ok
        done.set()
        if ok:
            if pid not in self.known:
                self.known[pid] = {"id": pid, "name": str(meta.get("sender", ip)),
                                   "kind": "laptop", "ip": ip, "port": 0}
            if self.open_peer != pid:
                self.open_peer_page(pid)

    def tick(self):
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

        if self.open_peer is None:
            self.ip_label.configure(text=self.core.ip)
            self.draw_radar()
        else:
            self.refresh_status()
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
                          fill=mix(T["bg"], acc, 0.30 * k * k), width=4)

        with self.core.lock:
            peers = [dict(p) for p in self.core.peers.values()]
        self.hit = []
        for p in peers:
            hv = int(hashlib.md5(p["id"].encode()).hexdigest()[:8], 16)
            ang = math.radians(hv % 360)
            rad = R * (0.45 + 0.45 * (((hv >> 9) % 100) / 100))
            x, y = cx + rad * math.cos(ang), cy - rad * math.sin(ang)
            c.create_oval(x - 40, y - 40, x + 40, y + 40, fill=T["panel"],
                          outline=mix(T["bg"], acc, 0.6), width=2)
            c.create_image(x, y, image=tk_icon(device_icon(p["kind"]), acc, 44))
            c.create_text(x, y + 56, text=shorten(p["name"], 22), fill=T["text"], font=(FONT, 10, "bold"))
            c.create_text(x, y + 71, text=p["ip"], fill=T["muted"], font=(FONT, 8))
            self.hit.append((p, x, y))

        c.create_oval(cx - 36, cy - 36, cx + 36, cy + 36, fill=T["panel"], outline=acc, width=2)
        c.create_image(cx, cy, image=tk_icon(device_icon(self.core.kind), T["text"], 44))
        c.create_text(cx, cy + 54, text=f"{self.core.name} (you)", fill=T["muted"], font=(FONT, 9))

        if not peers:
            c.create_text(cx, h - 30, fill=T["muted"], font=(FONT, 11),
                          text="Scanning… open the app on another device on the same Wi-Fi")

    def on_close(self):
        self.core.stop()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
