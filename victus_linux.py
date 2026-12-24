"""
Victus Record en Linux: lo que en Windows hacen las funciones propias del sistema.

victus_record.py llama a install() al cargarse y aquí se sustituyen sus funciones de captura,
audio, ventanas y atajos:
  * X11:     ffmpeg x11grab (pantalla, región o una ventana) y atajos globales con Xlib.
  * Wayland: el permiso de compartir pantalla del sistema (xdg-desktop-portal) entrega la imagen
             por PipeWire; victus_pipewire.py la lee y se pasa a ffmpeg.
  * Audio:   PulseAudio, o PipeWire con su compatibilidad con PulseAudio.
  * Vídeo:   NVENC (NVIDIA), VAAPI (Intel y AMD) o el procesador.
"""

import atexit
import ctypes
import ctypes.util
import fcntl
import functools
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

try:
    from Xlib import X, XK, Xatom, display as xdisplay, error as xerror
except ImportError:  # sin python-xlib no hay atajos globales ni lista de ventanas
    X = XK = Xatom = xdisplay = xerror = None

WAYLAND = os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))
SESSION = "wayland" if WAYLAND else "x11"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "victus-record"
G = {}  # variables globales de victus_record.py


def _out(args, timeout=5):
    """Salida de una orden del sistema, siempre en inglés para poder leerla. Vacía si falla."""
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                              env=dict(os.environ, LC_ALL="C.UTF-8", LANGUAGE="en")).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _spawn(args, **kw):
    """Lanza un programa sin esperarlo (y sin dejar procesos zombis)."""
    p = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    threading.Thread(target=p.wait, daemon=True).start()
    return p


# --------------------------------------------------------------------------- X11: ventanas

_xlock = threading.RLock()
_xd = None


def _x(default=None):
    """Usa la conexión X compartida; si la ventana ya no existe devuelve default."""
    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a):
            global _xd
            if xdisplay is None:
                return default
            with _xlock:
                try:
                    if _xd is None:
                        _xd = xdisplay.Display()
                    return fn(_xd, *a)
                except (xerror.XError, xerror.DisplayError, AttributeError, OSError):
                    return default
                except xerror.ConnectionClosedError:
                    _xd = None
                    return default
        return wrap
    return deco


def _prop(d, win, name, kind=0):
    p = win.get_full_property(d.intern_atom(name), kind or X.AnyPropertyType)
    return p.value if p else None


@_x(0)
def foreground_window(d):
    v = _prop(d, d.screen().root, "_NET_ACTIVE_WINDOW")
    return int(v[0]) if v is not None and len(v) else 0


@_x(False)
def window_exists(d, wid):
    d.create_resource_object("window", wid).get_geometry()
    return True


@_x(False)
def window_minimized(d, wid):
    st = _prop(d, d.create_resource_object("window", wid), "_NET_WM_STATE")
    return st is not None and d.intern_atom("_NET_WM_STATE_HIDDEN") in st


@_x(0)
def _parent(d, wid):
    """La ventana que ve el sistema es la que envuelve a la de Tk."""
    return d.create_resource_object("window", wid).query_tree().parent.id


@_x("")
def window_title(d, wid):
    w = d.create_resource_object("window", wid)
    v = _prop(d, w, "_NET_WM_NAME")
    if v is None or not len(v):
        v = _prop(d, w, "WM_NAME")
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")


@_x(0)
def _window_pid(d, wid):
    v = _prop(d, d.create_resource_object("window", wid), "_NET_WM_PID")
    return int(v[0]) if v is not None and len(v) else 0


@_x(False)
def _normal_window(d, wid):
    """Descarta paneles, escritorios y avisos."""
    kinds = _prop(d, d.create_resource_object("window", wid), "_NET_WM_WINDOW_TYPE")
    if kinds is None or not len(kinds):
        return True
    return not {d.intern_atom("_NET_WM_WINDOW_TYPE_" + n)
                for n in ("DOCK", "DESKTOP", "NOTIFICATION", "SPLASH", "TOOLBAR")} & set(kinds)


@_x((0, 0, 0, 0))
def window_rect(d, wid):
    w = d.create_resource_object("window", wid)
    g = w.get_geometry()
    # posición dentro de la pantalla: la de la ventana está referida a su marco
    p = d.screen().root.translate_coords(w, 0, 0)
    return p.x, p.y, p.x + g.width, p.y + g.height


@_x([])
def _client_windows(d):
    root = d.screen().root
    v = _prop(d, root, "_NET_CLIENT_LIST_STACKING")
    if v is None:
        v = _prop(d, root, "_NET_CLIENT_LIST")
    return [int(w) for w in reversed(v)] if v is not None else []


def is_capturable_window(wid, minimized=False):
    if not wid or _window_pid(wid) == os.getpid() or not _normal_window(wid):
        return False
    return bool(window_title(wid).strip()) and (minimized or not window_minimized(wid))


def list_windows(exclude=()):
    found = []
    for wid in _client_windows():
        if wid not in exclude and is_capturable_window(wid, minimized=True):
            try:
                exe = Path(f"/proc/{_window_pid(wid)}/comm").read_text().strip()
            except OSError:
                exe = ""
            found.append((wid, window_title(wid), exe))
    return found


