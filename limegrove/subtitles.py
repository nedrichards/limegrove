"""Read timed cues from BBC-style TTML and WebVTT captions."""

import re
from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction
from html import escape, unescape
from itertools import accumulate
from xml.etree import ElementTree

MAX_CAPTION_BYTES = 1024 * 1024
_NS = "{http://www.w3.org/ns/ttml#parameter}"
_CLOCK = re.compile(r"(\d{2,4}):([0-5]\d):([0-5]\d)(?:(\.\d{1,6})|:(\d{2,3})(?:\.(\d{1,4}))?)?")
_VTT_TIMESTAMP = r"(?:[0-9]{2,4}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}"
_VTT_CUE = re.compile(
    rf"(?m)^[ \t]*{_VTT_TIMESTAMP}[ \t]+-->[ \t]+{_VTT_TIMESTAMP}"
    r"(?:[ \t]+[^\r\n]*)?\r?\n[^\r\n]+"
)
_VTT_TIMING = re.compile(
    rf"(?m)^[ \t]*({_VTT_TIMESTAMP})[ \t]+-->[ \t]+({_VTT_TIMESTAMP})(?:[ \t]+[^\n]*)?$"
)
_OFFSET = re.compile(r"(\d{1,8}(?:\.\d{1,6})?)(ms|h|m|s|f|t)")


class SubtitleError(ValueError):
    pass


@dataclass(frozen=True)
class CaptionTimeline:
    starts: tuple[float, ...]
    ends: tuple[float, ...]
    latest_ends: tuple[float, ...]
    texts: tuple[str, ...]

    def at(self, position: float) -> tuple[str, float | None]:
        first = bisect_right(self.latest_ends, position)
        following = bisect_right(self.starts, position)
        active = [index for index in range(first, following) if position < self.ends[index]]
        boundary = min((self.ends[index] for index in active), default=None)
        if following < len(self.starts):
            next_start = self.starts[following]
            boundary = next_start if boundary is None else min(boundary, next_start)
        return "\n".join(dict.fromkeys(self.texts[index] for index in active)), boundary


def parse_captions(payload: bytes) -> CaptionTimeline:
    document = to_webvtt(payload).decode().replace("\r\n", "\n")
    cues = []
    for block in re.split(r"\n[ \t]*\n", document):
        timing = _VTT_TIMING.search(block)
        if timing is None or block.startswith(("WEBVTT", "NOTE ", "NOTE\n", "STYLE\n", "REGION\n")):
            continue
        times = []
        for stamp in timing.groups():
            seconds = 0.0
            for part in stamp.split(":"):
                seconds = seconds * 60 + float(part)
            times.append(seconds)
        start, end = times
        text = unescape(re.sub(r"<[^>\n]*>", "", block[timing.end() :])).strip()
        if text and start < end:
            cues.append((start, end, text))
    if not cues:
        raise SubtitleError("No supported timed cues found.")
    cues.sort(key=lambda cue: cue[0])
    starts, ends, texts = zip(*cues, strict=True)
    return CaptionTimeline(starts, ends, tuple(accumulate(ends, max)), texts)


def _time(value, frame_rate, subframe_rate, tick_rate):
    clock = _CLOCK.fullmatch(value)
    if clock:
        hours, minutes, seconds, decimal, frames, subframes = clock.groups()
        base = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
        if decimal:
            return base + Fraction(decimal)
        if frames is not None:
            return base + (int(frames) + Fraction(int(subframes or 0), subframe_rate)) / frame_rate
        return Fraction(base)
    offset = _OFFSET.fullmatch(value)
    if not offset:
        raise SubtitleError("Unsupported TTML cue time.")
    amount, unit = offset.groups()
    scale = {
        "h": 3600,
        "m": 60,
        "s": 1,
        "ms": Fraction(1, 1000),
        "f": 1 / frame_rate,
        "t": 1 / tick_rate,
    }
    return Fraction(amount) * scale[unit]


