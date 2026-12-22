"""Victus Record - lee la pantalla compartida por PipeWire (Wayland) y la escribe en la salida.

    python3 victus_pipewire.py <fd de PipeWire> <nodo>

Escribe una línea «ancho alto formato» y después las imágenes nuevas, sin compresión (32 bits).
Va en un proceso aparte: si PipeWire falla, Victus Record sigue vivo.

Se usa libpipewire directamente, y no GStreamer, porque el escritorio solo tiene unas pocas
imágenes de reserva: hay que copiarlas y devolverlas dentro del propio aviso de PipeWire. Si se
devuelven más tarde, algunos escritorios se quedan sin ninguna y el vídeo se congela.
"""
import ctypes as C
import os
import struct
import sys
import threading

# ---- libpipewire (stream.h, spa/buffer/buffer.h)
P = C.c_void_p
STATE_CB = C.CFUNCTYPE(None, P, C.c_int, C.c_int, C.c_char_p)
PARAM_CB = C.CFUNCTYPE(None, P, C.c_uint32, P)
PROCESS_CB = C.CFUNCTYPE(None, P)


class Events(C.Structure):  # pw_stream_events
    _fields_ = [("version", C.c_uint32), ("destroy", P), ("state_changed", STATE_CB), ("control_info", P),
                ("io_changed", P), ("param_changed", PARAM_CB), ("add_buffer", P), ("remove_buffer", P),
                ("process", PROCESS_CB), ("drained", P), ("command", P), ("trigger_done", P)]


class Chunk(C.Structure):
    _fields_ = [("offset", C.c_uint32), ("size", C.c_uint32), ("stride", C.c_int32), ("flags", C.c_int32)]


class Data(C.Structure):
    _fields_ = [("type", C.c_uint32), ("flags", C.c_uint32), ("fd", C.c_int64), ("mapoffset", C.c_uint32),
                ("maxsize", C.c_uint32), ("data", P), ("chunk", C.POINTER(Chunk))]


class Meta(C.Structure):
    _fields_ = [("type", C.c_uint32), ("size", C.c_uint32), ("data", P)]


class SpaBuffer(C.Structure):
    _fields_ = [("n_metas", C.c_uint32), ("n_datas", C.c_uint32), ("metas", C.POINTER(Meta)),
                ("datas", C.POINTER(Data))]


class PwBuffer(C.Structure):
    _fields_ = [("buffer", C.POINTER(SpaBuffer)), ("user_data", P), ("size", C.c_uint64)]


def load():
    pw = C.CDLL("libpipewire-0.3.so.0")
    for name, res, args in (
            ("pw_init", None, [P, P]),
            ("pw_thread_loop_new", P, [C.c_char_p, P]),
            ("pw_thread_loop_get_loop", P, [P]),
            ("pw_thread_loop_start", C.c_int, [P]),
            ("pw_thread_loop_stop", None, [P]),
            ("pw_thread_loop_lock", None, [P]),
            ("pw_thread_loop_unlock", None, [P]),
            ("pw_context_new", P, [P, P, C.c_size_t]),
            ("pw_context_connect_fd", P, [P, C.c_int, P, C.c_size_t]),
            ("pw_properties_new_string", P, [C.c_char_p]),
            ("pw_stream_new", P, [P, C.c_char_p, P]),
            ("pw_stream_add_listener", None, [P, P, C.POINTER(Events), P]),
            ("pw_stream_connect", C.c_int, [P, C.c_int, C.c_uint32, C.c_int, C.POINTER(P), C.c_uint32]),
            ("pw_stream_update_params", C.c_int, [P, C.POINTER(P), C.c_uint32]),
            ("pw_stream_dequeue_buffer", C.POINTER(PwBuffer), [P]),
            ("pw_stream_queue_buffer", C.c_int, [P, C.POINTER(PwBuffer)])):
        f = getattr(pw, name)
        f.restype, f.argtypes = res, args
    return pw


