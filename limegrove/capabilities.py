"""Inspect the GStreamer runtime and visible Linux render devices."""

import os
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402


@dataclass(frozen=True)
class VideoCapabilities:
    hls: bool
    dash: bool
    hevc_main10_va: bool
    hevc_software: bool
    render_nodes: int


def detect_video_capabilities():
    Gst.init(None)
    required = Gst.Caps.from_string("video/x-h265,profile=(string)main-10")
    va_decoders = Gst.ElementFactory.list_get_elements(
        Gst.ELEMENT_FACTORY_TYPE_DECODER | Gst.ELEMENT_FACTORY_TYPE_MEDIA_VIDEO, Gst.Rank.MARGINAL
    )
    hevc_main10_va = any(
        factory.get_name().startswith("vah265") and factory.can_sink_any_caps(required)
        for factory in va_decoders
    )
    return VideoCapabilities(
        hls=Gst.ElementFactory.find("hlsdemux2") is not None,
        dash=Gst.ElementFactory.find("dashdemux2") is not None,
        hevc_main10_va=hevc_main10_va,
        hevc_software=Gst.ElementFactory.find("avdec_h265") is not None,
        render_nodes=sum(
            os.access(node, os.R_OK | os.W_OK) for node in Path("/dev/dri").glob("renderD*")
        ),
    )