# --------------------------------------------------------------------------- pantallas

def list_monitors():
    mons, rects = [], []
    for line in _out(["xrandr", "--listmonitors"]).splitlines():
        # " 0: +*eDP-1 1920/344x1080/194+0+0  eDP-1"
        m = re.match(r"\s*\d+:\s+\+?(\*?)\S+\s+(\d+)/\d+x(\d+)/\d+([+-]\d+)([+-]\d+)", line)
        if m:
            w, h, x, y = (int(v) for v in m.groups()[1:])
            mons.append(f"{w}x{h}" + (" (principal)" if m.group(1) else ""))
            rects.append((x, y, x + w, y + h))
    if not rects:
        w, h = _root_size()
        mons, rects = [f"{w}x{h}"], [(0, 0, w, h)]
    G["MONITOR_RECTS"][:] = rects
    return [(i, f"Pantalla {i + 1}  {m}") for i, m in enumerate(mons)]


@_x((1920, 1080))
def _root_size(d):
    g = d.screen().root.get_geometry()  # no usar screen().width_in_pixels: no se actualiza
    return g.width, g.height


def _rects():
    if not G["MONITOR_RECTS"]:
        list_monitors()
    return G["MONITOR_RECTS"]


def screen_size():
    l, t, r, b = _rects()[0]
    return r - l, b - t


def virtual_screen():
    rs = _rects()
    l, t = min(r[0] for r in rs), min(r[1] for r in rs)
    return l, t, max(r[2] for r in rs) - l, max(r[3] for r in rs) - t


def work_area_of_foreground():
    fg = foreground_window()
    rect = window_rect(fg) if fg else _rects()[0]
    return _rects()[G["monitor_of_rect"](rect)]


def fullscreen_monitor(wid):
    list_monitors()  # el juego puede haber cambiado la resolución
    l, t, r, b = window_rect(wid)
    for i, (ml, mt, mr, mb) in enumerate(_rects()):
        if l <= ml and t <= mt and r >= mr and b >= mb:
            return i
    return None


# --------------------------------------------------------------------------- Wayland: permiso y PipeWire

class Portal:
    """Pide permiso para compartir la pantalla con xdg-desktop-portal (GNOME, KDE, Sway…)."""

    NAME, PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
    CAST = "org.freedesktop.portal.ScreenCast"

    def __init__(self):
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.session = None
        self.count = 0

    def prop(self, iface, name, default=0):
        try:
            r = self.bus.call_sync(self.NAME, self.PATH, "org.freedesktop.DBus.Properties", "Get",
                                   self.GLib.Variant("(ss)", (iface, name)), None, 0, 5000, None)
            return r.unpack()[0]
        except self.GLib.Error:
            return default

    def request(self, iface, method, sig, args, opts, timeout=180):
        """Llama al portal y espera su respuesta (el usuario puede tener que elegir algo)."""
        Gio, GLib = self.Gio, self.GLib
        self.count += 1
        token = f"victus{os.getpid()}_{self.count}"
        sender = self.bus.get_unique_name()[1:].replace(".", "_")
        path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        got = []
        sub = self.bus.signal_subscribe(self.NAME, "org.freedesktop.portal.Request", "Response", path, None,
                                        Gio.DBusSignalFlags.NONE, lambda *a: got.append(a[5].unpack()))
        try:
            opts = dict(opts, handle_token=GLib.Variant("s", token))
            self.bus.call_sync(self.NAME, self.PATH, iface, method, GLib.Variant(sig, (*args, opts)),
                               None, 0, 30000, None)
            end = time.time() + timeout
            while not got and time.time() < end:
                if not ctx.iteration(False):
                    time.sleep(0.02)
        except GLib.Error as e:
            raise ValueError(f"El escritorio no permite compartir la pantalla: {e.message}")
        finally:
            self.bus.signal_unsubscribe(sub)
            ctx.pop_thread_default()
        if not got:
            raise ValueError("El permiso para compartir la pantalla no llegó a tiempo")
        code, results = got[0]
        if code:
            raise ValueError("No se dio permiso para compartir la pantalla")
        return results

    def start(self, kind, cursor, token=None):
        """kind: 1 = pantalla, 2 = ventana. Devuelve (nodo, tamaño o None, token para otra vez)."""
        V = self.GLib.Variant
        self.close()
        r = self.request(self.CAST, "CreateSession", "(a{sv})", (),
                         {"session_handle_token": V("s", f"victus{os.getpid()}s{self.count}")})
        self.session = r["session_handle"]
        opts = {"types": V("u", kind), "multiple": V("b", False)}
        want = 2 if cursor else 1  # 2 = el cursor sale en la imagen, 1 = oculto
        if self.prop(self.CAST, "AvailableCursorModes") & want:
            opts["cursor_mode"] = V("u", want)
        if self.prop(self.CAST, "version") >= 4:
            opts["persist_mode"] = V("u", 2)  # recordar la elección hasta que se revoque
            if token:
                opts["restore_token"] = V("s", token)
        self.request(self.CAST, "SelectSources", "(oa{sv})", (self.session,), opts)
        r = self.request(self.CAST, "Start", "(osa{sv})", (self.session, ""), {})
        if not r.get("streams"):
            raise ValueError("No se eligió ninguna pantalla ni ventana")
        node, props = r["streams"][0]
        return node, props.get("size"), r.get("restore_token")

    def open_fd(self):
        r, fds = self.bus.call_with_unix_fd_list_sync(
            self.NAME, self.PATH, self.CAST, "OpenPipeWireRemote",
            self.GLib.Variant("(oa{sv})", (self.session, {})), None, 0, 10000, None, None)
        return fds.get(r.unpack()[0])

    def screenshot(self):
        r = self.request("org.freedesktop.portal.Screenshot", "Screenshot", "(sa{sv})", ("",),
                         {"interactive": self.GLib.Variant("b", False)})
        return Path(urllib.parse.unquote(urllib.parse.urlparse(r["uri"]).path))

    def close(self):
        if self.session:
            try:
                self.bus.call_sync(self.NAME, self.session, "org.freedesktop.portal.Session", "Close",
                                   None, None, 0, 3000, None)
            except self.GLib.Error:
                pass
            self.session = None


