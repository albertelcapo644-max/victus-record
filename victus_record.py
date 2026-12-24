"""
Victus Record — grabador de pantalla optimizado para Windows.

Cómo funciona (por qué gasta poco):
  * Captura con Windows Graphics Capture: la imagen se toma en la GPU, sin el lento
    BitBlt de GDI.
  * Con NVIDIA la imagen pasa de la captura a NVENC sin salir de la GPU (casi 0 % CPU).
    Si no, Quick Sync (Intel) y, como último recurso, x264 por CPU.
    Al arrancar se prueba cada opción y se elige la mejor que funcione en tu PC.
  * FPS variable por defecto: si la pantalla no cambia, no se codifican frames repetidos.
  * Graba a .mkv (si se cuelga el PC no pierdes el vídeo) y al terminar lo pasa a .mp4
    sin recodificar (tarda un segundo).
  * Audio del sistema por WASAPI loopback + micrófono opcional, mezclados en ffmpeg.

Atajo global (se puede cambiar): F9 empieza / para la grabación, aunque estés dentro de un juego.

Requisitos: ffmpeg en el PATH (8.1 o más nuevo) y  pip install pyaudiowpatch
Para NVENC en GPUs GTX 10 (driver 580) se usa ffmpeg-nvenc/ffmpeg.exe (8.1.1): las
versiones más nuevas de ffmpeg piden el driver 610, que esas GPUs no reciben.
"""

import collections
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import platform
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import wave
from datetime import datetime
from pathlib import Path
from tkinter import colorchooser, filedialog, ttk

WINDOWS = sys.platform == "win32"  # en Linux, victus_linux.py sustituye lo propio de Windows
if WINDOWS:
    import winsound

try:
    from PIL import Image, ImageGrab, ImageTk
except ImportError:  # sin Pillow no hay capturas de pantalla
    Image = ImageGrab = ImageTk = None

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # el grabador funciona sin audio del sistema
    pyaudio = None

APP_VERSION = "1.1.0"
FROZEN = getattr(sys, "frozen", False)  # True en la versión instalada (.exe)
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
if FROZEN:  # instalado: la configuración va a %APPDATA%\Victus Record
    DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "Victus Record"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
else:
    DATA_DIR = APP_DIR
CONFIG_FILE = DATA_DIR / "config.json"
DIAG_FILE = DATA_DIR / "diagnostico.txt"  # informe de la última comprobación
DEFAULT_OUT = Path.home() / "Videos" / "Grabaciones"

NO_WINDOW = 0x08000000 if WINDOWS else 0
ABOVE_NORMAL = 0x00008000 if WINDOWS else 0

# La versión instalada lleva su propio ffmpeg (8.1.1) y lo usa para todo. Al ejecutarlo
# desde el código se usa el ffmpeg del PATH y el 8.1.1 de ffmpeg-nvenc solo para NVENC.
_bundled = APP_DIR / "ffmpeg" / "ffmpeg.exe"
_nv = APP_DIR / "ffmpeg-nvenc" / "ffmpeg.exe"
FFMPEG = str(_bundled) if _bundled.exists() else "ffmpeg"
FFMPEG_NV = str(_nv) if _nv.exists() else FFMPEG


def ffmpeg_for(method):
    return FFMPEG_NV if method == "nvenc" else FFMPEG


QUALITY = {"Alta": 20, "Media": 25, "Baja": 30}  # menor = mejor calidad, más MB


# --------------------------------------------------------------------------- utilidades

def run_quiet(args, timeout=15):
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=NO_WINDOW)


# ---- lo que depende del sistema (victus_linux.py trae la versión de Linux de cada una)

def open_path(path):
    """Abre un archivo o carpeta con su programa predeterminado."""
    os.startfile(path)


def reveal_path(path):
    """Muestra el archivo seleccionado en el explorador."""
    subprocess.Popen(["explorer", "/select,", str(path)])


def play_wav(path):
    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


def screen_size():
    """Tamaño de la pantalla principal."""
    m = ctypes.windll.user32.GetSystemMetrics
    return m(0), m(1)


def virtual_screen():
    """(x, y, ancho, alto) del escritorio que forman todas las pantallas."""
    m = ctypes.windll.user32.GetSystemMetrics
    return m(76), m(77), m(78), m(79)


def foreground_window():
    return ctypes.windll.user32.GetForegroundWindow()


def window_exists(hwnd):
    return bool(ctypes.windll.user32.IsWindow(hwnd))


def window_minimized(hwnd):
    return bool(ctypes.windll.user32.IsIconic(hwnd))


def toplevel_hwnd(root):
    """Identificador de la ventana principal para el sistema."""
    return ctypes.windll.user32.GetParent(root.winfo_id())


def mic_input_args(device):
    return ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={device}"]


def cam_input_args(device, fast):
    src = ["-f", "dshow", "-rtbufsize", "64M"]
    if fast:
        src += ["-vcodec", "mjpeg", "-video_size", f"{CAM_W}x{CAM_H}", "-framerate", "30"]
    return src + ["-i", f"video={device}"]


def bubble_transparency(top, key):
    """Hace transparente el color key de la burbuja de la webcam."""
    top.attributes("-transparentcolor", key)


def bubble_shape(top, mask):
    """Recorta la ventana con la máscara (solo en Linux; en Windows basta el color)."""


def overlay_style(win):
    """Aviso flotante: deja pasar los clics, no roba el foco y no sale en las grabaciones."""
    u32 = ctypes.windll.user32
    hwnd = u32.GetParent(win.winfo_id())
    ex = u32.GetWindowLongPtrW(wt.HWND(hwnd), -20)
    # WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE: sin clics, sin barra de tareas
    u32.SetWindowLongPtrW(wt.HWND(hwnd), -20, ex | 0x20 | 0x80 | 0x8000000)
    u32.SetWindowDisplayAffinity(wt.HWND(hwnd), 0x11)  # WDA_EXCLUDEFROMCAPTURE


def bind_wheel(widget, callback):
    """callback(+1) al girar la rueda hacia arriba, callback(-1) hacia abajo."""
    widget.bind("<MouseWheel>", lambda e: callback(1 if e.delta > 0 else -1))


def prepare_source(app, src, go):
    """Paso previo a grabar (en Linux con Wayland, el permiso del sistema). Después llama a go(src)."""
    go(src)


MONITOR_RECTS = []  # (izq, arriba, der, abajo) de cada pantalla, en píxeles reales


def list_monitors():
    """Devuelve [(indice, 'Pantalla 1  1920x1080 (principal)'), ...] en el orden de Windows."""
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
    except Exception:
        pass
    mons = []

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                    ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, wt.HMONITOR, wt.HDC,
                              ctypes.POINTER(wt.RECT), wt.LPARAM)

    def cb(hmon, _hdc, _rect, _lp):
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(mi)
        user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
        r = mi.rcMonitor
        primary = " (principal)" if mi.dwFlags & 1 else ""
        mons.append(f"{r.right - r.left}x{r.bottom - r.top}{primary}")
        rects.append((r.left, r.top, r.right, r.bottom))
        return 1

    rects = []
    user32.EnumDisplayMonitors(None, None, proc(cb), 0)
    MONITOR_RECTS[:] = rects
    return [(i, f"Pantalla {i + 1}  {m}") for i, m in enumerate(mons)] or [(0, "Pantalla 1")]


def list_mics():
    """Micrófonos DirectShow: [(nombre visible, nombre alternativo para ffmpeg)]."""
    out = run_quiet([FFMPEG, "-hide_banner", "-list_devices", "true",
                     "-f", "dshow", "-i", "dummy"]).stderr
    mics, last = [], None
    for line in out.splitlines():
        m = re.search(r'"(.+)" \(audio\)', line)
        if m:
            last = m.group(1)
            continue
        m = re.search(r'Alternative name "(.+)"', line)
        if m and last:
            mics.append((last, m.group(1)))
            last = None
    return mics


def list_cams():
    """Cámaras DirectShow: [(nombre visible, nombre alternativo para ffmpeg)]."""
    out = run_quiet([FFMPEG, "-hide_banner", "-list_devices", "true",
                     "-f", "dshow", "-i", "dummy"]).stderr
    cams, last = [], None
    for line in out.splitlines():
        m = re.search(r'"(.+)" \(video\)', line)
        if m:
            last = m.group(1)
            continue
        m = re.search(r'Alternative name "(.+)"', line)
        if m and last:
            cams.append((last, m.group(1)))
            last = None
    return cams


# --------------------------------------------------------------------------- webcam

CAM_W, CAM_H = 640, 480  # la cámara se lee a 640x480 (MJPEG): ~0,2 núcleos de CPU


def cam_aspect(shape):
    return 1.0 if shape == "Círculo" else CAM_W / CAM_H


def shape_mask(shape, w, h, scale=1):
    """Máscara (L) de la forma de la webcam: círculo o rectángulo redondeado."""
    from PIL import ImageDraw
    m = Image.new("L", (w * scale, h * scale), 0)
    d = ImageDraw.Draw(m)
    if shape == "Círculo":
        d.ellipse((0, 0, w * scale - 1, h * scale - 1), fill=255)
    else:
        d.rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius=int(min(w, h) * 0.12 * scale), fill=255)
    return m.resize((w, h), Image.LANCZOS) if scale > 1 else m


def shape_ring(shape, w, h, color, scale=3):
    """Borde de color (RGBA) alrededor de la forma, suavizado."""
    from PIL import ImageDraw
    big = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    t = max(2, int(min(w, h) * 0.025)) * scale
    box = (t // 2, t // 2, w * scale - 1 - t // 2, h * scale - 1 - t // 2)
    if shape == "Círculo":
        d.ellipse(box, outline=color, width=t)
    else:
        d.rounded_rectangle(box, radius=int(min(w, h) * 0.12 * scale), outline=color, width=t)
    return big.resize((w, h), Image.LANCZOS)


def crop_to_aspect(img, aspect):
    w, h = img.size
    if w / h > aspect:
        nw = int(h * aspect)
        return img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    nh = int(w / aspect)
    return img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))


