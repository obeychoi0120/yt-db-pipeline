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
        help="make-split: reassign every video. extract-keyframes: extract again. "
        "crop-keyframes: cut again. resize-keyframes: resize again.",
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
    parser.add_argument(
        "--width", type=int,
        help="extract-keyframes: keyframe width in pixels instead of "
        "extraction.visual_evidence.image_resolution; frames go to "
        "keyframes/<width>_<height>/. crop-keyframes (with --height): the size the "
        "keyframes are centre-cut to, for a model that sets keyframe_crop. "
        "resize-keyframes (with --height): the size the keyframes are resized to, for a "
        "model that sets keyframe_size. Both write keyframes/<width>_<height>/ too.",
    )
    parser.add_argument(
        "--from", dest="source", metavar="WIDTH_HEIGHT",
        help="crop-keyframes, resize-keyframes: the keyframes to start from, as their folder "
        "name (640_360); default: extraction.visual_evidence.image_resolution.",
    )
    parser.add_argument(
        "--height", type=int,
        help="extract-keyframes: keyframe height in pixels. crop-keyframes: the cut height. "
        "resize-keyframes: the resized height.",
    )
    args = parser.parse_args(argv)
    try:
        if args.limit is not None and args.limit <= 0:
            raise ValueError("--limit must be a positive integer")
        if args.limit_per_genre is not None and args.limit_per_genre <= 0:
            raise ValueError("--limit-per-genre must be a positive integer")
        for name in ("width", "height"):
            value = getattr(args, name)
            if value is not None and value <= 0:
                raise ValueError(f"--{name} must be a positive integer")
        result = STEP_HANDLERS[args.step](
            RunContext.load(),
            csv_file=args.csv_file, limit=args.limit,
            content_ids=args.content_ids, force=args.force, fhd=args.fhd,
            limit_per_genre=args.limit_per_genre, width=args.width, height=args.height,
            source=args.source,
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
