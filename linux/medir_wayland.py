"""Temporal: cuenta las imágenes distintas que llegan de PipeWire con varias configuraciones."""
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, sys.argv[1])
import victus_record as v  # noqa: E402,F401
import victus_linux as vl  # noqa: E402

SIZE = 1920 * 1080 * 3 // 2
player = subprocess.Popen(["ffplay", "-loglevel", "error", "-noborder", "-f", "lavfi", "testsrc2=s=640x480:r=60"])
time.sleep(2)
C = "always-copy=true"
VARIANTS = {
    "actual": C, "sin copia": "", "min 8": C + " min-buffers=8", "min 16": C + " min-buffers=16",
    "min 16 sin copia": "min-buffers=16", "sin reloj": C + " provide-clock=false",
    "sin pool": C + " use-bufferpool=false", "keepalive": C + " keepalive-time=30",
    "min 16 keepalive": C + " min-buffers=16 keepalive-time=30",
}


def run(name, src, secs=2.5):
    node, _s, _t = vl.portal().start(1, 2, None)
    fd = vl.portal().open_fd()
    r, w = os.pipe()
    p = subprocess.Popen((f"gst-launch-1.0 -q pipewiresrc fd={fd} path={node} {src} ! queue max-size-buffers=2 "
                          f"leaky=downstream ! videoconvert n-threads=4 ! video/x-raw,format=I420 ! "
                          f"fdsink sync=false fd={w}").split(), pass_fds=(fd, w), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    t0 = time.monotonic()
    os.close(fd)
    os.close(w)
    threading.Timer(secs, p.terminate).start()
    f, n, distinct, last, first = os.fdopen(r, "rb", buffering=1 << 20), 0, 0, None, None
    while True:
        b = f.read(SIZE)
        if len(b) < SIZE:
            break
        first = first or round(time.monotonic() - t0, 2)
        n += 1
        s = b[::997]
        distinct += s != last
        last = s
    log = p.stdout.read().decode("utf-8", "replace").strip().splitlines()
    p.wait()
    vl.portal().close()
    print(f"MEDIDA {name:18} primera {first} s, {n} imágenes, {distinct} distintas", log[:1], flush=True)


for turn in (1, 2):
    for name, src in VARIANTS.items():
        try:
            run(name, src)
        except Exception as e:
            print("MEDIDA", name, "error", e, flush=True)
player.kill()
