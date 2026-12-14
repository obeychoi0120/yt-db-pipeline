"""keyframe_crop: a model reads keyframes centre-cut to its input size, in extraction and LoRA data."""

import json
from pathlib import Path

import pytest
from PIL import Image

from artifact_io import file_fingerprint, read_json, read_jsonl
from extraction.semantic_graph import parse_or_repair_graph
from extraction.step_support import visual_rows
from extraction.steps import engine_settings, prompt_provenance
from finetuning.dataset import build_dataset
from pipeline_runtime import ConfigError, RunContext
from preparation import cli, steps
from preparation.video.images import centre_cut, verified_image_size
from tests.test_parser import PROMPTS, prompt_examples

CONTENT_ID = "Sports_001_abc_123_x"
PROMPT = "scene_graph_v10.md"
MODELS = {
    "gemma": {"backend": "vllm", "path": "/models/gemma", "scene_max_new_tokens": 512,
              "mm_processor_kwargs": {"max_soft_tokens": 140}},
    "vp2": {"backend": "vllm", "path": "/models/vp2", "scene_max_new_tokens": 512,
            "keyframe_crop": [640, 352], "vllm": {"max_model_len": 3072}},
}


def row_image(width=640, height=360):
    """Every row has its own grey level, so a cut shows which rows it kept."""
    image = Image.new("L", (width, height))
    image.putdata([y % 256 for y in range(height) for _ in range(width)])
    return image


def make_context(tmp_path, models=MODELS, *, run_id=None):
    config = {
        "extraction": {
            "visual_evidence": {"image_resolution": [640, 360], "scene_duration": 30,
                                "num_keyframes": 6},
            "vllm": {"max_num_seqs": 8},
            "models": models,
        },
        "preparation": {},
    }
    (tmp_path / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    return RunContext.load(run_id, root=tmp_path)


def prepare_video(context, *, timestamps=(0, 5)):
    """A manifest of one train video with its extracted keyframes."""
    context.preparation_dir.mkdir(parents=True, exist_ok=True)
    context.manifest_path.write_text(
        f"content_id,url\n{CONTENT_ID},https://youtu.be/abc_123_x\n", encoding="utf-8"
    )
    context.splits_path.write_text(
        f"content_id,category,split\n{CONTENT_ID},Sports,train\n", encoding="utf-8"
    )
    assets = context.source_assets_dir / CONTENT_ID
    assets.mkdir(parents=True)
    (assets / "timestamp_fixed_30s.json").write_text(
        json.dumps([{"scene_start": 0, "scene_end": 10.0, "keyframe_timestamps": list(timestamps)}]),
        encoding="utf-8",
    )
    frames = context.keyframes_dir / CONTENT_ID
    frames.mkdir(parents=True)
    for timestamp in timestamps:
        row_image().save(frames / f"{timestamp:04d}.png")


def test_centre_cut_keeps_the_middle_rows_and_never_resizes():
    cut = centre_cut(row_image(), (640, 352))
    assert cut.size == (640, 352)
    assert [cut.getpixel((0, y)) for y in (0, 351)] == [4, 355 % 256]
    with pytest.raises(ValueError, match="does not cut"):
        centre_cut(row_image(640, 350), (640, 352))


def test_keyframe_crop_setting():
    def context(models):
        return RunContext(Path("."), None, {"extraction": {
            "visual_evidence": {"image_resolution": [640, 360]}, "models": models,
        }}, Path("artifacts"))

    base = context(MODELS)
    assert base.keyframe_crop("gemma") is None and base.keyframe_crop("vp2") == (640, 352)
    assert base.model_keyframes_dir("gemma") == base.model_keyframes_dir(None) == base.keyframes_dir
    assert base.keyframes_dir == base.preparation_dir / "keyframes" / "640_360"
    assert base.model_keyframes_dir("vp2") == base.preparation_dir / "keyframes" / "640_352"
    for value in ([640], [640, 0], [640, "352"], "640x352"):
        with pytest.raises(ConfigError, match="positive integers"):
            context({"m": {"backend": "vllm", "keyframe_crop": value}}).keyframe_crop("m")
    with pytest.raises(ConfigError, match="larger than the 640x360"):
        context({"m": {"backend": "vllm", "keyframe_crop": [640, 384]}}).keyframe_crop("m")
    gemini = context({"g": {"backend": "gemini", "keyframe_crop": [640, 352]}})
    gemini.config["cloud"] = {"vertex_api": {"project_id": "p", "location": "global"}}
    with pytest.raises(ConfigError, match="only to backend: vllm"):
        gemini.keyframe_crop("g")


def test_crop_keyframes_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)
    context = make_context(tmp_path)
    prepare_video(context)
    target = context.sized_keyframes_dir((640, 352)) / CONTENT_ID

    assert steps.crop(context, width=640, height=352) == {"failure_count": 0}
    assert "videos=1 keyframes=2 new_frames=2" in capsys.readouterr().out
    assert sorted(path.name for path in target.iterdir()) == ["0000.png", "0005.png"]
    assert verified_image_size(target / "0005.png") == (640, 352)
    with Image.open(target / "0000.png") as image:
        assert image.mode == "L" and image.getpixel((639, 0)) == 4

    # A second run keeps the frames; --force cuts them again.
    steps.crop(context, width=640, height=352)
    assert "new_frames=0" in capsys.readouterr().out
    steps.crop(context, width=640, height=352, force=True)
    assert "new_frames=2" in capsys.readouterr().out

    # --from names the frames to cut: here the 640x352 ones, cut again to 320x352.
    assert steps.crop(context, source="640_352", width=320, height=352) == {"failure_count": 0}
    narrow = context.sized_keyframes_dir((320, 352)) / CONTENT_ID
    assert verified_image_size(narrow / "0000.png") == (320, 352)
    with Image.open(narrow / "0000.png") as image:
        assert image.getpixel((0, 0)) == 4
    for source, message in (("640x352", "<width>_<height>"), ("320_352", "larger than the 320x352"),
                            ("640_352", "size of the source"), ("800_600", "no keyframes to cut")):
        with pytest.raises(ValueError, match=message):
            steps.crop(context, source=source, width=640, height=352)

    # A missing source frame fails that video and is reported.
    (context.keyframes_dir / CONTENT_ID / "0005.png").unlink()
    assert steps.crop(context, width=640, height=352, force=True) == {"failure_count": 1}
    assert (context.preparation_dir / "crop_keyframe_failures.jsonl").is_file()

    with pytest.raises(ValueError, match="requires --width and --height"):
        steps.crop(context, width=640)
    with pytest.raises(ValueError, match="only cuts"):
        steps.crop(context, width=640, height=384)
    assert cli.main(["crop-keyframes", "--height", "0"]) == 1


