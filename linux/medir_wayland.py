"""Mide cuánto tarda en llegar la primera imagen de PipeWire con varias configuraciones (Wayland).
Uso: medir_wayland.py <programa>"""
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, sys.argv[1])
import victus_record as v  # noqa: E402,F401
import victus_linux as vl  # noqa: E402

FRAME = 1920 * 1080 * 3 // 2
node, size, _tok = vl.portal().start(1, 2, None)
props = subprocess.run(["gst-inspect-1.0", "pipewiresrc"], capture_output=True, text=True).stdout
print("pipewiresrc:", [p for p in ("provide-clock", "use-bufferpool", "resend-last", "keepalive-time",
                                   "always-copy", "on-disconnect") if p in props], "| tamaño", size)
BASE = "do-timestamp=true keepalive-time=100 always-copy=true"
VARIANTS = {
    "actual": (BASE, ""),
    "skip-to-first": (BASE, "skip-to-first=true"),
    "sin keepalive": ("do-timestamp=true always-copy=true", "skip-to-first=true"),
    "sin always-copy": ("do-timestamp=true keepalive-time=100", "skip-to-first=true"),
    "sin timestamp": ("keepalive-time=100 always-copy=true", "skip-to-first=true"),
}
if "provide-clock" in props:
    VARIANTS["sin reloj"] = (BASE + " provide-clock=false", "skip-to-first=true")


def run(name, src, rate, secs=3.5):
    fd = vl.portal().open_fd()
    r, w = os.pipe()
    args = (f"gst-launch-1.0 -q pipewiresrc fd={fd} path={node} {src} ! videorate {rate} ! "
            f"video/x-raw,framerate=60/1 ! queue max-size-buffers=8 ! videoconvert n-threads=4 ! "
            f"video/x-raw,format=I420 ! fdsink fd={w}").split()
    env = dict(os.environ, GST_DEBUG="2")
    t0 = time.monotonic()
    p = subprocess.Popen(args, pass_fds=(fd, w), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    os.close(fd)
    os.close(w)
    threading.Timer(secs, p.kill).start()
    total, first, per = 0, None, {}
    while True:
        b = os.read(r, 1 << 20)
        if not b:
            break
        now = time.monotonic() - t0
        first = now if first is None else first
        per[int(now * 2)] = per.get(int(now * 2), 0) + len(b)
        total += len(b)
    os.close(r)
    log = p.stdout.read().decode("utf-8", "replace").strip().splitlines()
    p.wait()
    print(f"MEDIDA {name:16} primera imagen {first if first is None else round(first, 2)} s, {total / FRAME:.0f} imágenes, "
          f"cada 0,5 s: {[round(per.get(i, 0) / FRAME) for i in range(int(secs * 2))]}", flush=True)
    for line in log[:4]:
        print("      ", line[:260], flush=True)


for turn in (1, 2):
    for name, (src, rate) in VARIANTS.items():
        run(f"{name} ({turn})", src, rate)
        time.sleep(0.4)