_portal = None


def portal():
    global _portal
    if _portal is None:
        try:
            _portal = Portal()
        except Exception as e:
            raise ValueError(f"Falta python3-gi o no hay sesión de escritorio ({e})")
    return _portal


class Feed:
    """Una sola conexión con PipeWire por grabación, también durante las pausas.

    Volver a conectar en cada tramo es lento y a veces no llega nada. Además, muchos escritorios
    solo mandan una imagen cuando algo cambia: aquí se guarda la última y cada tramo la escribe
    a su ritmo exacto, de modo que una pantalla quieta no detiene el vídeo.
    """

    def __init__(self, node, fps):
        self.first = threading.Event()   # ya llegan imágenes
        self.latest = None               # última imagen, lista para escribir
        self.count = 0                   # imágenes recibidas
        self.fps = fps
        self.input = None                # formato, para ffmpeg
        self.closed = False
        fd = portal().open_fd()
        r, w = os.pipe()
        _big_pipe(w)
        CACHE.mkdir(parents=True, exist_ok=True)
        try:
            with open(CACHE / "pipewire.log", "wb") as log:
                self.proc = subprocess.Popen(
                    [sys.executable, str(Path(__file__).with_name("victus_pipewire.py")), str(fd), str(node)],
                    pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=w, stderr=log)
        except OSError:
            os.close(r)
            raise
        finally:
            os.close(fd)
            os.close(w)
        self.pipe = os.fdopen(r, "rb", buffering=0)
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            head = b""
            while not head.endswith(b"\n"):
                c = self.pipe.read(1)
                if not c:
                    return
                head += c
            w, h, fmt = head.decode().split()
            self.input = ["-f", "rawvideo", "-pixel_format", fmt, "-video_size", f"{w}x{h}",
                          "-framerate", str(self.fps)]
            size = int(w) * int(h) * 4
            while True:
                frame = memoryview(bytearray(size))
                got = 0
                while got < size:
                    n = self.pipe.readinto(frame[got:])
                    if not n:
                        return
                    got += n
                self.latest = frame
                self.count += 1
                self.first.set()
        finally:
            self.closed = True
            self.first.set()  # que nadie se quede esperando
            self.pipe.close()

    def attach(self):
        """Tubería con nombre de la que leerá el ffmpeg de un tramo."""
        if self.closed:
            raise ValueError("Se dejó de compartir la pantalla")
        fifo = Path(tempfile.mkdtemp(prefix="victus-")) / "video"
        os.mkfifo(fifo, 0o600)
        _temps.append(fifo.parent)
        threading.Thread(target=self._write_segment, args=(fifo,), daemon=True).start()
        return fifo

    def _write_segment(self, fifo):
        out, end = None, time.monotonic() + 15
        while out is None and time.monotonic() < end:
            try:
                out = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)  # falla si ffmpeg aún no la abrió
            except OSError:
                time.sleep(0.01)
        if out is None:
            return
        try:
            os.set_blocking(out, True)
            _big_pipe(out)
            start, n = time.monotonic(), 0
            while not self.closed:
                _write(out, self.latest)  # si ffmpeg se retrasa, se repite para no perder la sincronía
                n += 1
                time.sleep(max(0.0, start + n / self.fps - time.monotonic()))
        except OSError:
            pass  # ffmpeg cerró el tramo
        finally:
            os.close(out)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


_feed = None
_temps = []


def _big_pipe(fd):
    try:
        fcntl.fcntl(fd, 1031, 1 << 20)  # F_SETPIPE_SZ: 1 MB
    except OSError:
        pass


def _write(fd, data):
    data = memoryview(data)
    while data:
        data = data[os.write(fd, data):]


def _pipewire_input(_src, _fps):
    if _feed is None:
        raise ValueError("No se está compartiendo la pantalla")
    return _feed.input + ["-i", str(_feed.attach())]