class WebcamFeed:
    """Lee la webcam con ffmpeg (una sola vez) y reparte los frames: a la burbuja de vista
    previa y, si hace falta, a la grabación (modos Ventana y Juego) por TCP local."""

    def __init__(self, device):
        self.device = device
        self.latest, self.frame_id = None, 0
        self.error = None
        self.proc = None
        self.sink = None
        self.sink_lock = threading.Lock()
        self.running = True
        threading.Thread(target=self._run, daemon=True).start()

    def _open(self, fast):
        src = cam_input_args(self.device, fast)
        vf = [] if fast else ["-vf", f"scale={CAM_W}:{CAM_H}"]
        return subprocess.Popen([FFMPEG, "-hide_banner", "-loglevel", "error"] + src + vf +
                                ["-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def _run(self):
        size = CAM_W * CAM_H * 3
        for fast in (True, False):  # MJPEG 640x480 si la cámara lo admite; si no, lo que dé
            if not self.running:
                return
            self.proc = self._open(fast)
            got = False
            while self.running:
                buf = self.proc.stdout.read(size)
                if len(buf) < size:
                    break
                got = True
                self.latest = buf
                self.frame_id += 1
                with self.sink_lock:
                    if self.sink:
                        try:
                            self.sink.sendall(buf)
                        except OSError:
                            self.sink = None
            if got or not self.running:
                break
            err = self.proc.stderr.read().decode("utf-8", "replace").strip().splitlines()
            self.error = err[-1] if err else "no se pudo abrir la cámara"
        if self.running and not self.latest:
            self.error = self.error or "no se pudo abrir la cámara"

    def attach(self, port, alive):
        """Empieza a enviar frames a un ffmpeg que escucha en ese puerto."""
        deadline = time.time() + 10
        while True:
            if not alive():
                raise RuntimeError("ffmpeg (webcam) se cerró al arrancar")
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        with self.sink_lock:
            self.sink = s

    def detach(self):
        with self.sink_lock:
            s, self.sink = self.sink, None
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
                s.close()
            except OSError:
                pass

    def stop(self):
        self.running = False
        self.detach()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


class CamBubble:
    """Ventana flotante con la webcam: siempre encima, se arrastra con el ratón y la rueda
    cambia el tamaño. En los modos Pantalla y Región se graba tal cual se ve."""

    KEY = "#010203"  # color que Windows vuelve transparente (esquinas de la forma)

    def __init__(self, root, feed, cfg, on_change):
        self.root, self.feed, self.cfg, self.on_change = root, feed, cfg, on_change
        self.top = tk.Toplevel(root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.configure(bg=self.KEY)
        bubble_transparency(self.top, self.KEY)
        self.label = tk.Label(self.top, bg=self.KEY, bd=0, cursor="fleur")
        self.label.pack()
        self.photo, self.shown_id, self._mask_key = None, -1, None
        self.label.bind("<ButtonPress-1>", self._press)
        self.label.bind("<B1-Motion>", self._drag)
        self.label.bind("<ButtonRelease-1>", lambda _e: self.on_change())
        bind_wheel(self.label, self._wheel)
        self.place()
        self._loop()

    # tamaño y posición en píxeles reales de pantalla
    def size(self):
        w = int(self.cfg.get("cam_size", 260))
        return w, int(round(w / cam_aspect(self.cfg.get("cam_shape", "Círculo"))))

    def place(self):
        w, h = self.size()
        pos = self.cfg.get("cam_pos")
        if not pos:  # por defecto: abajo a la derecha de la pantalla principal
            sw, sh = screen_size()
            pos = [sw - w - 40, sh - h - 100]
            self.cfg["cam_pos"] = pos
        self.top.geometry(f"{w}x{h}+{int(pos[0])}+{int(pos[1])}")
        self.shown_id = -1  # redibujar con el nuevo tamaño

    def rect(self):
        """Rectángulo absoluto (l, t, r, b) de la burbuja."""
        x, y = self.cfg["cam_pos"]
        w, h = self.size()
        return (int(x), int(y), int(x) + w, int(y) + h)

    def _press(self, e):
        self._off = (e.x_root - self.top.winfo_x(), e.y_root - self.top.winfo_y())

    def _drag(self, e):
        x, y = e.x_root - self._off[0], e.y_root - self._off[1]
        self.cfg["cam_pos"] = [x, y]
        self.top.geometry(f"+{x}+{y}")

    def _wheel(self, step):
        w = int(self.cfg.get("cam_size", 260)) + 20 * step
        self.set_size(w)
        self.on_change()

    def set_size(self, w):
        old_w, old_h = self.size()
        self.cfg["cam_size"] = max(120, min(640, int(w)))
        nw, nh = self.size()
        x, y = self.cfg["cam_pos"]  # crecer/encoger desde el centro
        self.cfg["cam_pos"] = [x - (nw - old_w) // 2, y - (nh - old_h) // 2]
        self.place()

    def _loop(self):
        if not self.top.winfo_exists():
            return
        fid = self.feed.frame_id
        if fid != self.shown_id and self.feed.latest:
            self.shown_id = fid
            self._render()
        self.root.after(30, self._loop)

    def _render(self):
        shape = self.cfg.get("cam_shape", "Círculo")
        w, h = self.size()
        img = Image.frombuffer("RGB", (CAM_W, CAM_H), self.feed.latest, "raw", "RGB", 0, 1)
        img = crop_to_aspect(img, cam_aspect(shape)).resize((w, h), Image.BILINEAR)
        if self.cfg.get("cam_mirror", True):
            img = img.transpose(Image.FLIP_LEFT_RIGHT)
        key = (shape, w, h, ACCENT)
        if key != self._mask_key:
            self._mask_key = key
            self._mask = shape_mask(shape, w, h)
            self._ring = shape_ring(shape, w, h, ACCENT)
            kc = tuple(int(self.KEY[i:i + 2], 16) for i in (1, 3, 5))
            self._bg = Image.new("RGB", (w, h), kc)
            bubble_shape(self.top, self._mask)
        out = Image.composite(img, self._bg, self._mask.point(lambda v: 255 if v > 127 else 0))
        out.paste(self._ring, (0, 0), self._ring)
        self.photo = ImageTk.PhotoImage(out)
        self.label.config(image=self.photo)

    def destroy(self):
        try:
            self.top.destroy()
        except tk.TclError:
            pass


# --------------------------------------------------------------------------- fuentes web (como en OBS)

WEB_TITLE = "Victus Web · "
try:
    import importlib.util
    WEBVIEW_OK = importlib.util.find_spec("webview") is not None
except Exception:
    WEBVIEW_OK = False
# El mismo CSS que OBS pone por defecto en sus fuentes de navegador: fondo transparente.
OBS_CSS = "body { background-color: rgba(0, 0, 0, 0) !important; margin: 0px auto; overflow: hidden; }"


def run_web_source(spec_json):
    """Proceso aparte para una fuente web: ventana sin bordes, transparente y siempre encima.

    Usa WebView2 (el motor de Edge, incluido en Windows 10/11) a través de pywebview.
    """
    spec = json.loads(spec_json)
    import webview  # solo en este proceso: no carga nada en la ventana principal
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    title = WEB_TITLE + spec["id"]
    # tamaño pedido a pywebview (lógico, ya corregido por la ventana principal); la posición
    # exacta la pone la ventana principal moviéndola
    w, h = (int(v) for v in spec["req"])
    win = webview.create_window(title, spec["url"], x=0, y=0, width=w, height=h, frameless=True,
                                on_top=True, transparent=True, easy_drag=True, shadow=False,
                                focus=False, min_size=(60, 40))
    css = OBS_CSS + "\n" + spec.get("css", "")
    # además del CSS, un cuadradito de 8 px casi transparente (2-3 %) que cambia 4 veces por
    # segundo: así la captura de Windows recibe imágenes aunque la página esté quieta (si no,
    # ffmpeg se queda esperando). Con 1 px Windows no lo cuenta como cambio.
    js = ("(function(){var s=document.createElement('style');s.textContent=%s;"
          "(document.head||document.documentElement).appendChild(s);"
          "var k=document.createElement('div');k.style.cssText='position:fixed;right:0;bottom:0;"
          "width:8px;height:8px;pointer-events:none;z-index:2147483647';"
          "document.documentElement.appendChild(k);var t=0;setInterval(function(){t^=1;"
          "k.style.background=t?'rgba(0,0,0,0.02)':'rgba(0,0,0,0.03)';},250);})();") % json.dumps(css)

    def on_loaded():
        try:
            win.evaluate_js(js)
        except Exception:
            pass

    win.events.loaded += on_loaded

    def setup():
        hwnd = 0
        for _ in range(200):
            hwnd = u32.FindWindowW(None, title)
            if hwnd:
                break
            time.sleep(0.05)
        if hwnd:
            u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
            ex = u32.GetWindowLongPtrW(hwnd, -20)
            u32.SetWindowLongPtrW(hwnd, -20, ctypes.c_ssize_t(ex | 0x80))  # WS_EX_TOOLWINDOW: fuera de la barra de tareas

        # si Victus Record se cierra (o se cuelga), esta ventana también
        hp = k32.OpenProcess(0x00100000, False, int(spec["ppid"]))  # SYNCHRONIZE
        if hp:
            k32.WaitForSingleObject(hp, 0xFFFFFFFF)
            win.destroy()

    store = DATA_DIR / "web"
    store.mkdir(parents=True, exist_ok=True)
    # sin modo privado: si inicias sesión en una página (chat, alertas), se recuerda
    webview.start(setup, private_mode=False, storage_path=str(store))


class WebSource:
    """Una fuente web abierta desde la ventana principal (su ventana vive en otro proceso)."""

    def __init__(self, spec):
        self.spec = spec
        self.proc = None

    def start(self):
        s = dict(self.spec, ppid=os.getpid())
        if FROZEN:
            args = [sys.executable, "--web-source", json.dumps(s)]
        else:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            args = [str(pyw if pyw.exists() else sys.executable), str(Path(__file__).resolve()),
                    "--web-source", json.dumps(s)]
        self.proc = subprocess.Popen(args, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def hwnd(self):
        return ctypes.windll.user32.FindWindowW(None, WEB_TITLE + self.spec["id"]) if self.alive() else 0

    def rect(self):
        h = self.hwnd()
        if not h:
            return None
        r = wt.RECT()
        ctypes.windll.user32.GetWindowRect(h, ctypes.byref(r))
        return (r.left, r.top, r.right, r.bottom)

    def move(self, x, y):
        """Mueve la ventana a píxeles reales de pantalla. Solo la mueve: cambiarle el tamaño
        desde aquí le quitaría la transparencia (para otro tamaño se vuelve a abrir)."""
        hw = self.hwnd()
        if not hw:
            return False
        return bool(ctypes.windll.user32.SetWindowPos(
            wt.HWND(hw), wt.HWND(-1), int(x), int(y), 0, 0, 0x0001 | 0x0010))  # NOSIZE, NOACTIVATE

    def stop(self):
        if self.alive():
            self.proc.kill()
        self.proc = None


# --------------------------------------------------------------------------- ventanas

_SKIP_EXES = {"explorer.exe", "textinputhost.exe", "applicationframehost.exe",
              "shellexperiencehost.exe", "searchhost.exe", "startmenuexperiencehost.exe",
              "systemsettings.exe", "lockapp.exe"}


def _window_exe(hwnd):
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    pid = wt.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf, size = ctypes.create_unicode_buffer(520), wt.DWORD(520)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        k32.CloseHandle(h)


def window_title(hwnd):
    u32 = ctypes.windll.user32
    n = u32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def is_capturable_window(hwnd, minimized=False):
    u32 = ctypes.windll.user32
    if not hwnd or not u32.IsWindowVisible(hwnd) or (u32.IsIconic(hwnd) and not minimized):
        return False
    if u32.GetWindowLongW(hwnd, -20) & 0x80:  # WS_EX_TOOLWINDOW
        return False
    cloaked = ctypes.c_int(0)  # ventanas "ocultas" de apps UWP / otros escritorios
    ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)
    return not cloaked.value and bool(window_title(hwnd).strip())


def list_windows(exclude=()):
    """Ventanas de aplicaciones abiertas: [(hwnd, título, exe)], en orden de uso reciente."""
    u32 = ctypes.windll.user32
    found = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def cb(hwnd, _lp):
        # también las minimizadas: los juegos a pantalla completa se minimizan al salir de ellos
        if hwnd not in exclude and is_capturable_window(hwnd, minimized=True):
            exe = _window_exe(hwnd)
            if exe.lower() not in _SKIP_EXES:
                found.append((hwnd, window_title(hwnd), exe))
        return True

    u32.EnumWindows(proc(cb), 0)
    return found


def window_label(title, exe):
    title = title if len(title) <= 46 else title[:45] + "…"
    return f"{title}  ·  {exe}" if exe else title


class RegionSelector:
    """Oscurece las pantallas y deja dibujar un rectángulo con el ratón. Esc cancela."""

    def __init__(self, root, on_done, S):
        self.vx, self.vy, vw, vh = virtual_screen()
        self.on_done, self.S, self.start, self.rect = on_done, S, None, None
        self.top = tk.Toplevel(root)
        self.top.overrideredirect(True)
        self.top.geometry(f"{vw}x{vh}+{self.vx}+{self.vy}")
        self.top.attributes("-topmost", True)
        self.top.attributes("-alpha", 0.45)
        self.cv = tk.Canvas(self.top, bg="#000000", highlightthickness=0, cursor="crosshair")
        self.cv.pack(fill="both", expand=True)
        self.cv.create_text(vw / 2, 60 * S, text="Arrastra para elegir la zona a grabar  ·  Esc para cancelar",
                            fill="#ffffff", font=("Segoe UI", 14, "bold"))
        self.cv.bind("<ButtonPress-1>", self._press)
        self.cv.bind("<B1-Motion>", self._drag)
        self.cv.bind("<ButtonRelease-1>", self._release)
        self.top.bind("<Escape>", lambda _e: self._finish(None))
        self.cv.bind("<Button-3>", lambda _e: self._finish(None))
        self.top.focus_force()

    def _press(self, e):
        self.start = (e.x, e.y)

    def _drag(self, e):
        if not self.start:
            return
        self.cv.delete("sel")
        x0, y0 = self.start
        self.cv.create_rectangle(x0, y0, e.x, e.y, outline=ACCENT, width=max(2, 2 * self.S),
                                 fill=ACCENT, stipple="gray25", tags="sel")
        w, h = abs(e.x - x0), abs(e.y - y0)
        self.cv.create_text(min(x0, e.x) + 6, min(y0, e.y) - 14 * self.S, anchor="w", tags="sel",
                            text=f"{w} × {h}", fill="#ffffff", font=("Segoe UI", 11, "bold"))

    def _release(self, e):
        if not self.start:
            return
        x0, y0 = self.start
        l, r = sorted((x0, e.x))
        t, b = sorted((y0, e.y))
        if r - l < 32 or b - t < 32:  # clic sin arrastrar
            self.cv.delete("sel")
            self.start = None
            return
        self._finish((l + self.vx, t + self.vy, r + self.vx, b + self.vy))

    def _finish(self, rect):
        self.top.destroy()
        self.on_done(rect)


def monitor_of_rect(rect):
    """Índice del monitor que contiene el centro del rectángulo."""
    if not MONITOR_RECTS:
        list_monitors()
    cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    for i, (l, t, r, b) in enumerate(MONITOR_RECTS):
        if l <= cx < r and t <= cy < b:
            return i
    return 0


# --------------------------------------------------------------------------- pipelines de vídeo

def monitor_rect(idx):
    if not MONITOR_RECTS:
        list_monitors()
    return MONITOR_RECTS[idx] if idx < len(MONITOR_RECTS) else MONITOR_RECTS[0]


def region_crop(src):
    """Convierte una región absoluta (l, t, r, b) en recortes para gfxcapture (lados pares)."""
    ml, mt, mr, mb = monitor_rect(src["idx"])
    l, t, r, b = src["rect"]
    l, t = max(l, ml) - ml, max(t, mt) - mt
    w = (min(r, mr) - ml - l) // 2 * 2
    h = (min(b, mb) - mt - t) // 2 * 2
    return l, t, (mr - ml) - l - w, (mb - mt) - t - h


# Cómo se captura en este PC (lo decide probe_system):
#   wgc        Windows Graphics Capture; si no funciona se usa GDI (compatible, más lento)
#   nv_direct  NVENC acepta la imagen directamente de la GPU; si no, pasa por la RAM
#   qsv_direct, amf_direct  lo mismo con Intel y AMD (gasta varias veces menos procesador)
CAPTURE = {"wgc": True, "nv_direct": True, "qsv_direct": False, "amf_direct": False}
GPU_VENDORS = {"qsv": "0x8086", "amf": "0x1002"}  # la captura tiene que hacerse en la misma gráfica


def color_tag(matrix="bt709"):
    """Anota en el vídeo con qué fórmula se convirtió el color, para que se vea igual en todas partes."""
    return f",setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace={matrix}"


def to_nv12():
    """Conversión de color en el procesador. Más hilos gastan más CPU: solo en pantallas grandes."""
    w, h = virtual_screen()[2:]
    return (f",scale=flags=fast_bilinear:threads={2 if w * h <= 2560 * 1440 else 4}"
            ":out_color_matrix=bt709:out_range=tv,format=nv12" + color_tag())


def direct_pipeline(method, inp, vf):
    """La imagen capturada va directa al codificador, sin salir de la gráfica."""
    if method == "nvenc":  # NVENC convierte siempre con la fórmula 601
        return inp, vf + color_tag("smpte170m")
    inp = ["-init_hw_device", f"d3d11va=dx,vendor_id={GPU_VENDORS[method]}", "-filter_hw_device", "dx"] + inp
    return inp, vf + color_tag() + (",hwmap=derive_device=qsv,format=qsv" if method == "qsv" else "")


def window_rect(hwnd):
    """Rectángulo visible de una ventana (sin la sombra)."""
    r = wt.RECT()
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)):
        ctypes.windll.user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def fullscreen_monitor(hwnd):
    """Índice del monitor que la ventana cubre entero, o None si no está a pantalla completa."""
    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
    u32 = ctypes.WinDLL("user32")  # instancia propia: sus tipos no afectan al resto del programa
    u32.MonitorFromWindow.restype = ctypes.c_void_p
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    if not u32.GetMonitorInfoW(ctypes.c_void_p(u32.MonitorFromWindow(wt.HWND(hwnd), 2)), ctypes.byref(mi)):
        return None
    if u32.GetWindowLongW(wt.HWND(hwnd), -16) & 0xC00000 == 0xC00000:
        return None  # con barra de título: ventana maximizada, no pantalla completa
    m = mi.rcMonitor
    l, t, r, b = window_rect(hwnd)
    if l > m.left or t > m.top or r < m.right or b < m.bottom:
        return None
    list_monitors()  # el juego puede haber cambiado la resolución
    return monitor_of_rect((m.left, m.top, m.right, m.bottom))


def gdi_rect(src):
    """Zona de la pantalla que corresponde a la fuente, recortada al escritorio y con lados pares."""
    kind = src.get("kind", "monitor")
    if kind in ("window", "game"):
        l, t, r, b = window_rect(src["hwnd"])
    elif kind == "region":
        l, t, r, b = src["rect"]
    else:
        l, t, r, b = monitor_rect(src.get("idx", 0))
    vx, vy, vw, vh = virtual_screen()
    l, t, r, b = max(l, vx), max(t, vy), min(r, vx + vw), min(b, vy + vh)
    w, h = (r - l) // 2 * 2, (b - t) // 2 * 2
    if w < 16 or h < 16:
        raise ValueError("La ventana está minimizada o fuera de la pantalla")
    return l, t, w, h


def capture_source(src, fps):
    """Fuente de vídeo según el modo. Devuelve (args de entrada, filtro, ¿frames en GPU?).

    src = {"kind": "monitor", "idx": 0}            pantalla completa de un monitor
          {"kind": "desktop"}                      todo el escritorio (varios monitores)
          {"kind": "region", "idx": 0, "rect": (l, t, r, b)}
          {"kind": "window", "hwnd": 1234}         una aplicación (aunque esté tapada)
          {"kind": "game", "hwnd": 1234}           juego: sin cursor de Windows y se adapta
                                                   si el juego cambia de resolución
    """
    kind = src.get("kind", "monitor")
    if kind == "desktop":
        # Windows Graphics Capture no une monitores: para el escritorio entero se usa GDI
        return (["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1", "-i", "desktop"],
                "crop=trunc(iw/2)*2:trunc(ih/2)*2", False)
    if not CAPTURE["wgc"]:
        l, t, w, h = gdi_rect(src)
        return (["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "0" if kind == "game" or src.get("game") else "1",
                 "-offset_x", str(l), "-offset_y", str(t), "-video_size", f"{w}x{h}", "-i", "desktop"],
                "null", False)
    cap = f"gfxcapture=max_framerate={fps}"
    if kind == "region":
        cl, ct, cr, cb = region_crop(src)
        cap += (f":monitor_idx={src['idx']}:capture_cursor=1:crop_left={cl}:crop_top={ct}"
                f":crop_right={cr}:crop_bottom={cb}")
    elif kind in ("window", "game"):
        cursor = 0 if kind == "game" else 1  # los juegos dibujan su propio cursor
        cap += (f":hwnd={src['hwnd']}:capture_cursor={cursor}:width=-2:height=-2"
                ":resize_mode=scale_aspect")
    else:
        cap += f":monitor_idx={src.get('idx', 0)}:capture_cursor={0 if src.get('game') else 1}"
        if src.get("game"):  # se adapta si el juego cambia la resolución de la pantalla
            cap += ":width=-2:height=-2:resize_mode=scale_aspect"
    return [], cap, True


def video_pipeline(method, src, fps):
    """Devuelve (args de entrada, filtro) para la fuente y el método de codificación."""
    if isinstance(src, int):
        src = {"kind": "monitor", "idx": src}
    inp, vf, on_gpu = capture_source(src, fps)
    direct = CAPTURE.get({"nvenc": "nv_direct"}.get(method, f"{method}_direct"))
    if (on_gpu and direct) or (method == "nvenc" and not on_gpu):
        return direct_pipeline(method, inp, vf)
    if on_gpu:  # se baja a la RAM y convierte el procesador
        vf += ",hwdownload,format=bgra"
    return inp, vf + to_nv12()


def encoder_args(method, codec, q):
    hevc = codec == "H.265"
    if method == "nvenc":
        return ["-c:v", "hevc_nvenc" if hevc else "h264_nvenc", "-preset", "p4",
                "-tune", "ll", "-rc", "vbr", "-cq", str(q), "-b:v", "0", "-bf", "0"]
    if method == "amf":
        args = ["-c:v", "hevc_amf" if hevc else "h264_amf", "-usage", "lowlatency",
                "-quality", "speed", "-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q)]
        return args if hevc else args + ["-bf", "0"]
    if method == "qsv":
        # sin B-frames: menos latencia y timestamps limpios con FPS variable
        args = ["-c:v", "hevc_qsv" if hevc else "h264_qsv", "-preset", "veryfast",
                "-global_quality", str(q), "-bf", "0", "-async_depth", "4"]
        return args + (["-profile:v", "main"] if hevc else ["-look_ahead", "0"])
    w, h = virtual_screen()[2:]  # menos hilos gastan menos en total; con pantallas grandes hacen falta
    args = ["-c:v", "libx265" if hevc else "libx264", "-preset", "superfast",
            "-crf", str(q + 2), "-threads", "3" if w * h <= 1920 * 1200 and not hevc else "6"]
    # sin cola de imágenes en espera: ~100 MB de RAM en vez de ~270, igual de rápido y mismo tamaño
    return args if hevc else args + ["-tune", "zerolatency"]


METHOD_NAMES = {"nvenc": "NVIDIA NVENC (GPU)", "amf": "AMD AMF (GPU)", "qsv": "Intel Quick Sync (GPU)",
                "x264": "Procesador (x264)"}


def gpu_names():
    """Tarjetas gráficas y versión del driver (del registro de Windows), para el diagnóstico."""
    import winreg
    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    names = []
    for i in range(16):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{base}\\{i:04d}") as k:
                text = (f"{winreg.QueryValueEx(k, 'DriverDesc')[0]} "
                        f"(driver {winreg.QueryValueEx(k, 'DriverVersion')[0]})")
        except OSError:
            continue
        if text not in names:
            names.append(text)
    return names


def _probe(args, timeout=20):
    """Ejecuta una prueba de ffmpeg. Devuelve (¿funciona?, texto del error)."""
    try:
        r = run_quiet(args, timeout=timeout)
        return r.returncode == 0, r.stderr.strip()[:700] or f"código {r.returncode}"
    except subprocess.TimeoutExpired:
        return False, f"sin respuesta en {timeout} s"
    except OSError as e:
        return False, f"no se pudo ejecutar ffmpeg: {e}"


def probe_system(monitor=0):
    """Prueba por separado la captura y los codificadores, para que un fallo no tape al otro.

    Devuelve (codificadores que funcionan, del más ligero al más pesado; ajustes de CAPTURE;
    informe de texto).
    """
    head = ["-hide_banner", "-loglevel", "error", "-y"]
    null = ["-f", "null", "-"]
    grab = f"gfxcapture=max_framerate=30:monitor_idx={max(0, monitor)}:capture_cursor=1"
    l, t, w, h = gdi_rect({"kind": "monitor", "idx": max(0, monitor)})
    tests = {
        "captura Windows": [FFMPEG] + head + ["-filter_complex", grab + ",hwdownload,format=bgra",
                                              "-frames:v", "1"] + null,
        "captura GDI": [FFMPEG] + head + ["-f", "gdigrab", "-offset_x", str(l), "-offset_y", str(t),
                                          "-video_size", f"{w}x{h}", "-i", "desktop", "-frames:v", "1"] + null,
        "nvenc directo": [FFMPEG_NV] + head + ["-filter_complex", grab, "-frames:v", "1"] +
                         encoder_args("nvenc", "H.264", 25) + null,
    }
    for m in GPU_VENDORS:
        inp, vf = direct_pipeline(m, [], grab)
        for name, codec in ((f"{m} directo", "H.264"), (f"{m} directo H.265", "H.265")):
            tests[name] = [FFMPEG] + head + inp + ["-filter_complex", vf, "-frames:v", "5"] + \
                encoder_args(m, codec, 25) + null
    for m in METHOD_NAMES:  # imagen sintética: no depende de la pantalla
        tests[m] = [ffmpeg_for(m)] + head + ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30", "-vf",
                    "format=nv12", "-frames:v", "15"] + encoder_args(m, "H.264", 25) + null
    res = {}

    def run(name):
        res[name] = _probe(tests[name])

    threads = [threading.Thread(target=run, args=(n,), daemon=True) for n in tests]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    if not res["captura Windows"][0]:  # segundo intento a solas, por si fue por ir todo a la vez
        run("captura Windows")
    if res["nvenc"][0] and res["captura Windows"][0] and not res["nvenc directo"][0]:
        run("nvenc directo")
    caps = {"wgc": res["captura Windows"][0], "nv_direct": res["nvenc directo"][0]}
    for m in GPU_VENDORS:
        names = f"{m} directo", f"{m} directo H.265"
        if res[m][0] and caps["wgc"]:
            for n in names:
                if not res[n][0]:  # segundo intento a solas
                    run(n)
        # si H.265 solo funciona pasando por la RAM, se usa siempre ese camino
        ok_265 = res[names[1]][0]
        if res[names[0]][0] and not ok_265:
            ok_265 = not _probe([FFMPEG] + head + ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30", "-vf",
                                "format=nv12", "-frames:v", "5"] + encoder_args(m, "H.265", 25) + null)[0]
        caps[f"{m}_direct"] = res[m][0] and res[names[0]][0] and ok_265
    can_capture = caps["wgc"] or res["captura GDI"][0]
    ok = [m for m in METHOD_NAMES if res[m][0]] if can_capture else []
    lines = [f"{APP_NAME} - diagnóstico {datetime.now():%Y-%m-%d %H:%M}",
             f"Windows {platform.version()}  ·  pantalla {w}x{h}",
             "Gráficas: " + (", ".join(gpu_names()) or "ninguna"), ""]
    for n in tests:
        good, err = res[n]
        lines.append(f"[{'OK' if good else 'FALLA'}] {n}" + ("" if good else "\n    " +
                     err.replace(str(Path.home()), "~").replace("\n", "\n    ")))
    return ok, caps, "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- audio del sistema

class ClockedAudio:
    """Envía sonido a ffmpeg por TCP local, colocando cada trozo en su instante real.

    El sistema y el micrófono comparten «origin», el instante cero del audio: aunque uno tarde más
    en abrirse, los dos quedan en su sitio. Si faltan datos (no suena nada, un tirón del PC) se
    rellena con silencio, y si llegan tarde se descarta lo que sobra: el retraso no se acumula.
    """

    rate, channels = 48000, 2
    sock = None
    running = False
    stopped = False

    def __init__(self):
        self.queue = collections.deque()  # (instante en que llegó, datos)
        self.frame_bytes = 2 * self.channels
        self._stop_lock = threading.Lock()

    def ffmpeg_input(self, port):
        return ["-f", "s16le", "-ar", str(self.rate), "-ac", str(self.channels),
                "-i", f"tcp://127.0.0.1:{port}?listen=1"]

    def connect(self, port, alive):
        # ffmpeg abre el puerto al arrancar; reintentamos hasta que escuche
        deadline = time.time() + 10
        while True:
            if not alive():
                raise RuntimeError("ffmpeg se cerró al arrancar")
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        self.sock.settimeout(None)  # si ffmpeg va lento se espera; no se corta el sonido
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.running = True

    def pump(self, origin):
        threading.Thread(target=self._pump, args=(origin,), daemon=True).start()

    def _pump(self, origin):
        """Con el PC cargado (un juego), el sonido puede llegar tarde y a golpes. Ese retraso no es un
        hueco: antes de rellenar con silencio se espera un momento a ver si los datos llegan."""
        written = 0  # muestras enviadas; la número n corresponde al instante origin + n / rate
        rate, size = self.rate, self.frame_bytes
        margin = rate * 0.04
        held, n, lead, since = [], 0, None, 0.0  # trozos por enviar, sus muestras, adelanto y desde cuándo
        try:
            while self.running:
                time.sleep(0.01)
                now = time.perf_counter()
                while self.queue:
                    at, data = self.queue.popleft()
                    if not held:
                        since, lead = now, None
                    held.append(data)
                    n += len(data) // size
                    # llegar tarde solo puede restar: el valor bueno es el mayor
                    ahead = written + n - (at - origin) * rate
                    lead = ahead if lead is None else max(lead, ahead)
                if held:
                    if lead < -margin and now - since < 0.3:
                        continue
                    data = b"".join(held)
                    if lead > margin:  # sobra: vamos retrasados
                        data = data[int(lead) * size:]
                    elif lead < -margin:  # faltaba de verdad: antes no sonaba nada
                        data = b"\0" * (int(-lead) * size) + data
                    held, n = [], 0
                else:
                    gap = int((now - origin) * rate) - written
                    if gap < rate * 0.6:
                        continue
                    data = b"\0" * int(gap - rate * 0.35) * size  # no suena nada
                if data:
                    self.sock.sendall(data)
                    written += len(data) // size
        except OSError:
            pass

    def close_source(self):
        pass

    def stop(self):
        with self._stop_lock:  # se puede llamar desde varios hilos: solo actúa la primera vez
            if self.stopped:
                return
            self.stopped = True
        self.running = False
        try:
            self.close_source()
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.shutdown(socket.SHUT_RDWR)
                self.sock.close()
        except OSError:
            pass


class MicAudio(ClockedAudio):
    """El micrófono, leído por su propio ffmpeg."""

    def __init__(self, device):
        super().__init__()
        self.error = None
        self.proc = subprocess.Popen(
            [FFMPEG, "-hide_banner", "-loglevel", "error"] + mic_input_args(device) +
            ["-ac", str(self.channels), "-ar", str(self.rate), "-f", "s16le", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NO_WINDOW | ABOVE_NORMAL)
        die_with_app(self.proc)

    def start(self, port, origin, alive=lambda: True):
        threading.Thread(target=self._read, daemon=True).start()
        self.connect(port, alive)
        self.pump(origin)

    def _read(self):
        fd, rest = self.proc.stdout.fileno(), b""
        while True:
            data = os.read(fd, 65536)
            if not data:
                break
            now = time.perf_counter()
            data = rest + data
            whole = len(data) - len(data) % self.frame_bytes
            rest = data[whole:]
            self.queue.append((now, data[:whole]))
        if not self.stopped:
            self.error = "El micrófono dejó de funcionar: " + \
                self.proc.stderr.read().decode("utf-8", "replace").strip()[-160:]

    def close_source(self):
        self.proc.kill()


class LoopbackAudio(ClockedAudio):
    """Lo que suena en los altavoces (WASAPI loopback, que no entrega datos si no suena nada)."""

    _pa = None                      # PortAudio se inicia una vez para toda la app:
    _pa_lock = threading.Lock()     # crearlo y cerrarlo en cada tramo lo hacía fallar

    def __init__(self):
        super().__init__()
        with LoopbackAudio._pa_lock:
            if LoopbackAudio._pa is None:
                LoopbackAudio._pa = pyaudio.PyAudio()
        self.pa = LoopbackAudio._pa
        self.dev = self.pa.get_default_wasapi_loopback()
        self.rate = int(self.dev["defaultSampleRate"])
        self.channels = max(1, min(int(self.dev["maxInputChannels"]), 8))
        self.frame_bytes = 2 * self.channels
        self.stream = None

    def start(self, port, origin, alive=lambda: True):
        self.connect(port, alive)
        # el audio de Windows (WASAPI) necesita COM iniciado en el hilo que abre el stream;
        # al reanudar una pausa esto se hace desde un hilo secundario
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        for attempt in range(8):  # tras cerrar un tramo, Windows tarda un instante en liberar el audio
            try:
                self.stream = self.pa.open(format=pyaudio.paInt16, channels=self.channels,
                                           rate=self.rate, input=True,
                                           input_device_index=self.dev["index"],
                                           frames_per_buffer=self.rate // 5,  # 200 ms: con menos se pierde sonido en los tirones
                                           stream_callback=self._on_audio)
                break
            except OSError:
                if attempt == 7:
                    raise
                time.sleep(0.25)
        self.pump(origin)

    def _on_audio(self, data, _frames, _time, _status):
        self.queue.append((time.perf_counter(), data))
        return (None, pyaudio.paContinue)

    def close_source(self):
        if self.stream:
            self.stream.stop_stream()
            self.stream.close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- grabación

_job_object = None


def die_with_app(proc):
    """Si Victus se cierra de golpe, Windows cierra también ffmpeg (si no, grabaría sin fin)."""
    global _job_object
    if not WINDOWS:
        return
    k32 = ctypes.WinDLL("kernel32")
    k32.CreateJobObjectW.restype = wt.HANDLE
    if _job_object is None:
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION: solo LimitFlags = KILL_ON_JOB_CLOSE
        info = (ctypes.c_byte * (144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112))()
        ctypes.c_uint32.from_buffer(info, 16).value = 0x2000
        job = wt.HANDLE(k32.CreateJobObjectW(None, None))
        k32.SetInformationJobObject(job, 9, info, ctypes.sizeof(info))
        _job_object = job
    k32.AssignProcessToJobObject(_job_object, wt.HANDLE(int(proc._handle)))


def remove_file(path):
    """Borra un temporal. Si otro programa lo tiene abierto (antivirus, miniaturas…), insiste."""
    for _ in range(10):
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            time.sleep(0.3)
    return False  # se recogerá la próxima vez que se abra Victus


class FFmpegJob:
    """Un proceso ffmpeg con su log y una estimación de cuándo empezó su línea de tiempo.

    Con cada línea de progreso (time=...) se calcula  reloj_actual - time; el mínimo de esos
    valores es el instante real en que empezó lo grabado (los retrasos solo lo aumentan).
    """

    fixed_t0 = None  # instante de inicio exacto, si se conoce

    def __init__(self, args):
        self.log = []
        self.t0 = None
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL,
                                     creationflags=NO_WINDOW | ABOVE_NORMAL)
        die_with_app(self.proc)
        threading.Thread(target=self._read_log, daemon=True).start()

    def _read_log(self):
        buf = b""
        while True:
            ch = self.proc.stderr.read(1)
            if not ch:
                break
            if ch not in b"\r\n":
                buf += ch
                continue
            line = buf.decode("utf-8", "replace").strip()
            buf = b""
            if not line:
                continue
            self.log.append(line)
            del self.log[:-50]
            m = re.search(r"time=(\d+):(\d+):([\d.]+)", line)
            if m:
                secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                if secs > 0:
                    est = time.perf_counter() - secs
                    self.t0 = est if self.t0 is None else min(self.t0, est)

    def alive(self):
        return self.proc.poll() is None

    def quit(self, force_after=8, nudge=None):
        if self.alive():
            try:
                self.proc.stdin.write(b"q")  # cierre limpio de ffmpeg
                self.proc.stdin.flush()
            except OSError:
                pass
            if nudge:  # la captura solo entrega imágenes cuando algo cambia: se provoca un cambio
                def poke():
                    end = time.time() + force_after
                    while self.alive() and time.time() < end:
                        try:
                            nudge()
                        except Exception:
                            pass
                        time.sleep(0.2)
                threading.Thread(target=poke, daemon=True).start()
            # si ffmpeg no responde (p. ej. aún no recibió ninguna imagen), se cierra a la fuerza
            threading.Timer(force_after, lambda: self.alive() and self.proc.kill()).start()


class Segment:
    """Un tramo de grabación: vídeo y audio en dos procesos ffmpeg separados que se unen al parar.

    Así, si la captura deja de recibir imágenes (pantalla quieta, juego a pantalla completa),
    el audio no se bloquea y el vídeo sigue en cuanto vuelve a haber movimiento.
    """

    def __init__(self, cfg, on_finished, base, ext=".mp4"):
        self.cfg = cfg
        self.on_finished = on_finished
        self.base, self.ext = base, ext
        self.mic_input = None  # índice de la entrada del micrófono (para cambiar su volumen)
        self.cam = cfg.get("cam")  # webcam a superponer después (modos Ventana / Juego)
        self.cam_job = None
        self.mkc = None
        self.webs = cfg.get("webs") or []  # fuentes web a superponer después (Ventana / Juego)
        self.web_jobs = []                 # [(job, archivo, fuente)]
        self.video = None
        self.audio_job = None
        self.audio = None        # audio del sistema
        self.mic_audio = None    # micrófono (en Linux lo abre ffmpeg directamente)
        self.mkv = None      # vídeo en curso (la interfaz muestra su tamaño)
        self.mka = None      # audio en curso
        self.extra_log = []

    @property
    def log(self):
        return self.video.log if self.video else self.extra_log

    def start(self):
        c = self.cfg
        base = self.base
        self.final_mp4 = base.with_name(base.name + self.ext)
        self.mkv = base.with_name(base.name + " (video).mkv")
        self.mka = base.with_name(base.name + " (audio).mka")
        common = ["-hide_banner", "-loglevel", "warning", "-stats", "-stats_period", "0.1", "-y"]

        # ---- vídeo
        fps = int(c["fps"])
        src = c.get("source") or {"kind": "monitor", "idx": c["monitor"]}
        inp, vf = video_pipeline(c["method"], src, fps)
        if c["cfr"]:
            vf += f",fps={fps}"
        vargs = [ffmpeg_for(c["method"])] + common + inp + ["-filter_complex", vf]
        vargs += encoder_args(c["method"], c["codec"], QUALITY[c["quality"]])
        # -cluster_time_limit: se escribe a disco cada segundo (si se corta, no se pierde)
        vargs += ["-fps_mode", "cfr" if c["cfr"] else "vfr", "-cluster_time_limit", "1000", str(self.mkv)]

        # ---- audio
        aargs, n = [FFMPEG] + common, 0
        port = None
        if c["sys_audio"] and pyaudio is not None:
            try:
                self.audio = LoopbackAudio()
                port = free_port()
                aargs += self.audio.ffmpeg_input(port)
                n += 1
            except Exception as e:
                self.extra_log.append(f"Audio del sistema no disponible: {e}")
                self.audio = None
        if c["mic"] and c.get("mic_device"):
            if WINDOWS:
                self.mic_audio = MicAudio(c["mic_device"])
                mic_port = free_port()
                aargs += self.mic_audio.ffmpeg_input(mic_port)
            else:
                aargs += mic_input_args(c["mic_device"])
            self.mic_input = n
            n += 1
        stereo = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
        parts = []
        for i in range(n):
            vol = f",volume@mic={self.cfg.get('mic_volume', 1.0):.2f}" if i == self.mic_input else ""
            parts.append(f"[{i}:a]{stereo}{vol}[a{i}]")
        if n == 2:
            parts.append("[a0][a1]amix=inputs=2:duration=longest:normalize=0[a]")
        if n:
            # la suma de juego y micrófono puede pasarse del máximo y sonar rota: se frena a tiempo
            parts.append(f"[{'a' if n == 2 else 'a0'}]alimiter=limit=0.84:attack=5:release=80:level=0[o]")
            out = "[o]"
            aargs += ["-filter_complex", ";".join(parts), "-map", out]
        aargs += ["-c:a", "aac", "-b:a", "192k", "-cluster_time_limit", "1000", "-flush_packets", "1",
                  str(self.mka)]

        self.video = FFmpegJob(vargs)
        if self.cam:  # la webcam se graba aparte y se coloca al cerrar el tramo
            self.mkc = base.with_name(base.name + " (webcam).mkv")
            cport = free_port()
            self.cam_job = FFmpegJob([FFMPEG] + common + [
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{CAM_W}x{CAM_H}",
                "-use_wallclock_as_timestamps", "1", "-i", f"tcp://127.0.0.1:{cport}?listen=1",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-fps_mode", "vfr", "-cluster_time_limit", "1000", str(self.mkc)])
            try:
                self.cam["feed"].attach(cport, self.cam_job.alive)
            except Exception as e:
                self.extra_log.append(f"Webcam no disponible: {e}")
                self.cam_job.proc.kill()
                self.cam_job = None
        for i, wsrc in enumerate(self.webs):  # cada fuente web se graba aparte, con transparencia
            path = base.with_name(base.name + f" (web {i + 1}).mkv")
            job = FFmpegJob([FFMPEG_NV if Path(FFMPEG_NV).exists() else FFMPEG] + common + [
                "-filter_complex",
                f"gfxcapture=hwnd={wsrc['hwnd']}:capture_cursor=0:max_framerate={fps},hwdownload,format=bgra",
                "-c:v", "utvideo", "-pix_fmt", "gbrap", "-fps_mode", "vfr",
                "-cluster_time_limit", "1000", str(path)])
            self.web_jobs.append((job, path, wsrc))
        if n:
            self.audio_job = FFmpegJob(aargs)
            origin = time.perf_counter()
            try:  # ffmpeg abre sus entradas en este mismo orden
                if self.audio:
                    self.audio.start(port, origin, self.audio_job.alive)
                if self.mic_audio:
                    self.mic_audio.start(mic_port, origin, self.audio_job.alive)
            except Exception as e:
                self.extra_log.append(f"No se pudo conectar el audio: {e}")
                self.stop()
                raise
            if WINDOWS:
                self.audio_job.fixed_t0 = origin  # se sabe con exactitud: no hace falta estimarlo
        threading.Thread(target=self._wait, daemon=True).start()

    def set_mic_volume(self, value):
        """Cambia el volumen del micrófono al momento, sin cortar la grabación."""
        job = self.audio_job
        if self.mic_input is None or not job or not job.alive():
            return
        try:
            job.proc.stdin.write(b"c")
            job.proc.stdin.flush()
            time.sleep(0.03)  # ffmpeg espera la orden tras la tecla «c»
            job.proc.stdin.write(f"volume@mic -1 volume {value:.2f}\n".encode())
            job.proc.stdin.flush()
        except OSError:
            pass

    def stop(self):
        if self.cam_job:
            self.cam["feed"].detach()
            self.cam_job.quit()
        for job, _p, _w in self.web_jobs:
            job.quit()
        self.video.quit(nudge=self._nudge)
        if self.audio_job:  # el sonido llega en trozos de 0,2 s: se espera al último
            threading.Timer(0.25, self.audio_job.quit).start()
        for a in (self.audio, self.mic_audio):
            if a:  # un momento para que ffmpeg lea lo último antes de cortar el audio
                threading.Timer(0.75, a.stop).start()

    def _wait(self):
        code = self.video.proc.wait()
        if self.audio_job:
            time.sleep(0.25)
            self.audio_job.quit()  # si el vídeo falló, paramos también el audio
            try:
                self.audio_job.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.audio_job.proc.kill()
        for a in (self.audio, self.mic_audio):
            if a:
                a.stop()
        if self.mic_audio and self.mic_audio.error:
            self.extra_log.append(self.mic_audio.error)
        if self.cam_job:
            self.cam["feed"].detach()
            self.cam_job.quit()
            try:
                self.cam_job.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.cam_job.proc.kill()
        for job, _p, _w in self.web_jobs:
            job.quit()
            try:
                job.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                job.proc.kill()
        log = list(self.extra_log) + self.video.log + (self.audio_job.log if self.audio_job else [])

        final = None
        if self.mkv.exists() and self.mkv.stat().st_size > 0:
            has_audio = self.mka.exists() and self.mka.stat().st_size > 0
            if has_audio and "Audio:" not in run_quiet([FFMPEG, "-hide_banner", "-i", str(self.mka)]).stderr:
                log.append("El audio no se pudo leer: se guarda solo el vídeo")
                remove_file(self.mka)
                has_audio = False
            args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
            if has_audio:
                if self.audio_job.fixed_t0 is not None:
                    self.audio_job.t0 = self.audio_job.fixed_t0
                vt, at = self.video.t0, self.audio_job.t0
                delay = (at - vt) if (vt is not None and at is not None) else 0.0
                # el que empezó después se retrasa para que coincidan
                args += ["-itsoffset", f"{max(0.0, -delay):.3f}", "-i", str(self.mkv),
                         "-itsoffset", f"{max(0.0, delay):.3f}", "-i", str(self.mka),
                         "-map", "0:v", "-map", "1:a"]
            else:
                args += ["-i", str(self.mkv)]
            args += ["-c", "copy"]
            if self.ext == ".mp4":
                args += ["-movflags", "+faststart"]
            r = run_quiet(args + [str(self.final_mp4)], timeout=600)
            if r.returncode == 0 and self.final_mp4.exists():
                remove_file(self.mkv)
                remove_file(self.mka)
                final = self.final_mp4
                origin = self.video.t0
                if has_audio and self.audio_job.t0 is not None and origin is not None:
                    origin = min(origin, self.audio_job.t0)  # inicio de la línea de tiempo del tramo
                ok = lambda p: p is not None and p.exists() and p.stat().st_size > 0
                cam = self.cam_job if (self.cam_job and ok(self.mkc)) else None
                webs = [(j, p, w) for j, p, w in self.web_jobs if ok(p)]
                if cam or webs:
                    err = self._overlay_extras(origin, cam, webs)
                    if err:
                        log.append("No se pudo añadir la webcam / fuentes web: " + err)
                    else:
                        self.mkc and remove_file(self.mkc)
                        for _j, p, _w in self.web_jobs:
                            remove_file(p)
            else:
                log.append("No se pudo unir vídeo y audio: " + r.stderr.strip()[-200:])
                final = self.mkv  # se quedan los archivos sueltos, que también se reproducen
        self.on_finished(final, code, log)

    def _nudge(self):
        """Provoca un cambio mínimo en lo que se captura para que ffmpeg reciba una imagen."""
        u32 = ctypes.windll.user32
        src = self.cfg.get("source") or {}
        if src.get("kind") in ("window", "game"):
            # RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW | RDW_FRAME
            u32.RedrawWindow(src["hwnd"], None, None, 0x1 | 0x4 | 0x80 | 0x100 | 0x400)
        else:  # pantalla/región: el cursor forma parte de la captura; 1 píxel y vuelta
            pt = wt.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            u32.SetCursorPos(pt.x + 1, pt.y)
            u32.SetCursorPos(pt.x, pt.y)

    def _overlay_extras(self, origin, cam_job, webs):
        """Coloca sobre el vídeo del tramo las fuentes web y la webcam grabadas aparte
        (modos Ventana y Juego), en una sola recodificación."""
        c = self.cfg
        probe = run_quiet([FFMPEG, "-hide_banner", "-i", str(self.final_mp4)]).stderr
        m = re.search(r"Video: .*?, (\d{2,5})x(\d{2,5})", probe)
        if not m:
            return "no se pudo leer el tamaño del vídeo"
        W, H = int(m.group(1)), int(m.group(2))
        fps = int(c["fps"])
        off = lambda job: (job.t0 - origin) if (origin and job.t0) else 0.0
        inputs, graph, temps = ["-i", str(self.final_mp4)], [f"[0:v]fps={fps}[b0]"], []
        cur, k = "b0", 1

        for i, (job, path, w) in enumerate(webs):  # fuentes web, con su transparencia
            ww = max(2, round(w["fw"] * W) // 2 * 2)
            hh = max(2, round(w["fh"] * H) // 2 * 2)
            x, y = round(w["fx"] * W), round(w["fy"] * H)
            inputs += ["-itsoffset", f"{off(job):.3f}", "-i", str(path)]
            graph.append(f"[{k}:v]scale={ww}:{hh},format=rgba[w{i}];"
                         f"[{cur}][w{i}]overlay={x}:{y}:eof_action=pass[b{k}]")
            cur, k = f"b{k}", k + 1

        if cam_job:  # la webcam, encima de todo
            cam = self.cam
            shape = cam["shape"]
            w = max(2, int(cam["fw"] * W) // 2 * 2)
            h = max(2, int(round(w / cam_aspect(shape))) // 2 * 2)
            x = min(max(0, int(cam["fx"] * W)), W - w)
            y = min(max(0, int(cam["fy"] * H)), H - h)
            mask_p = self.base.with_name(self.base.name + " (mascara).png")
            ring_p = self.base.with_name(self.base.name + " (borde).png")
            shape_mask(shape, w, h, scale=3).save(mask_p)
            shape_ring(shape, w, h, (0x2e, 0xe6, 0xd6, 255)).save(ring_p)
            temps += [mask_p, ring_p]
            a = cam_aspect(shape)
            crop = f"crop='min(iw,ih*{a:.4f})':'min(ih,iw/{a:.4f})'"
            flip = "hflip," if cam["mirror"] else ""
            inputs += ["-itsoffset", f"{off(cam_job):.3f}", "-i", str(self.mkc),
                       "-loop", "1", "-i", str(mask_p), "-loop", "1", "-i", str(ring_p)]
            graph.append(f"[{k}:v]{flip}{crop},scale={w}:{h},format=rgba[c0];"
                         f"[{k + 1}:v]format=gray,scale={w}:{h}[m];[c0][m]alphamerge[c];"
                         f"[{cur}][c]overlay={x}:{y}:eof_action=pass[o1];"
                         f"[o1][{k + 2}:v]overlay={x}:{y}:shortest=1[bc]")
            cur = "bc"
        graph.append(f"[{cur}]format=nv12[o]")

        tmp = self.final_mp4.with_name(self.final_mp4.stem + " (con extras)" + self.final_mp4.suffix)
        args = [ffmpeg_for(c["method"]), "-hide_banner", "-loglevel", "error", "-y"] + inputs + [
                "-filter_complex", ";".join(graph), "-map", "[o]", "-map", "0:a?"]
        args += encoder_args(c["method"], c["codec"], QUALITY[c["quality"]])
        args += ["-c:a", "copy", str(tmp)]
        r = run_quiet(args, timeout=3600)
        for t in temps:
            t.unlink(missing_ok=True)
        if r.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            return r.stderr.strip()[-300:]
        os.replace(tmp, self.final_mp4)
        return None


class Recorder:
    """Una grabación completa, que se puede pausar y reanudar.

    Cada pausa cierra el tramo en curso; al reanudar empieza otro. Al parar se unen todos los
    tramos en un único .mp4 sin recodificar.
    """

    def __init__(self, cfg, on_finished):
        self.cfg = cfg
        self.on_finished = on_finished
        self.parts = []          # tramos terminados (.mkv)
        self.logs = []
        self.current = None      # tramo en curso
        self.paused = False
        self._stopping = False
        self._resume_pending = False
        self._lock = threading.Lock()

    @property
    def log(self):
        return self.current.log if self.current else self.logs

    def start(self):
        out_dir = Path(self.cfg["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        self.base = out_dir / f"Victus Record {datetime.now():%Y-%m-%d %H-%M-%S}"
        self._new_segment()

    def _new_segment(self):
        n = len(self.parts) + 1
        seg = Segment(self.cfg, self._segment_done, self.base.with_name(f"{self.base.name} (parte {n})"),
                      ext=".mkv")
        self.current = seg
        seg.start()

    def _segment_done(self, path, code, log):
        with self._lock:
            if path:
                self.parts.append(path)
            self.logs += log
            self.current = None
            if self._stopping or not self.paused:  # parada normal, o el tramo falló solo
                self._stopping = True
                threading.Thread(target=self._finalize, args=(code,), daemon=True).start()
            elif self._resume_pending:  # se reanudó mientras se cerraba el tramo
                self._resume_pending = False
                self.paused = False
                self._start_or_finish()

    def pause(self):
        with self._lock:
            if self.paused or self._stopping or not self.current:
                return
            self.paused = True
            self.current.stop()

    def resume(self):
        with self._lock:
            if not self.paused or self._stopping:
                return
            if self.current:  # aún se está cerrando el tramo anterior
                self._resume_pending = True
            else:
                self.paused = False
                self._start_or_finish()

    def _start_or_finish(self):
        """Empieza un tramo nuevo; si falla, se guarda lo grabado hasta ahora."""
        try:
            self._new_segment()
        except Exception as e:
            self.logs.append(f"No se pudo reanudar: {e}")
            seg = self.current
            if seg:  # cerrar y borrar el tramo que no llegó a arrancar
                for a in (seg.audio, seg.mic_audio):
                    if a:
                        a.stop()
                for job in (seg.video, seg.audio_job):
                    if job and job.alive():
                        job.proc.kill()
                        job.proc.wait()
                for f in (seg.mkv, seg.mka):
                    if f:
                        f.unlink(missing_ok=True)
            self.current = None
            self._stopping = True
            threading.Thread(target=self._finalize, args=(1,), daemon=True).start()

    def stop(self):
        with self._lock:
            self._stopping = True
            self._resume_pending = False
            if self.current:
                self.current.stop()
                return
        threading.Thread(target=self._finalize, args=(0,), daemon=True).start()

    def set_mic_volume(self, value):
        self.cfg["mic_volume"] = value
        if self.current:
            self.current.set_mic_volume(value)

    def size_mb(self):
        total = sum(p.stat().st_size for p in self.parts if p.exists())
        cur = self.current
        for f in ((cur.mkv, cur.mka) if cur else ()):
            if f and f.exists():
                total += f.stat().st_size
        return total / 1e6

    def _finalize(self, code):
        parts = [p for p in self.parts if p.exists() and p.stat().st_size > 0]
        final = self.base.with_suffix(".mp4")
        if not parts:
            self.on_finished(None, code, self.logs)
            return
        err = join_parts(parts, final, self.cfg.get("codec") == "H.265")
        if err is None:
            for p in parts:
                remove_file(p)
            self.on_finished(final, code, self.logs)
        else:
            self.logs.append("No se pudieron unir los tramos: " + err)
            self.on_finished(parts[0], code, self.logs)  # quedan los tramos sueltos


def join_parts(parts, final, hevc=False):
    """Une los tramos en un .mp4 sin recodificar. Devuelve None si fue bien, o el error.

    Se escribe con otro nombre y se renombra al acabar: nunca queda un .mp4 a medias."""
    tmp = final.with_name(final.stem + " (guardando).mp4")
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    listfile = None
    try:
        if len(parts) == 1:
            args += ["-i", str(parts[0])]
        else:
            listfile = final.with_name(final.stem + " (lista).txt")
            listfile.write_text("".join("file '%s'\n" % str(p).replace("'", "'\\''") for p in parts), "utf-8")
            args += ["-f", "concat", "-safe", "0", "-i", str(listfile)]
        args += ["-c", "copy"] + (["-tag:v", "hvc1"] if hevc else [])  # hvc1: más reproductores lo abren
        r = run_quiet(args + ["-movflags", "+faststart", str(tmp)], timeout=900)
        if r.returncode or not tmp.exists():
            return r.stderr.strip()[-200:] or f"código {r.returncode}"
        for n in range(10):  # el antivirus puede tenerlo abierto un momento
            try:
                os.replace(tmp, final)
                return None
            except OSError:
                if n == 9:
                    raise
                time.sleep(0.3)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    finally:
        if listfile:
            remove_file(listfile)
        remove_file(tmp)


_LEFTOVER = re.compile(r"^(Victus Record \d{4}-\d\d-\d\d \d\d-\d\d-\d\d) \(parte (\d+)\)"
                       r"(?: \((video|audio)\))?\.(?:mkv|mka)$")


def _media(path):
    """(texto de ffmpeg sobre el archivo, duración en s o None)."""
    text = run_quiet([FFMPEG, "-hide_banner", "-i", str(path)], timeout=60).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text)
    return text, (int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None)


def recover_recordings(folder, busy=lambda: None):
    """Convierte a .mp4 las grabaciones que quedaron en .mkv porque Victus o el PC se cerraron antes
    de terminar. Los .mkv van a la papelera, no se borran. busy() da la grabación en curso.
    Devuelve los .mp4 recuperados."""
    groups = {}
    try:
        for p in Path(folder).iterdir():
            m = _LEFTOVER.match(p.name)
            if m:
                groups.setdefault(m[1], {}).setdefault(int(m[2]), {})[m[3] or "junto"] = p
    except OSError:
        return []
    saved = []
    for name, found in sorted(groups.items()):
        files = [p for kinds in found.values() for p in kinds.values()]
        try:
            if name == busy() or time.time() - max(p.stat().st_mtime for p in files) < 10:
                continue  # todavía se está grabando
            final = Path(folder) / f"{name}.mp4"
            parts, made, hevc = [], [], False
            for n, kinds in sorted(found.items()):
                video, audio, part = kinds.get("video"), kinds.get("audio"), kinds.get("junto")
                if video and "Video:" in _media(video)[0]:  # el tramo no llegó a unirse con su audio
                    part = Path(folder) / f"{name} (parte {n}) (recuperado).mkv"
                    made.append(part)
                    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video)]
                    if audio and "Audio:" in _media(audio)[0]:
                        args += ["-i", str(audio), "-map", "0:v", "-map", "1:a"]
                    if run_quiet(args + ["-c", "copy", str(part)], timeout=600).returncode:
                        part = None
                text = _media(part)[0] if part else ""
                if "Video:" in text:
                    parts.append(part)
                    hevc = hevc or "Video: hevc" in text
            if not parts:
                continue  # nada aprovechable: no se toca
            total = sum(_media(p)[1] or 0 for p in parts)
            done = _media(final)[1] if final.exists() else None
            if done is None or done < total - 2:  # si el .mp4 ya está entero, solo sobran los .mkv
                if join_parts(parts, final, hevc) is not None:
                    continue
                saved.append(final)
            for p in files:
                to_recycle_bin(p)
        except (OSError, subprocess.TimeoutExpired):
            continue
        finally:
            for p in made:
                remove_file(p)
    return saved


# --------------------------------------------------------------------------- capturas de pantalla

def _grab_gdi(rect=None):
    """Captura instantánea (~0,1 s) con GDI de un rectángulo absoluto (o todo el escritorio)."""
    full = ImageGrab.grab(all_screens=True)
    if rect is None:
        return full
    user32 = ctypes.windll.user32
    vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)  # origen del escritorio virtual
    l, t, r, b = rect
    return full.crop((l - vx, t - vy, r - vx, b - vy))


def _grab_wgc(src, method):
    """Captura con Windows Graphics Capture: más lenta (~0,6 s) pero ve juegos y ventanas tapadas."""
    if not CAPTURE["wgc"]:
        l, t, w, h = gdi_rect(src)
        return _grab_gdi((l, t, l + w, t + h))
    _inp, cap, _gpu = capture_source(src, 30)
    tmp = Path(tempfile.gettempdir()) / f"victus_captura_{os.getpid()}.png"
    run_quiet([ffmpeg_for(method), "-hide_banner", "-loglevel", "error", "-y", "-filter_complex",
               f"{cap},hwdownload,format=bgra,format=rgb24", "-frames:v", "1", str(tmp)], timeout=15)
    img = Image.open(tmp)
    img.load()
    tmp.unlink(missing_ok=True)
    return img


def take_screenshot(src, out_dir, method):
    """Guarda un PNG según el modo en <carpeta>/Capturas y devuelve (ruta, imagen)."""
    if isinstance(src, int):
        src = {"kind": "monitor", "idx": src}
    kind = src.get("kind", "monitor")
    if kind in ("window", "game"):
        img = _grab_wgc(src, method)
    else:
        if kind == "desktop":
            img = _grab_gdi()
        elif kind == "region":
            img = _grab_gdi(src["rect"])
        else:
            img = _grab_gdi(monitor_rect(src.get("idx", 0)))
        if kind != "desktop" and img.convert("L").getextrema()[1] < 8:  # negro: juego que GDI no ve
            try:
                img = _grab_wgc(src, method)
            except Exception:
                pass
    folder = Path(out_dir) / "Capturas"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    path, n = folder / f"Captura {stamp}.png", 2
    while path.exists():
        path, n = folder / f"Captura {stamp} ({n}).png", n + 1
    img.save(path, compress_level=3)
    return path, img


def copy_image_to_clipboard(img):
    """Copia la imagen al portapapeles de Windows (para pegarla con Ctrl+V)."""
    import io
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "BMP")
    data = buf.getvalue()[14:]  # CF_DIB = BMP sin la cabecera de archivo
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    h = k32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
    ctypes.memmove(k32.GlobalLock(h), data, len(data))
    k32.GlobalUnlock(h)
    for _ in range(10):  # otro programa puede tener el portapapeles abierto un instante
        if u32.OpenClipboard(None):
            break
        time.sleep(0.02)
    else:
        return False
    try:
        u32.EmptyClipboard()
        return bool(u32.SetClipboardData(8, h))  # CF_DIB
    finally:
        u32.CloseClipboard()


# --------------------------------------------------------------------------- atajos globales

MODS = ("Ctrl", "Alt", "Shift")
KEYS = {  # nombre -> (código en Windows, nombre en Linux, texto en pantalla)
    **{f"F{n}": (0x6F + n, f"F{n}", f"F{n}") for n in range(1, 25)},
    **{c: (ord(c), c.lower(), c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"},
    **{f"Num{n}": (0x60 + n, f"KP_{n}", f"Num {n}") for n in range(10)},
    "NumMul": (0x6A, "KP_Multiply", "Num *"), "NumAdd": (0x6B, "KP_Add", "Num +"),
    "NumSub": (0x6D, "KP_Subtract", "Num -"), "NumDot": (0x6E, "KP_Decimal", "Num ."),
    "NumDiv": (0x6F, "KP_Divide", "Num /"),
    "Insert": (0x2D, "Insert", "Insert"), "Delete": (0x2E, "Delete", "Supr"),
    "Home": (0x24, "Home", "Inicio"), "End": (0x23, "End", "Fin"),
    "PageUp": (0x21, "Prior", "Re Pág"), "PageDown": (0x22, "Next", "Av Pág"),
    "Pause": (0x13, "Pause", "Pausa"), "ScrollLock": (0x91, "Scroll_Lock", "Bloq Despl"),
    "Space": (0x20, "space", "Espacio"), "Left": (0x25, "Left", "←"), "Up": (0x26, "Up", "↑"),
    "Right": (0x27, "Right", "→"), "Down": (0x28, "Down", "↓"),
}
KEY_ACTIONS = {  # acción -> (tecla de fábrica, nombre, explicación)
    "record": ("F9", "Grabar", "También para, si «Parar» está vacía"),
    "stop": ("", "Parar", "Opcional: tecla aparte"),
    "pause": ("F8", "Pausar", "También sigue, si «Seguir» está vacía"),
    "resume": ("", "Seguir grabando", "Opcional: tecla aparte"),
    "shot": ("F10", "Capturar pantalla", ""),
}


def split_combo(combo):
    """'Ctrl+F9' -> (['Ctrl'], 'F9'). None si no es válida."""
    if not isinstance(combo, str):
        return None
    *mods, key = combo.split("+")
    return (mods, key) if key in KEYS and all(m in MODS for m in mods) else None


def combo_text(combo):
    parts = split_combo(combo)
    return " + ".join([{"Shift": "Mayús"}.get(m, m) for m in parts[0]] + [KEYS[parts[1]][2]]) if parts else "Ninguna"


def combo_from_event(e):
    """Combinación de una pulsación en la ventana. '' si solo es Ctrl, Mayús…; None si no se admite."""
    if re.match(r"(Control|Shift|Alt|Meta|Super|Win|ISO|Caps|Num_Lock)", e.keysym):
        return ""
    if WINDOWS:
        key = next((k for k, v in KEYS.items() if v[0] == e.keycode), None)
    else:
        sym = e.keysym.lower() if len(e.keysym) == 1 else e.keysym
        key = next((k for k, v in KEYS.items() if v[1] == sym), None)
    if not key:
        return None
    held = (("Ctrl", 0x4), ("Alt", 0x20000 if WINDOWS else 0x8), ("Shift", 0x1))
    return "+".join([m for m, bit in held if e.state & bit] + [key])


def combo_problem(combo):
    """Por qué no conviene una combinación (texto) o None. Se la quitaría a los demás programas."""
    mods, key = split_combo(combo)
    if set(mods) <= {"Shift"} and (len(key) == 1 or key in ("Space", "Left", "Up", "Right", "Down", "Delete")):
        return "Esa tecla sola no podrías usarla al escribir: añade Ctrl o Alt"
    if combo in ("Alt+F4", "Ctrl+C", "Ctrl+V", "Ctrl+X", "Ctrl+Z", "Ctrl+A", "Ctrl+S"):
        return "Esa combinación ya la usan casi todos los programas"
    return None


class GlobalHotkey(threading.Thread):
    """Atajos de teclado que funcionan aunque la ventana no tenga el foco (p. ej. en un juego)."""
    WM_HOTKEY, MOD_NOREPEAT = 0x0312, 0x4000
    MOD_BITS = {"Alt": 1, "Ctrl": 2, "Shift": 4}

    def __init__(self, bindings):
        super().__init__(daemon=True)
        self.bindings = list(bindings.items())  # {combinación: función}
        self.failed = []
        self.ready = threading.Event()

    def run(self):
        user32 = ctypes.windll.user32
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # crea la cola: stop() puede llegar ya
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        for i, (combo, _cb) in enumerate(self.bindings, 1):
            mods, key = split_combo(combo)
            bits = self.MOD_NOREPEAT | sum(self.MOD_BITS[m] for m in mods)
            if not user32.RegisterHotKey(None, i, bits, KEYS[key][0]):
                self.failed.append(combo)  # otra aplicación ya usa esa tecla
        self.ready.set()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and 1 <= msg.wParam <= len(self.bindings):
                self.bindings[msg.wParam - 1][1]()
        for i in range(1, len(self.bindings) + 1):
            user32.UnregisterHotKey(None, i)

    def stop(self):
        """Suelta las teclas y espera a que queden libres."""
        if self.ready.wait(2):
            ctypes.windll.user32.PostThreadMessageW(self.tid, 0x12, 0, 0)  # WM_QUIT
            self.join(2)


# --------------------------------------------------------------------------- interfaz

APP_NAME = "Victus Record"

THEME_ROLES = {  # colores que se pueden elegir; los demás se calculan a partir de estos
    "BG": "Fondo", "CARD": "Tarjetas", "FIELD": "Botones y campos", "TEXT": "Texto",
    "MUTED": "Texto secundario", "ACCENT": "Color principal", "RED": "Grabando", "AMBER": "En pausa",
}


def _theme(*colors):
    return dict(zip(THEME_ROLES, colors))


THEMES = {
    "Victus (oscuro)": _theme("#0b1416", "#112024", "#182d33", "#e8f6f4", "#7d9fa0", "#2ee6d6", "#ff4d5e", "#ffb547"),
    "Claro": _theme("#eef3f4", "#ffffff", "#e0e9ea", "#10262a", "#54696c", "#007d74", "#d3263a", "#a86200"),
    "Negro": _theme("#000000", "#0c0c0d", "#1c1c1f", "#f4f4f5", "#94949c", "#2ee6d6", "#ff4d5e", "#ffb547"),
    "Violeta": _theme("#120e1c", "#1c162b", "#2a2140", "#f1ecfb", "#a094bb", "#b18cff", "#ff4d6d", "#ffb547"),
    "Carbón y naranja": _theme("#151515", "#1f1f1f", "#2d2d2d", "#f3f0ec", "#a39d95", "#ff9a3d", "#ff4d5e", "#ffd447"),
}
DEFAULT_THEME = "Victus (oscuro)"
CUSTOM_THEME = "Personalizado (sin guardar)"
THEME_VARS = ("BG", "CARD", "FIELD", "FIELD_HI", "BORDER", "TEXT", "MUTED", "ACCENT", "ACCENT_HI",
              "ACCENT_DIM", "ON_ACCENT", "RED", "RED_DIM", "AMBER")


def rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def mix(a, b, t):
    """Color a mezclado con una parte t (0-1) de b."""
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(rgb(a), rgb(b)))


def contrast(a, b):
    """Contraste entre dos colores (WCAG): 1 = iguales, 21 = blanco y negro."""
    def lum(c):
        v = [x / 255 for x in rgb(c)]
        v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
        return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def parse_color(text):
    """«#2ee6d6», «2ee6d6», «#abc», «46, 230, 214» o «rgb(46 230 214)» -> «#2ee6d6». None si no vale."""
    t = str(text).strip().lower()
    m = re.fullmatch(r"#?([0-9a-f]{6}|[0-9a-f]{3})", t)
    if m:
        h = m.group(1)
        return "#" + (h if len(h) == 6 else "".join(c * 2 for c in h))
    m = re.fullmatch(r"(?:rgb)?\s*\(?\s*(\d{1,3})[\s,;]+(\d{1,3})[\s,;]+(\d{1,3})\s*\)?", t)
    if m and all(int(v) <= 255 for v in m.groups()):
        return "#%02x%02x%02x" % tuple(int(v) for v in m.groups())
    return None


def clean_theme(colors):
    """Tema completo y válido a partir de lo guardado (lo que falte, del tema de fábrica)."""
    colors = colors if isinstance(colors, dict) else {}
    return {k: parse_color(colors.get(k, "")) or v for k, v in THEMES[DEFAULT_THEME].items()}


def is_dark(color):
    return contrast(color, "#ffffff") > contrast(color, "#000000")


def set_theme(colors):
    """Cambia los colores del programa. Devuelve {color anterior: color nuevo} para repintar."""
    g = globals()
    old = [g.get(n) for n in THEME_VARS]
    c = clean_theme(colors)
    edge = "#ffffff" if is_dark(c["CARD"]) else "#000000"
    c["FIELD_HI"] = mix(c["FIELD"], edge, 0.08)
    c["BORDER"] = mix(c["CARD"], mix(c["ACCENT"], edge, 0.3), 0.14)
    c["ACCENT_HI"] = mix(c["ACCENT"], edge, 0.3)
    c["ACCENT_DIM"] = mix(c["CARD"], c["ACCENT"], 0.24)
    c["RED_DIM"] = mix(c["CARD"], c["RED"], 0.24)
    c["ON_ACCENT"] = max((c["BG"], "#ffffff", "#0b1416"), key=lambda x: contrast(x, c["ACCENT"]))
    used = set()
    for n in THEME_VARS:  # ninguno repetido: así al cambiar de tema se sabe qué era cada color
        while c[n] in used:
            v = int(c[n][1:], 16)
            c[n] = f"#{v - 1 if v & 0xff else v + 1:06x}"
            while c[n] in used and int(c[n][1:], 16) & 0xff:
                c[n] = f"#{int(c[n][1:], 16) - 1:06x}"
            if c[n] in used:
                c[n] = f"#{(int(c[n][1:], 16) + 0x100 + len(used)) & 0xffffff:06x}"
        used.add(c[n])
    g.update({n: c[n] for n in THEME_VARS})
    return dict(zip(old, (g[n] for n in THEME_VARS)))


set_theme(THEMES[DEFAULT_THEME])

FONT = "Segoe UI"


# --------------------------------------------------------------------------- avisos: sonidos, aviso flotante y bandeja

SOUND_DIR = Path(tempfile.gettempdir()) / "Victus Record sonidos"
SOUNDS = {  # (frecuencia Hz, segundos); 0 = silencio
    "start": [(660, .07), (990, .10)],
    "stop": [(990, .07), (660, .11)],
    "pause": [(587, .10)],
    "resume": [(784, .09)],
    "shot": [(1568, .035), (0, .02), (2093, .05)],
    "error": [(330, .12), (262, .16)],
}


def play_sound(name):
    """Sonido corto generado en código (no hace falta ningún archivo de audio)."""
    path = SOUND_DIR / f"{name}.wav"
    try:
        if not path.exists():
            SOUND_DIR.mkdir(parents=True, exist_ok=True)
            rate, frames = 44100, bytearray()
            for freq, dur in SOUNDS[name]:
                n = int(rate * dur)
                for i in range(n):
                    env = min(1.0, i / (rate * 0.005), (n - i) / (rate * 0.03))
                    frames += struct.pack("<h", int(32767 * 0.22 * env * math.sin(2 * math.pi * freq * i / rate)))
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(bytes(frames))
        play_wav(path)
    except Exception:
        pass


def work_area_of_foreground():
    """Zona útil (sin barra de tareas) del monitor donde está la ventana activa."""
    u32 = ctypes.windll.user32

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
    u32.MonitorFromWindow.restype = wt.HMONITOR
    mon = u32.MonitorFromWindow(u32.GetForegroundWindow(), 1)  # MONITOR_DEFAULTTOPRIMARY
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    if mon and u32.GetMonitorInfoW(mon, ctypes.byref(mi)):
        r = mi.rcWork
        return r.left, r.top, r.right, r.bottom
    return 0, 0, u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)


class Toast:
    """Aviso pequeño arriba a la derecha («● Grabando», «Guardado»…).

    No sale en las grabaciones ni en las capturas (Windows lo excluye de la captura), no roba
    el foco al juego y deja pasar los clics. En juegos a pantalla completa exclusiva Windows no
    deja dibujar encima: para eso están los sonidos.
    """

    def __init__(self, root, S):
        self.root, self.S, self.win, self.job = root, S, None, None

    def show(self, title, sub="", color=None, ms=2600):
        S, color = self.S, color or ACCENT
        self.hide()
        w = tk.Toplevel(self.root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.attributes("-alpha", 0.0)
        w.configure(bg=color)
        box = tk.Frame(w, bg=BG, padx=int(14 * S), pady=int(9 * S))
        box.pack(padx=(int(4 * S), 1), pady=1)  # franja de color a la izquierda
        tk.Label(box, text=title, bg=BG, fg=color, font=(FONT, 11, "bold"), anchor="w").pack(fill="x")
        if sub:
            tk.Label(box, text=sub, bg=BG, fg=MUTED, font=(FONT, 9), anchor="w").pack(fill="x")
        w.update_idletasks()
        l, t, r, _b = work_area_of_foreground()
        w.geometry(f"+{r - w.winfo_reqwidth() - int(20 * S)}+{t + int(20 * S)}")
        w.deiconify()
        w.update_idletasks()
        overlay_style(w)
        self.win = w
        self._fade(0.0, 0.95, 0.19, lambda: self._later(ms))

    def _later(self, ms):
        self.job = self.root.after(ms, lambda: self._fade(0.95, 0.0, -0.12, self.hide))

    def _fade(self, a, end, step, done):
        if not self.win:
            return
        a = max(0.0, min(0.95, a + step))
        self.win.attributes("-alpha", a)
        if (step > 0 and a >= end) or (step < 0 and a <= end):
            done()
        else:
            self.job = self.root.after(16, self._fade, a, end, step, done)

    def hide(self):
        if self.job:
            self.root.after_cancel(self.job)
            self.job = None
        if self.win:
            self.win.destroy()
            self.win = None


def make_tray_ico(path, dot):
    """Icono de la bandeja: anillo turquesa con punto turquesa (en reposo) o rojo (grabando)."""
    from PIL import ImageDraw
    big = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    d.ellipse((8, 8, 248, 248), fill=BG)
    d.ellipse((30, 30, 226, 226), outline=ACCENT, width=26)
    d.ellipse((78, 78, 178, 178), fill=dot)
    big.save(path, sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64)])


class TrayIcon(threading.Thread):
    """Icono junto al reloj de Windows con su menú. Funciona en su propio hilo con una ventana
    oculta que recibe los clics; las órdenes se pasan a la interfaz con on_command(nombre)."""

    WM_TRAY, WM_SHOW = 0x8001, 0x8002  # WM_APP + 1 / + 2
    CLASS = "VictusRecordTray"

    def __init__(self, on_command, get_state):
        super().__init__(daemon=True)
        self.on_command, self.get_state = on_command, get_state
        self.hwnd = None
        self.icons = {}
        self.tip = APP_NAME
        self.recording = False
        self.ready = threading.Event()

    def _nid(self, flags):
        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                        ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", wt.WCHAR * 128),
                        ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", wt.WCHAR * 256),
                        ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wt.HICON)]
        n = NOTIFYICONDATAW()
        n.cbSize = ctypes.sizeof(n)
        n.hWnd, n.uID, n.uFlags, n.uCallbackMessage = self.hwnd, 1, flags, self.WM_TRAY
        n.hIcon = self.icons["rec" if self.recording else "idle"]
        n.szTip = self.tip[:127]
        return n

    def run(self):
        u32, k32, sh = ctypes.windll.user32, ctypes.windll.kernel32, ctypes.windll.shell32
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u32.DefWindowProcW.restype = LRESULT
        u32.CreateWindowExW.restype = wt.HWND
        u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        u32.RegisterClassW.argtypes = [ctypes.c_void_p]
        u32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
        u32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
        u32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p]
        u32.SetMenuDefaultItem.argtypes = [wt.HMENU, wt.UINT, wt.UINT]
        u32.DestroyMenu.argtypes = [wt.HMENU]
        sh.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.c_void_p]
        u32.LoadImageW.restype = wt.HANDLE
        k32.GetModuleHandleW.restype = wt.HMODULE
        u32.CreatePopupMenu.restype = wt.HMENU
        taskbar_created = u32.RegisterWindowMessageW("TaskbarCreated")

        def proc(hwnd, msg, wp, lp):
            if msg == self.WM_TRAY:
                if lp == 0x202:  # WM_LBUTTONUP
                    self.on_command("show")
                elif lp == 0x205:  # WM_RBUTTONUP
                    self._menu()
                return 0
            if msg == self.WM_SHOW:
                self.on_command("show")
                return 0
            if msg == taskbar_created:  # el explorador se reinició: volver a poner el icono
                sh.Shell_NotifyIconW(0, ctypes.byref(self._nid(0x7)))
                return 0
            return u32.DefWindowProcW(hwnd, msg, wp, lp)

        self._proc = WNDPROC(proc)  # se guarda: si Python lo libera, Windows llamaría a basura

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                        ("lpszClassName", wt.LPCWSTR)]
        wc = WNDCLASSW()
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, k32.GetModuleHandleW(None), self.CLASS
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, self.CLASS, APP_NAME, 0, 0, 0, 0, 0, None, None, wc.hInstance, None)
        size = u32.GetSystemMetrics(49)  # SM_CXSMICON (tiene en cuenta el escalado)
        self.load_icons(size)
        sh.Shell_NotifyIconW(0, ctypes.byref(self._nid(0x7)))  # NIM_ADD: mensaje, icono, texto
        self.ready.set()
        msg = wt.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        sh.Shell_NotifyIconW(2, ctypes.byref(self._nid(0)))  # NIM_DELETE

    def load_icons(self, size):
        for name, dot in (("idle", ACCENT), ("rec", RED)):
            ico = SOUND_DIR.parent / f"Victus Record bandeja {name}.ico"
            try:
                make_tray_ico(ico, dot)
                new = ctypes.windll.user32.LoadImageW(None, str(ico), 1, size, size, 0x10)  # LR_LOADFROMFILE
            except Exception:
                new = None
            old, self.icons[name] = self.icons.get(name), new
            if old:
                ctypes.windll.user32.DestroyIcon(wt.HICON(old))

    def repaint(self):
        """Iconos con los colores del tema actual."""
        if self.hwnd:
            self.load_icons(ctypes.windll.user32.GetSystemMetrics(49))
            ctypes.windll.shell32.Shell_NotifyIconW(1, ctypes.byref(self._nid(0x7)))

    def _menu(self):
        u32 = ctypes.windll.user32
        st = self.get_state()
        m = u32.CreatePopupMenu()
        key = {a: f"\t{t}" if t else "" for a, t in st["keys"].items()}
        items = [(1, "Parar grabación" + key["stop"] if st["recording"] else "Empezar a grabar" + key["record"], True),
                 (2, "Seguir grabando" + key["resume"] if st["paused"] else "Pausar" + key["pause"], st["recording"]),
                 (3, "Capturar pantalla" + key["shot"], True), (0, None, True),
                 (7, "Mis grabaciones", True), (4, "Abrir carpeta de vídeos", True),
                 (5, "Mostrar Victus Record", True), (0, None, True),
                 (6, "Salir", True)]
        for cid, text, on in items:
            if text is None:
                u32.AppendMenuW(m, 0x800, 0, None)  # separador
            else:
                u32.AppendMenuW(m, 0 if on else 0x1, cid, text)  # MF_STRING / MF_GRAYED
        u32.SetMenuDefaultItem(m, 5, False)
        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        u32.SetForegroundWindow(self.hwnd)  # si no, el menú no se cierra al hacer clic fuera
        cmd = u32.TrackPopupMenu(m, 0x100 | 0x2, pt.x, pt.y, 0, self.hwnd, None)  # RETURNCMD|RIGHTBUTTON
        u32.PostMessageW(self.hwnd, 0, 0, 0)
        u32.DestroyMenu(m)
        names = {1: "record", 2: "pause", 3: "shot", 4: "folder", 5: "show", 6: "quit", 7: "library"}
        if cmd in names:
            self.on_command(names[cmd])

    def update(self, recording, tip):
        if not self.hwnd or (recording == self.recording and tip == self.tip):
            return
        self.recording, self.tip = recording, tip
        ctypes.windll.shell32.Shell_NotifyIconW(1, ctypes.byref(self._nid(0x6)))  # NIM_MODIFY

    def close(self):
        if self.hwnd:
            ctypes.windll.user32.PostMessageW(self.hwnd, 0x12, 0, 0)  # WM_QUIT -> sale del bucle




