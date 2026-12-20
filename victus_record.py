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

Atajo global: F9 empieza / para la grabación, aunque estés dentro de un juego.

Requisitos: ffmpeg en el PATH (8.1 o más nuevo) y  pip install pyaudiowpatch
Para NVENC en GPUs GTX 10 (driver 580) se usa ffmpeg-nvenc/ffmpeg.exe (8.1.1): las
versiones más nuevas de ffmpeg piden el driver 610, que esas GPUs no reciben.
"""

import collections
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

try:
    from PIL import Image, ImageGrab, ImageTk
except ImportError:  # sin Pillow no hay capturas de pantalla
    Image = ImageGrab = ImageTk = None

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # el grabador funciona sin audio del sistema
    pyaudio = None

APP_VERSION = "1.0.0"
FROZEN = getattr(sys, "frozen", False)  # True en la versión instalada (.exe)
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
if FROZEN:  # instalado: la configuración va a %APPDATA%\Victus Record
    DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "Victus Record"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
else:
    DATA_DIR = APP_DIR
CONFIG_FILE = DATA_DIR / "config.json"
DEFAULT_OUT = Path.home() / "Videos" / "Grabaciones"

NO_WINDOW = 0x08000000
ABOVE_NORMAL = 0x00008000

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
        src = ["-f", "dshow", "-rtbufsize", "64M"]
        if fast:
            src += ["-vcodec", "mjpeg", "-video_size", f"{CAM_W}x{CAM_H}", "-framerate", "30"]
        src += ["-i", f"video={self.device}"]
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
        self.top.attributes("-transparentcolor", self.KEY)
        self.label = tk.Label(self.top, bg=self.KEY, bd=0, cursor="fleur")
        self.label.pack()
        self.photo, self.shown_id, self._mask_key = None, -1, None
        self.label.bind("<ButtonPress-1>", self._press)
        self.label.bind("<B1-Motion>", self._drag)
        self.label.bind("<ButtonRelease-1>", lambda _e: self.on_change())
        self.label.bind("<MouseWheel>", self._wheel)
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
            u32 = ctypes.windll.user32
            pos = [u32.GetSystemMetrics(0) - w - 40, u32.GetSystemMetrics(1) - h - 100]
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

    def _wheel(self, e):
        w = int(self.cfg.get("cam_size", 260)) + (20 if e.delta > 0 else -20)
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
        key = (shape, w, h)
        if key != self._mask_key:
            self._mask_key = key
            self._mask = shape_mask(shape, w, h)
            self._ring = shape_ring(shape, w, h, ACCENT)
            kc = tuple(int(self.KEY[i:i + 2], 16) for i in (1, 3, 5))
            self._bg = Image.new("RGB", (w, h), kc)
        out = Image.composite(img, self._bg, self._mask.point(lambda v: 255 if v > 127 else 0))
        out.paste(self._ring, (0, 0), self._ring)
        self.photo = ImageTk.PhotoImage(out)
        self.label.config(image=self.photo)

    def destroy(self):
        try:
            self.top.destroy()
        except tk.TclError:
            pass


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


def is_capturable_window(hwnd):
    u32 = ctypes.windll.user32
    if not hwnd or not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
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
        if hwnd not in exclude and is_capturable_window(hwnd):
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
        u32 = ctypes.windll.user32
        self.vx, self.vy = u32.GetSystemMetrics(76), u32.GetSystemMetrics(77)
        vw, vh = u32.GetSystemMetrics(78), u32.GetSystemMetrics(79)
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
        self.top.focus_force()

    def _press(self, e):
        self.start = (e.x, e.y)

    def _drag(self, e):
        if not self.start:
            return
        self.cv.delete("sel")
        x0, y0 = self.start
        self.cv.create_rectangle(x0, y0, e.x, e.y, outline="#2ee6d6", width=max(2, 2 * self.S),
                                 fill="#2ee6d6", stipple="gray25", tags="sel")
        w, h = abs(e.x - x0), abs(e.y - y0)
        self.cv.create_text(min(x0, e.x) + 6, min(y0, e.y) - 14 * self.S, anchor="w", tags="sel",
                            text=f"{w} × {h}", fill="#2ee6d6", font=("Segoe UI", 11, "bold"))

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
        cap += f":monitor_idx={src.get('idx', 0)}:capture_cursor=1"
    return [], cap, True


def video_pipeline(method, src, fps):
    """Devuelve (args de entrada, filtro) para la fuente y el método de codificación."""
    if isinstance(src, int):
        src = {"kind": "monitor", "idx": src}
    inp, vf, on_gpu = capture_source(src, fps)
    if method == "nvenc":
        # Copia cero: la textura capturada va directa a NVENC, que convierte el color en la GPU.
        return inp, vf
    # Quick Sync / x264: se baja a RAM (barato) -> conversión rápida a NV12
    if on_gpu:
        vf += ",hwdownload,format=bgra"
    return inp, vf + ",scale=flags=fast_bilinear:threads=4,format=nv12"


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
        return args if hevc else args + ["-look_ahead", "0"]
    return ["-c:v", "libx265" if hevc else "libx264", "-preset", "superfast",
            "-crf", str(q + 2), "-threads", "6"]


METHOD_NAMES = {"nvenc": "NVIDIA NVENC (GPU)", "amf": "AMD AMF (GPU)", "qsv": "Intel Quick Sync (GPU)",
                "x264": "x264 (CPU)"}


def detect_best_method(monitor=0):
    """Prueba cada método 1 s y devuelve el primero que funciona."""
    for method in ("nvenc", "amf", "qsv", "x264"):
        inp, vf = video_pipeline(method, monitor, 30)
        args = [ffmpeg_for(method), "-hide_banner", "-loglevel", "error", "-y"] + inp + [
                "-filter_complex", vf, "-t", "1"] + encoder_args(method, "H.264", 25) + \
               ["-f", "null", "-"]
        try:
            if run_quiet(args, timeout=20).returncode == 0:
                return method
        except subprocess.TimeoutExpired:
            pass
    return None


# --------------------------------------------------------------------------- audio del sistema

class LoopbackAudio:
    """Captura lo que suena en los altavoces y lo envía a ffmpeg por TCP local.

    WASAPI no entrega datos cuando no suena nada, así que se rellena con silencio según
    el reloj para que el audio no se desincronice del vídeo.
    """

    _pa = None                      # PortAudio se inicia una vez para toda la app:
    _pa_lock = threading.Lock()     # crearlo y cerrarlo en cada tramo lo hacía fallar

    def __init__(self):
        with LoopbackAudio._pa_lock:
            if LoopbackAudio._pa is None:
                LoopbackAudio._pa = pyaudio.PyAudio()
        self.pa = LoopbackAudio._pa
        self._stop_lock = threading.Lock()
        self.stopped = False
        self.dev = self.pa.get_default_wasapi_loopback()
        self.rate = int(self.dev["defaultSampleRate"])
        self.channels = max(1, min(int(self.dev["maxInputChannels"]), 8))
        self.frame_bytes = 2 * self.channels
        self.queue = collections.deque()
        self.stream = None
        self.sock = None
        self.running = False

    def ffmpeg_input(self, port):
        return ["-f", "s16le", "-ar", str(self.rate), "-ac", str(self.channels),
                "-i", f"tcp://127.0.0.1:{port}?listen=1"]

    def start(self, port, alive=lambda: True):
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
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.running = True
        # el audio de Windows (WASAPI) necesita COM iniciado en el hilo que abre el stream;
        # al reanudar una pausa esto se hace desde un hilo secundario
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        for attempt in range(8):  # tras cerrar un tramo, Windows tarda un instante en liberar el audio
            try:
                self.stream = self.pa.open(format=pyaudio.paInt16, channels=self.channels,
                                           rate=self.rate, input=True,
                                           input_device_index=self.dev["index"],
                                           frames_per_buffer=self.rate // 100,
                                           stream_callback=self._on_audio)
                break
            except OSError:
                if attempt == 7:
                    raise
                time.sleep(0.25)
        threading.Thread(target=self._pump, daemon=True).start()

    def _on_audio(self, data, _frames, _time, _status):
        self.queue.append(data)
        return (None, pyaudio.paContinue)

    def _pump(self):
        start = time.perf_counter()
        written = 0  # frames enviados
        try:
            while self.running:
                time.sleep(0.01)
                while self.queue:
                    chunk = self.queue.popleft()
                    n = len(chunk) // self.frame_bytes
                    expected = (time.perf_counter() - start) * self.rate
                    if written - expected > self.rate * 0.25:
                        continue  # vamos adelantados (llegó tarde tras rellenar): descartar
                    self.sock.sendall(chunk)
                    written += n
                expected = (time.perf_counter() - start) * self.rate
                gap = int(expected - written - self.rate * 0.05)
                if gap > 0:  # silencio real: rellenar con ceros
                    self.sock.sendall(b"\0" * gap * self.frame_bytes)
                    written += gap
        except OSError:
            pass

    def stop(self):
        with self._stop_lock:  # se puede llamar desde varios hilos: solo actúa la primera vez
            if self.stopped:
                return
            self.stopped = True
        self.running = False
        try:
            if self.stream:
                self.stream.stop_stream()
                self.stream.close()
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.shutdown(socket.SHUT_RDWR)
                self.sock.close()
        except OSError:
            pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- grabación

class FFmpegJob:
    """Un proceso ffmpeg con su log y una estimación de cuándo empezó su línea de tiempo.

    Con cada línea de progreso (time=...) se calcula  reloj_actual - time; el mínimo de esos
    valores es el instante real en que empezó lo grabado (los retrasos solo lo aumentan).
    """

    def __init__(self, args):
        self.log = []
        self.t0 = None
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL,
                                     creationflags=NO_WINDOW | ABOVE_NORMAL)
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
        self.video = None
        self.audio_job = None
        self.audio = None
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
            aargs += ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={c['mic_device']}"]
            self.mic_input = n
            n += 1
        stereo = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
        parts = []
        for i in range(n):
            vol = f",volume@mic={self.cfg.get('mic_volume', 1.0):.2f}" if i == self.mic_input else ""
            parts.append(f"[{i}:a]{stereo}{vol}[a{i}]")
        if n == 2:
            parts.append("[a0][a1]amix=inputs=2:duration=longest:normalize=0[a]")
            out = "[a]"
        else:
            out = "[a0]"
        if n:
            aargs += ["-filter_complex", ";".join(parts), "-map", out]
        aargs += ["-c:a", "aac", "-b:a", "192k", "-cluster_time_limit", "1000", str(self.mka)]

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
        if n:
            self.audio_job = FFmpegJob(aargs)
            if self.audio:
                try:
                    self.audio.start(port, self.audio_job.alive)
                except Exception as e:
                    self.extra_log.append(f"No se pudo conectar el audio: {e}")
                    self.stop()
                    raise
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
        self.video.quit(nudge=self._nudge)
        if self.audio_job:
            self.audio_job.quit()
        if self.audio:
            # un momento para que ffmpeg lea lo último antes de cortar el audio
            threading.Timer(0.5, self.audio.stop).start()

    def _wait(self):
        code = self.video.proc.wait()
        if self.audio_job:
            self.audio_job.quit()  # si el vídeo falló, paramos también el audio
            try:
                self.audio_job.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.audio_job.proc.kill()
        if self.audio:
            self.audio.stop()
        if self.cam_job:
            self.cam["feed"].detach()
            self.cam_job.quit()
            try:
                self.cam_job.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.cam_job.proc.kill()
        log = list(self.extra_log) + self.video.log + (self.audio_job.log if self.audio_job else [])

        final = None
        if self.mkv.exists() and self.mkv.stat().st_size > 0:
            has_audio = self.mka.exists() and self.mka.stat().st_size > 0
            args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
            if has_audio:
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
                self.mkv.unlink(missing_ok=True)
                self.mka.unlink(missing_ok=True)
                final = self.final_mp4
                if self.cam_job and self.mkc.exists() and self.mkc.stat().st_size > 0:
                    origin = self.video.t0
                    if has_audio and self.audio_job.t0 is not None and origin is not None:
                        origin = min(origin, self.audio_job.t0)  # inicio de la línea de tiempo del tramo
                    off = (self.cam_job.t0 - origin) if (origin and self.cam_job.t0) else 0.0
                    err = self._overlay_cam(off)
                    if err:
                        log.append("No se pudo añadir la webcam: " + err)
                    else:
                        self.mkc.unlink(missing_ok=True)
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

    def _overlay_cam(self, offset):
        """Coloca la webcam grabada aparte sobre el vídeo del tramo, en la posición elegida."""
        c, cam = self.cfg, self.cam
        probe = run_quiet([FFMPEG, "-hide_banner", "-i", str(self.final_mp4)]).stderr
        m = re.search(r"Video: .*?, (\d{2,5})x(\d{2,5})", probe)
        if not m:
            return "no se pudo leer el tamaño del vídeo"
        W, H = int(m.group(1)), int(m.group(2))
        shape = cam["shape"]
        w = max(2, int(cam["fw"] * W) // 2 * 2)
        h = max(2, int(round(w / cam_aspect(shape))) // 2 * 2)
        x = min(max(0, int(cam["fx"] * W)), W - w)
        y = min(max(0, int(cam["fy"] * H)), H - h)
        mask_p = self.base.with_name(self.base.name + " (mascara).png")
        ring_p = self.base.with_name(self.base.name + " (borde).png")
        shape_mask(shape, w, h, scale=3).save(mask_p)
        shape_ring(shape, w, h, (0x2e, 0xe6, 0xd6, 255)).save(ring_p)
        a = cam_aspect(shape)
        crop = f"crop='min(iw,ih*{a:.4f})':'min(ih,iw/{a:.4f})'"
        flip = "hflip," if cam["mirror"] else ""
        fps = int(c["fps"])
        graph = (f"[0:v]fps={fps}[b];"
                 f"[1:v]{flip}{crop},scale={w}:{h},format=rgba[c0];"
                 f"[2:v]format=gray,scale={w}:{h}[m];[c0][m]alphamerge[c];"
                 f"[b][c]overlay={x}:{y}:eof_action=pass[o1];"
                 f"[o1][3:v]overlay={x}:{y}:shortest=1,format=nv12[o]")
        tmp = self.final_mp4.with_name(self.final_mp4.stem + " (con webcam)" + self.final_mp4.suffix)
        args = [ffmpeg_for(c["method"]), "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(self.final_mp4), "-itsoffset", f"{offset:.3f}", "-i", str(self.mkc),
                "-loop", "1", "-i", str(mask_p), "-loop", "1", "-i", str(ring_p),
                "-filter_complex", graph, "-map", "[o]", "-map", "0:a?"]
        args += encoder_args(c["method"], c["codec"], QUALITY[c["quality"]])
        args += ["-c:a", "copy", str(tmp)]
        r = run_quiet(args, timeout=3600)
        mask_p.unlink(missing_ok=True)
        ring_p.unlink(missing_ok=True)
        if r.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            return r.stderr.strip()[-200:]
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
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
        listfile = None
        if len(parts) == 1:
            args += ["-i", str(parts[0])]
        else:
            listfile = self.base.with_name(self.base.name + " (lista).txt")
            listfile.write_text("".join("file '%s'\n" % str(p).replace("'", "'\\''") for p in parts),
                                "utf-8")
            args += ["-f", "concat", "-safe", "0", "-i", str(listfile)]
        r = run_quiet(args + ["-c", "copy", "-movflags", "+faststart", str(final)], timeout=900)
        if listfile:
            try:
                listfile.unlink(missing_ok=True)
            except OSError:
                pass
        if r.returncode == 0 and final.exists():
            for p in parts:
                p.unlink(missing_ok=True)
            self.on_finished(final, code, self.logs)
        else:
            self.logs.append("No se pudieron unir los tramos: " + r.stderr.strip()[-200:])
            self.on_finished(parts[0], code, self.logs)  # quedan los tramos sueltos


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

class GlobalHotkey(threading.Thread):
    """Atajos de teclado que funcionan aunque la ventana no tenga el foco (p. ej. en un juego)."""
    WM_HOTKEY, MOD_NOREPEAT = 0x0312, 0x4000
    VK_F8, VK_F9, VK_F10 = 0x77, 0x78, 0x79

    def __init__(self, bindings):
        super().__init__(daemon=True)
        self.bindings = list(bindings.items())  # {vk: callback}
        self.failed = []

    def run(self):
        user32 = ctypes.windll.user32
        for i, (vk, _cb) in enumerate(self.bindings, 1):
            if not user32.RegisterHotKey(None, i, self.MOD_NOREPEAT, vk):
                self.failed.append(vk)  # otra aplicación ya usa esa tecla
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and 1 <= msg.wParam <= len(self.bindings):
                self.bindings[msg.wParam - 1][1]()


# --------------------------------------------------------------------------- interfaz

APP_NAME = "Victus Record"

BG = "#0b1416"        # fondo
CARD = "#112024"      # tarjetas
FIELD = "#182d33"     # campos y botones
FIELD_HI = "#203b42"  # hover
BORDER = "#1d3a40"
TEXT = "#e8f6f4"
MUTED = "#7d9fa0"
ACCENT = "#2ee6d6"    # turquesa
ACCENT_HI = "#6ff3e8"
ACCENT_DIM = "#0e4b46"
RED = "#ff4d5e"
RED_DIM = "#4a1a20"
AMBER = "#ffb547"     # pausa

FONT = "Segoe UI"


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
            lbl.config(bg=ACCENT if sel else FIELD, fg=BG if sel else (TEXT if self.enabled else MUTED))

    def set_enabled(self, on):
        self.enabled = on
        for lbl in self.items.values():
            lbl.config(cursor="hand2" if on else "arrow")
        self.refresh()


class Toggle(tk.Canvas):
    """Interruptor on/off."""

    def __init__(self, parent, variable, S, bg=CARD):
        self.w, self.h = int(42 * S), int(24 * S)
        super().__init__(parent, width=self.w, height=self.h, bg=bg, highlightthickness=0,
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
        self.bind("<MouseWheel>", lambda e: self._set(self.var.get() + (self.step if e.delta > 0 else -self.step)))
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
        self.base = ACCENT if primary else FIELD
        self.hi = ACCENT_HI if primary else FIELD_HI
        super().__init__(parent, text=text, bg=self.base, fg=BG if primary else TEXT,
                         font=(FONT, 9, "bold" if primary else "normal"),
                         padx=int(12 * S), pady=int(5 * S), cursor="hand2")
        self.bind("<Button-1>", lambda _e: command())
        self.bind("<Enter>", lambda _e: self.config(bg=self.hi))
        self.bind("<Leave>", lambda _e: self.config(bg=self.base))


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
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)  # modo oscuro
        r, g, b = int(BG[1:3], 16), int(BG[3:5], 16), int(BG[5:7], 16)
        color = ctypes.c_int(r | g << 8 | b << 16)
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), 4)  # color barra (Win11)
    except Exception:
        pass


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
        self.cfg = self.load_cfg()
        self.recorder = None
        self.t0 = 0

        self.root = tk.Tk()
        self.S = self.root.winfo_fpixels("1i") / 96
        self.root.title(APP_NAME)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.icon = make_icon()
        self.root.iconphoto(True, self.icon)
        self.setup_styles()
        self.build()
        self.root.update_idletasks()
        dark_title_bar(self.root)
        self.hotkey = GlobalHotkey({
            GlobalHotkey.VK_F9: lambda: self.root.after(0, self.toggle, True),
            GlobalHotkey.VK_F10: lambda: self.root.after(0, self.screenshot),
            GlobalHotkey.VK_F8: lambda: self.root.after(0, self.toggle_pause),
        })
        self.hotkey.start()
        self.hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
        self.last_fg = None  # última ventana activa que no es Victus (para el modo Juego)
        self.track_foreground()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if not self.cfg.get("method"):
            self.detect()
        else:
            self.update_method_label()

    # ---- config
    def load_cfg(self):
        cfg = {"out_dir": str(DEFAULT_OUT), "fps": 60, "quality": "Media", "codec": "H.264",
               "monitor": 0, "sys_audio": True, "mic": False, "mic_device": "",
               "mic_name": "", "cfr": False, "method": None, "clip_copy": True,
               "mode": "Pantalla", "region": None, "window_title": "", "window_exe": "",
               "game_title": "", "game_exe": "", "mic_volume": 1.0,
               "cam_device": "", "cam_shape": "Círculo", "cam_size": 260, "cam_mirror": True,
               "cam_pos": None}
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text("utf-8")))
        except Exception:
            pass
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
        r = self.root
        r.option_add("*TCombobox*Listbox.background", FIELD)
        r.option_add("*TCombobox*Listbox.foreground", TEXT)
        r.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        r.option_add("*TCombobox*Listbox.selectForeground", BG)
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
        for key, what in (("F9", " grabar"), ("F8", " pausa"), ("F10", " captura")):
            tk.Label(chip, text=("" if key == "F9" else "   ") + key, bg=FIELD, fg=ACCENT,
                     font=(FONT, 9, "bold")).pack(side="left")
            tk.Label(chip, text=what, bg=FIELD, fg=MUTED, font=(FONT, 8)).pack(side="left")

        # dos columnas: grabar + guardado | ajustes
        body = tk.Frame(page, bg=BG)
        body.pack(fill="x")
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="y", anchor="n")
        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="y", anchor="n", padx=(int(10 * S), 0))
        col3 = tk.Frame(body, bg=BG)
        col3.pack(side="left", fill="y", anchor="n", padx=(int(10 * S), 0))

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
        self.thumb.bind("<Button-1>", lambda _e: self.last_shot and os.startfile(self.last_shot))
        self.shot_btn = FlatButton(cap, "Capturar pantalla   F10", lambda: self.screenshot(True),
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
        self.build_mode_card(right)

        # vídeo
        v = self.card(right, "VÍDEO")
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

        # audio
        a = self.card(col3, "AUDIO")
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
        self.build_cam_card(col3)

        # guardado
        g = self.card(col3, "GUARDADO")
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
        FlatButton(btns, "Abrir", self.open_dir, S, primary=True).pack(side="left")

        # pie
        foot = tk.Frame(page, bg=BG)
        foot.pack(fill="x", pady=(int(2 * S), 0))
        self.method_lbl = tk.Label(foot, text="", bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        self.method_lbl.pack(side="left")
        redetect = tk.Label(foot, text="Re-detectar GPU", bg=BG, fg=ACCENT, font=(FONT, 8, "underline"),
                            cursor="hand2")
        redetect.pack(side="right")
        redetect.bind("<Button-1>", lambda _e: self.recorder is None and self.detect())

        self.settings_widgets = [self.seg_fps, self.seg_q, self.seg_codec, self.tg_cfr, self.tg_mic]
        if pyaudio is not None:
            self.settings_widgets.append(self.tg_sys)

    def sync_mic_box(self):
        self.mic_box.state(["!disabled"] if self.mic_var.get() and self.recorder is None else ["disabled"])

    def lock_settings(self, locked):
        for w in self.settings_widgets:
            w.set_enabled(not locked)
        for box in (self.mon_box, self.win_box, self.game_box):
            box.state(["disabled"] if locked else ["!disabled", "readonly"])
        self.seg_mode.set_enabled(not locked)
        self.sync_mic_box()

    def set_status(self, text, color=MUTED):
        self.state_lbl.config(text=text, fg=color)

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
            return
        method, copy = self.cfg.get("method") or "x264", self.clip_var.get()
        self.cfg["clip_copy"] = copy
        self.save_cfg()
        # con el botón, la ventana se esconde un instante para no salir en la captura
        # (con F10 no: si estás en un juego, la ventana saltaría delante)
        hide = from_button and self.root.state() == "normal" and src["kind"] not in ("window", "game")
        if hide:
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
        if self.root.state() == "withdrawn":
            self.root.deiconify()
        if err:
            self.shot_lbl.config(text=f"Error en la captura: {err}", fg=RED)
            return
        self.last_shot = path
        self.thumb_img = ImageTk.PhotoImage(img)
        self.thumb.config(image=self.thumb_img, text="")
        self.shot_lbl.config(text=("✓ Guardada y copiada  ·  " if copied else "✓ Guardada  ·  ")
                             + shorten(path.name, 30), fg=ACCENT)
        # destello del borde como confirmación
        self.thumb.config(highlightbackground=ACCENT)
        self.root.after(600, lambda: self.thumb.config(highlightbackground=FIELD))

    def open_dir(self, sub=None):
        d = Path(self.out_var.get()) / sub if sub else Path(self.out_var.get())
        d.mkdir(parents=True, exist_ok=True)
        os.startfile(d)

    def update_method_label(self):
        m = self.cfg.get("method")
        txt = f"Codificador: {METHOD_NAMES.get(m, 'ninguno funciona')}"
        if m == "x264":
            txt += " · actualiza el driver de la GPU"
        self.method_lbl.config(text=txt)

    def detect(self):
        self.rec_btn.set_state("busy")
        self.set_status("Probando los codificadores de tu PC…")
        self.method_lbl.config(text="Detectando GPU…")

        def work():
            m = detect_best_method(self.selected_monitor())
            self.root.after(0, lambda: self._detected(m))

        threading.Thread(target=work, daemon=True).start()

    def _detected(self, m):
        self.cfg["method"] = m
        self.save_cfg()
        self.update_method_label()
        if m:
            self.rec_btn.set_state("idle")
            self.set_status("Listo para grabar")
        else:
            self.set_status("No se encontró ningún codificador que funcione", RED)

    def selected_monitor(self):
        for i, name in self.monitors:
            if name == self.mon_var.get():
                return i
        return 0

    # ---- modos de grabación
    ALL_SCREENS = "Todas las pantallas (escritorio completo)"
    GAME_AUTO = "Automático: la ventana activa al pulsar F9"
    MODE_HINTS = {
        "Pantalla": "Graba el monitor entero, con todo lo que se ve.",
        "Ventana": "Solo esa aplicación, aunque otras ventanas la tapen.",
        "Región": "Solo la zona que marques con el ratón.",
        "Juego": "Directo del juego, incluso a pantalla completa. Pulsa F9 en el juego.",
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
        fg = ctypes.windll.user32.GetForegroundWindow()
        if fg and fg != self.hwnd and is_capturable_window(fg):
            self.last_fg = fg
        self.root.after(500, self.track_foreground)

    def build_source(self, from_hotkey=False):
        """Fuente de captura según el modo elegido. Lanza ValueError con un mensaje claro."""
        u32 = ctypes.windll.user32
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
            if not h or not u32.IsWindow(h):
                raise ValueError("Esa ventana ya no existe: elige otra en la lista")
            if u32.IsIconic(h):
                raise ValueError("La ventana está minimizada: ábrela para poder grabarla")
            return {"kind": "window", "hwnd": h}, window_title(h)
        # Juego
        if self.game_var.get() == self.GAME_AUTO:
            fg = u32.GetForegroundWindow()
            h = fg if (from_hotkey and fg != self.hwnd and is_capturable_window(fg)) else self.last_fg
            if not h or not u32.IsWindow(h):
                raise ValueError("Abre el juego y pulsa F9 dentro de él")
        else:
            h = self._hwnd_for(self.game_var.get())
            if not h or not u32.IsWindow(h):
                raise ValueError("Ese juego ya no está abierto: elige otro en la lista")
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
            self.recorder.stop()
            return
        if not self.cfg.get("method"):
            return
        self.read_form()
        try:
            src, self.rec_what = self.build_source(from_hotkey)
        except ValueError as e:
            self.set_status(str(e), RED)
            return
        cfg = dict(self.cfg, source=src)
        cam = self.cam_overlay_for(src)
        if cam:
            cfg["cam"] = cam
        if src["kind"] == "monitor":
            cfg["monitor"] = src["idx"]
        self.recorder = Recorder(cfg, lambda *a: self.root.after(0, self.finished, *a))
        try:
            self.recorder.start()
        except Exception as e:
            self.set_status(f"Error al empezar: {e}", RED)
            self.recorder = None
            return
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
            self.set_status("⏸  En pausa  ·  F8 para seguir", AMBER)
        else:  # reanudar
            r.resume()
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
        if path:
            self.set_status(f"Guardado: {shorten(path.name, 40)}", ACCENT)
            self.stats.config(text=f"{path.stat().st_size / 1e6:,.1f} MB")
        else:
            errs = [l for l in log if not l.startswith("frame=")]
            self.set_status("Falló la grabación: " + shorten(errs[-1] if errs else f"código {code}", 50), RED)
            self.stats.config(text="")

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
        if src["kind"] not in ("window", "game"):
            return None  # en Pantalla/Región la burbuja ya sale en la captura
        r = wt.RECT()
        if ctypes.windll.dwmapi.DwmGetWindowAttribute(src["hwnd"], 9, ctypes.byref(r), ctypes.sizeof(r)):
            ctypes.windll.user32.GetWindowRect(src["hwnd"], ctypes.byref(r))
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

    def on_close(self):
        if self.cam_feed:
            self.cam_feed.stop()
        if self.recorder:
            self.recorder.stop()
            self.root.after(1500, self.root.destroy)
        else:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


def already_running():
    """Solo una copia abierta (si no, los atajos F8-F10 chocan): trae la ventana existente."""
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.CreateMutexW.restype = wt.HANDLE
    already_running.mutex = k32.CreateMutexW(None, False, "VictusRecord.SingleInstance")
    if k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return False
    hwnd = u32.FindWindowW(None, "Victus Record")
    if hwnd:
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
    return True


if __name__ == "__main__":
    if not already_running():
        App().run()
