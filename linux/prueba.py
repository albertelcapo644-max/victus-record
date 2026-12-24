"""Prueba automática de Victus Record en Linux: abre la aplicación y graba de verdad.

    python3 linux/prueba.py <carpeta con victus_record.py> <carpeta de resultados>
"""
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import victus_record as v  # noqa: E402
import victus_linux as vl  # noqa: E402

OUT = Path(sys.argv[2]).resolve()
OUT.mkdir(parents=True, exist_ok=True)
bad = []


def check(name, ok, info=""):
    print(("OK    " if ok else "FALLO ") + name, info, flush=True)
    if not ok:
        bad.append(name)


def media(path):
    e = v.run_quiet(["ffmpeg", "-hide_banner", "-i", str(path)]).stderr
    d = re.search(r"Duration: \d+:\d+:([\d.]+)", e)
    size = re.search(r"Video: .*?, (\d{2,5}x\d{2,5})", e)
    vol = re.search(r"mean_volume: (-?[\d.]+)", v.run_quiet(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-map", "0:a", "-af", "volumedetect", "-f", "null", "-"]).stderr)
    # brillo máximo y diferencia entre imágenes: detecta vídeos negros o congelados
    st = v.run_quiet(["ffmpeg", "-hide_banner", "-i", str(path), "-vf",
                      "signalstats,metadata=print:file=-", "-an", "-f", "null", "-"], timeout=60).stdout
    ymax = max([float(x) for x in re.findall(r"YMAX=([\d.]+)", st)] or [0])
    ydif = [float(x) for x in re.findall(r"YDIF=([\d.]+)", st)]
    return (float(d.group(1)) if d else 0, size.group(1) if size else None,
            float(vol.group(1)) if vol else -99, ymax, sum(ydif) / max(1, len(ydif)), len(ydif))


def timing(path):
    """Problemas de tiempo: sonido incompleto, que empieza tarde, o huecos en la imagen."""
    def pts(kind):
        o = v.run_quiet(["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "packet=pts_time",
                         "-of", "csv=p=0", str(path)]).stdout
        return sorted(float(x.strip(", ")) for x in o.split() if x.strip(", ") not in ("", "N/A"))
    vid, aud = pts("v"), pts("a")
    if not vid or not aud:
        return "falta la imagen o el sonido"
    out = []
    if abs(aud[0] - vid[0]) > 0.7:
        out.append(f"la imagen empieza en {vid[0]:.2f} y el sonido en {aud[0]:.2f}")
    if abs(aud[-1] - vid[-1]) > 0.5:
        out.append(f"la imagen acaba en {vid[-1]:.2f} y el sonido en {aud[-1]:.2f}")
    for name, t in (("imagen", vid), ("sonido", aud)):
        gap = max((b - a for a, b in zip(t, t[1:])), default=9)
        if gap > 0.4:
            out.append(f"hueco de {gap:.2f} s en la {name}" if name == "imagen" else f"hueco de {gap:.2f} s en el {name}")
    return "; ".join(out)


def sync(path):
    """Diferencia (s) entre los destellos y los pitidos del reproductor de prueba: + = sonido tarde."""
    o = v.run_quiet(["ffmpeg", "-hide_banner", "-i", str(path), "-vf",
                     "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
                     "-fps_mode" if vl_new else "-vsync", "passthrough", "-an", "-f", "null", "-"], timeout=60).stdout
    flash, last = [], 999.0  # el destello sube el brillo medio de toda la imagen
    for t, y in re.findall(r"pts_time:([\d.]+)\s+lavfi.signalstats.YAVG=([\d.]+)", o):
        if float(y) - last > 4:
            flash.append(float(t))
        last = float(y)
    # con async, el sonido conserva su posición en la línea de tiempo del vídeo
    o = v.run_quiet(["ffmpeg", "-hide_banner", "-i", str(path), "-vn", "-af",
                     "aresample=async=1:first_pts=0,silencedetect=noise=-35dB:d=0.3", "-f", "null", "-"]).stderr
    beep = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", o)]
    near = [min((b - f for b in beep), key=abs) for f in flash if beep]
    # más de medio segundo: a ese destello le falta su pitido (principio o final del vídeo)
    return [round(x, 3) for x in near if abs(x) < 0.5], len(flash), len(beep)


vl_new = "-fps_mode" in v.run_quiet(["ffmpeg", "-hide_banner", "-h", "long"]).stdout
player = None


def player_x():
    return min(1400, v.screen_size()[0] - 340)


def start_player():
    """Un vídeo con un destello y un pitido a la vez cada segundo, arriba a la derecha."""
    global player
    clip = "/tmp/destellos.mkv"
    if not os.path.exists(clip):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "color=white:s=320x240:r=60:d=60,format=yuv420p",
                        "-f", "lavfi", "-i", "sine=1000:r=48000:d=60",
                        "-vf", "drawbox=t=fill:color=black:enable='gte(mod(t,1),0.15)'",
                        "-af", "volume='if(lt(mod(t,1),0.15),1,0)':eval=frame,asetnsamples=480",
                        "-c:v", "libx264" if "libx264" in v.run_quiet(["ffmpeg", "-hide_banner", "-encoders"]).stdout
                        else "mpeg4", "-c:a", "pcm_s16le", clip], check=True)
    player = subprocess.Popen(["ffplay", "-loglevel", "error", "-left", str(player_x()), "-top", "50",
                               "-noborder", "-window_title", "destellos", clip],
                              stdout=subprocess.DEVNULL)