def shorten(path, n=34):
    return path if len(path) <= n else "…" + path[-(n - 1):]


class Segmented(tk.Frame):
    """Selector tipo píldora: [ 30 | 60 ]."""

    def __init__(self, parent, variable, options, S):
        super().__init__(parent, bg=FIELD, padx=int(3 * S), pady=int(3 * S))
        self.var, self.items, self.enabled = variable, {}, True
        for opt in options:
            lbl = tk.Label(self, text=opt, font=(FONT, 9, "bold"), padx=int(12 * S),
                           pady=int(3 * S), cursor="hand2", bd=0)
            lbl.pack(side="left", padx=1)
            lbl.bind("<Button-1>", lambda _e, o=opt: self.enabled and self.var.set(o))
            lbl.bind("<Enter>", lambda _e, l=lbl, o=opt: self._hover(l, o, True))
            lbl.bind("<Leave>", lambda _e, l=lbl, o=opt: self._hover(l, o, False))
            self.items[opt] = lbl
        variable.trace_add("write", lambda *_: self.refresh())
        self.refresh()

    def _hover(self, lbl, opt, on):
        if opt != self.var.get() and self.enabled:
            lbl.config(bg=FIELD_HI if on else FIELD)

    def refresh(self):
        for opt, lbl in self.items.items():
            sel = opt == self.var.get()
            lbl.config(bg=ACCENT if sel else FIELD, fg=ON_ACCENT if sel else (TEXT if self.enabled else MUTED))

    def set_enabled(self, on):
        self.enabled = on
        for lbl in self.items.values():
            lbl.config(cursor="hand2" if on else "arrow")
        self.refresh()


