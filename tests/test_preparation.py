from collections import Counter

import pytest

from preparation.download import format_selector
from preparation.manifest import (
    ManifestContractError, category_of, manifest_rows_from_list, video_id_from_url,
)
from preparation.split import assign_splits
from visual_sampling import build_fixed_windows

RATIOS = {"train": 0.8, "val": 0.1, "test": 0.1}


def test_manifest_from_txt(tmp_path):
    source = tmp_path / "list.txt"
    source.write_text(
        "[News]\n001_News001 https://www.youtube.com/watch?v=VV3qIkq5ofY\n\n"
        "[Tech]\n002_Tech001 https://youtu.be/NeqB-O1M7IY\n",
        encoding="utf-8",
    )
    rows = manifest_rows_from_list(source)
    assert [row["content_id"] for row in rows] == [
        "001_News001_VV3qIkq5ofY", "002_Tech001_NeqB-O1M7IY"
    ]
    assert category_of(rows[1]["content_id"]) == "Tech"


def test_manifest_from_named_list(tmp_path):
    source = tmp_path / "list.txt"
    source.write_text(
        "Lifestyle_and_Travel_001.mp4 https://www.youtube.com/watch?v=fulap_pZ_Uc\n"
        "Sports_001.mp4 https://youtu.be/abc_123_x\n"
        "Lifestyle_and_Travel_002 https://youtu.be/NeqB-O1M7IY\n",
        encoding="utf-8",
    )
    rows = manifest_rows_from_list(source)
    assert [row["content_id"] for row in rows] == [
        "Lifestyle_and_Travel_001_fulap_pZ_Uc", "Sports_001_abc_123_x",
        "Lifestyle_and_Travel_002_NeqB-O1M7IY",
    ]
    assert [category_of(row["content_id"]) for row in rows] == [
        "Lifestyle_and_Travel", "Sports", "Lifestyle_and_Travel"
    ]
    source.write_text("Sports_002.mp4 https://youtu.be/abc\n", encoding="utf-8")
    with pytest.raises(ManifestContractError):  # numbers start at 001 in each category
        manifest_rows_from_list(source)
    source.write_text("[Sports]\nDrama_001.mp4 https://youtu.be/abc\n", encoding="utf-8")
    with pytest.raises(ManifestContractError):
        manifest_rows_from_list(source)


def test_manifest_from_csv_list(tmp_path):
    source = tmp_path / "list.csv"
    source.write_text(
        "\ufeffName,Subcategory,Title,URL,Date\n"
        "Sports_001.mp4,Baseball,\"Title, with comma\",https://youtu.be/abc_123_x,2026-01-01\n"
        ",,,,\n"
        "Sports_002.mp4,,,https://www.youtube.com/watch?v=NeqB-O1M7IY,\n",
        encoding="utf-8",
    )
    rows = manifest_rows_from_list(source)
    assert rows == [
        {"content_id": "Sports_001_abc_123_x", "url": "https://youtu.be/abc_123_x"},
        {"content_id": "Sports_002_NeqB-O1M7IY",
         "url": "https://www.youtube.com/watch?v=NeqB-O1M7IY"},
    ]
    source.write_text("Name,URL\nSports_002.mp4,https://youtu.be/abc\n", encoding="utf-8")
    with pytest.raises(ManifestContractError, match="line 2 number must be 001"):
        manifest_rows_from_list(source)
    source.write_text("Name,Link\nSports_001.mp4,https://youtu.be/abc\n", encoding="utf-8")
    with pytest.raises(ManifestContractError, match="no URL column"):
        manifest_rows_from_list(source)


def test_manifest_rejects_wrong_section_and_bad_lines(tmp_path):
    source = tmp_path / "list.txt"
    source.write_text("[News]\n001_Tech001 https://youtu.be/abc\n", encoding="utf-8")
    with pytest.raises(ManifestContractError):
        manifest_rows_from_list(source)
    source.write_text("[News]\n002_News001 https://youtu.be/abc\n", encoding="utf-8")
    with pytest.raises(ManifestContractError):  # the list index must start at 001
        manifest_rows_from_list(source)
    source.write_text("[News]\nnot a video line\n", encoding="utf-8")
    with pytest.raises(ManifestContractError):
        manifest_rows_from_list(source)


def test_video_id_from_url_forms():
    assert video_id_from_url("https://www.youtube.com/shorts/abc123") == "abc123"
    assert video_id_from_url("https://www.youtube.com/watch?v=xyz&t=3") == "xyz"
    assert video_id_from_url("https://example.com/") == ""


