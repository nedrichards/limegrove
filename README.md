# Limegrove

Limegrove is a native GNOME client for browsing BBC iPlayer and playing live and on-demand television. It uses GTK4, libadwaita and GStreamer.

![Limegrove home screen showing top programs and continue watching](data/screenshot.png)

## Build and run

Install the GNOME 51 Platform and SDK from Flathub, then build and run the local Flatpak.

```sh
flatpak install --user flathub org.gnome.Platform//51 org.gnome.Sdk//51
flatpak-builder --user --disable-rofiles-fuse --force-clean --install build com.nedrichards.Limegrove.json
flatpak run --user com.nedrichards.Limegrove
```

For development outside the Flatpak, run `python3 -m limegrove` with Python 3.14 or later, GTK4, libadwaita, PyGObject and the GStreamer plugins from [ARCHITECTURE.md](ARCHITECTURE.md). Meson can also install the development build with `meson setup _build` and `meson install -C _build`.

## Intel hardware decode and Vulkan tone mapping

The system should be able to decode video in hardware and tone map the HLG HDR stream to SDR by default. A filter converts the supported Intel P010 DMA-BUF layout and passes ordinary SDR through. You can turn it off in **Preferences → Playback** to keep the original HLG input.

On a GNOME Wayland desktop with Intel VA-API video should be accelerated. There's a test suite for this, run the opt-in hardware decode check if you need.

```sh
flatpak run --user --socket=wayland --device=dri --filesystem="$PWD:ro" \
  --command=sh org.gnome.Sdk//51 -ec '
  cd "$1"
  export GIO_USE_PROXY_RESOLVER=dummy LIMEGROVE_MEDIA_TESTS=1 LIMEGROVE_REQUIRE_INTEL_VA=1
  python3 -m unittest discover -s tests -p test_media.py -k dash -v
' limegrove-tests "$PWD"
```


### Optional UHD client identity

Open **Preferences → BBC Ultra HD → Import…** and choose a PEM containing a client certificate and its matching unencrypted private key. A `.yaml` or `.yml` file can instead supply the same PEM as a base64 string in one top-level `certificate` field. The importer accepts inline strings and indented `|` or `>` blocks and uses only that field.
