# Victus Record

Grabador de pantalla para Windows y Linux que graba con la tarjeta gráfica, no con el procesador.

**[⬇ Descargar el instalador](../../releases/latest)** · Windows 10 (2004 o posterior) y Windows 11, 64 bits · [Linux](#linux)

## Funciones

- **Codificación por GPU**: NVIDIA NVENC, AMD AMF o Intel Quick Sync, elegido automáticamente. H.264 o H.265.
- **4 modos**: pantalla completa (o todas las pantallas), una ventana concreta, una región, o un juego (también a pantalla completa).
- **Audio del sistema y micrófono**, con volumen del micrófono ajustable mientras grabas.
- **Pausa** sin cortes: los tramos se unen en un único MP4.
- **Webcam** en una burbuja que colocas donde quieras.
- **Fuentes web** (Windows): chat, alertas o widgets encima de la grabación, con fondo transparente.
- **Mis grabaciones**: lista con miniaturas para ver, renombrar o borrar tus vídeos.
- **Capturas de pantalla** en PNG, copiadas al portapapeles.
- Graba primero en MKV y escribe a disco cada segundo: si el PC se cuelga, el vídeo se recupera al volver a abrir el programa.

| Atajo | Acción |
|---|---|
| F9 | Grabar / parar |
| F8 | Pausar / seguir |
| F10 | Captura de pantalla |

## Rendimiento

Grabando 10 s a 1920×1080 y 60 FPS en un portátil con Intel Core i7-8750H y GeForce GTX 1050:

| Codificador | CPU usada |
|---|---|
| Intel Quick Sync | ~0,8 núcleos |
| NVIDIA NVENC | ~0,1 núcleos |

## Instalación

Descarga `VictusRecord-Setup.exe` desde [Releases](../../releases/latest) y ábrelo. No necesita permisos de administrador.

Si Windows muestra «Windows protegió su PC», es porque el instalador no tiene firma digital: pulsa «Más información» y «Ejecutar de todas formas».

## Linux

La versión de Linux es una **beta**. Está probada en Ubuntu, Fedora y Arch con pruebas automáticas, pero no con gráficas, webcam ni micrófono reales. Si algo falla, abre un [issue](../../issues) con lo que salga en «Vídeo → Ver diagnóstico».

**Ubuntu, Debian y Mint:** descarga `VictusRecord-Linux.deb` de [Releases](../../releases/latest) e instálalo:

```bash
sudo apt install ./VictusRecord-Linux.deb
```

**Fedora, Arch y openSUSE:** descarga `VictusRecord-Linux.tar.gz`, descomprímelo y ejecuta `./instalar.sh` dentro de la carpeta. Pide `sudo` para instalar los programas que falten. Para desinstalar: `./instalar.sh --quitar`.

En Fedora, el FFmpeg que viene de serie no lleva x264. Victus Record usa otro codificador, pero la calidad mejora con el FFmpeg completo de [RPM Fusion](https://rpmfusion.org).

### Diferencias con Windows

- Codifica con NVIDIA (NVENC), con Intel o AMD (VA-API) o con el procesador.
- Todavía no hay fuentes web ni icono junto al reloj: al cerrar la ventana se cierra el programa.
- Los avisos flotantes no salen mientras grabas, porque aparecerían en el vídeo.

### Wayland

- El sistema te pregunta qué pantalla o ventana quieres compartir.
- El modo Región no está disponible.
- Los programas no pueden registrar atajos globales. Crea tú los atajos en los ajustes de teclado de tu escritorio, con estos comandos (Victus Record tiene que estar abierto):

| Atajo | Comando |
|---|---|
| F9 | `victus-record --grabar` |
| F8 | `victus-record --pausar` |
| F10 | `victus-record --capturar` |

## Ejecutar desde el código

Necesitas Python 3.12 y [FFmpeg 8.1](https://www.gyan.dev/ffmpeg/builds/) (con `gfxcapture`).

```powershell
pip install -r requirements.txt
python victus_record.py
```

- Pon `ffmpeg.exe` en el PATH, o en la carpeta `ffmpeg-nvenc\` junto al script.
- Las versiones de FFmpeg más nuevas que la 8.1 piden el driver NVIDIA 610 o superior. Las GTX 10 se quedan en el 580, así que con ellas usa FFmpeg 8.1.1 en `ffmpeg-nvenc\` para NVENC.

## Crear el instalador

Con PyInstaller e Inno Setup 6 instalados, y `ffmpeg-nvenc\ffmpeg.exe` en su sitio:

```powershell
powershell -ExecutionPolicy Bypass -File instalador\crear_instalador.ps1
```

El instalador queda en `instalador\salida\`.

## Página web

La página del producto está en [`docs/`](docs/) y se publica con GitHub Pages: https://albertelcapo644-max.github.io/victus-record/

## Licencias

El instalador incluye [FFmpeg](https://ffmpeg.org), distribuido bajo licencia GPL (el texto va en la carpeta `ffmpeg` del programa instalado).
