#!/bin/sh
# Crea el .deb y el .tar.gz de Linux en linux/salida (se ejecuta en Linux).
set -eu
cd "$(dirname "$0")/.."
version=$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' victus_record.py)
out=linux/salida
rm -rf linux/salida linux/build
mkdir -p "$out" linux/build

# ---- .deb
d=linux/build/deb
install -Dm644 -t "$d/usr/share/victus-record" victus_record.py victus_linux.py
install -Dm755 linux/victus-record "$d/usr/bin/victus-record"
install -Dm644 linux/victus-record.desktop "$d/usr/share/applications/victus-record.desktop"
install -Dm644 logo/victus-record-icono.svg "$d/usr/share/icons/hicolor/scalable/apps/victus-record.svg"
mkdir -p "$d/DEBIAN"
cat > "$d/DEBIAN/control" <<CONTROL
Package: victus-record
Version: $version
Architecture: all
Maintainer: Victus Record <albertelcapo644-max@users.noreply.github.com>
Homepage: https://github.com/albertelcapo644-max/victus-record
Section: video
Priority: optional
Depends: python3 (>= 3.9), python3-tk, python3-pil, python3-pil.imagetk, python3-xlib, python3-gi, ffmpeg, pulseaudio-utils, x11-xserver-utils, xdg-utils, gstreamer1.0-tools, gstreamer1.0-pipewire, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good
Recommends: xclip, wl-clipboard
Description: Grabador de pantalla
 Graba la pantalla, una ventana, una zona o un juego con el sonido del
 sistema y el microfono, usando la tarjeta grafica cuando es posible.
CONTROL
dpkg-deb --build --root-owner-group "$d" "$out/victus-record_${version}_all.deb"

# ---- .tar.gz
t="linux/build/victus-record-$version"
mkdir -p "$t"
cp victus_record.py victus_linux.py linux/instalar.sh linux/victus-record.desktop "$t/"
cp logo/victus-record-icono.svg "$t/victus-record.svg"
chmod +x "$t/instalar.sh"
tar -C linux/build --owner=0 --group=0 -czf "$out/victus-record-$version-linux.tar.gz" "victus-record-$version"
ls -l "$out"
