from __future__ import annotations

from pathlib import Path

from pipeline_logging import log_step_start
from preparation.download import download_settings, download_videos, shown_proxy
from preparation.keyframes import crop_keyframes, extract_keyframes, resize_keyframes
from preparation.manifest import (
    MANIFEST_FIELDS, SPLIT_FIELDS, SPLITS, category_of, manifest_rows_from_list,
    read_manifest_rows, read_splits, selected_content_ids, write_csv,
)
from preparation.split import assign_splits


def _preparation(context) -> dict:
    return context.config.get("preparation") or {}


def make_split(context, *, csv_file=None, force=False, **_):
    """Read the video list, write manifest.csv, and assign every video to train/val/test.

    Earlier assignments are kept, so adding videos to the list only assigns the new ones.
    """
    source = csv_file or _preparation(context).get("video_list")
    if not source:
        raise ValueError("pass --csv-file or set preparation.video_list")
    source = Path(source).expanduser()
    source = source if source.is_absolute() else context.root / source
    settings = _preparation(context).get("split") or {}
    seed = settings.get("seed", 42)
    ratios = settings.get("ratios", {"train": 0.8, "val": 0.1, "test": 0.1})
    log_step_start(context, "make-split", csv_file=source, seed=seed, ratios=ratios, force=force,
                   manifest=context.manifest_path, output=context.splits_path)
    rows = manifest_rows_from_list(source)
    write_csv(context.manifest_path, MANIFEST_FIELDS, rows)
    print(f"[MANIFEST] videos={len(rows)} path={context.manifest_path}", flush=True)
    content_ids = [row["content_id"] for row in rows]
    existing = {} if force or not context.splits_path.is_file() else read_splits(context.splits_path)
    assigned = assign_splits(content_ids, existing, seed=seed, ratios=ratios)
    write_csv(
        context.splits_path, SPLIT_FIELDS,
        [{"content_id": cid, "category": category_of(cid), "split": assigned[cid]}
         for cid in content_ids],
    )
    counts = {name: sum(split == name for split in assigned.values()) for name in SPLITS}
    kept = sum(cid in existing for cid in content_ids)
    print(f"[SPLIT] {counts} kept={kept} new={len(content_ids) - kept}", flush=True)
    return {"failure_count": 0}


def download(context, *, limit=None, content_ids=None, fhd=False, limit_per_genre=None,
             **_):
    settings = download_settings(context.config)
    shown = {key: value for key, value in settings.items() if key != "cookies_file"}
    shown["proxy"] = shown_proxy(settings["proxy"])
    if fhd:
        shown["height"] = 1080
    log_step_start(context, "download-videos", data_root=context.data_root, fhd=fhd,
                   limit_per_genre=limit_per_genre,
                   cookies=bool(settings["cookies_file"]), **shown)
    rows = read_manifest_rows(context.manifest_path)
    if content_ids:
        by_id = {row["content_id"]: row for row in rows}
        unknown = [cid for cid in content_ids if cid not in by_id]
        if unknown:
            raise ValueError(f"content ids not in the manifest: {', '.join(unknown)}")
        rows = [by_id[cid] for cid in content_ids]
    if limit is not None:
        rows = rows[:limit]
    result = download_videos(context, rows, settings=settings, fhd=fhd,
                             limit_per_genre=limit_per_genre)
    print(f"[DOWNLOAD] present={result['present']} downloaded={result['downloaded']} "
          f"skipped={result['skipped']} failed={result['failed']} "
          f"over_limit={result['over_limit']}", flush=True)
    return {"failure_count": result["failed"]}


def keyframes(context, *, force=False, limit=None, content_ids=None, width=None, height=None,
              **_):
    visual = context.config["extraction"]["visual_evidence"]
    if width is not None or height is not None:
        # The frame folder is named after the size, so context.keyframes_dir follows.
        config_width, config_height = visual["image_resolution"]
        visual["image_resolution"] = [width or config_width, height or config_height]
    workers = _preparation(context).get("keyframe_workers", 4)
    log_step_start(context, "extract-keyframes", output=context.keyframes_dir, force=force,
                   workers=workers, **visual)
    selected = content_ids or selected_content_ids(context, limit=limit)
    result = extract_keyframes(context, selected, force=force, workers=workers)
    print(f"[KEYFRAMES] videos={result['videos']} scenes={result['scenes']} "
          f"keyframes={result['keyframes']} new_frames={result['new_frames']} "
          f"not_downloaded={result['missing_video']} failed={result['failed']}", flush=True)
    return {"failure_count": result["failed"]}


def parse_size(value: str) -> tuple[int, int]:
    """A keyframe folder name, <width>_<height>, as (width, height)."""
    parts = value.split("_")
    if len(parts) != 2 or not all(part.isdigit() and int(part) > 0 for part in parts):
        raise ValueError(f"--from must be <width>_<height>, such as 640_360: {value!r}")
    return int(parts[0]), int(parts[1])


def crop(context, *, force=False, limit=None, content_ids=None, width=None, height=None,
         source=None, **_):
    """Cut keyframes of one size to the input size of a model that sets keyframe_crop.

    ``source`` (--from) names the frames to cut, as <width>_<height>; default: the extracted
    keyframes (image_resolution).
    """
    return _derive(context, "crop", crop_keyframes, force=force, limit=limit,
                   content_ids=content_ids, width=width, height=height, source=source)


def resize(context, *, force=False, limit=None, content_ids=None, width=None, height=None,
           source=None, **_):
    """Resize keyframes of one size to the input size of a model that sets keyframe_size.

    ``source`` (--from) names the frames to resize, as <width>_<height>; default: the
    extracted keyframes (image_resolution).
    """
    return _derive(context, "resize", resize_keyframes, force=force, limit=limit,
                   content_ids=content_ids, width=width, height=height, source=source)


def _derive(context, step, run, *, force, limit, content_ids, width, height, source):
    name = f"{step}-keyframes"
    if width is None or height is None:
        raise ValueError(f"{name} requires --width and --height")
    visual = context.config["extraction"]["visual_evidence"]
    source_size = tuple(visual["image_resolution"]) if source is None else parse_size(source)
    source_dir = context.sized_keyframes_dir(source_size)
    size = (width, height)
    if step == "crop" and (width > source_size[0] or height > source_size[1]):
        raise ValueError(
            f"--width {width} --height {height} is larger than the "
            f"{source_size[0]}x{source_size[1]} keyframes; crop-keyframes only cuts"
        )
    if size == source_size:
        raise ValueError(f"--width {width} --height {height} is the size of the source keyframes")
    if not source_dir.is_dir():
        raise ValueError(
            f"no keyframes to {'cut' if step == 'crop' else step} at {source_dir}; run "
            "python -m preparation "
            f"extract-keyframes --width {source_size[0]} --height {source_size[1]}"
        )
    workers = _preparation(context).get("keyframe_workers", 4)
    log_step_start(context, name, source=source_dir,
                   output=context.sized_keyframes_dir(size), size=list(size), force=force,
                   workers=workers)
    selected = content_ids or selected_content_ids(context, limit=limit)
    result = run(context, selected, size, source=source_size, force=force, workers=workers)
    print(f"[{step.upper()}] videos={result['videos']} keyframes={result['keyframes']} "
          f"new_frames={result['new_frames']} not_extracted={result['missing_keyframes']} "
          f"failed={result['failed']}", flush=True)
    return {"failure_count": result["failed"]}


STEP_HANDLERS = {
    "make-split": make_split,
    "download-videos": download,
    "extract-keyframes": keyframes,
    "crop-keyframes": crop,
    "resize-keyframes": resize,
}
