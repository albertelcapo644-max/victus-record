#!/bin/sh
# Escritorio X11 virtual con sonido, y dentro la prueba. Uso: prueba_x11.sh <programa> <resultados>
export DISPLAY=:77 XDG_SESSION_TYPE=x11
unset WAYLAND_DISPLAY
Xvfb :77 -screen 0 1920x1080x24 >/dev/null 2>&1 &
sleep 2
openbox >/dev/null 2>&1 &
if command -v pulseaudio >/dev/null; then
    pulseaudio --start --exit-idle-time=-1 2>/dev/null
else
    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/run-$(id -u)}"
    mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
    pipewire >/dev/null 2>&1 &
    sleep 1
    wireplumber >/dev/null 2>&1 &
    pipewire-pulse >/dev/null 2>&1 &
    sleep 1
fi
sleep 1
pactl load-module module-null-sink sink_name=prueba >/dev/null
pactl set-default-sink prueba
ffmpeg -loglevel error -y -f lavfi -i sine=440:d=120 /tmp/tono.wav
paplay /tmp/tono.wav &
xsetroot -solid '#335577'
glxgears -geometry 640x480+1200+500 >/dev/null 2>&1 &
sleep 3
timeout 180 python3 "$(dirname "$0")/prueba.py" "$1" "$2"
code=$?
if [ $code != 0 ]; then  # datos del sonido para encontrar el fallo
    pactl info | grep -i "server\|default"
    pactl list short sources; pactl list short sink-inputs
    timeout 20 ffmpeg -hide_banner -nostats -y -f pulse -i prueba.monitor -t 2 -c:a aac /tmp/directo.mka 2>&1 | tail -12
fi
exit $code