def _stamp(time):
    milliseconds = round(time * 1000)
    minutes, seconds = divmod(milliseconds, 60_000)
    hours, minutes = divmod(minutes, 60)
    seconds, milliseconds = divmod(seconds, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"


def _cue_lines(element):
    parts = [re.sub(r"\s+", " ", element.text or "")]
    for child in element:
        parts.append("\n" if child.tag.rsplit("}", 1)[-1] == "br" else _cue_lines(child))
        parts.append(re.sub(r"\s+", " ", child.tail or ""))
    return "".join(parts)


def _ttml(document):
    if re.search(r"<!\s*(?:doctype|entity)", document, re.I):
        raise SubtitleError("Unsupported TTML document declaration.")
    try:
        root = ElementTree.fromstring(document)
        if root.tag.rsplit("}", 1)[-1] != "tt":
            raise SubtitleError("Unrecognized subtitle format.")
        if root.get(_NS + "timeBase", "media") != "media":
            raise SubtitleError("Unsupported TTML time base.")
        declared_frame_rate = root.get(_NS + "frameRate")
        frame_rate = Fraction(int(declared_frame_rate or "30"))
        multiplier = root.get(_NS + "frameRateMultiplier", "1 1").split()
        if len(multiplier) != 2:
            raise SubtitleError("Invalid TTML frame-rate multiplier.")
        frame_rate *= Fraction(int(multiplier[0]), int(multiplier[1]))
        subframe_rate = int(root.get(_NS + "subFrameRate", "1"))
        declared_tick_rate = root.get(_NS + "tickRate")
        tick_rate = Fraction(1)
        if declared_tick_rate is not None:
            tick_rate = Fraction(int(declared_tick_rate))
        elif declared_frame_rate is not None:
            tick_rate = frame_rate * subframe_rate
        if frame_rate <= 0 or subframe_rate <= 0 or tick_rate <= 0:
            raise SubtitleError("Invalid TTML timing rate.")
        cues = []
        stack = [(root, Fraction(0), None, 0)]
        while stack:
            element, parent_start, parent_end, depth = stack.pop()
            if depth > 32 or element.get("timeContainer") == "seq":
                raise SubtitleError("Unsupported TTML cue structure.")
            start = parent_start + _time(
                element.get("begin", "0s"), frame_rate, subframe_rate, tick_rate
            )
            end_value = element.get("end")
            duration = element.get("dur")
            bounds = [parent_end] if parent_end is not None else []
            if end_value is not None:
                bounds.append(parent_start + _time(end_value, frame_rate, subframe_rate, tick_rate))
            if duration is not None:
                bounds.append(start + _time(duration, frame_rate, subframe_rate, tick_rate))
            end = min(bounds) if bounds else None
            tag = element.tag.rsplit("}", 1)[-1]
            if tag == "p":
                lines = [" ".join(line.split()) for line in _cue_lines(element).splitlines()]
                content = "\n".join(escape(line, quote=False) for line in lines if line)
                if content and end is not None and _stamp(start) != _stamp(end) and start < end:
                    cues.append((start, end, content))
            elif tag in {"tt", "body", "div"}:
                stack.extend((child, start, end, depth + 1) for child in reversed(element))
    except (ElementTree.ParseError, RecursionError, ZeroDivisionError, ValueError) as error:
        if isinstance(error, SubtitleError):
            raise
        raise SubtitleError("Invalid TTML subtitles.") from None
    if not cues:
        raise SubtitleError("No supported timed cues found.")
    cues.sort(key=lambda cue: cue[0])
    return (
        "WEBVTT\n\n"
        + "\n\n".join(f"{_stamp(start)} --> {_stamp(end)}\n{text}" for start, end, text in cues)
        + "\n"
    )


def to_webvtt(payload: bytes) -> bytes:
    if not payload or len(payload) > MAX_CAPTION_BYTES:
        raise SubtitleError("Subtitle file size is unsupported.")
    try:
        document = payload.decode("utf-8-sig")
    except UnicodeError:
        raise SubtitleError("Subtitles are not valid UTF-8.") from None
    if re.match(r"WEBVTT(?:[ \t][^\r\n]*)?\r?\n", document):
        if _VTT_CUE.search(document):
            return document.encode()
        raise SubtitleError("No supported timed cues found.")
    return _ttml(document).encode()