@atexit.register
def stop_feed():
    """Al terminar la grabación: primero PipeWire y después el permiso (quita el icono de «compartiendo»)."""
    global _feed
    feed, _feed = _feed, None
    if feed:
        feed.stop()
        portal().close()
    while _temps:
        shutil.rmtree(_temps.pop(), ignore_errors=True)


def prepare_source(app, src, go):
    """En Wayland el sistema pregunta qué compartir (la primera vez): se espera sin bloquear la ventana."""
    if src["kind"] != "portal":
        go(src)
        return
    fps = int(app.fps_var.get())
    app.rec_btn.set_state("busy")
    app.set_status("Elige qué compartir en el aviso del sistema…")
    key = f"portal_token_{src['types']}"
    saved = app.cfg.get(key) if src["types"] == 1 else None  # la ventana se elige cada vez

    def fail(msg):
        app.rec_btn.set_state("idle")
        app.set_status(msg, G["RED"])
        app.notify_error("No se pudo grabar", msg)

    def ready(node, size, token):
        if token:
            app.cfg[key] = token
            app.save_cfg()
        app.rec_btn.set_state("idle")
        go(dict(src, node=node, size=size))

    def work():
        global _feed
        try:
            stop_feed()
            node, size, token = portal().start(src["types"], src["cursor"], saved)
            for attempt in range(3):
                # el cambio de texto también sirve para que haya algo nuevo que capturar
                app.root.after(0, app.set_status, "Preparando la grabación" + "." * (attempt + 1))
                if attempt == 2 and token:  # último intento: pedir de nuevo la pantalla, sin preguntar
                    node, size, token = portal().start(src["types"], src["cursor"], token)
                feed = Feed(node, fps)
                if feed.first.wait(4) and not feed.closed:
                    break
                feed.stop()
            else:
                portal().close()
                raise ValueError("No llega la imagen de la pantalla compartida")
            _feed = feed
        except Exception as e:
            app.root.after(0, fail, str(e))
        else:
            app.root.after(0, ready, node, size, token)

    threading.Thread(target=work, daemon=True).start()


# --------------------------------------------------------------------------- captura y codificadores

EVEN = "crop=trunc(iw/2)*2:trunc(ih/2)*2"


def _display():
    return os.environ.get("DISPLAY", ":0")


def capture_source(src, fps):
    """Igual que en Windows: (args de entrada, filtro, ¿frames en GPU?)."""
    kind = src.get("kind", "monitor")
    if kind == "portal":
        return _pipewire_input(src, fps), EVEN, False
    cursor = "0" if kind == "game" or src.get("game") else "1"
    inp = ["-f", "x11grab", "-framerate", str(fps), "-draw_mouse", cursor]
    if kind in ("window", "game"):
        return inp + ["-window_id", hex(src["hwnd"]), "-i", _display()], EVEN, False
    if kind == "desktop":
        l, t, w, h = virtual_screen()
    else:
        l, t, r, b = src["rect"] if kind == "region" else G["monitor_rect"](src.get("idx", 0))
        vx, vy, vw, vh = virtual_screen()
        l, t = max(l, vx), max(t, vy)
        w, h = min(r, vx + vw) - l, min(b, vy + vh) - t
    return (inp + ["-video_size", f"{w // 2 * 2}x{h // 2 * 2}", "-i", f"{_display()}+{l},{t}"],
            "null", False)


def video_pipeline(method, src, fps):
    if isinstance(src, int):
        src = {"kind": "monitor", "idx": src}
    inp, vf, _gpu = capture_source(src, fps)
    if method == "vaapi":
        return (["-vaapi_device", G["CAPTURE"].get("vaapi") or "/dev/dri/renderD128"] + inp,
                vf + G["to_nv12"]() + ",hwupload")
    if method == "nvenc":  # NVENC convierte el color en la GPU
        return inp, vf + G["color_tag"]("smpte170m")
    return inp, vf + G["to_nv12"]()


CPU_ENCODERS = ("libx264", "libopenh264", "mpeg4")  # del mejor al más básico
METHOD_NAMES = {"nvenc": "NVIDIA NVENC (GPU)", "vaapi": "Intel / AMD VAAPI (GPU)",
                "x264": "Procesador"}


def gpu_names():
    return [l.split(": ", 1)[-1] for l in _out(["lspci"]).splitlines()
            if re.search(r"VGA|3D controller|Display controller", l)]


def _loads(lib):
    try:
        return bool(ctypes.CDLL(lib))
    except OSError:
        return False


def _distro():
    try:
        return re.search(r'^PRETTY_NAME="?([^"\n]+)', Path("/etc/os-release").read_text(), re.M).group(1)
    except (OSError, AttributeError):
        return "Linux"


