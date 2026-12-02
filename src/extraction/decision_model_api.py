"""Gemini Decisions API code shared by the IAB, segment and UMD classification steps.

The Decisions API runs on the Gemini Developer API, not Vertex AI, so it authenticates with the
cloud.gemini_api.api_key of config.yaml. extraction.decision_model sets the model and how many
questions are in flight at once.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Sequence

from artifact_io import atomic_write_json, atomic_write_jsonl, read_json, read_jsonl
from extraction.backends.gemini import (
    RESOURCE_EXHAUSTED_MAX_ATTEMPTS, RESOURCE_EXHAUSTED_RETRY_DELAY_SECONDS, _google_genai,
    _is_resource_exhausted,
)
from extraction.progress import InferenceProgress
from extraction.step_support import result, visual_rows, write_progress
from visual_sampling import timestamp_stem

DEFAULTS = {"model_id": "gemini-decision-1", "threads": 16}
# The Decisions endpoint is served on v1beta only; the SDK default (v1) answers 404.
API_VERSION = "v1beta"
OUTCOMES = ("ok", "failed")
NONE = "none"
MAX_OPTIONS = 255


def _is_rate_limited(exc: Exception) -> bool:
    """429: the Decisions API errors carry it as status_code, the other Gemini errors as code."""
    return getattr(exc, "status_code", None) == 429 or _is_resource_exhausted(exc)


# The service answers 503 (and other 5xx) for a moment under load, and a connection can drop:
# such a request is sent again after each of these waits, then fails like any other error.
UNAVAILABLE_STATUSES = {500, 502, 503, 504, 529}
UNAVAILABLE_ERRORS = {"APIConnectionError", "APITimeoutError"}
UNAVAILABLE_RETRY_DELAYS_SECONDS = (2, 5, 10, 20, 30)


def _is_unavailable(exc: Exception) -> bool:
    """A failure of the service or the connection, not of the request itself."""
    if getattr(exc, "status_code", None) in UNAVAILABLE_STATUSES:
        return True
    return any(cls.__name__ in UNAVAILABLE_ERRORS for cls in type(exc).__mro__)


class DecisionClient:
    """One single-select question per call against the Gemini Developer API."""

    def __init__(self, *, api_key: str, model_id: str, client: Any = None) -> None:
        if client is None:
            genai, types = _google_genai()
            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=300_000, retry_options=types.HttpRetryOptions(attempts=1)
                ),
            )
            if not hasattr(client, "decisions"):
                raise RuntimeError(
                    "this google-genai has no Decisions API; pip install -U 'google-genai>=3.6'"
                )
        self.client = client
        self.model_id = model_id
        self.input_tokens = 0
        self._lock = threading.Lock()

    def decide(self, input: Sequence[dict[str, str]], questions: dict[str, dict]) -> Any:
        """One request: every question is answered over the same input, which is billed once."""
        unavailable = exhausted = 0
        while True:
            try:
                response = self.client.decisions.create(
                    model=self.model_id, input=list(input), questions=questions,
                    api_version=API_VERSION,
                )
                break
            except Exception as exc:
                if _is_unavailable(exc) and unavailable < len(UNAVAILABLE_RETRY_DELAYS_SECONDS):
                    delay = UNAVAILABLE_RETRY_DELAYS_SECONDS[unavailable]
                    unavailable += 1
                elif _is_rate_limited(exc) and (
                    exhausted + 1 < RESOURCE_EXHAUSTED_MAX_ATTEMPTS
                ):
                    delay = RESOURCE_EXHAUSTED_RETRY_DELAY_SECONDS
                    exhausted += 1
                else:
                    raise
                time.sleep(delay)
        tokens = getattr(getattr(response, "usage", None), "total_input_tokens", None)
        if tokens:
            with self._lock:
                self.input_tokens += tokens
        return response

    def choose(
        self, images: Sequence[dict[str, str]], instructions: str, options: dict[str, str]
    ) -> tuple[str, float, dict[str, float]]:
        questions = {"q": {"type": "choice", "instructions": instructions, "criteria": options}}
        response = self.decide(images, questions)
        answer = (getattr(response, "answers", None) or {}).get("q")
        choice = getattr(answer, "choice", None)
        if choice not in options:
            feedback = getattr(response, "prompt_feedback", None)
            reason = getattr(feedback, "block_reason", None)
            raise RuntimeError(
                f"no usable decision answer (choice={choice!r}, block_reason={reason})"
            )
        return choice, float(answer.confidence), dict(answer.probabilities)


def decision_settings(context) -> dict:
    """extraction.decision_model (model_id, threads) with the cloud.gemini_api API key."""
    config = context.config
    if "iab" in (config.get("extraction") or {}):
        raise ValueError(
            "extraction.iab moved: model_id and threads to extraction.decision_model, "
            "api_key to cloud.gemini_api.api_key (see config.example.yaml)"
        )
    settings = {**DEFAULTS, **((config.get("extraction") or {}).get("decision_model") or {})}
    if "api_key" in settings:
        raise ValueError("extraction.decision_model.api_key moved to cloud.gemini_api.api_key")
    key = ((config.get("cloud") or {}).get("gemini_api") or {}).get("api_key")
    if not isinstance(key, str) or not key.strip() or key.strip().startswith("YOUR_"):
        raise ValueError(
            "cloud.gemini_api.api_key is missing; set a Gemini API key in config.yaml"
        )
    if not isinstance(settings["threads"], int) or settings["threads"] <= 0:
        raise ValueError("extraction.decision_model.threads must be a positive integer")
    return {**settings, "api_key": key.strip()}


def table_path(context, table: str | Path, flag: str) -> Path:
    """A class table given on the command line; relative paths resolve from the repository."""
    path = Path(table).expanduser()
    if not path.is_absolute():
        path = context.root / path
    if not path.is_file():
        raise ValueError(f"{flag} file not found: {path}")
    return path


def image_blocks(image_paths: Sequence[str | Path]) -> list[dict[str, str]]:
    return [
        {
            "type": "image",
            "mime_type": "image/png",
            "data": base64.b64encode(Path(path).read_bytes()).decode("ascii"),
        }
        for path in image_paths
    ]


def keyframe_paths(visual: dict) -> dict[int, list[str]]:
    windows = json.loads(Path(visual["timestamp_json"]).read_text(encoding="utf-8"))
    return {
        index: [str(Path(visual["frames_dir"]) / f"{timestamp_stem(t)}.png")
                for t in window["keyframe_timestamps"]]
        for index, window in enumerate(windows)
    }


def drop_stale_labels(
    output_dir: Path, identity: dict, *, force: bool, name: str, tag: str, what: str,
) -> None:
    """Labels made with another table, model or question wording are deleted first."""
    path = output_dir / name
    saved = read_json(path) if path.is_file() else None
    stale = sorted(output_dir.glob("*.jsonl")) if output_dir.is_dir() else []
    if stale and (force or saved != identity):
        why = "--force" if force else f"{what} or model changed"
        print(f"[{tag}] {why}; removing {len(stale)} label files in {output_dir}", flush=True)
        for old in stale:
            old.unlink()
    atomic_write_json(path, identity, durable=True)


def label_scenes(
    context, *, stage: str, tag: str, output_dir: Path, settings: dict, classify, split, limit,
    client_factory,
):
    """Label every pending scene with classify(client, images) and keep one JSONL per video.

    Scenes labelled by an earlier run are reused; failed ones are asked again.
    """
    visuals = visual_rows(context, split=split, limit=limit)
    rows: dict[str, dict[int, dict]] = {}
    pending: list[tuple[str, int, list[str]]] = []
    reused = 0
    for visual in visuals:
        cid = visual["content_id"]
        label_path = output_dir / f"{cid}.jsonl"
        cached = {row["scene_idx"]: row for row in read_jsonl(label_path)} if (
            label_path.is_file()
        ) else {}
        rows[cid] = {}
        for scene_idx, images in keyframe_paths(visual).items():
            row = cached.get(scene_idx)
            if row is not None and "error" not in row:
                rows[cid][scene_idx] = row
                reused += 1
            else:
                pending.append((cid, scene_idx, images))
    client = client_factory(api_key=settings["api_key"], model_id=settings["model_id"])
    locks = {cid: threading.Lock() for cid in rows}

    def label(cid: str, scene_idx: int, images: list[str]) -> str:
        row = {"content_id": cid, "scene_idx": scene_idx}
        try:
            row.update(classify(client, image_blocks(images)))
        except Exception as exc:  # one failed scene never stops the others
            row["error"] = f"{type(exc).__name__}: {exc}"
        with locks[cid]:
            rows[cid][scene_idx] = row
            atomic_write_jsonl(
                output_dir / f"{cid}.jsonl",
                [rows[cid][index] for index in sorted(rows[cid])],
                durable=True, sort_keys=False,
            )
        return "failed" if "error" in row else "ok"

    with InferenceProgress(
        total=len(pending), reused=reused, desc=output_dir.name, unit="scene", outcomes=OUTCOMES,
    ) as progress:
        executor = ThreadPoolExecutor(settings["threads"], thread_name_prefix=tag.lower())
        try:
            futures = {
                executor.submit(label, cid, scene_idx, images): (cid, scene_idx)
                for cid, scene_idx, images in pending
            }
            for future in as_completed(futures):
                cid, scene_idx = futures[future]
                outcome = future.result()
                progress.complete(outcome=outcome, task_id=f"{cid}:{scene_idx}")
                if outcome == "failed":
                    write_progress(
                        progress,
                        f"[{tag}] {cid} scene {scene_idx}: {rows[cid][scene_idx]['error']}",
                    )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
    tokens = getattr(client, "input_tokens", 0)
    if tokens:
        print(f"[{tag}] input_tokens={tokens} over {len(pending)} scene(s)", flush=True)
    failure_count = sum("error" in row for scenes in rows.values() for row in scenes.values())
    return result(stage, content_count=len(visuals), failure_count=failure_count)
