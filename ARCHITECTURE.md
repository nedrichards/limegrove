# Architecture

Limegrove uses Python, PyGObject, GTK4 and libadwaita. The BBC transport, catalogue and selector logic run without GTK, allowing fixtures and a headless diagnostic to exercise the same service entry points as the window. The GTK interface owns navigation and queues network requests off the main thread. SQLite holds saved programmes and per-episode progress. CDN stream addresses are session data.

## HTTP boundaries

The Python transport closes redirect responses without reading their bodies and validates each destination before connecting. It permits up to five redirects for ordinary requests, including top-level CDN changes. Artwork stays on the approved image origin and diagnostic HLS variants stay on the effective master's origin. Initialization requests and the separate, fixed-host UHD client certificate connection reject redirects.

Each Python fetch shares an eight-second budget across redirects, retries and reads, including headers and chunk framing. Workers with a cancellation event recheck it at least every 250 ms while waiting for HTTP data. System DNS resolution, connection setup and TLS handshakes can still delay cancellation. External caption downloads use the parser's 1 MiB limit.

GStreamer fetches playback media independently. In a GNOME 51 SDK test, two HTTP servers on different loopback ports redirected a master playlist from the first server to the second, then a child playlist back to the first. Both redirects were followed and the generated three-second HLS clip played to completion. This test covered HTTP loopback traffic only.

## Browsing and playback requests

Search recognises BBC links locally. Only the programme identifier and route are used to look up a supported link. Unsupported links produce a local message. Ordinary titles still go to BBC search.

Catalogue grids request artwork around the viewport and release pictures when hidden. The shared cache can supply images again on return. Episode lists and the full Continue Watching list add rows in batches of ten inside the page's scroller. Home shows the three most recent unfinished episodes. **Forget Progress** removes the displayed checkpoint and leaves Saved intact. Undo restores the original ordering unless playback has already written a replacement. Stop playback before forgetting the open episode.

Two workers resolve playback independently of catalogue requests. A new selection cancels queued work, signals running requests to stop and invalidates callbacks from the old selection. A separate worker fetches captions after the playable stream has been handed to GStreamer. GTK applies a result only if that request is still active. Automatic expiry recovery, UHD fallback and autoplay leave the current navigation page in place. The background bar can reopen the player after a failure.

## Playback decision