def probe_system(monitor=0):
    probe, enc, ffmpeg = G["_probe"], G["encoder_args"], G["FFMPEG"]
    head = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    pattern = ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30"]
    end = ["-frames:v", "15"]
    null = ["-f", "null", "-"]
    res, node = {}, None
    if WAYLAND:
        missing = [] if _loads("libpipewire-0.3.so.0") else ["libpipewire"]
        try:
            ver = portal().prop(Portal.CAST, "version")
        except ValueError as e:
            ver, missing = 0, missing + [str(e)]
        if not ver:
            missing.append("xdg-desktop-portal con ScreenCast")
        res["captura Wayland"] = (not missing, "falta: " + ", ".join(missing))
    else:
        inp, _vf, _g = capture_source({"kind": "monitor", "idx": max(0, monitor)}, 30)
        res["captura X11"] = probe(head + inp + ["-frames:v", "1"] + null)
    can_capture = all(ok for ok, _e in res.values())
    audio = "pulse" in _out([ffmpeg, "-hide_banner", "-devices"])
    res["audio (PulseAudio)"] = (audio, "este ffmpeg no lleva PulseAudio")
    res["nvenc"] = probe(head + pattern + ["-vf", "format=nv12"] + end + enc("nvenc", "H.264", 25) + null)
    res["vaapi"] = (False, "no hay ninguna gráfica en /dev/dri")
    for dev in sorted(Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").exists() else []:
        res["vaapi"] = probe(head + ["-vaapi_device", str(dev)] + pattern +
                             ["-vf", "format=nv12,hwupload"] + end + enc("vaapi", "H.264", 25) + null)
        if res["vaapi"][0]:
            node = str(dev)
            break
    for cpu in CPU_ENCODERS:  # el ffmpeg de Fedora no lleva x264
        G["CAPTURE"]["cpu"] = cpu
        res["x264"] = probe(head + pattern + ["-vf", "format=nv12,format=yuv420p"] + end +
                            enc("x264", "H.264", 25) + null)
        if res["x264"][0]:
            break
    ok = [m for m in METHOD_NAMES if res[m][0]] if can_capture else []
    first = (_out([ffmpeg, "-version"]).splitlines() or ["ffmpeg no encontrado"])[0]
    if res["x264"][0]:
        first += f"\nCodificador del procesador: {G['CAPTURE']['cpu']}"
    lines = [f"{G['APP_NAME']} - diagnóstico {datetime.now():%Y-%m-%d %H:%M}",
             f"{_distro()}  ·  {'Wayland' if WAYLAND else 'X11'}  ·  "
             f"{os.environ.get('XDG_CURRENT_DESKTOP', '?')}", first,
             "Gráficas: " + (", ".join(gpu_names()) or "ninguna"), ""]
    for n, (good, err) in res.items():
        lines.append(f"[{'OK' if good else 'FALLA'}] {n}" + ("" if good else "\n    " +
                     err.replace(str(Path.home()), "~").replace("\n", "\n    ")))
    return ok, {"wgc": True, "nv_direct": True, "qsv_direct": False, "amf_direct": False, "vaapi": node, "session": SESSION,
                "cpu": G["CAPTURE"]["cpu"]}, "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- audio y cámara

# sin fragment_size, ffmpeg 4 recibe el sonido en trozos de varios segundos
PULSE = ["-f", "pulse", "-fragment_size", "9600"]


class PulseLoopback:
    """Lo que suena en los altavoces: ffmpeg lee el «monitor» de la salida predeterminada."""

    def ffmpeg_input(self, _port):
        sink = _out(["pactl", "get-default-sink"]).strip()
        return PULSE + ["-i",
                sink + ".monitor" if sink else "@DEFAULT_MONITOR@"]

    def start(self, *_a):
        pass

    def stop(self):
        pass


def list_mics():
    mics, name = [], None
    for line in _out(["pactl", "list", "sources"]).splitlines():
        line = line.strip()
        if line.startswith("Name: "):
            name = line[6:]
        elif line.startswith("Description: ") and name:
            if not name.endswith(".monitor"):
                mics.append((line[13:], name))
            name = None
    return mics


def mic_input_args(device):
    return PULSE + ["-i", device]


def list_cams():
    cams = []
    for d in sorted(Path("/sys/class/video4linux").glob("video*")):
        try:
            if (d / "index").read_text().strip() == "0":  # el resto son datos de la misma cámara
                cams.append((f"{(d / 'name').read_text().strip()} ({d.name})", f"/dev/{d.name}"))
        except OSError:
            pass
    return cams


def cam_input_args(device, fast):
    src = ["-f", "v4l2"]
    if fast:
        src += ["-input_format", "mjpeg", "-video_size", f"{G['CAM_W']}x{G['CAM_H']}", "-framerate", "30"]
    return src + ["-i", device]


# --------------------------------------------------------------------------- burbuja de la webcam

class _XRect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short), ("w", ctypes.c_ushort), ("h", ctypes.c_ushort)]


