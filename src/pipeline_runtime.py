from __future__ import annotations
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import yaml
from visual_sampling import validate_sampling

# Relative to the repository root; YT_DB_PIPELINE_CONFIG selects another file.
CONFIG_PATH = Path(os.environ.get("YT_DB_PIPELINE_CONFIG") or "config.yaml")
# Generation backends an extraction.models entry may name.
GENERATION_BACKENDS = ("vllm", "gemini")
# Vertex AI connection keys; they live in cloud.vertex_api, shared by every gemini model.
VERTEX_KEYS = ("project_id", "location")


class ConfigError(RuntimeError):
    pass


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"failed to read YAML {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"YAML root must be an object: {path}")
    return value


def _require_mapping(parent: dict[str, Any], key: str) -> dict[str, Any]:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must be an object")
    return value


def _resolve(root: Path, value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty path")
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (root / path).resolve()


@dataclass(frozen=True)
class RunContext:
    """Paths and settings of one invocation.

    Preparation is shared by every Run and needs no run_id; extraction, scoring,
    fine-tuning and evaluation write under ``artifacts/runs/<run_id>``.
    """

    root: Path
    run_id: str | None
    config: dict[str, Any]
    artifact_root: Path

    @classmethod
    def load(cls, run_id: str | None = None, *, root: Path | None = None) -> "RunContext":
        repo_root = (root or Path(__file__).resolve().parents[1]).resolve()
        selected = None
        if run_id is not None:
            selected = str(run_id).strip()
            if (
                not selected
                or selected in {".", ".."}
                or Path(selected).name != selected
                or ("\\" in selected)
            ):
                raise ConfigError("run_id must be a single non-empty directory name")
        config = _load_yaml(repo_root / CONFIG_PATH)
        _validate_config(config)
        artifact_root = _resolve(
            repo_root, config.get("artifacts_root", "artifacts"), "artifacts_root"
        )
        return cls(repo_root, selected, config, artifact_root)

    @property
    def run_root(self) -> Path:
        if self.run_id is None:
            raise ConfigError("this step requires --run-id")
        return self.artifact_root / "runs" / self.run_id

    # Preparation (shared by every Run)

    @property
    def preparation_dir(self) -> Path:
        return self.artifact_root / "preparation"

    @property
    def manifest_path(self) -> Path:
        return self.preparation_dir / "manifest.csv"

    @property
    def splits_path(self) -> Path:
        return self.preparation_dir / "splits.csv"

    @property
    def data_root(self) -> Path:
        """Downloaded videos and metadata; set by preparation.data_root."""
        preparation = _require_mapping(self.config, "preparation")
        return _resolve(self.root, preparation.get("data_root"), "preparation.data_root")

    @property
    def videos_dir(self) -> Path:
        return self.data_root / "videos"

    @property
    def metadata_dir(self) -> Path:
        return self.data_root / "metadata"

    @property
    def videos_1080p_dir(self) -> Path:
        """1080p copies from download-videos --fhd; nothing else reads them."""
        return self.data_root / "videos_1080p"

    @property
    def metadata_1080p_dir(self) -> Path:
        return self.data_root / "metadata_1080p"

    @property
    def keyframes_dir(self) -> Path:
        """The extracted keyframes, at extraction.visual_evidence.image_resolution."""
        return self.sized_keyframes_dir(
            self.config["extraction"]["visual_evidence"]["image_resolution"]
        )

    def sized_keyframes_dir(self, size) -> Path:
        """keyframes/<width>_<height>/: frames of one size, extracted (extract-keyframes),
        centre-cut (crop-keyframes) or resized (resize-keyframes) from another size."""
        return self.preparation_dir / "keyframes" / f"{size[0]}_{size[1]}"

    def model_frames(self, model: str | None) -> tuple[str, tuple[int, int]] | None:
        """How one generation model's frames differ from the extracted keyframes:
        ("crop", size) for keyframe_crop, ("resize", size) for keyframe_size, else None."""
        if model is None:
            return None
        crop, size = self.keyframe_crop(model), self.keyframe_size(model)
        if crop is not None and size is not None:
            raise ConfigError(
                f"extraction.models.{model} sets both keyframe_crop and keyframe_size; keep one"
            )
        if crop is not None:
            return "crop", crop
        return None if size is None else ("resize", size)

    def model_keyframes_dir(self, model: str | None) -> Path:
        """The frames one generation model reads: cut ones when it sets keyframe_crop,
        resized ones when it sets keyframe_size."""
        frames = self.model_frames(model)
        return self.keyframes_dir if frames is None else self.sized_keyframes_dir(frames[1])

    @property
    def source_assets_dir(self) -> Path:
        return self.preparation_dir / "source_assets"

    # Run outputs

    def scene_dir(self, model: str) -> Path:
        return self.run_root / "extraction" / scene_arm(model)

    def scoring_dir(self, model: str) -> Path:
        return self.run_root / "scoring" / scene_arm(model)

    @property
    def iab_dir(self) -> Path:
        """IAB taxonomy labels of each scene (extract-iab-gt)."""
        return self.run_root / "extraction" / "scene_iab_taxonomy"

    @property
    def segment_dir(self) -> Path:
        """TV genre segment labels of each scene (extract-segment-gt)."""
        return self.run_root / "extraction" / "segment_gt"

    @property
    def umd_dir(self) -> Path:
        """UMD category labels of each video (classify-umd-categories)."""
        return self.run_root / "extraction" / "video_umd_class"

    @property
    def reports_dir(self) -> Path:
        return self.run_root / "reports"

    def prompt_path(self, schema: str | Path) -> Path:
        path = _resolve(self.root, str(schema), "--schema")
        if not path.is_file():
            raise ValueError(f"--schema prompt not found: {path}")
        return path

    # Models

    def model_settings(self, model: str) -> dict[str, Any]:
        """One generation model (a --model name) of extraction.models."""
        models = self.config["extraction"].get("models")
        value = models.get(model) if isinstance(models, dict) else None
        if isinstance(value, str):
            value = {"path": value}
        if not isinstance(value, dict):
            raise ConfigError(f"extraction.models.{model} is missing; add it to {CONFIG_PATH}")
        if value.get("backend") != "gemini":
            return value
        moved = sorted(key for key in VERTEX_KEYS if key in value)
        if moved:
            raise ConfigError(
                f"extraction.models.{model}.{', '.join(moved)} moved to cloud.vertex_api; "
                "every gemini model shares it (see config.example.yaml)"
            )
        # Vertex keys first, as they were when each entry carried them.
        return {**self.cloud_settings("vertex_api"), **value}

    def cloud_settings(self, name: str) -> dict[str, Any]:
        """Connection settings of one Google Cloud API under cloud (vertex_api, gemini_api)."""
        value = (self.config.get("cloud") or {}).get(name)
        if not isinstance(value, dict):
            raise ConfigError(f"cloud.{name} is missing; add it to {CONFIG_PATH}")
        return value

    def model_path(self, model: str) -> Path:
        return _resolve(
            self.root, self.model_settings(model).get("path"), f"extraction.models.{model}.path"
        )

    def _frame_setting(self, model: str, key: str) -> tuple[int, int] | None:
        settings = self.model_settings(model)
        value = settings.get(key)
        if value is None:
            return None
        label = f"extraction.models.{model}.{key}"
        if settings.get("backend") == "gemini":
            raise ConfigError(f"{label} applies only to backend: vllm models")
        if (
            not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(side) is not int or side <= 0 for side in value)
        ):
            raise ConfigError(f"{label} must be [width, height] in positive integers")
        return value[0], value[1]

    def keyframe_size(self, model: str) -> tuple[int, int] | None:
        """extraction.models.<model>.keyframe_size as (width, height); None when it is not set.

        The model reads keyframes resized to this size by resize-keyframes. A model with
        mm_processor_kwargs.max_soft_tokens (Gemma) resizes every image again to fill that
        budget, so the size must be one that resize leaves as it is.
        """
        size = self._frame_setting(model, "keyframe_size")
        if size is None:
            return None
        settings = self.model_settings(model)
        budget = (settings.get("mm_processor_kwargs") or {}).get("max_soft_tokens")
        config_path = self.model_path(model) / "config.json" if budget is not None else None
        if config_path is not None and config_path.is_file():
            vision = json.loads(config_path.read_text(encoding="utf-8")).get("vision_config") or {}
            patch, kernel = vision.get("patch_size"), vision.get("pooling_kernel_size")
            if patch and kernel:
                kept = soft_token_size(size, budget, patch, kernel)
                if kept != size:
                    raise ConfigError(
                        f"extraction.models.{model}.keyframe_size {list(size)} is resized again "
                        f"to {kept[0]}x{kept[1]} by max_soft_tokens {budget}; use a size it keeps, "
                        f"such as {kept_sizes(size, budget, patch, kernel)}"
                    )
        return size

    def keyframe_crop(self, model: str) -> tuple[int, int] | None:
        """extraction.models.<model>.keyframe_crop as (width, height); None when it is not set."""
        value = self._frame_setting(model, "keyframe_crop")
        if value is None:
            return None
        label = f"extraction.models.{model}.keyframe_crop"
        width, height = self.config["extraction"]["visual_evidence"]["image_resolution"]
        if value[0] > width or value[1] > height:
            raise ConfigError(
                f"{label} {list(value)} is larger than the {width}x{height} keyframes it is cut from"
            )
        return value[0], value[1]

    def step_path(self, step: str, key: str) -> Path:
        """A model path owned by one step, such as scoring.d3_path or evaluation.bge_path."""
        return _resolve(self.root, (self.config.get(step) or {}).get(key), f"{step}.{key}")

    def generation_backend(self, model: str) -> str:
        backend = self.model_settings(model).get("backend")
        if backend not in GENERATION_BACKENDS:
            raise ConfigError(
                f"extraction.models.{model}.backend must be one of {', '.join(GENERATION_BACKENDS)}"
            )
        return backend

    def max_new_tokens(self, model: str) -> int:
        value = self.model_settings(model).get("scene_max_new_tokens")
        if not isinstance(value, int) or value <= 0:
            raise ConfigError(
                f"extraction.models.{model}.scene_max_new_tokens must be a positive integer"
            )
        return value



