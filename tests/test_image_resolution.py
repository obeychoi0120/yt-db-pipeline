"""image_resolution of a model: it reads the keyframes of that size, cut or resized beforehand,
in extraction and LoRA data."""

import json
from pathlib import Path

import pytest
from PIL import Image

from artifact_io import file_fingerprint, read_json, read_jsonl
from extraction.semantic_graph import parse_or_repair_graph
from extraction.step_support import visual_rows
from extraction.steps import engine_settings, prompt_provenance
from finetuning.dataset import build_dataset
from pipeline_runtime import ConfigError, RunContext, kept_sizes, soft_token_size
from preparation import cli, steps
from preparation.video.images import centre_cut, verified_image_size
from tests.test_parser import PROMPTS, prompt_examples

CONTENT_ID = "Sports_001_abc_123_x"
PROMPT = "scene_graph_v10.md"
MODELS = {
    "gemma": {"backend": "vllm", "path": "/models/gemma", "scene_max_new_tokens": 512,
              "mm_processor_kwargs": {"max_soft_tokens": 140}},
    "vp2": {"backend": "vllm", "path": "/models/vp2", "scene_max_new_tokens": 512,
            "image_resolution": [640, 352], "vllm": {"max_model_len": 3072}},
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


def test_image_resolution_setting():
    def context(models):
        return RunContext(Path("."), None, {
            "cloud": {"vertex_api": {"project_id": "p", "location": "global"}},
            "extraction": {"visual_evidence": {"image_resolution": [640, 360]}, "models": models},
        }, Path("artifacts"))

    base = context(MODELS)
    # Without its own value a model reads the extracted keyframes.
    assert base.image_resolution("gemma") == (640, 360) and base.image_resolution("vp2") == (640, 352)
    assert base.model_keyframes_dir("gemma") == base.model_keyframes_dir(None) == base.keyframes_dir
    assert base.keyframes_dir == base.preparation_dir / "keyframes" / "640_360"
    assert base.model_keyframes_dir("vp2") == base.preparation_dir / "keyframes" / "640_352"
    assert base.keyframes_command("gemma") is None and base.keyframes_command(None) is None
    assert "--width 640 --height 352" in base.keyframes_command("vp2")
    for value in ([640], [640, 0], [640, "352"], "640x352"):
        with pytest.raises(ConfigError, match="positive integers"):
            context({"m": {"backend": "vllm", "image_resolution": value}}).image_resolution("m")
    gemini = context({"g": {"backend": "gemini", "image_resolution": [1280, 720]}})
    assert gemini.model_keyframes_dir("g").name == "1280_720"
    for old in ("keyframe_crop", "keyframe_size"):
        with pytest.raises(ConfigError, match=f"{old} is now image_resolution"):
            context({"m": {"backend": "vllm", old: [640, 352]}}).image_resolution("m")


def test_gemini_frame_size_is_recorded_but_not_sent(tmp_path):
    context = make_context(tmp_path, {"g": {
        "backend": "gemini", "model_id": "gemini-x", "image_resolution": [1280, 720],
        "scene_max_new_tokens": 1024,
    }})
    context.config["cloud"] = {"vertex_api": {"project_id": "p", "location": "global"}}
    provenance = prompt_provenance(context, PROMPTS / PROMPT, "g")
    assert provenance["settings"]["visual_evidence"]["image_resolution"] == [1280, 720]
    # The same keys go to the Gemini worker, which takes no frame size.
    assert provenance["model"] == {"project_id": "p", "location": "global", "model_id": "gemini-x"}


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
    with pytest.raises(RuntimeError, match="crop-keyframes .* --width 640 --height 352"):
        visual_rows(context, model="vp2")
    assert "without 640_352 keyframes" in capsys.readouterr().out
    steps.crop(context, width=640, height=352)
    assert [row["frames_dir"] for row in visual_rows(context, model="vp2")] == [
        str(context.sized_keyframes_dir((640, 352)) / CONTENT_ID)
    ]


def test_provenance_records_the_frame_size_of_the_model(tmp_path):
    context = make_context(tmp_path)
    schema = PROMPTS / PROMPT
    plain = prompt_provenance(context, schema, "gemma")["settings"]
    assert plain["visual_evidence"] == {
        "image_resolution": [640, 360], "scene_duration": 30, "num_keyframes": 6,
        "keyframe_position": "start",
    }
    assert plain["vllm"]["max_model_len"] == "auto" and plain["vllm"]["max_num_seqs"] == 8
    assert plain["vllm"]["mm_processor_kwargs"] == {"max_soft_tokens": 140}
    cut = prompt_provenance(context, schema, "vp2")["settings"]
    assert cut["visual_evidence"]["image_resolution"] == [640, 352]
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
    # No teacher scores exist here: a threshold above 0 keeps nothing, 0 asks for no scores.
    with pytest.raises(RuntimeError, match="have no gemini score"):
        build_dataset(context, teacher="gemini", schema=str(schema), min_scene_score=0.7)
    build_dataset(context, teacher="gemini", schema=str(schema), min_scene_score=0.0)
    stats = json.loads((context.run_root / "sft" / "stats.json").read_text())
    assert stats["min_scene_score"] is None
    assert stats["splits"]["train"]["kept"] == stats["splits"]["train"]["scenes"] > 0
    record = read_jsonl(context.run_root / "sft" / "train.jsonl")[0]
    assert record["images"] == [
        str(context.keyframes_dir / CONTENT_ID / name) for name in ("0000.png", "0005.png")
    ]
    assert "image_resolution" not in read_json(context.run_root / "sft" / "stats.json")

    # A student with its own image_resolution needs the cut frames first.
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
    assert stats["student"] == "vp2" and stats["image_resolution"] == [640, 352]
    assert stats["keyframes_dir"] == str(cut.parent)
    # The dataset of the first call is untouched.
    assert read_jsonl(context.run_root / "sft" / "train.jsonl")[0]["images"][0].endswith(
        "640_360/" + CONTENT_ID + "/0000.png"
    )


def gemma_checkpoint(tmp_path):
    """A model directory whose config.json has Gemma 4's vision patch and pooling sizes."""
    path = tmp_path / "gemma_ckpt"
    path.mkdir(parents=True)
    (path / "config.json").write_text(json.dumps(
        {"model_type": "gemma4", "vision_config": {"patch_size": 16, "pooling_kernel_size": 3}}
    ), encoding="utf-8")
    return path


def sized_models(tmp_path, size=(768, 384)):
    return {**MODELS, "sized": {
        "backend": "vllm", "path": str(gemma_checkpoint(tmp_path)), "scene_max_new_tokens": 512,
        "mm_processor_kwargs": {"max_soft_tokens": 140}, "image_resolution": list(size),
    }}


def test_soft_token_size_matches_gemma_resize():
    # The values the Gemma 4 image processor gives with max_soft_tokens 140.
    assert soft_token_size((640, 360), 140, 16, 3) == (720, 384)
    assert soft_token_size((720, 384), 140, 16, 3) == (768, 384)
    assert soft_token_size((768, 384), 140, 16, 3) == (768, 384)
    assert soft_token_size((640, 352), 70, 16, 3) == (528, 288)
    assert kept_sizes((720, 384), 140, 16, 3).startswith("768x384 (128 tokens), 720x432")


def test_image_resolution_of_a_model_with_a_token_budget(tmp_path):
    context = make_context(tmp_path, sized_models(tmp_path))
    assert context.image_resolution("sized") == (768, 384)
    assert context.model_keyframes_dir("sized") == context.preparation_dir / "keyframes" / "768_384"
    # The extracted size is accepted although Gemma resizes it (once, to 720x384).
    extracted = make_context(tmp_path, sized_models(tmp_path / "b", (640, 360)))
    assert extracted.image_resolution("sized") == (640, 360)
    assert extracted.keyframes_command("sized") is None

    # 720x384 is what Gemma makes of 640x360, but it resizes 720x384 again.
    resized = make_context(tmp_path, sized_models(tmp_path / "a", (720, 384)))
    with pytest.raises(ConfigError, match=r"resized again to 768x384 .* 768x384 \(128 tokens\)"):
        resized.image_resolution("sized")
    # Without max_soft_tokens the size is taken as given.
    plain = make_context(tmp_path, {"m": {"backend": "vllm", "path": "/models/m",
                                          "image_resolution": [720, 384]}})
    assert plain.image_resolution("m") == (720, 384)


def test_resize_keyframes_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)
    context = make_context(tmp_path, sized_models(tmp_path))
    prepare_video(context)
    target = context.sized_keyframes_dir((768, 384)) / CONTENT_ID

    # Larger than the source is fine: resize-keyframes scales, it does not cut.
    assert steps.resize(context, width=768, height=384) == {"failure_count": 0}
    assert "[RESIZE] videos=1 keyframes=2 new_frames=2" in capsys.readouterr().out
    assert verified_image_size(target / "0000.png") == (768, 384)
    with Image.open(target / "0000.png") as image:
        # Rows are stretched, not cut: the first and last rows keep their grey levels.
        assert image.getpixel((0, 0)) <= 1 and image.getpixel((767, 383)) >= 358 % 256 - 1
    steps.resize(context, width=768, height=384)
    assert "new_frames=0" in capsys.readouterr().out
    with pytest.raises(ValueError, match="size of the source"):
        steps.resize(context, width=640, height=360)
    with pytest.raises(ValueError, match="no keyframes to resize"):
        steps.resize(context, source="800_600", width=768, height=384)
    with pytest.raises(ValueError, match="resize-keyframes requires --width and --height"):
        steps.resize(context, width=768)
    assert cli.main(["resize-keyframes", "--width", "0"]) == 1


def test_resized_frames_reach_extraction_and_dataset(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)
    context = make_context(tmp_path, sized_models(tmp_path), run_id="R")
    prepare_video(context)
    with pytest.raises(RuntimeError, match="resize-keyframes .* --width 768 --height 384"):
        visual_rows(context, model="sized")
    assert "without 768_384 keyframes" in capsys.readouterr().out
    steps.resize(context, width=768, height=384)
    resized = context.sized_keyframes_dir((768, 384)) / CONTENT_ID
    assert [row["frames_dir"] for row in visual_rows(context, model="sized")] == [str(resized)]

    settings = prompt_provenance(context, PROMPTS / PROMPT, "sized")["settings"]
    assert settings["visual_evidence"]["image_resolution"] == [768, 384]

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
    build_dataset(context, teacher="gemini", schema=str(schema), student="sized")
    output = context.run_root / "sft" / "sized"
    assert read_jsonl(output / "train.jsonl")[0]["images"][0] == str(resized / "0000.png")
    stats = read_json(output / "stats.json")
    assert stats["image_resolution"] == [768, 384]
