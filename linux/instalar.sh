#!/bin/sh
# Instala Victus Record para tu usuario, en ~/.local (para Ubuntu, Debian y Mint es mejor el .deb).
#   ./instalar.sh            instala, y pide sudo solo si faltan programas
#   ./instalar.sh --quitar   desinstala (no borra tus vídeos ni tus ajustes)
set -eu
cd "$(dirname "$0")"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
app="$data/victus-record"
bin="$HOME/.local/bin"
icon="$data/icons/hicolor/scalable/apps/victus-record.svg"
desktop="$data/applications/victus-record.desktop"

if [ "${1:-}" = "--quitar" ]; then
    rm -f "${app:?}/victus_record.py" "$app/victus_linux.py" "$bin/victus-record" "$icon" "$desktop"
    rm -rf "${app:?}/__pycache__"
    rmdir "$app" 2>/dev/null || true
    echo "Victus Record desinstalado."
    exit 0
fi

sudo=sudo
[ "$(id -u)" = 0 ] && sudo=
echo "Instalando los programas que necesita Victus Record…"
if command -v apt-get >/dev/null; then
    $sudo apt-get install -y python3 python3-tk python3-pil python3-pil.imagetk python3-xlib python3-gi \
        ffmpeg pulseaudio-utils x11-xserver-utils xclip wl-clipboard xdg-utils \
        gstreamer1.0-tools gstreamer1.0-pipewire gstreamer1.0-plugins-base gstreamer1.0-plugins-good
elif command -v dnf >/dev/null; then
    # el ffmpeg completo está en RPM Fusion; si no lo tienes, Fedora trae ffmpeg-free
    command -v ffmpeg >/dev/null || $sudo dnf install -y ffmpeg-free openh264
    $sudo dnf install -y python3 python3-tkinter python3-pillow python3-pillow-tk python3-xlib python3-gobject \
        pulseaudio-utils xrandr xclip wl-clipboard xdg-utils \
        gstreamer1 pipewire-gstreamer gstreamer1-plugins-base-tools gstreamer1-plugins-good
elif command -v pacman >/dev/null; then
    $sudo pacman -S --needed --noconfirm python tk python-pillow python-xlib python-gobject ffmpeg libpulse \
        xorg-xrandr xclip wl-clipboard xdg-utils gstreamer gst-plugin-pipewire gst-plugins-base gst-plugins-good
elif command -v zypper >/dev/null; then
    $sudo zypper install -y python3 python3-tk python3-Pillow python3-Pillow-tk python3-python-xlib \
        python3-gobject ffmpeg pulseaudio-utils xrandr xclip wl-clipboard xdg-utils \
        gstreamer gstreamer-plugin-pipewire gstreamer-plugins-base gstreamer-plugins-good
else
    echo "No reconozco tu distribución: instala a mano lo que indica el LÉEME." >&2
fi

mkdir -p "$app" "$bin" "$(dirname "$icon")" "$(dirname "$desktop")"
cp victus_record.py victus_linux.py "$app/"
printf '#!/bin/sh\nexec python3 "%s/victus_record.py" "$@"\n' "$app" > "$bin/victus-record"
chmod +x "$bin/victus-record"
cp victus-record.svg "$icon"
sed "s|^Exec=victus-record|Exec=$bin/victus-record|" victus-record.desktop > "$desktop"
echo "Listo. Busca «Victus Record» en el menú de aplicaciones, o ejecuta $bin/victus-record"