def test_split_is_stratified_and_keeps_existing_assignments():
    ids = [f"{k * 40 + i + 1:03d}_{category}{i + 1:03d}_v{i}"
           for k, category in enumerate(("News", "Tech")) for i in range(40)]
    first = assign_splits(ids, {}, seed=42, ratios=RATIOS)
    for category in ("News", "Tech"):
        counts = Counter(split for cid, split in first.items() if category_of(cid) == category)
        assert counts == {"train": 32, "val": 4, "test": 4}
    assert assign_splits(ids, {}, seed=42, ratios=RATIOS) == first
    more = ids + [f"{81 + i:03d}_News{41 + i:03d}_n{i}" for i in range(10)]
    second = assign_splits(more, first, seed=42, ratios=RATIOS)
    assert all(second[cid] == first[cid] for cid in ids)
    assert Counter(second[cid] for cid in more if category_of(cid) == "News") == {
        "train": 40, "val": 5, "test": 5
    }


def test_format_selector_prefers_requested_height():
    assert format_selector(360).startswith("bv[ext=mp4][height=360]/")


def test_fhd_download_skips_videos_without_1080p(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from preparation import download
    from preparation.download import DOWNLOAD_DEFAULTS, FHD_FORMAT_SELECTOR, download_videos

    context = SimpleNamespace(
        videos_dir=tmp_path / "videos", metadata_dir=tmp_path / "metadata",
        videos_1080p_dir=tmp_path / "videos_1080p",
        metadata_1080p_dir=tmp_path / "metadata_1080p",
    )
    commands = []

    def fake_run(command, env=None):
        commands.append(command)
        if command[-1] == "u-low":      # no 1080p format
            return 1, False, True
        if command[-1] == "u-broken":   # any other failure
            return 1, False, False
        (context.videos_1080p_dir / "News_001.mp4").write_bytes(b"x")
        return 0, False, False

    monkeypatch.setattr(download, "run_ytdlp", fake_run)
    monkeypatch.setattr(download, "valid_video", lambda path: path.is_file())
    rows = [{"content_id": "News_001", "url": "u-fhd"},
            {"content_id": "News_002", "url": "u-low"},
            {"content_id": "News_003", "url": "u-broken"}]
    settings = {**DOWNLOAD_DEFAULTS, "sleep_seconds": 0}
    result = download_videos(context, rows, settings=settings, fhd=True)

    assert {k: result[k] for k in ("present", "downloaded", "skipped", "failed")} == {
        "present": 0, "downloaded": 1, "skipped": 1, "failed": 1}
    assert result["failures"] == [{"content_id": "News_003", "reason": "download_failed"}]
    assert all(c[c.index("-f") + 1] == FHD_FORMAT_SELECTOR for c in commands)
    assert str(context.videos_1080p_dir / "News_001.%(ext)s") in commands[0]
    assert not context.videos_dir.exists()


def test_limit_per_genre_counts_present_videos_and_makes_up_for_failures(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from preparation import download
    from preparation.download import DOWNLOAD_DEFAULTS, download_videos

    videos = tmp_path / "videos"
    videos.mkdir()
    context = SimpleNamespace(videos_dir=videos, metadata_dir=tmp_path / "metadata")
    ids = ["News_001_a", "News_002_b", "News_003_c", "News_004_d",
           "Sports_001_e", "Sports_002_f", "Sports_003_g"]
    (videos / "News_003_c.mp4").write_bytes(b"x")     # already there, counts toward News
    tried = []

    def fake_run(command, env=None):
        cid = command[-1]
        tried.append(cid)
        if cid == "Sports_001_e":
            return 1, False, False
        (videos / f"{cid}.mp4").write_bytes(b"x")
        return 0, False, False

    monkeypatch.setattr(download, "run_ytdlp", fake_run)
    monkeypatch.setattr(download, "valid_video", lambda path: path.is_file())
    rows = [{"content_id": cid, "url": cid} for cid in ids]
    result = download_videos(context, rows, settings={**DOWNLOAD_DEFAULTS, "sleep_seconds": 0},
                             limit_per_genre=2)

    assert tried == ["News_001_a", "Sports_001_e", "Sports_002_f", "Sports_003_g"]
    assert {k: result[k] for k in ("present", "downloaded", "failed", "over_limit")} == {
        "present": 1, "downloaded": 3, "failed": 1, "over_limit": 2}


def test_six_keyframes_per_thirty_second_window():
    windows = build_fixed_windows(65, scene_duration=30, num_keyframes=6)
    assert [w["keyframe_timestamps"] for w in windows[:2]] == [
        [0, 5, 10, 15, 20, 25], [30, 35, 40, 45, 50, 55]
    ]
    assert windows[2]["keyframe_timestamps"] == [60]


def test_short_video_and_uneven_interval_keyframes():
    assert build_fixed_windows(3, scene_duration=30, num_keyframes=6)[0][
        "keyframe_timestamps"
    ] == [0]
    # 30 / 7 seconds apart, floored to tenths.
    assert build_fixed_windows(30, scene_duration=30, num_keyframes=7)[0][
        "keyframe_timestamps"
    ] == [0, 4.2, 8.5, 12.8, 17.1, 21.4, 25.7]


def test_ytdlp_command_for_a_corporate_proxy(tmp_path):
    from pathlib import Path

    from preparation.download import (
        DOWNLOAD_DEFAULTS, shown_proxy, ytdlp_command, ytdlp_env,
    )

    ca = tmp_path / "ca.crt"
    ca.write_text("cert")
    video, info = Path("/d/videos/v.mp4"), Path("/d/metadata/v")
    plain = ytdlp_command("https://youtu.be/x", video, info, dict(DOWNLOAD_DEFAULTS))
    assert "--proxy" not in plain and "--no-check-certificates" not in plain
    assert plain[-1] == "https://youtu.be/x"
    assert "/d/videos/v.%(ext)s" in plain

    settings = {**DOWNLOAD_DEFAULTS, "proxy": "http://p:8080", "ca_cert_file": str(ca)}
    command = ytdlp_command("https://youtu.be/x", video, info, settings)
    assert command[command.index("--proxy") + 1] == "http://p:8080"
    assert command[command.index("--compat-options") + 1] == "no-certifi"
    env = ytdlp_env(settings)
    assert env["HTTPS_PROXY"] == "http://p:8080" and env["SSL_CERT_FILE"] == str(ca)

    insecure = ytdlp_command("u", video, info, {**settings, "no_check_certificates": True})
    assert "--no-check-certificates" in insecure and "--compat-options" not in insecure
    assert shown_proxy("http://user:pw@p:8080") == "http://***@p:8080"


def test_make_split_writes_the_manifest_from_a_csv_list(tmp_path, monkeypatch):
    from pipeline_runtime import RunContext
    from preparation import cli, steps
    from preparation.manifest import read_manifest_rows, read_splits

    (tmp_path / "config.yaml").write_text(
        "extraction:\n  visual_evidence: {scene_duration: 30, num_keyframes: 6}\n"
        "preparation: {}\n",
        encoding="utf-8",
    )
    source = tmp_path / "list.csv"
    lines = ["Name,Title,URL"] + [
        f"Sports_{index:03d}.mp4,t,https://youtu.be/v{index}" for index in range(1, 11)
    ]
    source.write_text("\n".join(lines[:6]) + "\n", encoding="utf-8")
    context = RunContext.load(root=tmp_path)
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)

    steps.make_split(context, csv_file=str(source))
    assert [row["content_id"] for row in read_manifest_rows(context.manifest_path)] == [
        f"Sports_{index:03d}_v{index}" for index in range(1, 6)
    ]
    first = read_splits(context.splits_path)
    # More videos in the list keep the earlier assignments.
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    steps.make_split(context, csv_file=str(source))
    again = read_splits(context.splits_path)
    assert len(again) == 10 and all(again[cid] == split for cid, split in first.items())
    assert "create-manifest" not in steps.STEP_HANDLERS
    with pytest.raises(SystemExit):
        cli.main(["create-manifest"])


def test_keyframe_size_options_override_the_config(tmp_path, monkeypatch, capsys):
    from pipeline_runtime import RunContext
    from preparation import cli, steps

    (tmp_path / "config.yaml").write_text(
        "extraction:\n  visual_evidence: {image_resolution: [640, 360], scene_duration: 30, "
        "num_keyframes: 6}\npreparation: {}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(steps, "log_step_start", lambda *args, **kwargs: None)
    seen = []

    def fake_extract(context, selected, **kwargs):
        seen.append((context.config["extraction"]["visual_evidence"]["image_resolution"],
                     context.keyframes_dir.name))
        return {"videos": 0, "scenes": 0, "keyframes": 0, "new_frames": 0,
                "missing_video": 0, "failed": 0}

    monkeypatch.setattr(steps, "extract_keyframes", fake_extract)
    for size in ({}, {"width": 1280, "height": 720}, {"height": 480}):
        steps.keyframes(RunContext.load(root=tmp_path), content_ids=["a"], **size)
    assert seen == [([640, 360], "640_360"), ([1280, 720], "1280_720"), ([640, 480], "640_480")]
    assert cli.main(["extract-keyframes", "--width", "0"]) == 1
    assert "--width must be a positive integer" in capsys.readouterr().err