def soft_token_size(size, budget: int, patch: int, kernel: int) -> tuple[int, int]:
    """The size Gemma's image processor (and vLLM's token count) resizes an image to:
    its area scaled to the max_soft_tokens budget, each side then floored to patch * kernel."""
    width, height = size
    unit = patch * kernel
    scale = math.sqrt(budget * kernel**2 / ((width / patch) * (height / patch)))
    return (max(unit, math.floor(width * scale / unit) * unit),
            max(unit, math.floor(height * scale / unit) * unit))


def kept_sizes(size, budget: int, patch: int, kernel: int, count: int = 3) -> str:
    """Sizes the resize keeps as they are, nearest in aspect ratio to ``size``."""
    unit = patch * kernel
    kept = [
        (w * unit, h * unit) for w in range(1, budget + 1) for h in range(1, budget // w + 1)
        if soft_token_size((w * unit, h * unit), budget, patch, kernel) == (w * unit, h * unit)
        and soft_token_size((w * unit, h * unit), budget, patch, kernel) == (w * unit, h * unit)
    ]
    ratio = size[0] / size[1]
    kept.sort(key=lambda s: (abs(math.log(s[0] / s[1] / ratio)), -s[0] * s[1]))
    return ", ".join(
        f"{w}x{h} ({(w // unit) * (h // unit)} tokens)" for w, h in kept[:count]
    )

def scene_arm(model: str) -> str:
    """Directory name of one model's scene graphs."""
    return f"graph_{model}"


def _validate_config(value: dict[str, Any]) -> None:
    """Only check what every step needs to start; everything else is read where it is used."""
    if "models" in value:
        raise ConfigError(
            "the top-level models section moved into the steps: generation models to "
            "extraction.models, models.d3.path to scoring.d3_path and models.bge.path to "
            "evaluation.bge_path (see config.example.yaml)"
        )
    _require_mapping(value, "extraction")
    visual_evidence = _require_mapping(value["extraction"], "visual_evidence")
    try:
        validate_sampling(visual_evidence["scene_duration"], visual_evidence["num_keyframes"])
    except (KeyError, ValueError) as exc:
        raise ConfigError(f"extraction.visual_evidence: {exc}") from exc
