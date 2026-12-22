#!/bin/sh
# Escritorio Wayland (Sway) virtual con PipeWire y el portal de compartir pantalla.
# Uso: dbus-run-session -- prueba_wayland.sh <programa> <resultados>
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/run-$(id -u)}" XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=sway
mkdir -p "$XDG_RUNTIME_DIR" "$HOME/.config/xdg-desktop-portal-wlr" "$HOME/.config/xdg-desktop-portal"
chmod 700 "$XDG_RUNTIME_DIR"
printf '[screencast]\nchooser_type=none\noutput_name=HEADLESS-1\nmax_fps=60\n' > "$HOME/.config/xdg-desktop-portal-wlr/config"
printf '[preferred]\ndefault=wlr;gtk\n' > "$HOME/.config/xdg-desktop-portal/portals.conf"
cp "$HOME/.config/xdg-desktop-portal/portals.conf" "$HOME/.config/xdg-desktop-portal/sway-portals.conf"
printf 'output HEADLESS-1 resolution 1920x1080\noutput * bg #335577 solid_color\nxwayland force\nfor_window [title=".*"] floating enable\nfor_window [title="destellos"] move absolute position 1400 50\n' > /tmp/sway.conf
export WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman
cp "$(command -v sway)" /tmp/sway-prueba  # sin permisos especiales, que Docker no admite
/tmp/sway-prueba -c /tmp/sway.conf >/tmp/sway.log 2>&1 &
sleep 3
WAYLAND_DISPLAY=$(ls "$XDG_RUNTIME_DIR" | grep -E '^wayland-[0-9]+$' | head -1)
export WAYLAND_DISPLAY DISPLAY=:0
pipewire >/tmp/pipewire.log 2>&1 &
sleep 1
wireplumber >/tmp/wireplumber.log 2>&1 &
pipewire-pulse >/tmp/pulse.log 2>&1 &
sleep 2
pactl load-module module-null-sink sink_name=prueba >/dev/null
pactl set-default-sink prueba
dbus-update-activation-environment WAYLAND_DISPLAY DISPLAY XDG_CURRENT_DESKTOP XDG_SESSION_TYPE XDG_RUNTIME_DIR
portal=$(ls /usr/libexec/xdg-desktop-portal-wlr /usr/lib/xdg-desktop-portal-wlr 2>/dev/null | head -1)
"$portal" -l INFO >/tmp/portal-wlr.log 2>&1 &
sleep 1
"$(dirname "$portal")/xdg-desktop-portal" -v >/tmp/portal.log 2>&1 &
sleep 2
# permiso de capturas ya dado: en un escritorio real lo pregunta el sistema la primera vez
gdbus call --session --dest org.freedesktop.impl.portal.PermissionStore --object-path /org/freedesktop/impl/portal/PermissionStore \
    --method org.freedesktop.impl.portal.PermissionStore.SetPermission screenshot true screenshot "" "['yes']"
timeout 100 python3 "$(dirname "$0")/medir_wayland.py" "$1"
timeout 180 python3 "$(dirname "$0")/prueba.py" "$1" "$2"
code=$?
if [ $code != 0 ]; then
    tail -n 25 /tmp/sway.log /tmp/portal-wlr.log /tmp/portal.log /tmp/wireplumber.log /tmp/pipewire.log "$HOME/.cache/victus-record/gstreamer.log"
fi
exit $code