app = v.App()
r = app.root


def on_error(*exc):
    traceback.print_exception(*exc)
    check("sin errores en la interfaz", False)


r.report_callback_exception = on_error


def flow():
    """Pasos de la prueba; cada yield es una espera en ms."""
    t = time.time()
    while app.rec_btn.state == "busy" and time.time() - t < 60:
        yield 200
    print(v.DIAG_FILE.read_text("utf-8"), flush=True)
    check("hay codificador", bool(app.cfg.get("method")), str(app.cfg.get("methods_ok")))
    print("Fuente:", v.FONT, "| escala", app.S, "| ventana", r.winfo_width(), "x", r.winfo_height())
    app.out_var.set(str(OUT))
    app.sound_var.set(True)
    app.sys_var.set(True)
    if not vl.WAYLAND:
        for n in app.tabs.pages:
            app.tabs.select(n)
            r.update()
            yield 300
            l, t0, w, h = r.winfo_rootx(), r.winfo_rooty(), r.winfo_width(), r.winfo_height()
            v._grab_gdi((l, t0, l + w, t0 + h)).save(OUT / f"ventana_{n.replace(' ', '_')}.png")
        app.tabs.select("Grabar")

    wins = [] if vl.WAYLAND else v.list_windows()
    print("Ventanas:", wins)
    gears = next((h for h, t1, _e in wins if "gears" in t1), None)
    modes = ["Pantalla"] if vl.WAYLAND else ["Pantalla", "Ventana", "Región", "Juego"]
    if not vl.WAYLAND:
        check("detecta la ventana del juego", gears is not None)
        app.cfg["region"] = [101, 101, 742, 503]
        app.refresh_windows()
        app.win_var.set(next(v.window_label(t1, e) for h, t1, e in app.windows if h == gears))
    start_player()
    yield 2500
    for mode in modes:
        app.mode_var.set(mode)
        app.last_fg = gears
        app.toggle()
        t = time.time()
        while app.recorder is None and time.time() - t < 25:
            yield 100
        if app.recorder is None:
            check(mode, False, app.state_lbl.cget("text"))
            continue
        yield 2500
        if mode == "Pantalla":  # pausa y seguir: dos tramos en un vídeo
            app.toggle_pause()
            yield 1500
            app.toggle_pause()
            yield 2500
        app.toggle()
        rec = app.recorder
        t = time.time()
        while app.recorder and time.time() - t < 30:
            yield 100
        files = sorted(OUT.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        if not files or "Guardado" not in app.state_lbl.cget("text"):
            check(mode, False, app.state_lbl.cget("text") + "\n" + "\n".join(rec.logs[-15:]))
            continue
        d, size, vol, ymax, move, n = media(files[-1])
        want = 3.5 if mode == "Pantalla" else 1.7
        wrong = timing(files[-1])
        check(mode, d > want and vol > -60 and ymax > 60 and move > 0 and not wrong,
              (f"[{wrong}] " if wrong else "") +
              f"{d:.1f} s, {size}, {n} imágenes, volumen {vol} dB, brillo {ymax:.0f}, movimiento {move:.2f}")
        if mode == "Pantalla":
            diffs, nf, nb = sync(files[-1])
            check("sincronía", len(diffs) >= 2 and abs(sorted(diffs)[len(diffs) // 2]) < 0.12,
                  f"sonido respecto a la imagen {diffs} ({nf} destellos, {nb} pitidos)")
        if bad and bad[-1] == mode:
            print("   registro:", *rec.logs[-20:], sep="\n      ", flush=True)
        files[-1].rename(files[-1].with_name(f"{mode}.mp4"))
    check("no quedan archivos temporales", not [p for p in OUT.iterdir() if "(" in p.name],
          str([p.name for p in OUT.iterdir() if "(" in p.name]))

    app.mode_var.set("Pantalla")
    app.screenshot()
    t = time.time()
    while app._shooting and time.time() - t < 30:
        yield 100
    check("captura", bool(app.last_shot), app.shot_lbl.cget("text"))

    if not vl.WAYLAND:
        yield 300
        clip = subprocess.run(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
                              capture_output=True, text=True).stdout
        check("portapapeles", "image/png" in clip)
        subprocess.run(["xdotool", "key", "F9"])
        yield 2500
        check("F9 empieza", app.recorder is not None)
        subprocess.run(["xdotool", "key", "F9"])
        yield 4000
        check("F9 para", app.recorder is None, app.state_lbl.cget("text"))
        # cambiar una tecla desde la pestaña «Teclas»
        app.tabs.select("Teclas")
        app.ask_key("record")
        yield 500
        subprocess.run(["xdotool", "key", "ctrl+shift+F7"])
        yield 1000
        check("elegir tecla", app.cfg["keys"]["record"] == "Ctrl+Shift+F7" and not app.hotkey.failed,
              f"{app.cfg['keys']} {app.key_msg.cget('text')}")
        subprocess.run(["xdotool", "key", "F9"])
        yield 1000
        check("la tecla anterior queda libre", app.recorder is None and app.rec_btn.state == "idle")
        subprocess.run(["xdotool", "key", "ctrl+shift+F7"])
        yield 2500
        check("la tecla nueva empieza", app.recorder is not None)
        subprocess.run(["xdotool", "key", "ctrl+shift+F7"])
        yield 4000
        check("la tecla nueva para", app.recorder is None, app.state_lbl.cget("text"))
        app.reset_keys()
        yield 500
    # diseños de colores
    app.tabs.select("Colores")
    app.pick_theme("Claro")
    yield 500
    check("tema claro", str(app.root.cget("bg")) == v.BG == "#eef3f4", str(app.root.cget("bg")))
    app.pick_theme(v.DEFAULT_THEME)
    yield 300
    player.kill()  # a partir de aquí, la pantalla se queda casi quieta
    # órdenes desde fuera, como un atajo del escritorio
    cmd = [sys.executable, os.path.join(sys.argv[1], "victus_record.py"), "--grabar"]
    subprocess.run(cmd, timeout=20)
    yield 5000
    check("--grabar empieza", app.recorder is not None, app.state_lbl.cget("text"))
    subprocess.run(cmd, timeout=20)
    yield 5000
    check("--grabar para", app.recorder is None, app.state_lbl.cget("text"))
    last = max(OUT.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
    ends = [x for x in timing(last).split("; ") if x and "sonido" not in x]  # ya no suena nada: solo la imagen
    check("pantalla quieta", not ends and media(last)[0] > 3, f"{media(last)[0]:.1f} s {ends}")

    app.open_library()
    yield 3000
    lib = app.library
    check("lista de grabaciones", len(lib.files) >= 2, str([p.name for p in lib.files]))
    if not vl.WAYLAND:
        l, t0 = lib.winfo_rootx(), lib.winfo_rooty()
        v._grab_gdi((l, t0, l + lib.winfo_width(), t0 + lib.winfo_height())).save(OUT / "lista.png")
    victim = lib.files[0]
    try:
        v.to_recycle_bin(victim)
        check("papelera", not victim.exists())
    except OSError as e:
        check("papelera", False, str(e))
    lib.destroy()


steps = flow()


def step():
    try:
        r.after(next(steps), step)
    except StopIteration:
        app.quit_app()
    except Exception:
        traceback.print_exc()
        check("la prueba termina", False)
        app.quit_app()


assert not v.already_running()
import threading  # noqa: E402
threading.Thread(target=vl._serve, args=(app,), daemon=True).start()
r.after(500, step)
app.run()
print("\nRESULTADO:", "todo bien" if not bad else "fallos: " + ", ".join(bad))
sys.exit(bool(bad))
