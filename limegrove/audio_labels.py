"""Labels for selectable audio tracks."""

from collections import Counter
from collections.abc import Iterable

# hlsdemux2 uses the HLS rendition NAME in the final component of the stream ID.
# Recognize the observed BBC names without exposing arbitrary stream IDs in the UI.
_BBC_HLS_AUDIO_NAMES = {
    "audio-Main Stereo": "Main Stereo",
    "audio-Audio Description Stereo": "Audio Description Stereo",
}


def audio_track_name(stream_id: str, title: str | None) -> str | None:
    return title or _BBC_HLS_AUDIO_NAMES.get(stream_id.rsplit("/", 1)[-1])


def audio_track_labels(
    tracks: Iterable[tuple[str, str | None, str | None]],
) -> tuple[str, ...]:
    """Label tracks given their stream IDs, title tags and language tags."""
    labels = [
        audio_track_name(stream_id, title) or language or f"Audio {index}"
        for index, (stream_id, title, language) in enumerate(tracks, start=1)
    ]
    counts = Counter(label.casefold() for label in labels)
    occurrences = Counter()
    for index, label in enumerate(labels):
        key = label.casefold()
        if counts[key] > 1:
            occurrences[key] += 1
            labels[index] = f"{label} ({occurrences[key]})"
    return tuple(labels)