def bubble_shape(top, mask):
    """Recorta la ventana con la forma de la máscara (extensión Shape de X11)."""
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xext = ctypes.CDLL(ctypes.util.find_library("Xext") or "libXext.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        xext.XShapeCombineRectangles.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                                 ctypes.c_int, ctypes.POINTER(_XRect)] + [ctypes.c_int] * 3
        w, h = mask.size
        data = mask.convert("L").point(lambda v: 255 if v > 127 else 0).tobytes()
        rows = []
        for y in range(h):
            row = data[y * w:(y + 1) * w]
            a, b = row.find(b"\xff"), row.rfind(b"\xff")
            if a >= 0:
                rows.append(_XRect(a, y, b - a + 1, 1))
        top.update_idletasks()
        d = x11.XOpenDisplay(None)
        if d:
            # wm_frame: la ventana exterior, que es la que se ve
            xext.XShapeCombineRectangles(d, int(top.wm_frame(), 16), 0, 0, 0, (_XRect * len(rows))(*rows),
                                         len(rows), 0, 0)
            x11.XCloseDisplay(d)
    except (OSError, ValueError, AttributeError):
        pass  # sin la extensión, la burbuja se ve cuadrada


# --------------------------------------------------------------------------- capturas y portapapeles

def _grab_screen(rect=None):
    """Imagen de un rectángulo absoluto, o de todo el escritorio."""
    Image = G["Image"]
    if WAYLAND:
        path = portal().screenshot()
        img = Image.open(path)
        img.load()
        path.unlink(missing_ok=True)  # el portal la deja en Imágenes; Victus guarda la suya
        return img.convert("RGB")
    src = {"kind": "region", "rect": rect} if rect else {"kind": "desktop"}
    return _grab_x11(src)


def _grab_x11(src, _method=None):
    inp, vf, _g = capture_source(src, 30)
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        r = G["run_quiet"]([G["FFMPEG"], "-hide_banner", "-loglevel", "error", "-y"] + inp +
                           ["-vf", vf, "-frames:v", "1", "-pix_fmt", "rgb24", tmp])
        if r.returncode:
            raise RuntimeError(r.stderr.strip()[-200:])
        img = G["Image"].open(tmp)
        img.load()
        return img
    finally:
        os.unlink(tmp)


def copy_image_to_clipboard(img):
    import io
    if WAYLAND and shutil.which("wl-copy"):
        args = ["wl-copy", "--type", "image/png"]
    elif shutil.which("xclip"):
        args = ["xclip", "-selection", "clipboard", "-t", "image/png", "-i"]
    else:
        return False
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    p = _spawn(args, stdin=subprocess.PIPE)  # se queda abierto hasta que se copie otra cosa
    p.stdin.write(buf.getvalue())
    p.stdin.close()
    return True


# --------------------------------------------------------------------------- atajos y sistema

class GlobalHotkey(threading.Thread):
    """Atajos en cualquier ventana (X11). En Wayland el sistema no lo permite: allí se
    asignan en los ajustes del escritorio a «victus-record --grabar», «--pausar» y «--capturar»."""

    MOD_BITS = {"Ctrl": "ControlMask", "Alt": "Mod1Mask", "Shift": "ShiftMask"}

    def __init__(self, bindings):
        super().__init__(daemon=True)
        self.bindings, self.failed, self.ending = bindings, [], threading.Event()

    def run(self):
        if xdisplay is None or WAYLAND:
            self.failed = list(self.bindings)
            return
        d = xdisplay.Display()
        root = d.screen().root
        codes, last = {}, {}
        all_mods = X.ControlMask | X.Mod1Mask | X.ShiftMask
        for combo, cb in self.bindings.items():
            mods, key = G["split_combo"](combo)
            code = d.keysym_to_keycode(XK.string_to_keysym(G["KEYS"][key][1]))
            if not code:  # este teclado no tiene esa tecla
                self.failed.append(combo)
                continue
            bits = 0
            for m in mods:
                bits |= getattr(X, self.MOD_BITS[m])
            codes[code, bits] = cb
            err = xerror.CatchError(xerror.BadAccess)
            for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):  # Bloq Mayús y Bloq Núm
                root.grab_key(code, bits | extra, True, X.GrabModeAsync, X.GrabModeAsync, onerror=err)
            d.sync()
            if err.get_error():
                self.failed.append(combo)  # otra aplicación ya usa esa tecla
        while not self.ending.is_set():
            if not d.pending_events():
                select.select([d.fileno()], [], [], 0.25)
                continue
            ev = d.next_event()
            if ev.type == X.KeyPress and (ev.detail, ev.state & all_mods) in codes:
                k = ev.detail, ev.state & all_mods
                now = time.monotonic()
                held = now - last.get(k, 0) < 0.4  # tecla mantenida: se repite sola
                last[k] = now
                if not held:
                    codes[k]()
        d.close()  # al cerrar la conexión se sueltan las teclas

    def stop(self):
        self.ending.set()
        self.join(2)


def play_wav(path):
    for args in (["paplay"], ["pw-play"], ["aplay", "-q"]):
        if shutil.which(args[0]):
            _spawn(args + [str(path)])
            return


def open_path(path):
    _spawn(["xdg-open", str(path)])


