"""Fixed-window keyframes of every downloaded manifest video."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import os

from PIL import Image
from tqdm import tqdm

from artifact_io import write_jsonl
from preparation.video.fixed30 import (
    prepare_visual_item, selected_keyframe_timestamps, visual_evidence_matches,
)
from preparation.video.images import centre_cut, verified_image_size
from preparation.video.media import resolve_duration
from visual_sampling import build_fixed_windows, timestamp_filename, timestamp_stem


def source_row(context, content_id: str) -> dict | None:
    """Identity of the downloaded video; None when it is not downloaded."""
    path = context.videos_dir / f"{content_id}.mp4"
    try:
        stat = path.stat()
    except OSError:
        return None
    return {
        "content_id": content_id,
        "source_video_path": str(path),
        "source_file_size": stat.st_size,
        "source_mtime_ns": stat.st_mtime_ns,
    }


def extract_keyframes(context, content_ids, *, force=False, workers=4) -> dict:
    settings = context.config["extraction"]["visual_evidence"]
    image_size = tuple(settings["image_resolution"])
    sampling = {key: settings[key] for key in ("scene_duration", "num_keyframes")}
    assets_root = context.source_assets_dir
    name = timestamp_filename(**sampling)

    def prepare(content_id):
        row = source_row(context, content_id)
        if row is None:
            return content_id, "missing_video", None
        try:
            duration = resolve_duration(assets_root, row)
            frames = context.keyframes_dir / content_id
            if not force and visual_evidence_matches(
                assets_root / content_id / name, frames, image_size, duration, **sampling
            ):
                counts = {"extracted_frames": 0}
            else:
                counts = prepare_visual_item(
                    content_id=content_id,
                    source_video_path=row["source_video_path"],
                    assets_root=assets_root,
                    output_root=context.preparation_dir,
                    duration_seconds=duration,
                    image_size=image_size,
                    force=force,
                    **sampling,
                )
            windows = build_fixed_windows(duration, **sampling)
            return content_id, None, {
                "scenes": len(windows),
                "keyframes": sum(len(w["keyframe_timestamps"]) for w in windows),
                "new_frames": counts["extracted_frames"],
            }
        except Exception as exc:  # one broken video must not stop the others
            return content_id, f"{type(exc).__name__}: {exc}", None

    totals = {"videos": 0, "scenes": 0, "keyframes": 0, "new_frames": 0, "missing_video": 0}
    failures = []
    bar = tqdm(total=len(content_ids), desc="keyframes", unit="video", dynamic_ncols=True,
               smoothing=0)  # ETA from the whole-run average
    with bar, ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(prepare, content_id) for content_id in content_ids]
        for future in as_completed(futures):
            content_id, error, counts = future.result()
            if error == "missing_video":
                totals["missing_video"] += 1
            elif error is not None:
                failures.append({"content_id": content_id, "error": error})
                tqdm.write(f"[KEYFRAMES] {content_id}: FAILED: {error}")
            else:
                totals["videos"] += 1
                for key in ("scenes", "keyframes", "new_frames"):
                    totals[key] += counts[key]
            bar.set_postfix(done=totals["videos"], new_frames=totals["new_frames"],
                            not_downloaded=totals["missing_video"], failed=len(failures),
                            refresh=False)
            bar.update(1)
    failures.sort(key=lambda row: row["content_id"])
    failure_path = context.preparation_dir / "keyframe_failures.jsonl"
    if failures:
        write_jsonl(failure_path, failures)
    else:
        failure_path.unlink(missing_ok=True)
    return {**totals, "failed": len(failures)}


def crop_keyframes(context, content_ids, size, *, source=None, force=False, workers=4) -> dict:
    """Centre-cut the keyframes of each video to ``size`` (width, height).

    ``source`` is the size of the frames to cut; default: the extracted keyframes.

    The cut frames are what a model with this image_resolution reads, in extraction and in LoRA
    training alike. A frame already there at the right size is kept unless ``force``.
    """
    return _derive_keyframes(context, content_ids, size, source=source, force=force,
                             workers=workers, make=centre_cut, step="crop")


def resize_keyframes(context, content_ids, size, *, source=None, force=False, workers=4) -> dict:
    """Resize the keyframes of each video to ``size`` (width, height) with bicubic
    resampling, the filter of Gemma's image processor; the aspect ratio follows ``size``.

    The resized frames are what a model with this image_resolution reads, in extraction and in LoRA
    training alike. A frame already there at the right size is kept unless ``force``.
    """
    return _derive_keyframes(
        context, content_ids, size, source=source, force=force, workers=workers,
        make=lambda image, target: image.resize(target, Image.Resampling.BICUBIC), step="resize",
    )


def _derive_keyframes(context, content_ids, size, *, source, force, workers, make, step) -> dict:
    """Write keyframes/<size>/ from the frames of ``source`` with ``make(image, size)``."""
    label = step.upper()
    settings = context.config["extraction"]["visual_evidence"]
    name = timestamp_filename(settings["scene_duration"], settings["num_keyframes"])
    source_root = context.keyframes_dir if source is None else context.sized_keyframes_dir(source)
    target_root = context.sized_keyframes_dir(size)

    def derive(content_id):
        timestamp = context.source_assets_dir / content_id / name
        if not timestamp.is_file():
            return content_id, "missing_keyframes", None
        try:
            target = target_root / content_id
            target.mkdir(parents=True, exist_ok=True)
            stems = [timestamp_stem(value) for value in selected_keyframe_timestamps(timestamp)]
            new = 0
            for stem in stems:
                destination = target / f"{stem}.png"
                if not force and verified_image_size(destination) == size:
                    continue
                with Image.open(source_root / content_id / f"{stem}.png") as image:
                    cut = make(image, size)
                # Publish a frame only when it is complete.
                partial = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
                cut.save(partial, format="PNG")
                os.replace(partial, destination)
                new += 1
            return content_id, None, {"keyframes": len(stems), "new_frames": new}
        except Exception as exc:  # one broken video must not stop the others
            return content_id, f"{type(exc).__name__}: {exc}", None

    totals = {"videos": 0, "keyframes": 0, "new_frames": 0, "missing_keyframes": 0}
    failures = []
    bar = tqdm(total=len(content_ids), desc=step, unit="video", dynamic_ncols=True, smoothing=0)
    with bar, ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(derive, content_id) for content_id in content_ids]
        for future in as_completed(futures):
            content_id, error, counts = future.result()
            if error == "missing_keyframes":
                totals["missing_keyframes"] += 1
            elif error is not None:
                failures.append({"content_id": content_id, "error": error})
                tqdm.write(f"[{label}] {content_id}: FAILED: {error}")
            else:
                totals["videos"] += 1
                for key in ("keyframes", "new_frames"):
                    totals[key] += counts[key]
            bar.set_postfix(done=totals["videos"], new_frames=totals["new_frames"],
                            not_extracted=totals["missing_keyframes"], failed=len(failures),
                            refresh=False)
            bar.update(1)
    failures.sort(key=lambda row: row["content_id"])
    failure_path = context.preparation_dir / f"{step}_keyframe_failures.jsonl"
    if failures:
        write_jsonl(failure_path, failures)
    else:
        failure_path.unlink(missing_ok=True)
    return {**totals, "failed": len(failures)}