The integrated player uses **GStreamer playbin3 and gtk4paintablesink**. Playbin3 pairs adaptive HLS and DASH demuxing with stream collections for track selection, and exposes a pipeline bus for buffering, seek completion and failures. GstPlay also wraps playbin3, but the first implementation uses the pipeline directly to inspect decoder and sink caps and handle stream selection. [GstPlay](https://gstreamer.freedesktop.org/documentation/play/gstplay.html) [playbin3](https://gstreamer.freedesktop.org/documentation/playback/playbin3.html)

The GTK paintable sink supports GL textures and DMA-BUF when built with the relevant features. Hardware decode depends on the GStreamer VA elements, an accessible render device, the installed driver and support for the stream profile. A GStreamer caps report can establish the decoded format. The Intel decode test verifies negotiated HEVC Main 10 and BT.2020/HLG caps. Correct SDR mapping, end-to-end zero-copy and physical Wayland HDR each need separate validation on a suitable desktop. [gtk4paintablesink](https://gstreamer.freedesktop.org/documentation/gtk4/index.html) [vah265dec](https://gstreamer.freedesktop.org/documentation/va/vah265dec.html)

Fullscreen places the picture inside `Gtk.GraphicsOffload` and keeps the controls in `Adw.ToolbarView`'s separate bottom bar. Pointer motion, tap and keyboard activity reveal the bar. Hovering over controls or opening a playback popover holds the bar and pointer visible. The bar hides after one second of pointer inactivity or three seconds after using the controls with the keyboard. If a control has focus when the bar hides, focus goes to the video so playback shortcuts work. Tab or Shift+Tab returns to the last available control. In windowed mode, the pointer hides after one second over the picture and the controls stay visible. The opacity transition applies only to the control bar. The picture extends behind the bar in fullscreen and can use graphics offload once the controls hide, subject to platform and format support. [GTK graphics offload](https://docs.gtk.org/gtk4/class.GraphicsOffload.html) [Adw toolbar reveal](https://gnome.pages.gitlab.gnome.org/libadwaita/doc/main/class.ToolbarView.html)

Standalone **mpv** via the headless diagnostic provides a second playback route for authorized clear media. `gpu-next` uses libplacebo for color management and tone mapping and can provide Wayland output color-space hints. libmpv embedding would require a separate graphics and color management integration, while the standalone window can use mpv's own Wayland output path directly. Integrated GStreamer and standalone mpv must be tested side by side before claiming equivalent results. [mpv manual](https://mpv.io/manual/stable/)

The backend exposes commands for play, pause, resume, seek, volume and track selection and emits a playback status independent of the catalogue model. The same interface can support a different engine if the HDR tests expose an implementation gap.

Adaptive HLS uses the demuxer's measured download bandwidth. On a local two-rendition stream, the installed Flatpak switched from 256×144 to 960×540 and back when the server limited delivery to 800 kbit/s. Playback stayed in the same pipeline. The GNOME SDK regression checks segment requests on both sides of the throttle, advancing playback position and fresh sink frame counts at the changed resolutions. [GStreamer HLS demuxer](https://gstreamer.freedesktop.org/documentation/adaptivedemux2/hlsdemux2.html)

An equivalent DASH test uses two HEVC Main 10 BT.2020/HLG renditions at 25 fps. The installed Flatpak decoded 320×180, rose to 1280×720 and returned to 320×180 when throttled. In the isolated Intel Wayland run, `vah265dec` and the Vulkan SDR filter stayed active at both resolutions. GTK received AB24 DMA-BUF. The report kept the first 320×180 initialization and the 1280×720 manifest ceiling separate from each decoded resolution. [GStreamer DASH demuxer](https://gstreamer.freedesktop.org/documentation/adaptivedemux2/dashdemux2.html)

Live audio tracks can share an English language tag. The player distinguishes Main Stereo and Audio Description Stereo using BBC HLS rendition names or DASH role and accessibility descriptors tied to GStreamer track IDs. Both tracks stay selectable. When the stream metadata supplies only a shared language, the menu numbers the entries.

Desktop media controls use MPRIS under Flatpak’s default app-scoped session-bus policy. An external D-Bus client on a private session bus verified that the installed app paused a playing HLS clip, held its position, sought in both directions and resumed playback. It also observed `Seeked` and the final `Stopped` status. [Flatpak session-bus policy](https://docs.flatpak.org/en/latest/sandbox-permissions.html#d-bus-access)

The player asks GTK to inhibit idle while playback is active and releases the request on pause, stop or error. On isolated Mutter 51.1, the installed Flatpak playing a local HLS clip created Wayland inhibitors on play and resume, and destroyed them on pause and stop. Mutter forwarded both transitions to the test ScreenSaver service, which ended with no active inhibitors. [GTK idle inhibition](https://docs.gtk.org/gtk4/method.Application.inhibit.html)

The engine retains the last successful position and duration independently for each attempt. For on-demand playback, an end-of-stream message with an unknown duration, an unsettled seek or no confirmed position triggers recovery. Completion requires a settled position within two seconds of the known end. Live playback does not require a duration.

Pausing removes the periodic status timer. Bus messages continue to drive preroll, track selection and seek completion. While a seek is in flight the timeline follows the latest requested target. When the pipeline settles, the engine issues only the last outstanding target. MPRIS reports the observed position after the final seek. The state worker skips an identical checkpoint only after a successful write within the same attempt.

The player checkpoints on close and clears progress when an episode finishes. A retry uses the position for the current playback attempt, including zero for a restart that failed to open. On the installed Flatpak, a loopback HLS check closed the app at 1.319 seconds, reopened it, resumed at that position and decoded the next episode after the first ended. With autoplay disabled, completing playback in the background removed the episode from Continue Watching while Home stayed open.

## Packaging decision

Use Meson to install the Python package, command, desktop entry, icon and AppStream metadata. GNOME 51 supplies PyGObject, GTK, libadwaita, the GTK sink and the adaptive demuxers. The Flatpak uses Wayland, audio, network and render-device access. The upstream runtime selects the compatible codec and Intel VA extensions. The manifest uses the project checkout as its sole app source. The reproducible build uses exact SDK and Platform commits and a fixed export timestamp for both the app and its debug extension. [Reproducible Flatpak builds](README.md#reproducible-x86-64-flatpak-builds) · [Flatpak runtime extensions](https://docs.flatpak.org/en/latest/extension.html)

### SDR colour readback

An opt-in GTK readback sends four synthetic neutral BT.2020/HLG samples at 0%, 50%, 75% and 100% through GSK and downloads the result as 8-bit sRGB. On the GNOME 51 Wayland/Vulkan stack used for the hardware check, the output was `(0, 137, 255, 255)`. The transfer conversion changed the midtone, but the two brightest samples both saturated. Treat this as a reason to evaluate a separate highlight-preserving tone-mapping path before claiming SDR quality. This test covers GSK texture rendering and readback. The full video pipeline and compositor scanout require separate checks.

Run `GSK_RENDERER=vulkan LIMEGROVE_COLOUR_TESTS=1 python3 -m unittest discover -s tests -p test_colour.py -v` in the GNOME 51 SDK with Wayland and render-device access, using the same Flatpak invocation as the hardware decode check in the README.

A direct GDK download of the same HLG texture also gave `(0, 137, 255, 255)`. The saturation therefore reproduces without the Vulkan render step. Changing the GSK renderer alone is unlikely to resolve this readback case.

The GNOME 51 Intel stack also exposes the [GStreamer VA postprocessor's HDR tone-mapping switch](https://gstreamer.freedesktop.org/documentation/va/vapostproc.html#vapostproc:hdr-tone-mapping). For a synthetic HLG gradient, both switch settings negotiated BT.709 output and produced byte-identical 86,400-byte NV12 frames. Negotiated caps alone therefore give no evidence that this switch preserves HLG highlights on the tested stack.

Inside the GNOME 51 SDK with render-device access, compare the raw files with the following commands.

```sh
results=$(mktemp -d)
for enabled in false true; do
  gst-launch-1.0 -q videotestsrc pattern=gradient num-buffers=1 ! \
    video/x-raw,format=P010_10LE,width=320,height=180,colorimetry=bt2100-hlg ! \
    vapostproc hdr-tone-mapping="$enabled" ! video/x-raw,format=NV12,colorimetry=bt709 ! \
    filesink location="$results/$enabled"
done
cmp "$results/false" "$results/true"
```

The FFmpeg build in GNOME 51 provides a software reference through the `scale` filter's perceptual intent. A synthetic limited-range 10-bit BT.2020 HLG frame converted to 8-bit BT.709 produced luma code values `(16, 139, 234, 236)` with relative colorimetric intent and `(16, 115, 164, 234)` with perceptual intent. The two highest patches remained distinct with perceptual mapping. The same opt-in colour suite runs this comparison. It establishes a reference for highlight separation on the test pattern. Playback integration, throughput at 2160p50, and accuracy for real scenes remain open.

### 2160p50 throughput and mpv comparison

On the test machine, FFmpeg's perceptual software filter processed 100 uncompressed 3840×2160 HLG frames in 5.27 seconds, about 19fps. This benchmark used a generated solid-colour source and no decoder or presentation work. The tested software path is below the real-time 50fps requirement.

Standalone mpv 0.42.0, Flatpak commit `13baef0d642fdf97a1c8b542288453e27b2335ec29e54c5cb29c0a2df509b5bc`, used `gpu-next` and Intel VA-API P010 for a synthetic 2160p50 BT.2020/HLG clip. In a four-second, four-patch clip, an SDR window screenshot using `--target-prim=bt.709 --target-trc=bt.1886 --target-colorspace-hint=no` gave neutral RGB codes of `(0,124,231,255)` with clipping and `(0,125,207,255)` with BT.2390. BT.2390 gave the top two patches more separation. The BT.2390 run recorded six dropped frames around startup and screenshot capture, with no increase in its last three seconds. These short synthetic runs validate a GPU-backed comparison. They leave sustained performance, real-scene colour accuracy and physical HDR output unverified.

The mpv Flatpak also exited normally using the diagnostic's stdin playlist flags with local synthetic media. The native diagnostic can discover this installed player without adding host-launch access to the Limegrove sandbox.

On 21 November 2026, the native `inspect --play --sdr` route opened BBC One London and *Blue Planet III: Open Ocean* in mpv on an isolated Wayland display. A private IPC check reported 1280×720 at 50 fps with VA-API decoding and about 2.1 seconds of advancing playback in each short, muted sample. The diagnostic keeps the media URL in stdin. Its bounded manifest probes include both HLS and DASH when both are offered and the limit allows it. [mpv JSON IPC](https://mpv.io/manual/stable/#json-ipc)

The native diagnostic exposes the tested mpv target through `inspect --play --sdr`. Its default remains automatic output negotiation. The GNOME 51 GStreamer SDK's generic shader elements advertise only 8-bit RGBA (`glshader`) and BGRA (`vulkanshaderspv`) on their pads. An integrated filter should accept the decoded 10-bit input directly and apply the mapping before quantizing to SDR. A native GPU filter also needs an explicit way to select SDR versus HDR output and runtime verification that it preserves ordinary SDR playback.

The integrated hardware test now reports negotiated buffer types at the decoder and at the GTK sink. On the GNOME 51 Intel Wayland stack, `vah265dec` delivered DMA-BUF and the GTK sink negotiated DMA-BUF with `P010:0x0100000000000002`. The synthetic 2160p50 sample completed with zero reported drops through 7.87 seconds. An integrated tone mapper should accept this 10-bit, modifier-bearing input. Matching memory types at two pads do not prove buffer identity, scanout or physical HDR.

### Importing the Intel P010 surface

The GNOME 51 SDK's stock `vulkanupload` advertises system memory and Vulkan buffers at its sink pad. It has no DMA-BUF sink pad template. On Intel Wayland, a stock EGL pipeline could pass the observed `P010:0x0100000000000002` format into `glupload`. Its output negotiated `RGBA` with an external-OES texture target and dropped the HLG colourimetry field. A downstream `glcolorconvert` could negotiate `RGB10A2_LE`, but that later caps change provides no evidence of precision at import. Forcing a 2D P010 GL texture failed to link.

The Intel Iris Xe probe encodes six known 10-bit HLG patches, decodes the 3840×2160 frame with `vah265dec` and imports its P010 DMA-BUF directly. It uses the exported plane offsets and strides and waits for the producer's DMA-BUF fence. A compute shader samples luma and interleaved Cb/Cr from separate plane views.

| Source Y / Cb / Cr | Vulkan readback Y / Cb / Cr | SDR RGB |
| --- | --- | --- |
| 64 / 512 / 512 | 64 / 513 / 512 | 0 / 0 / 0 |
| 350 / 440 / 600 | 350 / 440 / 600 | 145 / 66 / 38 |
| 502 / 512 / 512 | 502 / 512 / 512 | 130 / 130 / 130 |
| 660 / 596 / 412 | 659 / 594 / 413 | 128 / 211 / 255 |
| 721 / 512 / 512 | 720 / 512 / 512 | 214 / 215 / 214 |
| 940 / 512 / 512 | 939 / 512 / 512 | 255 / 255 / 255 |

The shader writes directly into a 3840×2160 RGBA8 Vulkan storage image. The luminance curve follows the display-light approach in ITU-R BT.2446-1 §5.2. It uses a 291 cd/m² HLG peak, system gamma 1.03 and a unity-slope transition to logarithmic compression at 55 cd/m². The shader scales linear RGB to preserve chromaticity through highlight compression, then applies BT.709 gamut compression and sRGB encoding for GTK. The probe checks neutral 50% and 75% HLG at 130 and 215 sRGB codes with a three-code tolerance. The previous shoulder yielded about 185 and 234. The probe writes six patch samples and the chroma edge samples to host-visible memory. [ITU-R BT.2446-1](https://www.itu.int/dms_pub/itu-r/opb/rep/R-REP-BT.2446-1-2021-PDF-E.pdf)

The sequence check encodes the fixture before starting the timer. It alternates between two patch layouts, verifies 20 ms presentation-timestamp intervals and checks the patches on every frame. The sequence reuses the compute pipeline, command buffer, fence and sample buffer. The decode and compute measurement uses a low-complexity fixture.

With a PNG output path, the SDR storage image is exported as an ABGR8888 DMA-BUF. GDK imports each buffer and GSK renders it offscreen at 640×360. The probe prefers Intel Y tiling when both Vulkan and GDK support it and otherwise tries linear output. The downloaded image matched all six GPU patches within two 8-bit codes. The probe allocates a fresh export image for each presented frame and the timing includes the final download and PNG save. [GDK DMA-BUF texture builder](https://docs.gtk.org/gdk4/class.DmabufTextureBuilder.html) · [Vulkan DRM modifier extension](https://docs.vulkan.org/refpages/latest/refpages/source/VK_EXT_image_drm_format_modifier.html)

Run the import and shader check inside the GNOME 51 SDK with render-device access.

```sh
probe_dir=$(mktemp -d)
glslc native/hlg.comp -o "$probe_dir/read.spv"
cc -std=c11 -Wall -Wextra -Werror tests/vulkan_dmabuf_probe.c \
  $(pkg-config --cflags --libs gtk4 vulkan gstreamer-app-1.0 gstreamer-allocators-1.0 gstreamer-video-1.0) \
  -o "$probe_dir/probe"
"$probe_dir/probe" "$probe_dir/read.spv" - 300
GSK_RENDERER=vulkan "$probe_dir/probe" "$probe_dir/read.spv" "$probe_dir/sdr.png" 300
```

### Integrated SDR filter

The `limegrovehlgtonemap` element uses the same shader through playbin3's video filter property. It converts progressive limited-range BT.2020 HLG on the tested Intel P010 DMA-BUF layout and advertises sRGB on the returned AB24 DMA-BUF. Other formats retain their caps. It forwards the original timestamps, crop and subtitle overlay metadata with a new one-plane layout. The input buffer stays referenced until Vulkan finishes reading it. The returned file descriptor keeps the output memory alive until the downstream buffer is released. [GStreamer video filters](https://gstreamer.freedesktop.org/documentation/playback/playbin3.html#playbin3:video-filter) · [Vulkan external memory file descriptors](https://docs.vulkan.org/refpages/latest/refpages/source/vkGetMemoryFdKHR.html)

The shader reconstructs chroma at each luma sample when the stream signals its chroma siting and Vulkan advertises linear sampling for the chroma plane's view format and modifier. If decoded caps omit `chroma-site`, the filter can recover the site from agreeing SPS records in the original `hvc1` decoder configuration. Missing, unsupported or conflicting siting uses nearest sampling. The 300-frame GPU probe checks horizontal and vertical edges for all six HEVC siting values and the nearest fallback. The installed player check also verified centred, horizontally cosited and untagged HEVC through Intel VA decoding and the Vulkan filter. [ITU-T H.273 §8.7](https://www.itu.int/rec/T-REC-H.273) · [GStreamer H.265 parser](https://gstreamer.freedesktop.org/documentation/codecparsers/gsth265parser.html) · [Vulkan image view format features](https://docs.vulkan.org/spec/latest/chapters/resources.html#resources-image-view-format-features)

The playback preferences store the SDR conversion choice in SQLite. Conversion is enabled when no choice has been saved. The player reads the choice when it starts a stream. The one-launch environment override can also enable the filter. Playback diagnostics identify active conversion from negotiated caps and label the dropped-frame count as the GTK sink's count.

GStreamer handles embedded subtitles. The HLS media test serves two WebVTT renditions with the same language tag and verifies that the menu distinguishes them by name and that the overlay receives both tracks' cues. After a rendition switch, HLS can render the whole video without emitting a pipeline end-of-stream message. The player also completes such on-demand streams once the playback position and the end timestamp of the GTK sink's last video sample both reach the known duration and frame activity has stopped for a second. [HLS rendition IDs](https://github.com/GStreamer/gstreamer/blob/1.28.6/subprojects/gst-plugins-good/ext/adaptivedemux2/hls/gsthlsdemux.c#L470-L508) · [GStreamer last sink sample](https://gstreamer.freedesktop.org/documentation/base/gstbasesink.html#GstBaseSink:last-sample)

An installed HLS check confirmed that frames arriving at the GTK sink carried overlay composition metadata during each enabled track. That metadata was absent on the frames sampled after Off took effect. An installed-player loopback check also switched between two DASH WebVTT tracks, each carried in one timeline-wide text resource. Both tracks delivered cues and the video reached EOS. Raw embedded DASH TTML exposed no selectable tracks in the installed runtime. In a fragmented `stpp` test, track names appeared and no cues reached the overlay. [GStreamer subtitle overlay factory selection](https://github.com/GStreamer/gstreamer/blob/1.28.6/subprojects/gst-plugins-base/gst/playback/gstsubtitleoverlay.c#L329-L353)

The caption worker parses external TTML and WebVTT as programme-relative cues. **Programme Captions** displays the text in a GTK strip above the video and outside `Gtk.GraphicsOffload`. The strip stays in place between cues and shows up to four lines so the playback controls fit within the window. A timer checks the playback position at cue boundaries and stops while paused, buffering, seeking, or switched off. This keeps external captions out of the video pipeline and avoids forcing video frames through the subtitle overlay.

In GNOME SDK 51 on Intel Iris Xe and Wayland, playbin3 decoded an eight-second 3840×2160 HEVC Main 10 fixture at 50 fps. With the filter active, the decoder output remained HLG P010 DMA-BUF and gtk4paintablesink received AB24 DMA-BUF with zero reported drops. An AVC HLS fixture still played with seeking, pausing and TTML captions. With Vulkan driver discovery disabled, the HLG fixture completed after one filter-error retry on the ordinary path. Real-scene colour matching and physical HDR output require separate checks. [BBC UHD playback evidence](UHD_FEASIBILITY.md#honey-series-1-episode-1)

The installed Flatpak also played a 67-second stream-copy excerpt starting near 60 seconds into the IEC broadcast test clip. FFprobe verified 3840×2160 HEVC Main 10 at 50 fps with BT.2020, HLG and AAC audio. With the revised curve, the player advanced 60.31 seconds over 60.28 seconds of observation. All sampled player states showed the Vulkan filter active. The GTK sink counted 2,973 rendered frames and zero drops at the sink. The prior curve counted 3,008 rendered frames on a separate run. These counters leave upstream frame loss and physical presentation unmeasured. [IEC 62087-2 source test clip](https://assets.iec.ch/public/tc100/IEC_Broadcast_UHD_50p_HLG_HEVC_AAC_v1-0.MP4) · [IEC clip specifications](https://assets.iec.ch/public/tc100/IEC62087-2_2023-ED2_Test-Clip-Details_r8.pdf)

A separate run of the excerpt verified the player's timed diagnostic sample on an isolated GTK display. The installed Flatpak reported 2,998 rendered and zero dropped frames at the sink over 60.011 seconds of observed 3840×2160 HEVC Main 10, 50 fps BT.2020/HLG. Intel `vah265dec` and Vulkan SDR tone mapping were active, with AB24 DMA-BUF at the sink. Pausing preserved the completed sample. [IEC 62087-2 source test clip](https://assets.iec.ch/public/tc100/IEC_Broadcast_UHD_50p_HLG_HEVC_AAC_v1-0.MP4)

The diagnostic also compares elapsed time and the advance of the observed video timestamps at the GTK sink. In a 1070×680 window on isolated Mutter, the installed Flatpak played a generated 2160p50 HLG clip with Intel VA and Vulkan SDR conversion. The timestamps advanced 60.220 seconds in 60.227 seconds of observation. The sink counted 3,011 rendered frames and zero drops, or 49.99 rendered frames per second. The sample and the displayed counters survived the pause transition even though GStreamer reset its counters. [GStreamer BaseSink pause transition](https://github.com/GStreamer/gstreamer/blob/1.28.6/subprojects/gstreamer/libs/gst/base/gstbasesink.c#L5455-L5458)

At the excerpt's 16-second frame, the median 8-bit luma code was 77.6 with the previous Vulkan curve and 47.1 with the revised curve. The mpv 0.42.0 window capture at the same timestamp gave 64.5 using `gpu-next`, BT.2390, BT.709 primaries, an sRGB transfer and a 100 cd/m² target.

A matched patch comparison fed both installed Flatpaks the same generated 3840×2160 HEVC Main 10 clip at 25 fps with limited-range BT.2020 HLG. Both used Intel VA-API. Limegrove's Vulkan filter delivered AB24 DMA-BUF to GTK. The 4×4 source grid began with neutral HLG percentages `0, 5, 10, 20, 35, 50, 60, 70, 75, 80, 90, 100`, then used colour patches with Y/Cb/Cr values `(350,440,600)`, `(660,596,412)`, `(500,646,790)` and `(580,192,448)`. The table shows medians over 21×21 pixels at patch centres from a 640×360 GSK sRGB readback and a 640×360 mpv window capture. The mpv reference used `gpu-next` with `--tone-mapping=bt.2390 --target-prim=bt.709 --target-trc=srgb --target-peak=100 --hdr-reference-white=100 --target-contrast=inf --target-colorspace-hint=no --hdr-compute-peak=no --gamut-mapping-mode=desaturate --no-config`.

| Input HLG level or decoded Y / Cb / Cr | Limegrove sRGB | mpv BT.2390 sRGB |
| --- | --- | --- |
| 0% | 0 / 0 / 0 | 0 / 0 / 0 |
| 10% | 22 / 23 / 22 | 27 / 27 / 27 |
| 20% | 51 / 52 / 51 | 67 / 67 / 67 |
| 50% | 130 / 130 / 130 | 162 / 162 / 162 |
| 75% | 214 / 215 / 214 | 223 / 223 / 223 |
| 90% | 241 / 242 / 241 | 249 / 249 / 249 |
| 100% | 255 / 255 / 255 | 255 / 255 / 255 |
| 349 / 445 / 596 | 141 / 67 / 41 | 175 / 86 / 53 |
| 661 / 591 / 416 | 123 / 211 / 255 | 52 / 197 / 243 |

Both paths kept the twelve neutral levels distinct. The largest neutral difference was 32 codes at 50% HLG. Limegrove applies the BT.2446 Method B display-light bridge at 291 cd/m² and writes sRGB for GTK. Libplacebo defaults untagged HLG to a 1,000 cd/m² source peak and applies a different shoulder and gamut reduction. These captures compare renderer output codes for one source. Physical display luminance and perceptual equivalence remain unverified. The Vulkan readback regression checks each RGB component of both colour patches as well as the neutral references. [ITU-R BT.2446-1](https://www.itu.int/dms_pub/itu-r/opb/rep/R-REP-BT.2446-1-2021-PDF-E.pdf) · [mpv renderer options](https://mpv.io/manual/stable/#video-output-drivers) · [libplacebo HLG defaults](https://github.com/haasn/libplacebo/blob/v7.387.0/src/colorspace.c)

### Wayland output verification

On the development machine, GNOME 51.1 reports the built-in display in default colour mode and advertises only default and native SDR modes. Wayland colour management reported BT.709 primaries, gamma 2.2 and 80 cd/m² reference white for the active output. GTK 4.24.1 skips binding the colour-management protocol at ordinary startup. A native HDR test still needs to verify the application's submitted surface description and physical output on an HDR-capable display. [Mutter DisplayConfig](https://gitlab.gnome.org/GNOME/mutter/-/blob/main/data/dbus-interfaces/org.gnome.Mutter.DisplayConfig.xml) · [Wayland colour management](https://wayland.freedesktop.org/docs/book/Color.html) · [GTK 4.24.1 Wayland backend](https://github.com/GNOME/gtk/blob/4.24.1/gdk/wayland/gdkdisplay-wayland.c)

In a Wayland trace of the installed Flatpak playing the IEC 2160p50 HLG clip with **Tone Map HLG to SDR** enabled, Intel VA decoded P010 HLG and the GTK sink received sRGB AB24. GTK composited the video into AR24 window buffers and Mutter returned 134 presentation events during the three-second sample. In a separate diagnostic run with the filter off and GTK's experimental colour management enabled, Mutter advertised PQ and omitted HLG. GTK tagged the composited window as BT.709 with gamma 2.2. Both paths yielded SDR on this setup. [IEC test clip](https://assets.iec.ch/public/tc100/IEC_Broadcast_UHD_50p_HLG_HEVC_AAC_v1-0.MP4) · [Wayland presentation feedback](https://wayland.app/protocols/presentation-time)

A separate comparison used the installed player, a generated 2160p50 HLG clip, Intel Iris Xe, GTK's Vulkan renderer, and an isolated Mutter 51.1 virtual output at 1920×1080 and 60 Hz. GDK 4.24 recorded compositor-confirmed top-level surface updates from about 2 to 10 seconds into the clip. Across two runs per condition, Vulkan SDR conversion produced 50.8–51.0 updates per second in the 1070×680 window and 50.0–50.6 fullscreen. The P010 path with conversion disabled produced 5.7–6.0 updates per second across both modes. After conversion became the default, a retest with no override or saved preference produced 46.3 updates per second windowed and 44.6 fullscreen. The GStreamer sink recorded about 50 rendered video frames per second and zero drops throughout. A separate trace confirmed `wp_presentation` feedback and reported that clipping prevented GTK graphics offload in the windowed run. These are virtual-output surface update rates. Physical scanout and the windowed versus fullscreen difference on the physical display require separate confirmation. [GDK frame results](https://docs.gtk.org/gdk4/enum.FrameResult.html) · [GTK graphics offload](https://docs.gtk.org/gtk4/class.GraphicsOffload.html)

**Copy Video Diagnostics** includes the GTK window's frame-clock rate when GTK supplies presentation timing. The player reads recent timing history during its existing status updates and excludes cycles with no visual change. It revisits pending feedback, discards samples with missing history, and freezes the result on pause. Fullscreen and picture size changes start a fresh window sample. GTK can estimate presentation times from Wayland frame callbacks, popovers can share the window clock, and offloaded video may use a subsurface. The metric describes window updates during playback. [GDK frame results](https://docs.gtk.org/gdk4/enum.FrameResult.html) · [GTK Wayland frame timing](https://github.com/GNOME/gtk/blob/4.24.1/gdk/wayland/gdksurface-wayland.c#L288-L324) · [GTK popup frame clock](https://github.com/GNOME/gtk/blob/4.24.1/gdk/wayland/gdkpopup-wayland.c#L1032-L1043)

In a loopback test with a generated 2160p50 HLG clip and isolated Mutter, the installed player's clipboard reported 51.6 window updates per second windowed and 51.1 fullscreen with Vulkan SDR conversion. With conversion disabled it reported 5.6 windowed and 5.4 fullscreen. Each sample lasted about four seconds. The GTK sink recorded about 50 frames per second and zero drops in all four samples. Pausing preserved the sample, and switching to fullscreen reset it before playback resumed.

With no GTK renderer override, the installed Flatpak selected `GskVulkanRenderer` on Intel Iris Xe in both modes. Separate one-minute samples of a 70-second IEC 2160p50 HLG excerpt used the same isolated Mutter 51.1 output at 1920×1080 and 60 Hz. At 1120×730 windowed, GTK reported 51.82 window updates per second and the sink rendered 3,029 frames at 50.02 fps. At 1920×1080 fullscreen, GTK reported 51.64 window updates per second and the sink rendered 3,021 frames at 50.03 fps. Both samples used `vah265dec`, P010 DMA-BUF and Vulkan SDR conversion to AB24. The GTK sink reported zero drops. These samples describe window and sink activity on the virtual output. [IEC test clip](https://assets.iec.ch/public/tc100/IEC_Broadcast_UHD_50p_HLG_HEVC_AAC_v1-0.MP4) · [GTK renderer API](https://docs.gtk.org/gtk4/method.Native.get_renderer.html)

### Stalled stream recovery

The player treats 30 seconds without frames reaching the GTK sink as a failed stream while playback is requested. It measures activity from the sink's rendered and dropped counters. Buffering messages and decoder caps can arrive before any frames. Pausing suspends the deadline, while resuming and seeking start a new grace period. The player works through a bounded list of alternate streams and offers a manual retry once it runs out. It requests a fresh set of links once if a recorded expiry has passed before opening a stream or when playback fails. The refresh targets the same version or live channel and preserves the position and pause state. An access denial ends the attempt when the recorded expiry is absent or still in the future. [GStreamer buffering](https://gstreamer.freedesktop.org/documentation/application-development/advanced/buffering.html) · [GStreamer sink statistics](https://gstreamer.freedesktop.org/documentation/base/gstbasesink.html#gst_base_sink_get_stats)

When the demuxer supports it, HLS and DASH fragment retries use a short exponential delay with a two-second cap and the standard retry limit. This gives a short interruption time to clear within the active pipeline. GStreamer can emit end-of-stream when fragment retries are exhausted. For on-demand playback with a known duration, the player reads the final position before closing the pipeline. A gap of more than two seconds enters the existing recovery path at that position. Loopback tests cover a short HLS HTTP 503 burst and a persistent DASH fragment failure. [GStreamer adaptive retry properties](https://gstreamer.freedesktop.org/documentation/adaptivedemux2/GstAdaptiveDemux2.html#GstAdaptiveDemux2:retry-backoff-factor)

The installed player switched to a second loopback route after a persistent DASH HTTP 503 at 5.00 seconds into an eight-second clip. It saved the position and continued the same episode past that point. A separate test closed a DASH segment response halfway through its declared body after playback had started. The existing stall watchdog triggered a route switch, and playback resumed from the saved 32.40-second position in the same episode.

Explicit audio and subtitle choices are kept in memory while the same playback request retries. A replacement pipeline matches the choice against the new collection's track name or role and language. It requests only a unique match and keeps a named subtitle choice hidden until GStreamer confirms that track is active. A fresh playback request clears track identities and retains the viewer's captions on/off choice. The DASH regression reopens a programme at the previous position with different adaptation IDs and track order, selects the same audio-description track and receives the chosen Welsh cue. [GStreamer stream selection](https://gstreamer.freedesktop.org/documentation/additional/design/stream-selection.html)

An installed-player check selected both tracks through the GTK menus, forced a persistent HTTP 503, and verified that the alternate stream resumed at the saved 5.08-second position. The replacement selected the audio-description track and forwarded the Welsh cue with both tracks at different collection indices.

The public DVB live DASH sample reported 100% buffering and stayed at zero rendered frames on this stack. With the installed fix, the same source ended the failed attempt after 30.2 seconds. The offline live HLS fixture still resumed after a transient segment error. [DVB live test streams](https://live-linear.dvb.org/)

The GTK loopback test advances the expiry clock on the first CDN request and returns HTTP 403. Limegrove requests a fresh URL for the same version. A second 403 with a current deadline ends playback. The position and pause-state test verifies that recovery starts from the last observed position and skips expired alternatives.

After the authenticated UHD candidates are exhausted without a reported access denial, the player can request the standard streams for the same version once. It carries over the viewing position, pause state, track preferences and remaining expiry refresh. Expiry on that route stays on the standard selector. The player shows the received format and reports the failed UHD attempt in Copy Video Diagnostics. Offline tests cover the handoff, expiry on the standard route and terminal access denials.

## Keyboard and assistive technology

Catalogue cards use one focusable button per GTK FlowBox cell. The button exposes the programme and episode, with a separate Ultra HD description where applicable. The card artwork and visual text are presentational. The video area handles playback shortcuts when it has keyboard focus, and the controls use their native GTK interactions.

The window has a 360×360 logical-pixel minimum. On isolated Wayland, light and dark snapshots at 360×360 and 1050×680 verified the Home navigation and player layout. At the minimum width the timeline shows the full elapsed and total time. The status line shows decoded resolution, HDR transfer and frame rate, plus any sink-reported drops. The tooltip and clipboard hold the detailed format. [Libadwaita breakpoints](https://gnome.pages.gitlab.gnome.org/libadwaita/doc/main/adaptive-layouts.html#breakpoints)

The GNOME 51 SDK checks card focus, arrow navigation and activation. An AT-SPI inspection under isolated Wayland and Mutter confirmed the focusable card name, selected audio and subtitle descriptions, timeline value text and the named volume popover controls. [GTK accessibility guidance](https://docs.gtk.org/gtk4/section-accessibility.html)