# ---- parámetros en el formato binario de PipeWire (SPA POD)
ID, INT, RECT, FRACTION, OBJECT, CHOICE = 3, 4, 10, 11, 15, 19
OBJ_FORMAT, OBJ_BUFFERS, OBJ_META = 0x40003, 0x40004, 0x40005
PARAM_ENUM_FORMAT, PARAM_FORMAT, PARAM_BUFFERS, PARAM_META = 3, 4, 5, 6
VIDEO_FORMAT, VIDEO_SIZE, VIDEO_RATE = 0x20001, 0x20003, 0x20004
FORMATS = {8: "bgr0", 12: "bgr0", 7: "rgb0", 11: "rgb0"}  # BGRx, BGRA, RGBx, RGBA
META_CROP = 2


def pod(kind, body):
    return struct.pack("<II", len(body), kind) + body + b"\0" * (-len(body) % 8)


def value(kind, *v):
    return pod(kind, struct.pack(f"<{len(v)}I", *v))


def choice(how, kind, values):
    """how: 1 = rango (predeterminado, mínimo, máximo), 3 = lista (predeterminado y opciones), 4 = marcas."""
    body = b"".join(struct.pack(f"<{len(v)}I", *v) for v in values)
    return pod(CHOICE, struct.pack("<IIII", how, 0, 4 * len(values[0]), kind) + body)


def obj(kind, ident, props):
    return pod(OBJECT, struct.pack("<II", kind, ident) +
               b"".join(struct.pack("<II", key, 0) + p for key, p in props))


def read_format(ptr):
    """Formato elegido: (código, ancho, alto)."""
    size, _kind = struct.unpack("<II", C.string_at(ptr, 8))
    data = C.string_at(ptr + 8, size)
    out, pos = {}, 8
    while pos + 16 <= len(data):
        key, _f, n, kind = struct.unpack_from("<IIII", data, pos)
        body = data[pos + 16:pos + 16 + n]
        if kind == CHOICE:
            _how, _f, n2, kind = struct.unpack_from("<IIII", body)
            body = body[16:16 + n2]
        if kind in (ID, RECT):
            out[key] = struct.unpack(f"<{len(body) // 4}I", body)
        pos += 16 + n + (-n % 8)
    return (*out[VIDEO_FORMAT], *out[VIDEO_SIZE])