class Tabs(tk.Frame):
    """Pestañas: barra arriba y páginas apiladas (el alto es el de la más alta, la ventana no salta)."""

    def __init__(self, parent, names, S):
        super().__init__(parent, bg=BG)
        self.S, self.pages, self.heads, self.current = S, {}, {}, None
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", pady=(0, int(10 * S)))
        tk.Frame(bar, bg=BORDER, height=1).pack(side="bottom", fill="x")
        stack = tk.Frame(self, bg=BG)
        stack.pack(fill="both", expand=True)
        stack.columnconfigure(0, weight=1, minsize=int(470 * S))
        stack.rowconfigure(0, weight=1)
        for n in names:
            h = tk.Frame(bar, bg=BG, cursor="hand2")
            h.pack(side="left", padx=(0, int(4 * S)))
            lbl = tk.Label(h, text=n, bg=BG, fg=MUTED, font=(FONT, 10, "bold"),
                           padx=int(12 * S), pady=int(6 * S))
            lbl.pack()
            line = tk.Frame(h, bg=BG, height=max(2, int(3 * S)))
            line.pack(fill="x")
            for w in (h, lbl):
                w.bind("<Button-1>", lambda _e, n=n: self.select(n))
            lbl.bind("<Enter>", lambda _e, n=n: n != self.current and self.heads[n][0].config(fg=TEXT))
            lbl.bind("<Leave>", lambda _e, n=n: n != self.current and self.heads[n][0].config(fg=MUTED))
            self.heads[n] = (lbl, line)
            page = tk.Frame(stack, bg=BG)
            page.grid(row=0, column=0, sticky="nsew")
            self.pages[n] = page

    def select(self, name):
        self.current = name
        for n, (lbl, line) in self.heads.items():
            lbl.config(fg=ACCENT if n == name else MUTED)
            line.config(bg=ACCENT if n == name else BG)
        self.pages[name].tkraise()


class Toggle(tk.Canvas):
    """Interruptor on/off."""

    def __init__(self, parent, variable, S, bg=None):
        self.w, self.h = int(42 * S), int(24 * S)
        super().__init__(parent, width=self.w, height=self.h, bg=bg or CARD, highlightthickness=0,
                         cursor="hand2")
        self.var, self.enabled = variable, True
        self.bind("<Button-1>", lambda _e: self.enabled and self.var.set(not self.var.get()))
        variable.trace_add("write", lambda *_: self.draw())
        self.draw()

    def draw(self):
        self.delete("all")
        on, w, h = self.var.get(), self.w, self.h
        track = (ACCENT if on else FIELD_HI) if self.enabled else (ACCENT_DIM if on else FIELD)
        self.create_oval(0, 0, h, h, fill=track, outline="")
        self.create_oval(w - h, 0, w, h, fill=track, outline="")
        self.create_rectangle(h / 2, 0, w - h / 2, h, fill=track, outline="")
        p = h * 0.16
        x = w - h if on else 0
        self.create_oval(x + p, p, x + h - p, h - p, fill=BG if on else MUTED, outline="")

    def set_enabled(self, on):
        self.enabled = on
        self.config(cursor="hand2" if on else "arrow")
        self.draw()