def reveal_path(path):
    uri = Path(path).resolve().as_uri()
    try:
        ok = subprocess.run(["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.FileManager1",
                             "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1.ShowItems",
                             f"array:string:{uri}", "string:"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        open_path(Path(path).parent)


def to_recycle_bin(path):
    try:
        if subprocess.run(["gio", "trash", str(path)], capture_output=True, timeout=60).returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    # sin gio, o en discos que no admite: la papelera personal, según la norma de freedesktop
    path = Path(path).resolve()
    trash = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "Trash"
    for d in ("files", "info"):
        (trash / d).mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_dev != trash.stat().st_dev:
        raise OSError("este disco no tiene papelera")  # copiar un vídeo grande bloquearía la ventana
    name, i = path.name, 1
    while True:
        try:
            info = open(trash / "info" / f"{name}.trashinfo", "x", encoding="utf-8")
            break
        except FileExistsError:
            i += 1
            name = f"{path.stem} {i}{path.suffix}"
    with info:
        info.write(f"[Trash Info]\nPath={urllib.parse.quote(str(path))}\nDeletionDate={time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
    try:
        shutil.move(str(path), str(trash / "files" / name))
    except OSError:
        (trash / "info" / f"{name}.trashinfo").unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- una sola copia

COMMANDS = {"--grabar": "record", "--pausar": "pause", "--capturar": "shot"}
_server = None


def already_running():
    """Si Victus ya está abierto le pasa la orden (o le pide que muestre su ventana)."""
    global _server
    addr = f"\0victus-record-{os.getuid()}"
    cmd = next((COMMANDS[a] for a in sys.argv[1:] if a in COMMANDS), "show")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.bind(addr)
        s.listen(4)
        _server = s
        return False
    except OSError:
        s.close()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(3)
            c.connect(addr)
            c.sendall(cmd.encode())
    except OSError:
        pass
    return True


def _serve(app):
    while True:
        try:
            c, _a = _server.accept()
            with c:
                c.settimeout(2)
                cmd = c.recv(32).decode("ascii", "replace")
        except socket.timeout:
            continue
        except OSError:
            return
        if cmd == "record":
            app.root.after(0, app.toggle, True)
        elif cmd in ("pause", "shot", "show"):
            app.root.after(0, app.tray_command, cmd)


# --------------------------------------------------------------------------- instalación

def _user_videos():
    d = _out(["xdg-user-dir", "VIDEOS"]).strip()
    return (Path(d) if d and Path(d) != Path.home() else Path.home() / "Videos") / "Grabaciones"


def install(g):
    """Sustituye en victus_record (g = sus variables globales) lo que es propio de Windows."""
    global G
    G = g
    me = globals()
    for name in ("foreground_window window_exists window_minimized window_title window_rect "
                 "is_capturable_window list_windows list_monitors screen_size virtual_screen "
                 "work_area_of_foreground fullscreen_monitor prepare_source capture_source video_pipeline "
                 "METHOD_NAMES gpu_names probe_system list_mics mic_input_args list_cams cam_input_args "
                 "bubble_shape copy_image_to_clipboard GlobalHotkey play_wav open_path reveal_path "
                 "to_recycle_bin already_running").split():
        assert name in g, name
        g[name] = me[name]
    g["_grab_gdi"], g["_grab_wgc"] = _grab_screen, _grab_x11
    g["LoopbackAudio"], g["pyaudio"] = PulseLoopback, True
    g["toplevel_hwnd"] = lambda root: _parent(root.winfo_id()) or root.winfo_id()
    g["bubble_transparency"] = lambda top, key: None
    g["overlay_style"] = lambda win: None
    g["dark_title_bar"] = lambda root: None
    g["TrayIcon"] = None      # sin bandeja: al cerrar la ventana se cierra el programa
    g["WEBVIEW_OK"] = False   # fuentes web: todavía no
    g["Segment"]._nudge = lambda self: None  # la captura entrega imágenes aunque la pantalla esté quieta

    def bind_wheel(widget, callback):
        widget.bind("<Button-4>", lambda _e: callback(1))
        widget.bind("<Button-5>", lambda _e: callback(-1))
    g["bind_wheel"] = bind_wheel

    # carpetas
    data = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "victus-record"
    data.mkdir(parents=True, exist_ok=True)
    g["DATA_DIR"], g["CONFIG_FILE"], g["DIAG_FILE"] = data, data / "config.json", data / "diagnostico.txt"
    g["DEFAULT_OUT"] = _user_videos()
    g["SOUND_DIR"], g["THUMB_DIR"] = CACHE / "sonidos", CACHE / "miniaturas"
    g["FFMPEG"] = g["FFMPEG_NV"] = "ffmpeg"

    # ffmpeg 4 no pide poca latencia a PulseAudio y el sonido le llegaba con segundos de retraso
    os.environ.setdefault("PULSE_LATENCY_MSEC", "50")

    # Wayland: al terminar (o si no llega a empezar) se deja de compartir la pantalla
    rec = g["Recorder"]
    rec_init, rec_start = rec.__init__, rec.start

    def recorder_init(self, cfg, on_finished):
        def finished(*a):
            stop_feed()
            on_finished(*a)
        rec_init(self, cfg, finished if WAYLAND else on_finished)

    def recorder_start(self):
        try:
            rec_start(self)
        except Exception:
            stop_feed()
            raise
    rec.__init__, rec.start = recorder_init, recorder_start

    # codificador VAAPI (Intel y AMD)
    base_args = g["encoder_args"]

    def encoder_args(method, codec, q):
        if method == "vaapi":
            return ["-c:v", "hevc_vaapi" if codec == "H.265" else "h264_vaapi", "-rc_mode", "CQP",
                    "-qp", str(q), "-bf", "0"]
        cpu = g["CAPTURE"].get("cpu", "libx264")
        if method == "x264" and cpu == "libopenh264":  # sin calidad constante: bitrate alto para 1080p60
            return ["-c:v", cpu, "-pix_fmt", "yuv420p", "-b:v", {20: "16M", 25: "10M"}.get(q, "6M"), "-g", "120"]
        if method == "x264" and cpu == "mpeg4":
            return ["-c:v", cpu, "-pix_fmt", "yuv420p", "-q:v", {20: "2", 25: "4"}.get(q, "7"), "-g", "120"]
        return base_args(method, codec, q)
    g["encoder_args"] = encoder_args

    # la webcam se añade al final con el procesador: VAAPI no puede codificar imágenes de la RAM
    seg = g["Segment"]
    overlay = seg._overlay_extras

    def overlay_extras(self, origin, cam_job, webs):
        cfg = self.cfg
        if cfg["method"] == "vaapi":
            self.cfg = dict(cfg, method="x264")
        try:
            return overlay(self, origin, cam_job, webs)
        finally:
            self.cfg = cfg
    seg._overlay_extras = overlay_extras

    # ffmpeg anterior al 5.1 (Ubuntu 22.04, Mint 21) llama -vsync a -fps_mode
    m = re.search(r"ffmpeg version n?(\d+)\.(\d+)", _out(["ffmpeg", "-version"]))
    old = m and (int(m.group(1)), int(m.group(2))) < (5, 1)
    job = g["FFmpegJob"]
    init = job.__init__

    def job_init(self, args):
        if old:
            args = ["-vsync" if a == "-fps_mode" else a for a in args]
        if "ultrafast" in args and g["CAPTURE"].get("cpu", "libx264") != "libx264":  # copia de la webcam
            i = args.index("-c:v")
            args = args[:i] + ["-c:v", "mpeg4", "-q:v", "2"] + args[args.index("-pix_fmt", i):]
        init(self, args)
    job.__init__ = job_init

    # el aviso flotante saldría en el vídeo: mientras se graba solo hay sonidos
    toast = g["Toast"]
    show = toast.show

    def quiet_show(self, *a, **kw):
        app = getattr(self.root, "victus_app", None)
        if app is not None and app.recorder is not None:
            self.hide()
        else:
            show(self, *a, **kw)
    toast.show = quiet_show

    _patch_app(g)


def _patch_app(g):
    App = g["App"]
    init, setup, source, load = App.__init__, App.setup_styles, App.build_source, App.load_cfg

    def load_cfg(self):
        cfg = load(self)
        if (cfg.get("capture") or {}).get("session") != SESSION:
            cfg["capture"] = None  # se ha pasado de X11 a Wayland o al revés: volver a comprobar
        return cfg

    def setup_styles(self):
        import tkinter.font
        self.root.victus_app = self
        have = set(tkinter.font.families(self.root))
        g["FONT"] = next((f for f in ("Noto Sans", "Ubuntu", "Cantarell", "Liberation Sans", "DejaVu Sans")
                          if f in have), "TkDefaultFont")
        setup(self)

    def new_init(self):
        init(self)
        if WAYLAND:
            self.mode_hint.config(text=self.MODE_HINTS[self.mode_var.get()])
        if _server:
            threading.Thread(target=_serve, args=(self,), daemon=True).start()

    def build_source(self, from_hotkey=False):
        if not WAYLAND:
            return source(self, from_hotkey)
        mode = self.mode_var.get()
        if mode == "Región":
            raise ValueError("En Wayland no se puede grabar una región: usa Pantalla o Ventana")
        if mode == "Pantalla":
            return {"kind": "portal", "types": 1, "cursor": True}, "Pantalla"
        return {"kind": "portal", "types": 2, "cursor": mode == "Ventana"}, mode

    App.setup_styles, App.__init__, App.build_source = setup_styles, new_init, build_source
    App.load_cfg = load_cfg
    App.edit_web = lambda self, s: None  # fuentes web: todavía no disponibles
    if WAYLAND:
        App.KEY_HELP = "En Wayland las teclas se asignan en los ajustes de tu escritorio: mira el LÉEME."
        App.keys_failed_text = lambda self, failed: self.KEY_HELP
        App.GAME_AUTO = "El sistema te preguntará qué ventana grabar"
        App.MODE_HINTS = {
            "Pantalla": "La primera vez, el sistema te pregunta qué pantalla compartir.",
            "Ventana": "Al grabar, el sistema te pregunta qué ventana compartir.",
            "Región": "No disponible en Wayland. Inicia sesión con X11 (Xorg) para usarla.",
            "Juego": "Al grabar, elige la ventana del juego. Atajos: mira el LÉEME.",
        }