class Reader:
    def __init__(self, fd, node):
        self.pw = pw = load()
        self.format = None
        self.out = None          # (ancho, alto) de salida: los de la primera imagen
        self.latest = None
        self.error = None
        self.ready = threading.Condition()
        pw.pw_init(None, None)
        self.loop = pw.pw_thread_loop_new(b"victus-record", None)
        context = pw.pw_context_new(pw.pw_thread_loop_get_loop(self.loop), None, 0)
        pw.pw_thread_loop_start(self.loop)
        pw.pw_thread_loop_lock(self.loop)
        try:
            core = pw.pw_context_connect_fd(context, fd, None, 0)
            if not core:
                raise OSError("no se pudo conectar con PipeWire")
            self.stream = pw.pw_stream_new(core, b"Victus Record", pw.pw_properties_new_string(
                b"media.type=Video media.category=Capture media.role=Screen"))
            self.events = Events(version=2, state_changed=STATE_CB(self.on_state),
                                 param_changed=PARAM_CB(self.on_param), process=PROCESS_CB(self.on_process))
            self.hook = C.create_string_buffer(256)
            pw.pw_stream_add_listener(self.stream, self.hook, C.byref(self.events), None)
            fmt = obj(OBJ_FORMAT, PARAM_ENUM_FORMAT, [
                (1, value(ID, 2)), (2, value(ID, 1)),  # vídeo sin comprimir
                (VIDEO_FORMAT, choice(3, ID, [(8,), (8,), (12,), (7,), (11,)])),
                (VIDEO_SIZE, choice(1, RECT, [(1920, 1080), (1, 1), (16384, 16384)])),
                (VIDEO_RATE, choice(1, FRACTION, [(60, 1), (0, 1), (1000, 1)]))])
            # AUTOCONNECT | MAP_BUFFERS | RT_PROCESS (el aviso llega dentro del mismo ciclo)
            r = pw.pw_stream_connect(self.stream, 0, node, 1 | 4 | 16, *self.params(fmt))
            if r < 0:
                raise OSError(f"PipeWire no acepta la conexión ({r})")
        finally:
            pw.pw_thread_loop_unlock(self.loop)

    def params(self, *pods):
        self._keep = [C.create_string_buffer(p, len(p)) for p in pods]
        return (P * len(pods))(*[C.addressof(b) for b in self._keep]), len(pods)

    def fail(self, msg):
        with self.ready:
            self.error = msg
            self.ready.notify()

    def on_state(self, _data, _old, state, error):
        if state == -1:
            self.fail((error or b"error").decode("utf-8", "replace"))
        elif state == 0:
            self.fail("se dejó de compartir la pantalla")

    def on_param(self, _data, ident, param):
        if ident != PARAM_FORMAT or not param:
            return
        try:
            self.format = read_format(param)
            self.pw.pw_stream_update_params(self.stream, *self.params(
                obj(OBJ_BUFFERS, PARAM_BUFFERS, [
                    (1, choice(1, INT, [(8,), (2,), (32,)])),
                    (6, choice(4, INT, [(1 << 1 | 1 << 2,)]))]),  # memoria normal, no de la gráfica
                obj(OBJ_META, PARAM_META, [(1, value(ID, META_CROP)), (2, value(INT, 16))])))
        except Exception as e:
            self.fail(f"formato no reconocido: {e}")

    def on_process(self, _data):
        last = None
        while True:  # si hay varias, solo interesa la última
            b = self.pw.pw_stream_dequeue_buffer(self.stream)
            if not b:
                break
            if last:
                self.pw.pw_stream_queue_buffer(self.stream, last)
            last = b
        if not last:
            return
        try:
            frame = self.copy(last.contents.buffer.contents)
        except Exception as e:
            frame = None
            self.fail(f"imagen no válida: {e}")
        self.pw.pw_stream_queue_buffer(self.stream, last)
        if frame is not None:
            with self.ready:
                self.latest = frame
                self.ready.notify()

    def copy(self, buf):
        d = buf.datas[0]
        chunk = d.chunk.contents
        if not d.data or not chunk.size or chunk.flags & 1:  # solo se movió el cursor, o imagen dañada
            return None
        _fmt, w, h = self.format
        stride = chunk.stride if chunk.stride > 0 else w * 4
        x = y = 0
        for i in range(buf.n_metas):
            m = buf.metas[i]
            if m.type == META_CROP and m.data and m.size >= 16:
                cx, cy, cw, ch = struct.unpack("<iiII", C.string_at(m.data, 16))
                if cw and ch and cx >= 0 and cy >= 0 and cx + cw <= w and cy + ch <= h:
                    x, y, w, h = cx, cy, cw, ch
        if self.out is None:
            if w < 2 or h < 2:
                return None
            self.out = (w & ~1, h & ~1)
        ow, oh = self.out  # si la ventana cambia de tamaño, se recorta o se rellena con negro
        cols, rows = min(w, ow) * 4, min(h, oh)
        src = d.data + chunk.offset % max(1, d.maxsize) + y * stride + x * 4
        if cols == ow * 4 == stride and rows == oh:
            return C.string_at(src, cols * rows)
        frame = bytearray(ow * oh * 4)
        dst = C.addressof(C.c_char.from_buffer(frame))
        for r in range(rows):
            C.memmove(dst + r * ow * 4, src + r * stride, cols)
        return frame

    def run(self, fd):
        started = False
        while True:
            with self.ready:
                while self.latest is None and self.error is None:
                    self.ready.wait()
                frame, self.latest = self.latest, None
            if frame is None:
                raise OSError(self.error)
            if not started:
                write(fd, b"%d %d %s\n" % (*self.out, FORMATS[self.format[0]].encode()))
                started = True
            write(fd, frame)


def write(fd, data):
    data = memoryview(data)
    while data:
        data = data[os.write(fd, data):]


if __name__ == "__main__":
    code = 0
    try:
        Reader(int(sys.argv[1]), int(sys.argv[2])).run(1)
    except BrokenPipeError:
        pass  # Victus Record terminó
    except Exception as e:
        print("PipeWire:", e, file=sys.stderr, flush=True)
        code = 1
    os._exit(code)  # sin esperar a los hilos de PipeWire
