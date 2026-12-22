#!/bin/sh
# Escritorio X11 virtual con sonido, y dentro la prueba. Uso: prueba_x11.sh <programa> <resultados>
export DISPLAY=:77 XDG_SESSION_TYPE=x11
unset WAYLAND_DISPLAY
Xvfb :77 -screen 0 1920x1080x24 >/dev/null 2>&1 &
sleep 2
openbox >/dev/null 2>&1 &
pulseaudio --start --exit-idle-time=-1 2>/dev/null
sleep 1
pactl load-module module-null-sink sink_name=prueba >/dev/null
pactl set-default-sink prueba
ffmpeg -loglevel error -y -f lavfi -i sine=440:d=120 /tmp/tono.wav
paplay /tmp/tono.wav &
xsetroot -solid '#335577'
glxgears -geometry 640x480+1200+500 >/dev/null 2>&1 &
sleep 3
exec timeout 180 python3 "$(dirname "$0")/prueba.py" "$1" "$2"