class RecordButton(tk.Canvas):
    """Botón grande circular: turquesa en reposo, rojo con cuadrado mientras graba."""

    def __init__(self, parent, command, S):
        self.size = int(128 * S)
        super().__init__(parent, width=self.size, height=self.size, bg=CARD,
                         highlightthickness=0, cursor="hand2")
        self.command, self.state, self.hover, self.pulse = command, "idle", False, 0
        self.bind("<Button-1>", lambda _e: self.state in ("idle", "rec") and self.command())
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.draw()

    def _set_hover(self, on):
        self.hover = on
        self.draw()

    def set_state(self, state):  # idle | rec | busy
        self.state = state
        self.config(cursor="hand2" if state in ("idle", "rec") else "watch")
        self.draw()

    def tick(self):
        self.pulse = (self.pulse + 1) % 2
        self.draw()

    def draw(self):
        self.delete("all")
        s, c = self.size, self.size / 2
        rec, busy = self.state == "rec", self.state == "busy"
        main = MUTED if busy else (RED if rec else (ACCENT_HI if self.hover else ACCENT))
        glow = FIELD if busy else (RED_DIM if rec else ACCENT_DIM)
        # halo
        g = s * (0.02 if (rec and self.pulse) else 0.06)
        self.create_oval(g, g, s - g, s - g, fill=glow, outline="")
        # anillo
        r = s * 0.40
        self.create_oval(c - r, c - r, c + r, c + r, fill=CARD, outline=main, width=max(2, s * 0.025))
        if rec:  # cuadrado de parar
            q = s * 0.13
            self.create_rectangle(c - q, c - q, c + q, c + q, fill=main, outline="")
        elif busy:
            for i, a in enumerate((-0.12, 0, 0.12)):
                d = s * 0.03
                self.create_oval(c + a * s - d, c - d, c + a * s + d, c + d, fill=main, outline="")
        else:  # punto de grabar
            d = s * (0.22 if self.hover else 0.20)
            self.create_oval(c - d, c - d, c + d, c + d, fill=main, outline="")


class PauseButton(tk.Canvas):
    """Botón redondo pequeño: ‖ para pausar, ▶ para reanudar. Gris cuando no se graba."""

    def __init__(self, parent, command, S):
        self.size = int(52 * S)
        super().__init__(parent, width=self.size, height=self.size, bg=CARD, highlightthickness=0)
        self.command, self.state, self.hover = command, "off", False  # off | rec | paused
        self.bind("<Button-1>", lambda _e: self.state != "off" and self.command())
        self.bind("<Enter>", lambda _e: self._hov(True))
        self.bind("<Leave>", lambda _e: self._hov(False))
        self.draw()

    def _hov(self, on):
        self.hover = on
        self.draw()

    def set_state(self, state):
        self.state = state
        self.config(cursor="arrow" if state == "off" else "hand2")
        self.draw()

    def draw(self):
        self.delete("all")
        s, c = self.size, self.size / 2
        off = self.state == "off"
        col = FIELD_HI if off else (AMBER if self.state == "paused" else (ACCENT_HI if self.hover else ACCENT))
        self.create_oval(2, 2, s - 2, s - 2, fill=FIELD, outline=col, width=max(2, s * 0.04))
        if self.state == "paused":  # ▶ reanudar
            self.create_polygon(c - s * .11, c - s * .16, c - s * .11, c + s * .16, c + s * .17, c,
                                fill=col, outline="")
        else:  # ‖ pausar
            w, h = s * .07, s * .16
            for dx in (-s * .09, s * .09):
                self.create_rectangle(c + dx - w / 2, c - h, c + dx + w / 2, c + h, fill=col, outline="")


class Slider(tk.Canvas):
    """Deslizador horizontal (arrastrar, clic o rueda del ratón)."""

    def __init__(self, parent, variable, lo, hi, S, step=5):
        self.w, self.h = int(200 * S), int(22 * S)
        super().__init__(parent, width=self.w, height=self.h, bg=CARD, highlightthickness=0,
                         cursor="hand2")
        self.var, self.lo, self.hi, self.step, self.S = variable, lo, hi, step, S
        self.pad = self.h / 2
        for ev in ("<Button-1>", "<B1-Motion>"):
            self.bind(ev, self._mouse)
        bind_wheel(self, lambda n: self._set(self.var.get() + self.step * n))
        self.bind("<Configure>", lambda e: (setattr(self, "w", e.width), self.draw()))
        variable.trace_add("write", lambda *_: self.draw())
        self.draw()

    def _mouse(self, e):
        frac = (e.x - self.pad) / max(1, self.w - 2 * self.pad)
        self._set(self.lo + frac * (self.hi - self.lo))

    def _set(self, v):
        v = int(round(min(self.hi, max(self.lo, v)) / self.step) * self.step)
        if v != self.var.get():
            self.var.set(v)

    def draw(self):
        self.delete("all")
        p, w, h = self.pad, self.w, self.h
        frac = (self.var.get() - self.lo) / (self.hi - self.lo)
        x = p + frac * (w - 2 * p)
        t = max(3, h * 0.18)
        self.create_line(p, h / 2, w - p, h / 2, fill=FIELD_HI, width=t, capstyle="round")
        self.create_line(p, h / 2, x, h / 2, fill=ACCENT, width=t, capstyle="round")
        # marca del 100 %
        if self.lo < 100 < self.hi:
            m = p + (100 - self.lo) / (self.hi - self.lo) * (w - 2 * p)
            self.create_line(m, h * 0.15, m, h * 0.3, fill=MUTED, width=1)
        r = h * 0.36
        self.create_oval(x - r, h / 2 - r, x + r, h / 2 + r, fill=TEXT, outline=ACCENT, width=2)


class FlatButton(tk.Label):
    def __init__(self, parent, text, command, S, primary=False):
        super().__init__(parent, text=text, bg=ACCENT if primary else FIELD, fg=ON_ACCENT if primary else TEXT,
                         font=(FONT, 9, "bold" if primary else "normal"),
                         padx=int(12 * S), pady=int(5 * S), cursor="hand2")
        self.bind("<Button-1>", lambda _e: command())
        self.bind("<Enter>", lambda _e: self.config(bg=ACCENT_HI if primary else FIELD_HI))
        self.bind("<Leave>", lambda _e: self.config(bg=ACCENT if primary else FIELD))


def make_icon(size=64):
    """Icono de la ventana dibujado en código: anillo turquesa con punto."""
    img = tk.PhotoImage(width=size, height=size)
    c = (size - 1) / 2
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5 / (size / 2)
            if d <= 0.42:
                row.append(ACCENT)
            elif 0.66 <= d <= 0.92:
                row.append(ACCENT)
            elif d <= 0.98:
                row.append(BG)
            else:
                row.append(None)
        rows.append(row)
    for y, row in enumerate(rows):
        for x, col in enumerate(row):
            if col:
                img.put(col, (x, y))
    return img


def dark_title_bar(root):
    try:
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(is_dark(BG))), 4)  # modo oscuro
        r, g, b = int(BG[1:3], 16), int(BG[3:5], 16), int(BG[5:7], 16)
        color = ctypes.c_int(r | g << 8 | b << 16)
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), 4)  # color barra (Win11)
    except Exception:
        pass


class WebDialog(tk.Toplevel):
    """Añadir o editar una fuente web."""

    def __init__(self, app, s):
        super().__init__(app.root)
        self.app, self.s = app, s
        S = app.S
        self.title("Fuente web")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(app.root)
        self.iconphoto(False, app.icon)
        self.after(10, lambda: dark_title_bar(self))
        body = tk.Frame(self, bg=CARD, padx=int(18 * S), pady=int(16 * S),
                        highlightthickness=1, highlightbackground=BORDER)
        body.pack(fill="both", expand=True, padx=int(12 * S), pady=int(12 * S))
        body.columnconfigure(1, weight=1)
        tk.Label(body, text="AÑADIR FUENTE WEB" if s is None else "EDITAR FUENTE WEB", bg=CARD,
                 fg=ACCENT, font=(FONT, 8, "bold")).grid(row=0, column=0, columnspan=4, sticky="w")
        s = s or {}

        def entry(row, label, value, width=34, col=1, span=3):
            tk.Label(body, text=label, bg=CARD, fg=TEXT, font=(FONT, 10)).grid(
                row=row, column=col - 1, sticky="w", pady=int(6 * S), padx=(0, int(10 * S)))
            e = tk.Entry(body, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat",
                         font=(FONT, 10), width=width, highlightthickness=1,
                         highlightbackground=FIELD, highlightcolor=ACCENT)
            e.insert(0, value)
            e.grid(row=row, column=col, columnspan=span, sticky="we", ipady=int(4 * S))
            return e

        self.url = entry(1, "URL", s.get("url", "https://"))
        self.name = entry(2, "Nombre", s.get("name", ""))
        tk.Label(body, text="Opcional, para reconocerla en la lista", bg=CARD, fg=MUTED,
                 font=(FONT, 8)).grid(row=3, column=1, columnspan=3, sticky="w")
        size = tk.Frame(body, bg=CARD)
        size.grid(row=4, column=0, columnspan=4, sticky="w", pady=(int(8 * S), 0))
        tk.Label(size, text="Tamaño", bg=CARD, fg=TEXT, font=(FONT, 10)).pack(side="left", padx=(0, int(10 * S)))
        self.w = tk.Entry(size, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat", font=(FONT, 10),
                          width=6, highlightthickness=1, highlightbackground=FIELD, highlightcolor=ACCENT)
        self.w.insert(0, str(s.get("w", 400)))
        self.w.pack(side="left", ipady=int(4 * S))
        tk.Label(size, text="×", bg=CARD, fg=MUTED, font=(FONT, 10)).pack(side="left", padx=int(6 * S))
        self.h = tk.Entry(size, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat", font=(FONT, 10),
                          width=6, highlightthickness=1, highlightbackground=FIELD, highlightcolor=ACCENT)
        self.h.insert(0, str(s.get("h", 600)))
        self.h.pack(side="left", ipady=int(4 * S))
        tk.Label(size, text="píxeles", bg=CARD, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=int(8 * S))
        presets = tk.Frame(body, bg=CARD)
        presets.grid(row=5, column=0, columnspan=4, sticky="w", pady=(int(6 * S), 0))
        for label, (pw, ph) in (("Chat 400×600", (400, 600)), ("Alertas 800×600", (800, 600)),
                                ("Barra 1920×100", (1920, 100))):
            FlatButton(presets, label, lambda pw=pw, ph=ph: self.preset(pw, ph), S).pack(
                side="left", padx=(0, int(6 * S)))
        tk.Label(body, text="CSS personalizado", bg=CARD, fg=TEXT, font=(FONT, 10)).grid(
            row=6, column=0, columnspan=4, sticky="w", pady=(int(12 * S), int(2 * S)))
        tk.Label(body, text="Como en OBS: el fondo ya es transparente. Opcional.", bg=CARD, fg=MUTED,
                 font=(FONT, 8)).grid(row=7, column=0, columnspan=4, sticky="w")
        self.css = tk.Text(body, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat",
                           font=("Consolas", 9), height=4, width=46, highlightthickness=1,
                           highlightbackground=FIELD, highlightcolor=ACCENT)
        self.css.insert("1.0", s.get("css", ""))
        self.css.grid(row=8, column=0, columnspan=4, sticky="we", pady=(int(4 * S), 0))
        self.err = tk.Label(body, text="", bg=CARD, fg=RED, font=(FONT, 9), anchor="w")
        self.err.grid(row=9, column=0, columnspan=4, sticky="we", pady=(int(6 * S), 0))
        btns = tk.Frame(body, bg=CARD)
        btns.grid(row=10, column=0, columnspan=4, sticky="e", pady=(int(8 * S), 0))
        FlatButton(btns, "Cancelar", self.destroy, S).pack(side="left", padx=(0, int(8 * S)))
        FlatButton(btns, "Guardar", self.save, S, primary=True).pack(side="left")
        self.bind("<Return>", lambda _e: self.save() if self.focus_get() is not self.css else None)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.update_idletasks()
        x = app.root.winfo_rootx() + (app.root.winfo_width() - self.winfo_width()) // 2
        y = app.root.winfo_rooty() + (app.root.winfo_height() - self.winfo_height()) // 3
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.grab_set()
        self.url.focus_set()
        self.url.icursor("end")

    def preset(self, w, h):
        for e, v in ((self.w, w), (self.h, h)):
            e.delete(0, "end")
            e.insert(0, str(v))

    def save(self):
        url = self.url.get().strip()
        if url and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url):
            url = "https://" + url
        if not re.match(r"^(https?|file)://\S+$", url) or url in ("https://", "http://"):
            self.err.config(text="Escribe una dirección web válida (https://…)")
            return
        try:
            w, h = int(self.w.get()), int(self.h.get())
        except ValueError:
            self.err.config(text="El tamaño tiene que ser un número de píxeles")
            return
        if not (60 <= w <= 3840 and 40 <= h <= 2160):
            self.err.config(text="Tamaño entre 60×40 y 3840×2160 píxeles")
            return
        self.app.save_web(self.s, {"url": url, "name": self.name.get().strip()[:40], "w": w, "h": h,
                                   "css": self.css.get("1.0", "end").strip()})
        self.destroy()


# --------------------------------------------------------------------------- mis grabaciones

THUMB_DIR = Path(tempfile.gettempdir()) / "Victus Record miniaturas"
VIDEO_EXTS = (".mp4", ".mkv", ".mov")
# archivos intermedios de una grabación en curso: no se listan
_TEMP_PART = re.compile(r"\((video|audio|webcam|web \d+|parte \d+|lista|guardando|recuperado)\)\.\w+$", re.I)
MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def list_recordings(folder):
    """Vídeos de la carpeta, del más reciente al más antiguo."""
    try:
        files = [p for p in Path(folder).iterdir()
                 if p.is_file() and p.suffix.lower() in VIDEO_EXTS and not _TEMP_PART.search(p.name)]
    except OSError:
        return []
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def video_info(path, width=192):
    """(miniatura .jpg o None, duración en s o None). Se guardan en caché por archivo y fecha."""
    st = path.stat()
    key = re.sub(r"[^\w-]", "_", path.stem)[:60] + f"_{int(st.st_mtime)}_{st.st_size}"
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    jpg, meta = THUMB_DIR / f"{key}.jpg", THUMB_DIR / f"{key}.txt"
    if meta.exists():
        dur = float(meta.read_text() or 0) or None
        return (jpg if jpg.exists() else None), dur
    dur = None
    for ss in ("1", "0"):  # un segundo dentro (evita el primer fotograma negro); si dura menos, el 0
        r = run_quiet([FFMPEG, "-hide_banner", "-y", "-ss", ss, "-i", str(path), "-frames:v", "1",
                       "-vf", f"scale={width}:-2", "-q:v", "4", str(jpg)], timeout=30)
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
        if m:
            dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        if jpg.exists() and jpg.stat().st_size > 0:
            break
    meta.write_text(str(dur or 0))
    return (jpg if jpg.exists() else None), dur


def fmt_duration(secs):
    if secs is None:
        return "—"
    secs = int(round(secs))
    return f"{secs // 3600}:{secs // 60 % 60:02d}:{secs % 60:02d}" if secs >= 3600 else f"{secs // 60}:{secs % 60:02d}"


def fmt_size(n):
    return f"{n / 1e9:,.2f} GB".replace(".", ",") if n >= 1e9 else f"{n / 1e6:,.1f} MB".replace(".", ",")


def to_recycle_bin(path):
    """Manda el archivo a la Papelera de reciclaje (se puede recuperar)."""
    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wt.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wt.LPCWSTR)]
    op = SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = str(path) + "\0"  # lista terminada en doble nulo
    op.fFlags = 0x40 | 0x10 | 0x4 | 0x400  # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI
    if ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) or op.fAnyOperationsAborted:
        raise OSError("no se pudo mover a la papelera")


class RecordingsWindow(tk.Toplevel):
    """Ventana «Mis grabaciones»: miniatura, duración, fecha y tamaño de cada vídeo."""

    PAGE = 40

    def __init__(self, app):
        super().__init__(app.root)
        self.app, S = app, app.S
        self.S = S
        self.title("Mis grabaciones — " + APP_NAME)
        self.configure(bg=BG)
        self.iconphoto(False, app.icon)
        self.after(10, lambda: dark_title_bar(self))
        self.minsize(int(640 * S), int(360 * S))
        self.geometry(f"{int(780 * S)}x{int(620 * S)}")
        self.thumbs, self.rows, self.shown = {}, {}, 0
        self.tw, self.th = int(160 * S), int(90 * S)
        self.blank = tk.PhotoImage(width=self.tw, height=self.th)

        head = tk.Frame(self, bg=BG, padx=int(18 * S), pady=int(12 * S))
        head.pack(fill="x")
        tk.Label(head, text="Mis grabaciones", bg=BG, fg=TEXT, font=(FONT, 15, "bold")).pack(side="left")
        self.summary = tk.Label(head, text="", bg=BG, fg=MUTED, font=(FONT, 9))
        self.summary.pack(side="left", padx=(int(12 * S), 0), pady=(int(5 * S), 0))
        FlatButton(head, "Abrir carpeta", lambda: app.open_dir(), S).pack(side="right")
        FlatButton(head, "↻", self.refresh, S).pack(side="right", padx=(0, int(6 * S)))

        wrap = tk.Frame(self, bg=BG)
        wrap.pack(fill="both", expand=True, padx=(int(18 * S), int(6 * S)), pady=(0, int(12 * S)))
        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview, style="V.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y", padx=(int(6 * S), 0))
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=BG)
        self.win_id = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.win_id, width=e.width))
        bind_wheel(self, lambda n: self.canvas.yview_scroll(-3 * n, "units"))
        self.bind("<Escape>", lambda _e: self.destroy())
        self.refresh()

    # ---- lista
    def refresh(self):
        for child in self.inner.winfo_children():
            child.destroy()
        self.rows, self.shown = {}, 0
        self.canvas.yview_moveto(0)
        self.files = list_recordings(self.app.out_var.get())
        total = sum(p.stat().st_size for p in self.files if p.exists())
        n = len(self.files)
        self.summary.config(text=f"{n} vídeo{'s' if n != 1 else ''}  ·  {fmt_size(total)}" if n else "")
        if not self.files:
            box = tk.Frame(self.inner, bg=BG, pady=int(60 * self.S))
            box.pack(fill="x")
            tk.Label(box, text="Todavía no hay grabaciones", bg=BG, fg=TEXT, font=(FONT, 12)).pack()
            tk.Label(box, text="Cuando grabes algo, aparecerá aquí.", bg=BG, fg=MUTED,
                     font=(FONT, 9)).pack(pady=(int(4 * self.S), 0))
            return
        self.more_btn = None
        self.show_more()

    def show_more(self):
        if self.more_btn:
            self.more_btn.destroy()
            self.more_btn = None
        batch = self.files[self.shown:self.shown + self.PAGE]
        for p in batch:
            self.add_row(p)
        self.shown += len(batch)
        if self.shown < len(self.files):
            self.more_btn = FlatButton(self.inner, f"Mostrar más ({len(self.files) - self.shown})",
                                       self.show_more, self.S)
            self.more_btn.pack(pady=int(8 * self.S))
        threading.Thread(target=self._load_info, args=(batch,), daemon=True).start()

    def _load_info(self, paths):
        for p in paths:
            try:
                info = video_info(p)
            except Exception:
                info = (None, None)
            try:
                self.after(0, self._set_info, p, info)
            except (RuntimeError, tk.TclError):  # se cerró la ventana
                return

    def _set_info(self, path, info):
        row = self.rows.get(path)
        if not row or not row["frame"].winfo_exists():
            return
        jpg, dur = info
        if jpg:
            try:
                img = ImageTk.PhotoImage(Image.open(jpg).resize((self.tw, self.th)))
                self.thumbs[path] = img
                row["thumb"].config(image=img, text="")
            except Exception:
                pass
        row["dur"].config(text=f" {fmt_duration(dur)} ")
        row["dur"].lift()

    def add_row(self, path):
        S = self.S
        st = path.stat()
        f = tk.Frame(self.inner, bg=CARD, highlightthickness=1, highlightbackground=BORDER,
                     padx=int(10 * S), pady=int(10 * S))
        f.pack(fill="x", pady=(0, int(8 * S)))
        f.columnconfigure(1, weight=1)
        holder = tk.Frame(f, bg=FIELD, width=self.tw, height=self.th, cursor="hand2")
        holder.grid(row=0, column=0, rowspan=3, sticky="nw", padx=(0, int(14 * S)))
        holder.grid_propagate(False)
        thumb = tk.Label(holder, image=self.blank, text="…", compound="center", bg=FIELD, fg=MUTED,
                         bd=0, cursor="hand2")
        thumb.place(x=0, y=0, width=self.tw, height=self.th)
        dur = tk.Label(holder, text="", bg=BG, fg=TEXT, font=(FONT, 8, "bold"))
        dur.place(relx=1.0, rely=1.0, x=-int(5 * S), y=-int(5 * S), anchor="se")
        for w in (holder, thumb, dur):
            w.bind("<Button-1>", lambda _e, p=path: self.play(p))

        title = tk.Label(f, text=path.stem, bg=CARD, fg=TEXT, font=(FONT, 11, "bold"), anchor="w")
        title.grid(row=0, column=1, sticky="we")
        d = datetime.fromtimestamp(st.st_mtime)
        tk.Label(f, text=f"{d.day} {MONTHS[d.month - 1]} {d.year}  ·  {d:%H:%M}  ·  {fmt_size(st.st_size)}"
                 f"  ·  {path.suffix[1:].upper()}", bg=CARD, fg=MUTED, font=(FONT, 9),
                 anchor="w").grid(row=1, column=1, sticky="we", pady=(int(2 * S), 0))
        btns = tk.Frame(f, bg=CARD)
        btns.grid(row=2, column=1, sticky="sw", pady=(int(8 * S), 0))
        FlatButton(btns, "▶  Ver", lambda: self.play(path), S, primary=True).pack(side="left")
        FlatButton(btns, "Mostrar en carpeta", lambda: self.reveal(path), S).pack(side="left", padx=(int(6 * S), 0))
        FlatButton(btns, "Renombrar", lambda: self.rename(path), S).pack(side="left", padx=(int(6 * S), 0))
        trash = FlatButton(btns, "Papelera", lambda: self.delete(path), S)
        trash.pack(side="left", padx=(int(6 * S), 0))
        msg = tk.Label(f, text="", bg=CARD, fg=RED, font=(FONT, 8), anchor="w")
        msg.grid(row=3, column=0, columnspan=2, sticky="we")
        self.rows[path] = {"frame": f, "thumb": thumb, "dur": dur, "title": title, "trash": trash,
                           "msg": msg, "armed": None}

    # ---- acciones
    def play(self, path):
        try:
            open_path(path)
        except OSError as e:
            self.rows[path]["msg"].config(text=f"No se pudo abrir: {e}")

    def reveal(self, path):
        reveal_path(path)

    def busy(self, path):
        """La grabación en curso todavía no está en la lista; por si acaso, no tocar un archivo abierto."""
        try:
            os.rename(path, path)
            return False
        except OSError:
            self.rows[path]["msg"].config(text="El archivo está abierto en otro programa: ciérralo antes")
            return True

    def delete(self, path):
        row = self.rows[path]
        if not row["armed"]:  # primer clic: pide confirmación en el propio botón
            row["trash"].base = row["trash"].hi = RED
            row["trash"].config(text="¿Seguro? Clic otra vez", bg=RED, fg="white")
            row["armed"] = self.after(3000, self._disarm, path)
            return
        self.after_cancel(row["armed"])
        row["armed"] = None
        if self.busy(path):
            self._disarm(path)
            return
        try:
            to_recycle_bin(path)
        except OSError as e:
            row["msg"].config(text=f"No se pudo borrar: {e}")
            self._disarm(path)
            return
        row["frame"].destroy()
        self.rows.pop(path, None)
        self.files.remove(path)
        n = len(self.files)
        total = sum(p.stat().st_size for p in self.files if p.exists())
        self.summary.config(text=f"{n} vídeo{'s' if n != 1 else ''}  ·  {fmt_size(total)}  ·  "
                                 "el borrado está en la Papelera")
        if not self.files:
            self.refresh()

    def _disarm(self, path):
        row = self.rows.get(path)
        if not row or not row["frame"].winfo_exists():
            return
        row["armed"] = None
        b = row["trash"]
        b.base, b.hi = FIELD, FIELD_HI
        b.config(text="Papelera", bg=FIELD, fg=TEXT)

    def rename(self, path):
        row = self.rows[path]
        title = row["title"]
        e = tk.Entry(row["frame"], bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat",
                     font=(FONT, 11, "bold"), highlightthickness=1, highlightbackground=ACCENT,
                     highlightcolor=ACCENT)
        e.insert(0, path.stem)
        e.grid(row=0, column=1, sticky="we")
        e.select_range(0, "end")
        e.focus_set()
        title.grid_remove()

        def done(save):
            new = e.get().strip()
            e.destroy()
            title.grid()
            if not save or not new or new == path.stem:
                return
            if re.search(r'[<>:"/\\|?*]', new) or new.endswith("."):
                row["msg"].config(text='El nombre no puede llevar  < > : " / \\ | ? *')
                return
            target = path.with_name(new + path.suffix)
            if target.exists():
                row["msg"].config(text="Ya hay un vídeo con ese nombre")
                return
            if self.busy(path):
                return
            try:
                path.rename(target)
            except OSError as err:
                row["msg"].config(text=f"No se pudo renombrar: {err}")
                return
            self.refresh()

        e.bind("<Return>", lambda _e: done(True))
        e.bind("<Escape>", lambda _e: (done(False), "break")[1])
        e.bind("<FocusOut>", lambda _e: e.winfo_exists() and done(True))


