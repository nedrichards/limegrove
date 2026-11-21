"""Check public BBC catalogue and optional stream listings without a UHD identity."""

from __future__ import annotations

import argparse
import sys

from limegrove.bbc import BBCClient, BBCError, parse_pid
from limegrove.manifests import ManifestError, Protection, parse_manifest


def check_manifests(client, playback, label, *, live=False):
    checked = False
    for format_name in ("hls", "dash"):
        stream = next((stream for stream in playback.streams if stream.format == format_name), None)
        if stream is None:
            continue
        try:
            report = parse_manifest(client.fetch_manifest(stream))
        except ManifestError as error:
            raise BBCError(f"{label} {format_name.upper()} could not be parsed. {error}") from None
        heights = [
            video.height
            for video in report.representations
            if video.kind == "video" and video.height
        ]
        if report.kind != format_name or not heights:
            raise BBCError(f"{label} {format_name.upper()} contains no matching video listing.")
        if report.protection is Protection.PROTECTED:
            raise BBCError(f"{label} {format_name.upper()} signals media protection.")
        if format_name == "dash" and live != report.dynamic:
            raise BBCError(f"{label} DASH has an unexpected presentation type.")
        version = f" version {stream.version_pid}" if stream.version_pid else ""
        print(
            f"{label}{version} {format_name.upper()} lists video up to {max(heights)}p. "
            f"Manifest protection {report.protection.value}."
        )
        checked = True
    if not checked:
        raise BBCError(f"{label} returned no supported stream.")


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--programme",
        action="append",
        required=True,
        help="A currently available episode PID or iPlayer episode URL. Repeat for a second episode.",
    )
    parser.add_argument(
        "--check-streams",
        action="store_true",
        help="Check standard on-demand and live selectors and one manifest per available format",
    )
    parser.add_argument(
        "--channel", help="Live channel for --check-streams (default bbc_one_london)"
    )
    parsed = parser.parse_args(args)
    if len(parsed.programme) > 2:
        parser.error("Supply one or two episodes.")
    if parsed.channel and not parsed.check_streams:
        parser.error("--channel requires --check-streams.")

    client = BBCClient(uhd_selector=None)
    try:
        episodes = {parse_pid(reference): reference for reference in parsed.programme}
        if not client.categories():
            raise BBCError("BBC catalogue returned no genres.")
        channels = client.live_channels()
        if not channels:
            raise BBCError("BBC catalogue returned no live channels.")
        if parsed.check_streams:
            channel = parsed.channel or "bbc_one_london"
            if channel not in {entry.id for entry in channels}:
                raise BBCError("The selected live channel is absent from the catalogue.")
            for pid in episodes:
                check_manifests(client, client.resolve(pid), f"Episode {pid}")
            check_manifests(client, client.resolve_live(channel), f"Channel {channel}", live=True)
        else:
            for reference in episodes.values():
                episode = client.programme(reference)
                if episode.kind != "episode" or not episode.versions:
                    raise BBCError("The requested episode has no currently available version.")
    except BBCError as error:
        print(f"BBC service smoke test failed. {error}", file=sys.stderr)
        return 1
    print(
        f"BBC catalogue genres, television channels and episodes {', '.join(episodes)} are available."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
