from __future__ import annotations

import argparse
import sys

from pipeline_runtime import RunContext
from preparation.steps import STEP_HANDLERS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prepare YouTube videos: manifest and split, download and keyframes."
    )
    parser.add_argument("step", choices=tuple(STEP_HANDLERS))
    parser.add_argument(
        "--csv-file", help="Video list CSV with Name and URL columns, or a TXT list (make-split; "
        "default preparation.video_list).",
    )
    parser.add_argument("--limit", type=int, help="Only the first N manifest videos.")
    parser.add_argument("--content-id", dest="content_ids", nargs="+", help="Only these videos.")
    parser.add_argument(
        "--force", action="store_true",
        help="make-split: reassign every video. extract-keyframes: extract again.",
    )
    parser.add_argument(
        "--fhd", action="store_true",
        help="download-videos: 1080p copies into <data_root>/videos_1080p; a video without "
        "a 1080p format is skipped.",
    )
    parser.add_argument(
        "--limit-per-genre", type=int,
        help="download-videos: stop downloading a genre (Action_and_Thriller, ...) once it "
        "has N videos, counting the ones already there.",
    )
    args = parser.parse_args(argv)
    try:
        if args.limit is not None and args.limit <= 0:
            raise ValueError("--limit must be a positive integer")
        if args.limit_per_genre is not None and args.limit_per_genre <= 0:
            raise ValueError("--limit-per-genre must be a positive integer")
        result = STEP_HANDLERS[args.step](
            RunContext.load(),
            csv_file=args.csv_file, limit=args.limit,
            content_ids=args.content_ids, force=args.force, fhd=args.fhd,
            limit_per_genre=args.limit_per_genre,
        )
        if result.get("failure_count", 0):
            raise RuntimeError(f"{result['failure_count']} video(s) failed; rerun to retry")
    except KeyboardInterrupt:
        print(f"[INTERRUPTED] {args.step}", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[FAILED] {args.step}: {exc}", file=sys.stderr)
        return 1
    return 0