class App:
    def __init__(self):
        try:  # nitidez en pantallas con escalado (125 %, 150 %…)
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        try:  # icono propio en la barra de tareas
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Victus.Record")
        except Exception:
            pass
        if WINDOWS:  # si un juego ocupa todo el procesador, el sonido no puede esperar
            k32 = ctypes.WinDLL("kernel32")
            k32.SetPriorityClass(wt.HANDLE(-1), ABOVE_NORMAL)
        self.cfg = self.load_cfg()
        set_theme(self.cfg["theme_colors"])
        self.recorder = None
        self.t0 = 0
        self.hotkey = None
        self.pause_t0 = None  # instante en que se pausó

        self.root = tk.Tk() if WINDOWS else tk.Tk(className="victus-record")
        self.S = self.root.winfo_fpixels("1i") / 96
        if self.S < 1:  # pantallas que declaran menos de 96 ppp (pasa en algunos Linux)
            self.S = 1
            self.root.tk.call("tk", "scaling", 96 / 72)
        self.root.title(APP_NAME)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.icon = make_icon()
        self.root.iconphoto(True, self.icon)
        self.setup_styles()
        self.build()
        self.root.update_idletasks()
        dark_title_bar(self.root)
        self.start_hotkeys()
        self.hwnd = toplevel_hwnd(self.root)
        self.last_fg = None  # última ventana activa que no es Victus (para el modo Juego)
        self.track_foreground()
        self.toast = Toast(self.root, self.S)
        self.tray = None
        if Image is not None:
            try:
                self.tray = TrayIcon(lambda c: self.root.after(0, self.tray_command, c), self.tray_state)
                self.tray.start()
            except Exception:
                self.tray = None
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        CAPTURE.update(self.cfg.get("capture") or {})
        if not (self.cfg.get("method") and self.cfg.get("methods_ok")
                and "qsv_direct" in (self.cfg.get("capture") or {})):  # tras actualizar se vuelve a comprobar
            self.detect()
        else:
            self.update_method_label()

    # ---- config
    def load_cfg(self):
        cfg = {"out_dir": str(DEFAULT_OUT), "fps": 60, "quality": "Media", "codec": "H.264",
               "monitor": 0, "sys_audio": True, "mic": False, "mic_device": "",
               "mic_name": "", "cfr": False, "method": None, "methods_ok": None, "encoder": "auto",
               "capture": None, "clip_copy": True,
               "mode": "Pantalla", "region": None, "window_title": "", "window_exe": "",
               "game_title": "", "game_exe": "", "mic_volume": 1.0,
               "cam_device": "", "cam_shape": "Círculo", "cam_size": 260, "cam_mirror": True,
               "cam_pos": None, "web_sources": [], "web_calib": None, "sounds": True,
               "tray_hint_shown": False,
               "keys": {}, "theme": DEFAULT_THEME, "theme_colors": None, "themes": {}}
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text("utf-8")))
        except Exception:
            pass
        saved = cfg["keys"] if isinstance(cfg["keys"], dict) else {}
        cfg["keys"] = {a: saved[a] if a in saved and (saved[a] == "" or split_combo(saved[a])) else d[0]
                       for a, d in KEY_ACTIONS.items()}
        if not isinstance(cfg["themes"], dict):
            cfg["themes"] = {}
        cfg["theme_colors"] = clean_theme(cfg["theme_colors"])
        return cfg

    def save_cfg(self):
        CONFIG_FILE.write_text(json.dumps(self.cfg, indent=2, ensure_ascii=False), "utf-8")

    # ---- estilos
    def setup_styles(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure("V.TCombobox", fieldbackground=FIELD, background=FIELD, foreground=TEXT,
                     arrowcolor=ACCENT, bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD,
                     insertcolor=TEXT, padding=int(5 * self.S), arrowsize=int(12 * self.S))
        st.map("V.TCombobox",
               fieldbackground=[("readonly", FIELD), ("disabled", CARD)],
               foreground=[("disabled", MUTED), ("readonly", TEXT)],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", TEXT)],
               background=[("active", FIELD_HI), ("readonly", FIELD)],
               bordercolor=[("focus", ACCENT)], arrowcolor=[("disabled", MUTED)])
        st.configure("V.Vertical.TScrollbar", troughcolor=BG, background=FIELD, bordercolor=BG,
                     arrowcolor=MUTED, lightcolor=FIELD, darkcolor=FIELD, gripcount=0)
        st.map("V.Vertical.TScrollbar", background=[("active", FIELD_HI)])
        r = self.root
        r.option_add("*TCombobox*Listbox.background", FIELD)
        r.option_add("*TCombobox*Listbox.foreground", TEXT)
        r.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        r.option_add("*TCombobox*Listbox.selectForeground", ON_ACCENT)
        r.option_add("*TCombobox*Listbox.font", (FONT, 9))
        r.option_add("*TCombobox*Listbox.borderWidth", 0)

    # ---- UI
    def card(self, parent, title):
        S = self.S
        outer = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        outer.pack(fill="x", pady=(0, int(10 * S)))
        inner = tk.Frame(outer, bg=CARD, padx=int(16 * S), pady=int(12 * S))
        inner.pack(fill="x")
        if title:
            tk.Label(inner, text=title, bg=CARD, fg=ACCENT, font=(FONT, 8, "bold")).grid(
                row=0, column=0, columnspan=3, sticky="w", pady=(0, int(6 * S)))
        inner.columnconfigure(1, weight=1)
        return inner

    def row_label(self, parent, row, text, hint=None):
        f = tk.Frame(parent, bg=CARD)
        f.grid(row=row, column=0, sticky="w", pady=int(5 * self.S))
        tk.Label(f, text=text, bg=CARD, fg=TEXT, font=(FONT, 10)).pack(anchor="w")
        if hint:
            tk.Label(f, text=hint, bg=CARD, fg=MUTED, font=(FONT, 8)).pack(anchor="w")

    def build(self):
        S = self.S
        page = tk.Frame(self.root, bg=BG, padx=int(18 * S), pady=int(14 * S))
        page.pack(fill="both")

        # cabecera
        head = tk.Frame(page, bg=BG)
        head.pack(fill="x", pady=(0, int(12 * S)))
        logo = tk.Canvas(head, width=int(34 * S), height=int(34 * S), bg=BG, highlightthickness=0)
        logo.pack(side="left")
        L = 34 * S
        logo.create_oval(L * .08, L * .08, L * .92, L * .92, outline=ACCENT, width=max(2, 3 * S))
        logo.create_oval(L * .32, L * .32, L * .68, L * .68, fill=ACCENT, outline="")
        names = tk.Frame(head, bg=BG)
        names.pack(side="left", padx=int(10 * S))
        t = tk.Frame(names, bg=BG)
        t.pack(anchor="w")
        tk.Label(t, text="Victus", bg=BG, fg=TEXT, font=(FONT, 16, "bold")).pack(side="left")
        tk.Label(t, text=" Record", bg=BG, fg=ACCENT, font=(FONT, 16, "bold")).pack(side="left")
        tk.Label(names, text="Grabación de pantalla acelerada por GPU", bg=BG, fg=MUTED,
                 font=(FONT, 8)).pack(anchor="w")
        chip = tk.Frame(head, bg=FIELD, padx=int(8 * S), pady=int(3 * S))
        chip.pack(side="right")
        self.key_chips = {}
        for action, what in (("record", " grabar"), ("pause", " pausa"), ("shot", " captura")):
            box = tk.Frame(chip, bg=FIELD)
            k = tk.Label(box, bg=FIELD, fg=ACCENT, font=(FONT, 9, "bold"))
            k.pack(side="left")
            tk.Label(box, text=what, bg=FIELD, fg=MUTED, font=(FONT, 8)).pack(side="left")
            self.key_chips[action] = (box, k)

        # izquierda: grabar y capturas, siempre a la vista | derecha: ajustes en pestañas
        body = tk.Frame(page, bg=BG)
        body.pack(fill="x")
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="y", anchor="n")
        self.tabs = Tabs(body, ["Grabar", "Vídeo", "Webcam", "Fuentes web", "Guardado", "Teclas", "Colores"], S)
        self.tabs.pack(side="left", fill="both", expand=True, anchor="n", padx=(int(14 * S), 0))
        tab = self.tabs.pages

        # zona principal
        hero = self.card(left, None)
        hero.columnconfigure(0, weight=1)
        btn_row = tk.Frame(hero, bg=CARD)
        btn_row.grid(row=0, column=0, pady=(int(4 * S), int(6 * S)))
        tk.Frame(btn_row, bg=CARD, width=int(52 * S) + int(14 * S)).pack(side="left")  # equilibra
        self.rec_btn = RecordButton(btn_row, self.toggle, S)
        self.rec_btn.pack(side="left")
        self.pause_btn = PauseButton(btn_row, self.toggle_pause, S)
        self.pause_btn.pack(side="left", padx=(int(14 * S), 0))
        self.timer = tk.Label(hero, text="00:00:00", bg=CARD, fg=TEXT, font=(FONT + " Light", 26))
        self.timer.grid(row=1, column=0)
        self.state_lbl = tk.Label(hero, text="Listo para grabar", bg=CARD, fg=MUTED, font=(FONT, 9))
        self.state_lbl.grid(row=2, column=0)
        self.stats = tk.Label(hero, text="", bg=CARD, fg=ACCENT, font=(FONT, 9, "bold"))
        self.stats.grid(row=3, column=0, pady=(int(2 * S), int(10 * S)))

        # capturas de pantalla
        cap = self.card(left, "CAPTURAS")
        self.thumb_w, self.thumb_h = int(150 * S), int(84 * S)
        self.thumb_blank = tk.PhotoImage(width=self.thumb_w, height=self.thumb_h)
        self.thumb_img = None
        self.last_shot = None
        self.thumb = tk.Label(cap, image=self.thumb_blank, text="Sin capturas\ntodavía",
                              compound="center", bg=FIELD, fg=MUTED, font=(FONT, 8), bd=0,
                              highlightthickness=2, highlightbackground=FIELD, cursor="hand2")
        self.thumb.grid(row=1, column=0, rowspan=3, sticky="w", padx=(0, int(12 * S)))
        self.thumb.bind("<Button-1>", lambda _e: self.last_shot and open_path(self.last_shot))
        self.shot_btn = FlatButton(cap, "Capturar pantalla", lambda: self.screenshot(True),
                                   S, primary=True)
        self.shot_btn.grid(row=1, column=1, sticky="we")
        clip = tk.Frame(cap, bg=CARD)
        clip.grid(row=2, column=1, sticky="we", pady=(int(8 * S), 0))
        self.clip_var = tk.BooleanVar(value=self.cfg.get("clip_copy", True))
        Toggle(clip, self.clip_var, S).pack(side="left")
        tk.Label(clip, text=" Copiar al\n portapapeles", bg=CARD, fg=TEXT, font=(FONT, 8),
                 justify="left").pack(side="left")
        see = tk.Label(cap, text="Ver todas las capturas", bg=CARD, fg=ACCENT,
                       font=(FONT, 8, "underline"), cursor="hand2")
        see.grid(row=3, column=1, sticky="w", pady=(int(6 * S), 0))
        see.bind("<Button-1>", lambda _e: self.open_dir("Capturas"))
        self.shot_lbl = tk.Label(cap, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w")
        self.shot_lbl.grid(row=4, column=0, columnspan=3, sticky="we", pady=(int(6 * S), 0))
        if ImageGrab is None:
            self.shot_lbl.config(text="Falta Pillow: pip install pillow", fg=RED)

        # modo de grabación
        self.build_mode_card(tab["Grabar"])

        # vídeo
        v = self.card(tab["Vídeo"], "VÍDEO")
        self.row_label(v, 2, "FPS")
        self.fps_var = tk.StringVar(value=str(self.cfg["fps"]))
        self.seg_fps = Segmented(v, self.fps_var, ["30", "60"], S)
        self.seg_fps.grid(row=2, column=2, sticky="e")
        self.row_label(v, 3, "Calidad")
        self.q_var = tk.StringVar(value=self.cfg["quality"])
        self.seg_q = Segmented(v, self.q_var, ["Baja", "Media", "Alta"], S)
        self.seg_q.grid(row=3, column=2, sticky="e")
        self.row_label(v, 4, "Códec", "H.265 ocupa ~40 % menos")
        self.codec_var = tk.StringVar(value=self.cfg["codec"])
        self.seg_codec = Segmented(v, self.codec_var, ["H.264", "H.265"], S)
        self.seg_codec.grid(row=4, column=2, sticky="e")
        self.row_label(v, 5, "FPS constante", "Mejor para Premiere / CapCut")
        self.cfr_var = tk.BooleanVar(value=self.cfg["cfr"])
        self.tg_cfr = Toggle(v, self.cfr_var, S)
        self.tg_cfr.grid(row=5, column=2, sticky="e")

        # codificador: qué parte del PC comprime el vídeo
        e = self.card(tab["Vídeo"], "CODIFICADOR")
        self.row_label(e, 1, "Codificar con", "Solo salen los que funcionan en tu PC")
        self.enc_var = tk.StringVar()
        self.enc_box = ttk.Combobox(e, textvariable=self.enc_var, style="V.TCombobox", state="readonly",
                                    font=(FONT, 9), width=30)
        self.enc_box.grid(row=1, column=2, sticky="e")
        self.enc_box.bind("<<ComboboxSelected>>", lambda _e: self.pick_encoder())
        self.enc_hint = tk.Label(e, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w")
        self.enc_hint.grid(row=2, column=0, columnspan=3, sticky="w", pady=(int(6 * S), 0))
        links = tk.Frame(e, bg=CARD)
        links.grid(row=3, column=0, columnspan=3, sticky="w", pady=(int(4 * S), 0))
        redetect = tk.Label(links, text="Volver a comprobar", bg=CARD, fg=ACCENT,
                            font=(FONT, 8, "underline"), cursor="hand2")
        redetect.pack(side="left")
        diag = tk.Label(links, text="Ver diagnóstico", bg=CARD, fg=ACCENT, font=(FONT, 8, "underline"),
                        cursor="hand2")
        diag.pack(side="left", padx=(int(14 * S), 0))
        diag.bind("<Button-1>", lambda _e: self.open_diagnostic())
        redetect.bind("<Button-1>", lambda _e: self.recorder is None and self.rec_btn.state != "busy"
                      and self.detect())

        # fuentes web (como en OBS)
        self.build_web_card(tab["Fuentes web"])

        # audio
        a = self.card(tab["Grabar"], "AUDIO")
        self.row_label(a, 1, "Audio del sistema",
                       "Lo que suena en tus altavoces" if pyaudio else "Falta: pip install pyaudiowpatch")
        self.sys_var = tk.BooleanVar(value=self.cfg["sys_audio"] and pyaudio is not None)
        self.tg_sys = Toggle(a, self.sys_var, S)
        self.tg_sys.grid(row=1, column=2, sticky="e")
        if pyaudio is None:
            self.tg_sys.set_enabled(False)
        self.row_label(a, 2, "Micrófono")
        self.mic_var = tk.BooleanVar(value=self.cfg["mic"])
        self.tg_mic = Toggle(a, self.mic_var, S)
        self.tg_mic.grid(row=2, column=2, sticky="e")
        self.mics = list_mics()
        names_ = [m[0] for m in self.mics]
        self.mic_dev_var = tk.StringVar(
            value=self.cfg["mic_name"] if self.cfg["mic_name"] in names_ else (names_[0] if names_ else ""))
        self.mic_box = ttk.Combobox(a, textvariable=self.mic_dev_var, values=names_,
                                    style="V.TCombobox", state="readonly", font=(FONT, 9), width=10)
        self.mic_box.grid(row=3, column=0, columnspan=3, sticky="we", pady=(int(2 * S), 0))
        self.mic_var.trace_add("write", lambda *_: self.sync_mic_box())
        vol = tk.Frame(a, bg=CARD)
        vol.grid(row=4, column=0, columnspan=3, sticky="we", pady=(int(8 * S), 0))
        vol.columnconfigure(1, weight=1)
        tk.Label(vol, text="Volumen", bg=CARD, fg=TEXT, font=(FONT, 9)).grid(row=0, column=0, sticky="w")
        self.micvol_var = tk.IntVar(value=int(round(self.cfg.get("mic_volume", 1.0) * 100)))
        self.micvol = Slider(vol, self.micvol_var, 0, 200, S)
        self.micvol.grid(row=0, column=1, sticky="we", padx=int(10 * S))
        self.micvol_lbl = tk.Label(vol, text="", bg=CARD, fg=ACCENT, font=(FONT, 9, "bold"), width=5,
                                   anchor="e")
        self.micvol_lbl.grid(row=0, column=2, sticky="e")
        self._vol_job = None
        self.micvol_var.trace_add("write", lambda *_: self.on_mic_volume())
        self.on_mic_volume(apply=False)
        self.sync_mic_box()

        # webcam
        self.build_cam_card(tab["Webcam"])

        # guardado
        g = self.card(tab["Guardado"], "GUARDADO")
        self.out_var = tk.StringVar(value=self.cfg["out_dir"])
        path_box = tk.Frame(g, bg=FIELD, padx=int(10 * S), pady=int(6 * S))
        path_box.grid(row=1, column=0, columnspan=3, sticky="we")
        self.path_lbl = tk.Label(path_box, text=shorten(self.out_var.get()), bg=FIELD, fg=TEXT,
                                 font=(FONT, 9), anchor="w")
        self.path_lbl.pack(fill="x")
        self.out_var.trace_add("write", lambda *_: self.path_lbl.config(text=shorten(self.out_var.get())))
        btns = tk.Frame(g, bg=CARD)
        btns.grid(row=2, column=0, columnspan=3, sticky="e", pady=(int(8 * S), 0))
        FlatButton(btns, "Cambiar", self.pick_dir, S).pack(side="left", padx=(0, int(4 * S)))
        FlatButton(btns, "Carpeta", self.open_dir, S).pack(side="left", padx=(0, int(4 * S)))
        FlatButton(btns, "Mis grabaciones", self.open_library, S, primary=True).pack(side="left")
        snd = tk.Frame(g, bg=CARD)
        snd.grid(row=3, column=0, columnspan=3, sticky="we", pady=(int(10 * S), 0))
        self.sound_var = tk.BooleanVar(value=self.cfg.get("sounds", True))
        Toggle(snd, self.sound_var, S).pack(side="right")
        tk.Label(snd, text="Sonidos al grabar", bg=CARD, fg=TEXT, font=(FONT, 10)).pack(side="left")
        self.sound_var.trace_add("write", lambda *_: (self.cfg.update(sounds=self.sound_var.get()),
                                                      self.save_cfg()))

        self.build_keys_card(tab["Teclas"])
        self.build_theme_card(tab["Colores"])
        self.show_keys()

        # pie
        foot = tk.Frame(page, bg=BG)
        foot.pack(fill="x", pady=(int(2 * S), 0))
        self.method_lbl = tk.Label(foot, text="", bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        self.method_lbl.pack(side="left")
        lib = tk.Label(foot, text="Mis grabaciones", bg=BG, fg=ACCENT, font=(FONT, 9, "underline"),
                       cursor="hand2")
        lib.pack(side="right")
        lib.bind("<Button-1>", lambda _e: self.open_library())
        for var in (self.fps_var, self.q_var, self.codec_var):
            var.trace_add("write", lambda *_: self.update_method_label())
        self.tabs.select("Grabar")

        self.settings_widgets = [self.seg_fps, self.seg_q, self.seg_codec, self.tg_cfr, self.tg_mic]
        if pyaudio is not None:
            self.settings_widgets.append(self.tg_sys)

    def sync_mic_box(self):
        self.mic_box.state(["!disabled"] if self.mic_var.get() and self.recorder is None else ["disabled"])

    def lock_settings(self, locked):
        for w in self.settings_widgets:
            w.set_enabled(not locked)
        for box in (self.mon_box, self.win_box, self.game_box, self.enc_box):
            box.state(["disabled"] if locked else ["!disabled", "readonly"])
        self.seg_mode.set_enabled(not locked)
        self.sync_mic_box()

    def set_status(self, text, color=None):
        self.state_lbl.config(text=text, fg=color or MUTED)

    def pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.out_var.get())
        if d:
            self.out_var.set(d)

    # ---- capturas
    def screenshot(self, from_button=False):
        if ImageGrab is None or getattr(self, "_shooting", False):
            return
        self._shooting = True
        out_dir = self.out_var.get()
        try:
            src, _what = self.build_source(from_hotkey=not from_button)
        except ValueError as e:
            self._shooting = False
            self.shot_lbl.config(text=str(e), fg=RED)
            self.notify_error("No se pudo capturar", str(e))
            return
        method, copy = self.cfg.get("method") or "x264", self.clip_var.get()
        self.cfg["clip_copy"] = copy
        self.save_cfg()
        # con el botón, la ventana se esconde un instante para no salir en la captura
        # (con F10 no: si estás en un juego, la ventana saltaría delante)
        hide = from_button and self.root.state() == "normal" and src["kind"] not in ("window", "game")
        if hide:
            self._shot_hid = True
            self.root.withdraw()

        def work():
            if hide:
                time.sleep(0.25)  # que Windows termine de quitar la ventana
            try:
                path, img = take_screenshot(src, out_dir, method)
                copied = copy and copy_image_to_clipboard(img)
                img.thumbnail((self.thumb_w, self.thumb_h))
                self.root.after(0, self._shot_done, path, img, copied, None)
            except Exception as e:
                self.root.after(0, self._shot_done, None, None, False, e)

        threading.Thread(target=work, daemon=True).start()

    def _shot_done(self, path, img, copied, err):
        self._shooting = False
        if getattr(self, "_shot_hid", False):  # se escondió solo para la captura
            self._shot_hid = False
            self.root.deiconify()
        if err:
            self.shot_lbl.config(text=f"Error en la captura: {err}", fg=RED)
            self.notify_error("Error en la captura", shorten(str(err), 44))
            return
        self.last_shot = path
        self.thumb_img = ImageTk.PhotoImage(img)
        self.thumb.config(image=self.thumb_img, text="")
        self.shot_lbl.config(text=("✓ Guardada y copiada  ·  " if copied else "✓ Guardada  ·  ")
                             + shorten(path.name, 30), fg=ACCENT)
        self.toast.show("📷  Captura guardada", "Copiada al portapapeles" if copied else shorten(path.name, 34),
                        ACCENT, ms=1800)
        if self.sound_var.get() and not self.recorder:  # grabando no suena: quedaría en el vídeo
            play_sound("shot")
        # destello del borde como confirmación
        self.thumb.config(highlightbackground=ACCENT)
        self.root.after(600, lambda: self.thumb.config(highlightbackground=FIELD))

    def open_dir(self, sub=None):
        d = Path(self.out_var.get()) / sub if sub else Path(self.out_var.get())
        d.mkdir(parents=True, exist_ok=True)
        open_path(d)

    def encoder_options(self):
        """[(texto, clave)] para la lista: Automático y los codificadores que funcionan."""
        ok = self.cfg.get("methods_ok") or []
        auto = f"Automático · {METHOD_NAMES[ok[0]]}" if ok else "Automático"
        return [(auto, "auto")] + [(METHOD_NAMES[m], m) for m in ok]

    ENC_HINTS = {"nvenc": "La opción más ligera: casi no usa el procesador.",
                 "amf": "Usa la gráfica AMD.",
                 "qsv": "Usa la gráfica Intel y deja libre la dedicada.",
                 "vaapi": "Usa la gráfica Intel o AMD: casi no usa el procesador.",
                 "x264": "Usa el procesador: gasta más y puede dar tirones en juegos."}

    def update_method_label(self):
        m = self.cfg.get("method")
        opts = self.encoder_options()
        self.enc_box.config(values=[t for t, _k in opts])
        self.enc_var.set(next((t for t, k in opts if k == self.cfg.get("encoder")), opts[0][0]))
        self.enc_hint.config(text=self.ENC_HINTS.get(m, "") if CAPTURE["wgc"] else
                             "Captura compatible: más lenta; no tapes la ventana que grabes.")
        if not m:
            self.method_lbl.config(text="Ningún codificador funciona")
            return
        self.method_lbl.config(text=f"{METHOD_NAMES[m]}  ·  {self.fps_var.get()} FPS  ·  "
                                    f"Calidad {self.q_var.get().lower()}  ·  {self.codec_var.get()}")

    def pick_encoder(self):
        key = dict(self.encoder_options()).get(self.enc_var.get(), "auto")
        ok = self.cfg.get("methods_ok") or []
        self.cfg["encoder"] = key
        self.cfg["method"] = key if key in ok else (ok[0] if ok else None)
        self.save_cfg()
        self.update_method_label()
        self.enc_box.selection_clear()

    def detect(self):
        self.rec_btn.set_state("busy")
        self.enc_box.state(["disabled"])
        self.set_status("Probando los codificadores de tu PC…")
        self.method_lbl.config(text="Comprobando codificadores…")
        monitor = self.selected_monitor()

        def work():
            try:
                res = probe_system(monitor)
            except Exception as e:
                res = [], dict(CAPTURE), f"{APP_NAME} - diagnóstico\nError en la comprobación: {e}\n"
            self.root.after(0, lambda: self._detected(*res))

        threading.Thread(target=work, daemon=True).start()

    def _detected(self, ok, caps, report):
        self.cfg["methods_ok"], self.cfg["capture"] = ok, caps
        CAPTURE.update(caps)
        try:
            DIAG_FILE.write_text(report, "utf-8")
        except OSError:
            pass
        if self.cfg.get("encoder") not in ok:  # el elegido ya no funciona: volver a automático
            self.cfg["encoder"] = "auto"
        self.cfg["method"] = self.cfg["encoder"] if self.cfg["encoder"] in ok else (ok[0] if ok else None)
        self.save_cfg()
        self.enc_box.state(["!disabled", "readonly"])
        self.update_method_label()
        self.rec_btn.set_state("idle")
        if ok:
            self.set_status("Listo para grabar")
        else:
            self.set_status("No se puede grabar en este PC: mira Vídeo > Ver diagnóstico", RED)

    def open_diagnostic(self):
        if DIAG_FILE.exists():
            open_path(DIAG_FILE)
        elif self.recorder is None and self.rec_btn.state != "busy":
            self.detect()

    def selected_monitor(self):
        for i, name in self.monitors:
            if name == self.mon_var.get():
                return i
        return 0

    # ---- teclas
    def key(self, action):
        """Texto de la tecla que hace esa acción (parar y seguir pueden compartirla con grabar y pausar)."""
        k = self.cfg["keys"]
        combo = k[action] or {"stop": k["record"], "resume": k["pause"]}.get(action, "")
        return combo_text(combo) if combo else "el botón"

    def start_hotkeys(self):
        k = self.cfg["keys"]

        def record():
            if not self.recorder or not k["stop"]:
                self.toggle(True)

        def pause():
            if self.pause_t0 is None or not k["resume"]:
                self.toggle_pause()

        todo = {"record": record, "stop": lambda: self.recorder and self.toggle(True), "pause": pause,
                "resume": lambda: self.pause_t0 is not None and self.toggle_pause(), "shot": self.screenshot}
        self.hotkey = GlobalHotkey({k[a]: lambda f=f: self.root.after(0, f) for a, f in todo.items() if k[a]})
        self.hotkey.start()
        self.root.after(400, self.show_keys)

    def stop_hotkeys(self):
        if self.hotkey:
            self.hotkey.stop()
            self.hotkey = None

    def build_keys_card(self, parent):
        S = self.S
        c = self.card(parent, "TECLAS")
        self.key_btns, self.key_wait = {}, None
        for i, (action, (_d, name, hint)) in enumerate(KEY_ACTIONS.items(), 1):
            self.row_label(c, i, name, hint)
            b = tk.Label(c, bg=FIELD, fg=TEXT, font=(FONT, 9, "bold"), width=20, pady=int(5 * S),
                         cursor="hand2", highlightthickness=1, highlightbackground=FIELD)
            b.grid(row=i, column=2, sticky="e")
            b.bind("<Button-1>", lambda _e, a=action: self.ask_key(a))
            self.key_btns[action] = b
        self.key_msg = tk.Label(c, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w", justify="left",
                                wraplength=int(430 * S))
        self.key_msg.grid(row=9, column=0, columnspan=3, sticky="we", pady=(int(8 * S), int(6 * S)))
        FlatButton(c, "Volver a las de fábrica", self.reset_keys, S).grid(row=10, column=0, columnspan=3, sticky="w")

    KEY_HELP = "Haz clic en una tecla para cambiarla. Funcionan aunque estés dentro de un juego."

    def show_keys(self, msg=None, color=None):
        """Actualiza los textos con las teclas actuales y avisa de las que tenga cogidas otro programa."""
        failed = self.hotkey.failed if self.hotkey else []
        for a, b in self.key_btns.items():
            combo = self.cfg["keys"][a]
            if a == self.key_wait:
                b.config(text="Pulsa una tecla…", fg=ACCENT, highlightbackground=ACCENT)
            else:
                b.config(text=combo_text(combo), highlightbackground=FIELD,
                         fg=RED if combo in failed else (TEXT if combo else MUTED))
        for a, (box, lbl) in self.key_chips.items():
            box.pack_forget()
            if self.cfg["keys"][a]:
                lbl.config(text=combo_text(self.cfg["keys"][a]))
                box.pack(side="left", padx=int(4 * self.S))
        if msg is None and failed:
            msg, color = self.keys_failed_text(failed), RED
        self.key_msg.config(text=msg or self.KEY_HELP, fg=color or MUTED)

    def keys_failed_text(self, failed):
        return "Otro programa ya usa " + ", ".join(map(combo_text, failed)) + ": elige otra tecla."

    def ask_key(self, action):
        if self.key_wait:
            self.end_key()
            return
        if self.recorder or self.rec_btn.state == "busy":
            self.show_keys("Para cambiar las teclas, termina antes la grabación.", RED)
            return
        self.stop_hotkeys()  # si no, F9 empezaría a grabar en vez de elegirse
        self.key_wait = action
        self.root.bind("<KeyPress>", self.on_key)
        self.root.bind("<FocusOut>", lambda e: e.widget is self.root and self.key_wait and self.end_key())
        self.root.focus_force()
        optional = not KEY_ACTIONS[action][0]
        self.show_keys("Pulsa la tecla o la combinación. Esc cancela" +
                       (" y Retroceso la deja vacía." if optional else "."), ACCENT)

    def on_key(self, e):
        a = self.key_wait
        if not a:
            return None
        if e.keysym == "Escape":
            self.end_key()
        elif e.keysym == "BackSpace" and not KEY_ACTIONS[a][0]:
            self.cfg["keys"][a] = ""
            self.end_key(True)
        else:
            combo = combo_from_event(e)
            if combo is None:
                self.show_keys("Esa tecla no se puede usar: prueba con otra.", RED)
            elif combo:
                other = next((x for x, v in self.cfg["keys"].items() if v == combo and x != a), None)
                bad = f"Ya la usas para «{KEY_ACTIONS[other][1]}»." if other else combo_problem(combo)
                if bad:
                    self.show_keys(bad, RED)
                else:
                    self.cfg["keys"][a] = combo
                    self.end_key(True)
        return "break"

    def end_key(self, save=False):
        self.key_wait = None
        self.root.unbind("<KeyPress>")
        self.root.unbind("<FocusOut>")
        if save:
            self.save_cfg()
        self.stop_hotkeys()
        self.start_hotkeys()
        self.show_keys()

    def reset_keys(self):
        if self.recorder or self.rec_btn.state == "busy":
            self.show_keys("Para cambiar las teclas, termina antes la grabación.", RED)
            return
        self.cfg["keys"] = {a: d[0] for a, d in KEY_ACTIONS.items()}
        self.end_key(True)

    # ---- colores
    def build_theme_card(self, parent):
        S = self.S
        c = self.card(parent, "COLORES")
        self.row_label(c, 1, "Diseño")
        self.theme_var = tk.StringVar()
        self.theme_box = ttk.Combobox(c, textvariable=self.theme_var, style="V.TCombobox", state="readonly",
                                      font=(FONT, 9), width=30)
        self.theme_box.grid(row=1, column=2, sticky="e")
        self.theme_box.bind("<<ComboboxSelected>>", lambda _e: self.pick_theme(self.theme_var.get()))
        grid = tk.Frame(c, bg=CARD)
        grid.grid(row=2, column=0, columnspan=3, sticky="we", pady=(int(8 * S), 0))
        grid.columnconfigure((0, 1), weight=1, uniform="c")
        self.color_rows = {}
        for i, (role, name) in enumerate(THEME_ROLES.items()):
            f = tk.Frame(grid, bg=CARD)
            f.grid(row=i // 2, column=i % 2, sticky="we", pady=int(4 * S), padx=(0, int(12 * S)) if i % 2 == 0 else 0)
            tk.Label(f, text=name, bg=CARD, fg=TEXT, font=(FONT, 9)).pack(side="left")
            sw = tk.Canvas(f, width=int(24 * S), height=int(20 * S), highlightthickness=1,
                           highlightbackground=MUTED, cursor="hand2")
            sw.role = role
            e = tk.Entry(f, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat", font=(FONT, 9), width=12,
                         highlightthickness=1, highlightbackground=FIELD, highlightcolor=ACCENT)
            e.pack(side="right", ipady=int(2 * S))
            sw.pack(side="right", padx=int(6 * S))
            sw.bind("<Button-1>", lambda _e, r=role: self.choose_color(r))
            e.bind("<Return>", lambda _e, r=role: self.type_color(r))
            e.bind("<FocusOut>", lambda _e, r=role: self.type_color(r))
            self.color_rows[role] = (sw, e)
        save = tk.Frame(c, bg=CARD)
        save.grid(row=3, column=0, columnspan=3, sticky="we", pady=(int(10 * S), 0))
        tk.Label(save, text="Nombre", bg=CARD, fg=TEXT, font=(FONT, 9)).pack(side="left")
        self.theme_name = tk.Entry(save, bg=FIELD, fg=TEXT, insertbackground=TEXT, relief="flat", font=(FONT, 9),
                                   width=22, highlightthickness=1, highlightbackground=FIELD, highlightcolor=ACCENT)
        self.theme_name.pack(side="left", padx=int(8 * S), ipady=int(3 * S))
        self.theme_name.bind("<Return>", lambda _e: self.save_theme())
        FlatButton(save, "Guardar diseño", self.save_theme, S, primary=True).pack(side="left")
        self.theme_del = FlatButton(save, "Borrar", self.delete_theme, S)
        self.theme_msg = tk.Label(c, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w", justify="left",
                                  wraplength=int(430 * S))
        self.theme_msg.grid(row=4, column=0, columnspan=3, sticky="we", pady=(int(8 * S), 0))
        self.show_theme()

    THEME_HELP = "Pulsa un color para elegirlo o escríbelo: #2ee6d6 o 46, 230, 214."

    def show_theme(self, msg=None, color=None):
        name, own = self.cfg["theme"], self.cfg["themes"]
        self.theme_box.config(values=list(THEMES) + sorted(own))
        self.theme_var.set(name if name in THEMES or name in own else CUSTOM_THEME)
        for role, (sw, e) in self.color_rows.items():
            c = self.cfg["theme_colors"][role]
            sw.config(bg=c)
            e.delete(0, "end")
            e.insert(0, c)
        self.theme_del.pack_forget()
        self.theme_del.config(text="Borrar")
        self.theme_del.armed = False
        if name in own:
            self.theme_del.pack(side="left", padx=int(6 * self.S))
        c = self.cfg["theme_colors"]
        if msg is None and min(contrast(c[t], c[b]) for t in ("TEXT", "MUTED", "ACCENT") for b in ("BG", "CARD")) < 2.5:
            msg, color = "Con estos colores cuesta leer algunos textos: sepáralos más del fondo.", AMBER
        self.theme_msg.config(text=msg or self.THEME_HELP, fg=color or MUTED)

    def pick_theme(self, name):
        colors = THEMES.get(name) or self.cfg["themes"].get(name)
        if colors:
            self.use_theme(name, colors)

    def use_theme(self, name, colors):
        self.cfg["theme"], self.cfg["theme_colors"] = name, clean_theme(colors)
        self.save_cfg()
        self.repaint(set_theme(self.cfg["theme_colors"]))
        self.show_theme()

    def set_color(self, role, color):
        if color != self.cfg["theme_colors"][role]:
            self.use_theme(CUSTOM_THEME, dict(self.cfg["theme_colors"], **{role: color}))

    def type_color(self, role):
        color = parse_color(self.color_rows[role][1].get())
        if color:
            self.set_color(role, color)
            e = self.color_rows[role][1]
            e.delete(0, "end")
            e.insert(0, color)
        else:
            self.show_theme("Ese color no vale: escribe algo como #2ee6d6 o 46, 230, 214.", RED)

    def choose_color(self, role):
        _rgb, color = colorchooser.askcolor(self.cfg["theme_colors"][role], parent=self.root,
                                            title=THEME_ROLES[role])
        if color:
            self.set_color(role, parse_color(color))

    def save_theme(self):
        name = " ".join(self.theme_name.get().split())[:30]
        if not name:
            self.show_theme("Escribe un nombre para tu diseño.", RED)
        elif name in THEMES or name == CUSTOM_THEME:
            self.show_theme("Ese nombre es de un diseño de Victus: usa otro.", RED)
        elif name in self.cfg["themes"] and name != self.cfg["theme"] and self._theme_over != name:
            self._theme_over = name
            self.show_theme(f"Ya tienes un diseño «{name}». Pulsa otra vez para sustituirlo.", AMBER)
        else:
            self._theme_over = None
            self.cfg["themes"][name] = dict(self.cfg["theme_colors"])
            self.cfg["theme"] = name
            self.save_cfg()
            self.theme_name.delete(0, "end")
            self.show_theme(f"Diseño «{name}» guardado.", ACCENT)

    _theme_over = None

    def delete_theme(self):
        if not self.theme_del.armed:
            self.theme_del.armed = True
            self.theme_del.config(text="¿Seguro? Clic otra vez")
            return
        self.cfg["themes"].pop(self.cfg["theme"], None)
        self.cfg["theme"] = CUSTOM_THEME
        self.save_cfg()
        self.show_theme("Diseño borrado. Los colores siguen puestos hasta que elijas otro.")

    def repaint(self, swap):
        """Cambia los colores de todo lo que hay abierto: {color anterior: color nuevo}."""
        self.setup_styles()
        self.icon = make_icon()

        def new(w, opt):
            try:
                return swap.get(str(w.cget(opt)))
            except tk.TclError:
                return None

        def walk(w):
            if isinstance(w, (tk.Tk, tk.Toplevel)):
                w.iconphoto(isinstance(w, tk.Tk), self.icon)
                dark_title_bar(w)
            if isinstance(w, ttk.Combobox):  # su lista desplegable no es un widget de Python
                box = w.tk.call("ttk::combobox::PopdownWindow", w) + ".f.l"
                w.tk.call(box, "configure", "-background", FIELD, "-foreground", TEXT,
                          "-selectbackground", ACCENT, "-selectforeground", ON_ACCENT)
            elif not isinstance(w, ttk.Widget):
                opts = {o: c for o in ("bg", "fg", "highlightbackground", "highlightcolor", "insertbackground",
                                       "selectbackground", "selectforeground") if (c := new(w, o))}
                if hasattr(w, "role"):  # muestra de color: su fondo es el color elegido
                    opts.pop("bg", None)
                if opts:
                    w.config(**opts)
                if hasattr(w, "draw"):
                    w.draw()
                elif isinstance(w, tk.Canvas):
                    for item in w.find_all():
                        for o in ("fill", "outline"):
                            try:
                                c = swap.get(w.itemcget(item, o))
                            except tk.TclError:
                                continue
                            if c:
                                w.itemconfig(item, **{o: c})
            for child in w.winfo_children():
                walk(child)
        walk(self.root)
        if self.tray:
            self.tray.repaint()

    # ---- modos de grabación
    ALL_SCREENS = "Todas las pantallas (escritorio completo)"
    GAME_AUTO = "Automático: la ventana activa al empezar"
    MODE_HINTS = {
        "Pantalla": "Graba el monitor entero, con todo lo que se ve.",
        "Ventana": "Solo esa aplicación, aunque otras ventanas la tapen.",
        "Región": "Solo la zona que marques con el ratón.",
        "Juego": "Directo del juego, incluso a pantalla completa. Empieza a grabar dentro de él.",
    }

    def build_mode_card(self, parent):
        S = self.S
        m = self.card(parent, "MODO DE GRABACIÓN")
        self.mode_var = tk.StringVar(value=self.cfg.get("mode", "Pantalla"))
        self.seg_mode = Segmented(m, self.mode_var, list(self.MODE_HINTS), S)
        self.seg_mode.grid(row=1, column=0, columnspan=3, sticky="w")
        self.mode_hint = tk.Label(m, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w", width=10)
        self.mode_hint.grid(row=2, column=0, columnspan=3, sticky="we", pady=(int(6 * S), int(4 * S)))

        holder = tk.Frame(m, bg=CARD)
        holder.grid(row=3, column=0, columnspan=3, sticky="we")
        holder.columnconfigure(0, weight=1)
        self.mode_panels = {}

        def panel(name):
            f = tk.Frame(holder, bg=CARD)
            f.grid(row=0, column=0, sticky="nswe")
            f.columnconfigure(0, weight=1)
            self.mode_panels[name] = f
            return f

        # Pantalla
        f = panel("Pantalla")
        self.monitors = list_monitors()
        names = [n for _i, n in self.monitors]
        if len(self.monitors) > 1:
            names.append(self.ALL_SCREENS)
        all_saved = self.cfg["monitor"] == -1 and self.ALL_SCREENS in names
        self.mon_var = tk.StringVar(value=self.ALL_SCREENS if all_saved else
                                    dict(self.monitors).get(self.cfg["monitor"], names[0]))
        self.mon_box = ttk.Combobox(f, textvariable=self.mon_var, values=names, state="readonly",
                                    style="V.TCombobox", font=(FONT, 9), width=10)
        self.mon_box.grid(row=0, column=0, sticky="we")

        # Ventana
        f = panel("Ventana")
        self.win_var = tk.StringVar()
        self.win_box = ttk.Combobox(f, textvariable=self.win_var, state="readonly", style="V.TCombobox",
                                    font=(FONT, 9), postcommand=self.refresh_windows, width=10)
        self.win_box.grid(row=0, column=0, sticky="we")
        FlatButton(f, "↻", self.refresh_windows, S).grid(row=0, column=1, padx=(int(6 * S), 0))

        # Región
        f = panel("Región")
        self.region_lbl = tk.Label(f, text="", bg=FIELD, fg=TEXT, font=(FONT, 9), anchor="w",
                                   padx=int(10 * S), pady=int(5 * S), width=10)
        self.region_lbl.grid(row=0, column=0, sticky="we")
        self.region_btn = FlatButton(f, "Seleccionar zona", self.pick_region, S, primary=True)
        self.region_btn.grid(row=0, column=1, padx=(int(6 * S), 0))
        self.update_region_label()

        # Juego
        f = panel("Juego")
        self.game_var = tk.StringVar(value=self.GAME_AUTO)
        self.game_box = ttk.Combobox(f, textvariable=self.game_var, state="readonly", style="V.TCombobox",
                                     font=(FONT, 9), postcommand=self.refresh_windows, width=10)
        self.game_box.grid(row=0, column=0, sticky="we")
        FlatButton(f, "↻", self.refresh_windows, S).grid(row=0, column=1, padx=(int(6 * S), 0))

        self.windows = []
        self.refresh_windows(initial=True)
        self.mode_var.trace_add("write", lambda *_: self.show_mode())
        self.show_mode()

    def show_mode(self):
        mode = self.mode_var.get()
        self.mode_panels[mode].tkraise()
        self.mode_hint.config(text=self.MODE_HINTS[mode])
        if mode in ("Ventana", "Juego"):
            self.refresh_windows()

    def refresh_windows(self, initial=False):
        """Rellena las listas de ventanas manteniendo la elegida (por título y programa)."""
        if initial:
            want_win = (self.cfg.get("window_title"), self.cfg.get("window_exe"))
            want_game = (self.cfg.get("game_title"), self.cfg.get("game_exe"))
        else:
            want_win = self._window_choice(self.win_var.get())
            want_game = self._window_choice(self.game_var.get())
        self.windows = list_windows(exclude={self.hwnd} if hasattr(self, "hwnd") else ())
        labels = [window_label(t, e) for _h, t, e in self.windows]
        self.win_box.config(values=labels)
        self.game_box.config(values=[self.GAME_AUTO] + labels)

        def pick(want, var, default):
            title, exe = want or ("", "")
            for (h, t, e), lbl in zip(self.windows, labels):  # mismo título y programa
                if t == title and e == exe:
                    return var.set(lbl)
            for (h, t, e), lbl in zip(self.windows, labels):  # mismo programa
                if exe and e == exe:
                    return var.set(lbl)
            var.set(default)

        pick(want_win, self.win_var, labels[0] if labels else "")
        if self.game_var.get() == self.GAME_AUTO and not initial:
            return
        pick(want_game, self.game_var, self.GAME_AUTO)

    def _window_choice(self, label):
        for (h, t, e) in self.windows:
            if window_label(t, e) == label:
                return (t, e)
        return None

    def _hwnd_for(self, label):
        for (h, t, e) in self.windows:
            if window_label(t, e) == label:
                return h
        return None

    def pick_region(self):
        self.root.withdraw()

        def done(rect):
            self.root.deiconify()
            if rect:
                self.cfg["region"] = list(rect)
                self.save_cfg()
                self.update_region_label()

        self.root.after(200, lambda: RegionSelector(self.root, done, self.S))

    def update_region_label(self):
        r = self.cfg.get("region")
        if r:
            src = {"idx": monitor_of_rect(r), "rect": r}
            cl, ct, cr, cb = region_crop(src)
            ml, mt, mr, mb = monitor_rect(src["idx"])
            w, h = (mr - ml) - cl - cr, (mb - mt) - ct - cb
            self.region_lbl.config(text=f"{w} × {h}  en Pantalla {src['idx'] + 1}", fg=TEXT)
        else:
            self.region_lbl.config(text="Ninguna zona elegida", fg=MUTED)

    def track_foreground(self):
        fg = foreground_window()
        if fg and fg != self.hwnd and is_capturable_window(fg):
            self.last_fg = fg
        self.root.after(500, self.track_foreground)

    def build_source(self, from_hotkey=False):
        """Fuente de captura según el modo elegido. Lanza ValueError con un mensaje claro."""
        mode = self.mode_var.get()
        if mode == "Pantalla":
            if self.mon_var.get() == self.ALL_SCREENS:
                return {"kind": "desktop"}, "Escritorio completo"
            i = self.selected_monitor()
            return {"kind": "monitor", "idx": i}, f"Pantalla {i + 1}"
        if mode == "Región":
            r = self.cfg.get("region")
            if not r:
                raise ValueError("Primero pulsa «Seleccionar zona»")
            return {"kind": "region", "idx": monitor_of_rect(r), "rect": r}, "Región"
        if mode == "Ventana":
            h = self._hwnd_for(self.win_var.get())
            if not h or not window_exists(h):
                raise ValueError("Esa ventana ya no existe: elige otra en la lista")
            if window_minimized(h):
                raise ValueError("La ventana está minimizada: ábrela para poder grabarla")
            return {"kind": "window", "hwnd": h}, window_title(h)
        # Juego
        if self.game_var.get() == self.GAME_AUTO:
            fg = foreground_window()
            h = fg if (from_hotkey and fg != self.hwnd and is_capturable_window(fg)) else self.last_fg
            if not h or not window_exists(h):
                raise ValueError(f"Abre el juego y pulsa {self.key('record')} dentro de él")
        else:
            h = self._hwnd_for(self.game_var.get())
            if not h or not window_exists(h):
                raise ValueError("Ese juego ya no está abierto: elige otro en la lista")
        if window_minimized(h):
            raise ValueError(f"El juego está minimizado: entra en él y pulsa {self.key('record')}")
        # A pantalla completa se graba el monitor: con algunos juegos (osu!, OpenGL…) la captura
        # de la ventana sale en negro o se queda sin imágenes
        full = fullscreen_monitor(h)
        if full is not None:
            return {"kind": "monitor", "idx": full, "game": True}, window_title(h)
        return {"kind": "game", "hwnd": h}, window_title(h)

    def read_form(self):
        mic_name = self.mic_dev_var.get()
        self.cfg.update(
            monitor=self.selected_monitor(), fps=int(self.fps_var.get()),
            quality=self.q_var.get(), codec=self.codec_var.get(),
            sys_audio=self.sys_var.get(), mic=self.mic_var.get() and bool(mic_name),
            mic_name=mic_name, mic_device=dict(self.mics).get(mic_name, ""),
            cfr=self.cfr_var.get(), out_dir=self.out_var.get(), clip_copy=self.clip_var.get(),
            mode=self.mode_var.get(), mic_volume=self.micvol_var.get() / 100)
        if self.mon_var.get() == self.ALL_SCREENS:
            self.cfg["monitor"] = -1
        win, game = self._window_choice(self.win_var.get()), self._window_choice(self.game_var.get())
        if win:
            self.cfg.update(window_title=win[0], window_exe=win[1])
        self.cfg.update(game_title=game[0] if game else "", game_exe=game[1] if game else "")
        self.save_cfg()

    # ---- grabar / parar
    def toggle(self, from_hotkey=False):
        if self.rec_btn.state == "busy":
            return
        if self.recorder:
            self.rec_btn.set_state("busy")
            self.pause_btn.set_state("off")
            self.set_status("Guardando el vídeo…")
            self.toast.show("Guardando el vídeo…", shorten(self.rec_what, 34), MUTED, ms=8000)
            self.recorder.stop()
            return
        if not self.cfg.get("method"):
            self.set_status("No hay codificador: ve a Vídeo y pulsa «Volver a comprobar»", RED)
            return
        self.read_form()
        try:
            src, self.rec_what = self.build_source(from_hotkey)
        except ValueError as e:
            self.set_status(str(e), RED)
            self.notify_error("No se pudo grabar", str(e))
            return
        prepare_source(self, src, self._record)

    def _record(self, src):
        cfg = dict(self.cfg, source=src)
        cam = self.cam_overlay_for(src)
        if cam:
            cfg["cam"] = cam
        cfg["webs"] = self.webs_for(src)
        if src["kind"] == "monitor":
            cfg["monitor"] = src["idx"]
        if self.sound_var.get():
            # el pitido suena antes de empezar, para que no quede grabado en el audio del sistema
            play_sound("start")
            self.rec_btn.set_state("busy")
            self.root.after(280, self._begin, cfg)
        else:
            self._begin(cfg)

    def _begin(self, cfg):
        self.recorder = Recorder(cfg, lambda *a: self.root.after(0, self.finished, *a))
        try:
            self.recorder.start()
        except Exception as e:
            self.set_status(f"Error al empezar: {e}", RED)
            self.notify_error("Error al empezar", str(e))
            self.recorder = None
            self.rec_btn.set_state("idle")
            return
        self.toast.show("● Grabando", f"{shorten(self.rec_what, 30)}  ·  {self.key('stop')} para parar", RED)
        self.t0 = time.time()
        self.paused_total, self.pause_t0 = 0.0, None
        self.rec_btn.set_state("rec")
        self.pause_btn.set_state("rec")
        self.lock_settings(True)
        self.set_status("● Grabando", RED)
        self.tick()

    def recorded_seconds(self):
        paused = self.paused_total + (time.time() - self.pause_t0 if self.pause_t0 else 0)
        return int(time.time() - self.t0 - paused)

    def toggle_pause(self):
        r = self.recorder
        if not r or self.rec_btn.state != "rec":
            return
        if self.pause_t0 is None:  # pausar
            r.pause()
            self.pause_t0 = time.time()
            self.pause_btn.set_state("paused")
            self.set_status(f"⏸  En pausa  ·  {self.key('resume')} para seguir", AMBER)
            self.toast.show("⏸  En pausa", f"{self.key('resume')} para seguir grabando", AMBER)
            if self.sound_var.get():  # cuando el tramo ya cerró su audio, para no grabarlo
                self.root.after(750, play_sound, "pause")
        else:  # reanudar
            if self.sound_var.get():
                play_sound("resume")
                self.root.after(250, r.resume)
            else:
                r.resume()
            self.toast.show("● Grabando de nuevo", f"{self.key('pause')} para pausar  ·  {self.key('stop')} para parar", RED, ms=1800)
            self.paused_total += time.time() - self.pause_t0
            self.pause_t0 = None
            self.pause_btn.set_state("rec")
            self.timer.config(fg=TEXT)

    def on_mic_volume(self, apply=True):
        v = self.micvol_var.get()
        self.micvol_lbl.config(text=f"{v} %")
        self.cfg["mic_volume"] = v / 100
        if not apply:
            return
        if self._vol_job:  # aplicar cuando se deja de mover (no inundar a ffmpeg de órdenes)
            self.root.after_cancel(self._vol_job)

        def push():
            self._vol_job = None
            self.save_cfg()
            if self.recorder:
                threading.Thread(target=self.recorder.set_mic_volume, args=(v / 100,), daemon=True).start()

        self._vol_job = self.root.after(150, push)

    def tick(self):
        if not self.recorder or self.rec_btn.state != "rec":
            return
        secs = self.recorded_seconds()
        paused = self.pause_t0 is not None
        blink = int(time.time() * 2) % 2 == 0
        self.timer.config(text=f"{secs // 3600:02d}:{secs // 60 % 60:02d}:{secs % 60:02d}",
                          fg=(AMBER if blink else MUTED) if paused else TEXT)
        last = self.recorder.log[-1] if self.recorder.log else ""
        fps = re.search(r"fps=\s*([\d.]+)", last)
        self.stats.config(text=f"{self.recorder.size_mb():,.1f} MB" +
                          (f"  ·  {fps.group(1)} fps" if fps and not paused else ""))
        if not paused:
            what = shorten(self.rec_what, 28)
            self.state_lbl.config(text=("● " if secs % 2 == 0 else "   ") + f"Grabando  ·  {what}", fg=RED)
            self.rec_btn.tick()
        state = "PAUSA" if paused else "● REC"
        self.root.title(f"{state} {secs // 60:02d}:{secs % 60:02d} — {APP_NAME}")
        self.last_secs = secs
        if self.tray:
            what = "En pausa" if paused else "Grabando"
            self.tray.update(True, f"{APP_NAME} — {what} {secs // 60:02d}:{secs % 60:02d}")
        self.root.after(500, self.tick)

    def finished(self, path, code, log):
        self.recorder = None
        self.root.title(APP_NAME)
        self.rec_btn.set_state("idle")
        self.pause_btn.set_state("off")
        self.pause_t0 = None
        self.timer.config(fg=TEXT)
        self.lock_settings(False)
        self.timer.config(text="00:00:00")
        self.tray and self.tray.update(False, APP_NAME)
        if path:
            mb = path.stat().st_size / 1e6
            self.set_status(f"Guardado: {shorten(path.name, 40)}", ACCENT)
            self.stats.config(text=f"{mb:,.1f} MB")
            secs = getattr(self, "last_secs", 0)
            self.toast.show("✓ Vídeo guardado", f"{secs // 60}:{secs % 60:02d} min  ·  {mb:,.1f} MB", ACCENT)
            lib = getattr(self, "library", None)
            if lib and lib.winfo_exists():
                lib.refresh()
            if self.sound_var.get():
                play_sound("stop")
        else:
            errs = [l for l in log if not l.startswith("frame=")]
            self.set_status("Falló la grabación: " + shorten(errs[-1] if errs else f"código {code}", 50), RED)
            self.notify_error("Falló la grabación", shorten(errs[-1] if errs else f"código {code}", 44))
            self.stats.config(text="")

    # ---- fuentes web (como las "fuentes de navegador" de OBS)
    def build_web_card(self, parent):
        S = self.S
        w = self.card(parent, "FUENTES WEB")
        tk.Label(w, text="Como en OBS: chat, alertas o widgets. Arrástralas para colocarlas.",
                 bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w", justify="left",
                 width=10).grid(row=1, column=0, columnspan=3, sticky="we")
        self.web_list = tk.Frame(w, bg=CARD)
        self.web_list.grid(row=2, column=0, columnspan=3, sticky="we", pady=(int(4 * S), 0))
        self.web_list.columnconfigure(1, weight=1)
        FlatButton(w, "+ Añadir URL", lambda: self.edit_web(None), S, primary=True).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(int(8 * S), 0))
        self.web_msg = tk.Label(w, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w", width=10)
        self.web_msg.grid(row=4, column=0, columnspan=3, sticky="we", pady=(int(4 * S), 0))
        self.web_procs = {}
        if not WEBVIEW_OK:
            self.web_msg.config(text="Falta el componente web (pip install pywebview)" if WINDOWS
                                else "Todavía no disponible en Linux", fg=RED)
        self.render_webs()
        for s in self.cfg["web_sources"]:
            if s.get("on") and WEBVIEW_OK:
                self.start_web(s)
        self.root.after(1000, self.poll_webs)

    def render_webs(self):
        S = self.S
        for child in self.web_list.winfo_children():
            child.destroy()
        srcs = self.cfg["web_sources"]
        if not srcs:
            tk.Label(self.web_list, text="Ninguna todavía", bg=CARD, fg=MUTED,
                     font=(FONT, 9)).grid(row=0, column=0, columnspan=4, sticky="w", pady=int(3 * S))
        for i, s in enumerate(srcs):
            var = tk.BooleanVar(value=bool(s.get("on")))
            Toggle(self.web_list, var, S).grid(row=i, column=0, sticky="w", pady=int(3 * S))
            var.trace_add("write", lambda *_a, s=s, v=var: self.set_web_on(s, v.get()))
            name = s.get("name") or re.sub(r"^[a-z]+://(www\.)?", "", s["url"])
            name = name if len(name) <= 24 else name[:23] + "…"
            tk.Label(self.web_list, text=name, bg=CARD, fg=TEXT, font=(FONT, 9), anchor="w",
                     width=10).grid(row=i, column=1, sticky="we", padx=(int(8 * S), int(4 * S)))
            FlatButton(self.web_list, "Editar", lambda s=s: self.edit_web(s), S).grid(
                row=i, column=2, padx=(0, int(4 * S)))
            FlatButton(self.web_list, "✕", lambda s=s: self.delete_web(s), S).grid(row=i, column=3)

    def web_busy(self):
        if self.recorder:
            self.web_msg.config(text="Para cambiarla, para antes la grabación.", fg=AMBER)
            return True
        return False

    def set_web_on(self, s, on):
        s["on"] = on
        if on and WEBVIEW_OK:
            self.start_web(s)
        else:
            self.stop_web(s)
        self.save_cfg()

    def start_web(self, s, recal=False):
        self.stop_web(s)
        S = self.S
        dx, dy = self.cfg.get("web_calib") or (14 * S, 38 * S)  # lo que pywebview descuenta del marco
        req = [round((int(s["w"]) + dx) / S), round((int(s["h"]) + dy) / S)]
        ws = WebSource({"id": s["id"], "url": s["url"], "css": s.get("css", ""), "req": req})
        try:
            ws.start()
        except Exception as e:
            self.web_msg.config(text=f"No se pudo abrir: {e}", fg=RED)
            return
        ws.req, ws.recal = req, recal
        self.web_procs[s["id"]] = ws
        self.web_msg.config(text="Abriendo " + (s.get("name") or "la página") + "…", fg=MUTED)
        self.root.after(300, self._place_web, s, ws, 0)

    def _place_web(self, s, ws, tries):
        if self.web_procs.get(s["id"]) is not ws:
            return
        if not ws.alive():
            self.web_msg.config(text="No se pudo abrir la página (¿falta WebView2?)", fg=RED)
            return
        if not ws.hwnd():
            if tries < 80:
                self.root.after(250, self._place_web, s, ws, tries + 1)
            return
        r = ws.rect()
        cw, ch = r[2] - r[0], r[3] - r[1]
        w, h = int(s["w"]), int(s["h"])
        if (abs(cw - w) > 2 or abs(ch - h) > 2) and not ws.recal:
            # mide cuánto descuenta pywebview en este PC, lo recuerda y la abre otra vez
            self.cfg["web_calib"] = [ws.req[0] * self.S - cw, ws.req[1] * self.S - ch]
            self.save_cfg()
            self.start_web(s, recal=True)
            return
        if s.get("x") is None:  # primera vez: arriba a la derecha de la pantalla principal
            s["x"], s["y"] = screen_size()[0] - cw - int(40 * self.S), int(80 * self.S)
        ws.move(s["x"], s["y"])
        self.web_msg.config(text="", fg=MUTED)
        self.save_cfg()

    def stop_web(self, s):
        ws = self.web_procs.pop(s["id"], None)
        if ws:
            ws.stop()

    def poll_webs(self):
        """Guarda dónde las deja el usuario al arrastrarlas."""
        changed = False
        for s in self.cfg["web_sources"]:
            ws = self.web_procs.get(s["id"])
            if not ws:
                continue
            if not ws.alive():
                self.web_procs.pop(s["id"], None)
                continue
            r = ws.rect()
            if r and s.get("x") is not None and [r[0], r[1]] != [s["x"], s["y"]]:
                s["x"], s["y"] = r[0], r[1]
                changed = True
        if changed:
            self.save_cfg()
        self.root.after(1000, self.poll_webs)

    def delete_web(self, s):
        if self.web_busy():
            return
        self.stop_web(s)
        self.cfg["web_sources"].remove(s)
        self.save_cfg()
        self.render_webs()

    def edit_web(self, s):
        if self.web_busy():
            return
        WebDialog(self, s)

    def save_web(self, s, data):
        """Llamado por el diálogo al pulsar Guardar."""
        if s is None:
            s = {"id": os.urandom(4).hex(), "on": True, "x": None, "y": None}
            self.cfg["web_sources"].append(s)
        s.update(data)
        self.save_cfg()
        self.render_webs()
        if s.get("on") and WEBVIEW_OK:
            self.start_web(s)  # se vuelve a abrir con la URL, el tamaño o el CSS nuevos

    def webs_for(self, src):
        """En Ventana/Juego las fuentes web se graban aparte: posición relativa a esa ventana."""
        if src["kind"] not in ("window", "game") or not CAPTURE["wgc"]:
            return []  # en Pantalla/Región ya salen en la captura
        r = wt.RECT(*window_rect(src["hwnd"]))
        ww, wh = max(1, r.right - r.left), max(1, r.bottom - r.top)
        out = []
        for ws in self.web_procs.values():
            b = ws.rect()
            if not b or not (b[2] > r.left and b[0] < r.right and b[3] > r.top and b[1] < r.bottom):
                continue  # solo las que están encima de la ventana grabada
            out.append({"hwnd": ws.hwnd(), "fx": (b[0] - r.left) / ww, "fy": (b[1] - r.top) / wh,
                        "fw": (b[2] - b[0]) / ww, "fh": (b[3] - b[1]) / wh})
        return out

    # ---- webcam
    def build_cam_card(self, parent):
        S = self.S
        w = self.card(parent, "WEBCAM")
        self.cam_feed, self.cam_bubble = None, None
        self.row_label(w, 1, "Mostrar webcam", "Arrastra la burbuja; la rueda cambia el tamaño")
        self.cam_on = tk.BooleanVar(value=False)  # siempre apagada al abrir (privacidad)
        Toggle(w, self.cam_on, S).grid(row=1, column=2, sticky="e")
        self.cams = list_cams()
        names = [n for n, _alt in self.cams]
        saved = self.cfg.get("cam_device")
        self.cam_dev_var = tk.StringVar(value=saved if saved in names else (names[0] if names else ""))
        self.cam_box = ttk.Combobox(w, textvariable=self.cam_dev_var, values=names, state="readonly",
                                    style="V.TCombobox", font=(FONT, 9), width=10)
        self.cam_box.grid(row=2, column=0, columnspan=3, sticky="we", pady=(int(2 * S), int(6 * S)))
        self.row_label(w, 3, "Forma")
        self.cam_shape_var = tk.StringVar(value=self.cfg.get("cam_shape", "Círculo"))
        Segmented(w, self.cam_shape_var, ["Círculo", "Rectángulo"], S).grid(row=3, column=2, sticky="e")
        size_row = tk.Frame(w, bg=CARD)
        size_row.grid(row=4, column=0, columnspan=3, sticky="we", pady=(int(6 * S), 0))
        size_row.columnconfigure(1, weight=1)
        tk.Label(size_row, text="Tamaño", bg=CARD, fg=TEXT, font=(FONT, 9)).grid(row=0, column=0, sticky="w")
        self.cam_size_var = tk.IntVar(value=int(self.cfg.get("cam_size", 260)))
        Slider(size_row, self.cam_size_var, 120, 640, S, step=10).grid(row=0, column=1, sticky="we",
                                                                         padx=int(10 * S))
        self.cam_size_lbl = tk.Label(size_row, text="", bg=CARD, fg=ACCENT, font=(FONT, 9, "bold"),
                                     width=6, anchor="e")
        self.cam_size_lbl.grid(row=0, column=2, sticky="e")
        self.row_label(w, 5, "Efecto espejo")
        self.cam_mirror_var = tk.BooleanVar(value=self.cfg.get("cam_mirror", True))
        Toggle(w, self.cam_mirror_var, S).grid(row=5, column=2, sticky="e")
        self.cam_msg = tk.Label(w, text="", bg=CARD, fg=MUTED, font=(FONT, 8), anchor="w", width=10)
        self.cam_msg.grid(row=6, column=0, columnspan=3, sticky="we")
        if not self.cams:
            self.cam_msg.config(text="No se encontró ninguna cámara", fg=RED)

        self.cam_on.trace_add("write", lambda *_: self.switch_cam())
        self.cam_dev_var.trace_add("write", lambda *_: self.cam_on.get() and self.switch_cam(restart=True))
        self.cam_shape_var.trace_add("write", lambda *_: self.update_cam(shape=True))
        self.cam_size_var.trace_add("write", lambda *_: self.update_cam(size=True))
        self.cam_mirror_var.trace_add("write", lambda *_: self.update_cam())
        self.cam_size_lbl.config(text=f"{self.cam_size_var.get()} px")

    def switch_cam(self, restart=False):
        if self.cam_bubble:
            self.cam_bubble.destroy()
            self.cam_bubble = None
        if self.cam_feed:
            self.cam_feed.stop()
            self.cam_feed = None
        if not self.cam_on.get():
            self.cam_msg.config(text="", fg=MUTED)
            return
        dev = dict(self.cams).get(self.cam_dev_var.get())
        if not dev or ImageTk is None:
            self.cam_msg.config(text="No hay cámara disponible", fg=RED)
            return
        self.cfg["cam_device"] = self.cam_dev_var.get()
        self.cam_feed = WebcamFeed(dev)
        self.cam_bubble = CamBubble(self.root, self.cam_feed, self.cfg, self.on_cam_moved)
        self.cam_msg.config(text="Abriendo la cámara…", fg=MUTED)
        self.root.after(3000, self.check_cam)

    def check_cam(self):
        f = self.cam_feed
        if not f:
            return
        if f.latest:
            self.cam_msg.config(text="En Pantalla y Región se graba tal como la ves.", fg=MUTED)
        elif f.error:
            self.cam_msg.config(text="Cámara ocupada o no disponible: " + shorten(f.error, 30), fg=RED)
        else:
            self.root.after(1000, self.check_cam)

    def update_cam(self, shape=False, size=False):
        self.cfg.update(cam_shape=self.cam_shape_var.get(), cam_mirror=self.cam_mirror_var.get())
        if size:
            self.cam_size_lbl.config(text=f"{self.cam_size_var.get()} px")
        if self.cam_bubble:
            if size:
                self.cam_bubble.set_size(self.cam_size_var.get())
            elif shape:
                self.cam_bubble.place()
            self.cam_bubble.shown_id = -1  # redibujar
        else:
            self.cfg["cam_size"] = self.cam_size_var.get()
        self.save_cfg()

    def on_cam_moved(self):
        """La burbuja se movió o cambió de tamaño con la rueda."""
        if self.cam_size_var.get() != self.cfg.get("cam_size"):
            self.cam_size_var.set(self.cfg["cam_size"])
        self.save_cfg()

    def cam_overlay_for(self, src):
        """En Ventana/Juego la webcam se superpone después: posición relativa a esa ventana."""
        if not (self.cam_bubble and self.cam_feed and self.cam_feed.latest):
            return None
        if src["kind"] not in ("window", "game") or not CAPTURE["wgc"]:
            return None  # en Pantalla/Región la burbuja ya sale en la captura
        r = wt.RECT(*window_rect(src["hwnd"]))
        ww, wh = max(1, r.right - r.left), max(1, r.bottom - r.top)
        bl, bt, br, bb = self.cam_bubble.rect()
        shape = self.cam_shape_var.get()
        if br > r.left and bl < r.right and bb > r.top and bt < r.bottom:  # la burbuja está encima
            fx, fy, fw = (bl - r.left) / ww, (bt - r.top) / wh, (br - bl) / ww
        else:  # fuera de la ventana: abajo a la derecha
            fw = 0.22
            fx = 1 - fw - 0.02
            fy = 1 - (fw * ww / cam_aspect(shape)) / wh - 0.03
        return {"feed": self.cam_feed, "fx": fx, "fy": fy, "fw": fw, "shape": shape,
                "mirror": self.cam_mirror_var.get()}

    def notify_error(self, title, sub):
        self.toast.show("✕  " + title, sub, RED, ms=3500)
        if self.sound_var.get():
            play_sound("error")

    def open_library(self):
        w = getattr(self, "library", None)
        if w and w.winfo_exists():
            w.deiconify()
            w.lift()
            w.focus_force()
            return
        self.library = RecordingsWindow(self)
        self.library.focus_force()

    def tray_state(self):
        k = self.cfg["keys"]
        keys = {a: combo_text(c) if c else "" for a, c in dict(
            k, stop=k["stop"] or k["record"], resume=k["resume"] or k["pause"]).items()}
        return {"keys": keys, "recording": self.recorder is not None, "paused": self.pause_t0 is not None}

    def tray_command(self, cmd):
        if cmd == "show":
            self.show_window()
        elif cmd == "record":
            self.toggle()
        elif cmd == "pause":
            self.toggle_pause()
        elif cmd == "shot":
            self.screenshot()
        elif cmd == "folder":
            self.open_dir()
        elif cmd == "library":
            self.show_window()
            self.open_library()
        elif cmd == "quit":
            self.quit_app()

    def show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def on_close(self):
        """La X esconde la ventana: Victus sigue en la bandeja con sus teclas funcionando."""
        if not self.tray:
            self.quit_app()
            return
        self.root.withdraw()
        if not self.cfg.get("tray_hint_shown"):
            self.cfg["tray_hint_shown"] = True
            self.save_cfg()
            self.toast.show("Victus Record sigue abierto", f"Junto al reloj  ·  {self.key('record')} graba  ·  clic derecho para salir",
                            ACCENT, ms=5000)

    def quit_app(self):
        if self.tray:
            self.tray.close()
        self.toast.hide()
        if self.cam_feed:
            self.cam_feed.stop()
        for ws in list(self.web_procs.values()):
            ws.stop()
        if not self.recorder:
            self.root.destroy()
            return
        # terminar de guardar antes de salir: si no, quedaría un .mkv sin convertir
        self.root.withdraw()
        if self.rec_btn.state != "busy":
            self.toggle()

        def wait():
            if self.recorder:
                self.root.after(200, wait)
            else:
                self.root.after(600, self.root.destroy)
        wait()

    def recover(self):
        """Al abrir: pasa a .mp4 lo que quedó a medias la última vez."""
        folder = self.cfg["out_dir"]

        def busy():
            base = getattr(self.recorder, "base", None)
            return base.name if base else None

        def work():
            saved = recover_recordings(folder, busy)
            if saved:
                self.root.after(0, lambda: self.toast.show(
                    "✓ Grabación recuperada" if len(saved) == 1 else f"✓ {len(saved)} grabaciones recuperadas",
                    "Está en «Mis grabaciones»", ACCENT, ms=5000))
        threading.Thread(target=work, daemon=True).start()

    def run(self):
        self.root.after(3000, self.recover)
        self.root.mainloop()


def already_running():
    """Solo una copia abierta (si no, los atajos chocan): trae la ventana existente."""
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.CreateMutexW.restype = wt.HANDLE
    already_running.mutex = k32.CreateMutexW(None, False, "VictusRecord.SingleInstance")
    if k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return False
    tray = u32.FindWindowW(TrayIcon.CLASS, None)
    if tray:  # la otra copia muestra su ventana (aunque esté escondida en la bandeja)
        u32.AllowSetForegroundWindow(-1)  # ASFW_ANY: que pueda ponerse delante
        u32.PostMessageW(tray, TrayIcon.WM_SHOW, 0, 0)
        return True
    hwnd = u32.FindWindowW(None, "Victus Record")
    if hwnd:
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
    return True


def self_test():
    """--probar: graba unos segundos, hace una captura y se cierra (para comprobar el instalador)."""
    app = App()
    root = app.root
    end = time.time() + 60

    def when(ready, then):
        if ready() or time.time() > end:
            then()
        else:
            root.after(200, when, ready, then)

    def stop():
        app.toggle()
        when(lambda: not app.recorder, shot)

    def shot():
        app.screenshot()
        root.after(3000, app.quit_app)

    def begin():
        app.toggle()
        root.after(6000, stop)

    root.after(1000, when, lambda: app.rec_btn.state == "idle" and app.cfg.get("method"), begin)
    app.run()


if not WINDOWS:
    import victus_linux
    victus_linux.install(globals())


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--web-source":
        run_web_source(sys.argv[2])
    elif "--probar" in sys.argv[1:]:
        self_test()
    elif not already_running():
        App().run()