def test_visual_rows_follow_the_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)
    context = make_context(tmp_path)
    prepare_video(context)
    extracted = str(context.keyframes_dir / CONTENT_ID)
    assert [row["frames_dir"] for row in visual_rows(context)] == [extracted]
    assert [row["frames_dir"] for row in visual_rows(context, model="gemma")] == [extracted]
    # Not cut yet: the video is skipped and the message names the step to run.
    with pytest.raises(RuntimeError, match="crop-keyframes --width 640 --height 352"):
        visual_rows(context, model="vp2")
    assert "without cut keyframes" in capsys.readouterr().out
    steps.crop(context, width=640, height=352)
    assert [row["frames_dir"] for row in visual_rows(context, model="vp2")] == [
        str(context.sized_keyframes_dir((640, 352)) / CONTENT_ID)
    ]


def test_provenance_records_the_crop_only_for_its_model(tmp_path):
    context = make_context(tmp_path)
    schema = PROMPTS / PROMPT
    plain = prompt_provenance(context, schema, "gemma")["settings"]
    # The identity of a model without keyframe_crop is what it was before the setting existed.
    assert plain["visual_evidence"] == {
        "image_resolution": [640, 360], "scene_duration": 30, "num_keyframes": 6,
        "keyframe_position": "start",
    }
    assert plain["vllm"]["max_model_len"] == "auto" and plain["vllm"]["max_num_seqs"] == 8
    assert plain["vllm"]["mm_processor_kwargs"] == {"max_soft_tokens": 140}
    cut = prompt_provenance(context, schema, "vp2")["settings"]
    assert cut["visual_evidence"]["keyframe_crop"] == [640, 352]
    # The model's own vLLM values go over extraction.vllm.
    assert cut["vllm"]["max_model_len"] == 3072 and cut["vllm"]["max_num_seqs"] == 8
    assert "mm_processor_kwargs" not in cut["vllm"]
    broken = make_context(tmp_path, {"m": {**MODELS["vp2"], "vllm": "max_model_len=3072"}})
    with pytest.raises(ValueError, match="must be a mapping"):
        engine_settings(broken, "m")


def test_build_dataset_uses_the_frames_of_the_student(tmp_path, monkeypatch):
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)
    context = make_context(tmp_path, run_id="R")
    prepare_video(context)
    schema = PROMPTS / PROMPT
    graph = parse_or_repair_graph(prompt_examples(PROMPT)[0]).graph
    teacher = context.scene_dir("gemini")
    teacher.mkdir(parents=True)
    (teacher / "generation_identity.json").write_text(json.dumps(
        {"identity": {"prompt_hash": file_fingerprint(schema), "prompt_path": str(schema)}}
    ), encoding="utf-8")
    (teacher / f"{CONTENT_ID}.jsonl").write_text(
        json.dumps({"scene_idx": 0, "scene_graph": graph}) + "\n", encoding="utf-8"
    )

    # Without a student: sft/ on the extracted keyframes, as before.
    build_dataset(context, teacher="gemini", schema=str(schema))
    record = read_jsonl(context.run_root / "sft" / "train.jsonl")[0]
    assert record["images"] == [
        str(context.keyframes_dir / CONTENT_ID / name) for name in ("0000.png", "0005.png")
    ]
    assert "keyframe_crop" not in read_json(context.run_root / "sft" / "stats.json")

    # A student with keyframe_crop needs the cut frames first.
    with pytest.raises(RuntimeError, match="no training records"):
        build_dataset(context, teacher="gemini", schema=str(schema), student="vp2")
    steps.crop(context, width=640, height=352)
    build_dataset(context, teacher="gemini", schema=str(schema), student="vp2")
    output = context.run_root / "sft" / "vp2"
    cut = context.sized_keyframes_dir((640, 352)) / CONTENT_ID
    record = read_jsonl(output / "train.jsonl")[0]
    assert record["images"] == [str(cut / name) for name in ("0000.png", "0005.png")]
    assert record["messages"][0]["content"].startswith("<image><image>")
    stats = read_json(output / "stats.json")
    assert stats["student"] == "vp2" and stats["keyframe_crop"] == [640, 352]
    assert stats["keyframes_dir"] == str(cut.parent)
    # The dataset of the first call is untouched.
    assert read_jsonl(context.run_root / "sft" / "train.jsonl")[0]["images"][0].endswith(
        "640_360/" + CONTENT_ID + "/0000.png"
    )
