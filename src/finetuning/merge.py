"""Pick the best LoRA checkpoint of a run and merge it into a standalone model.

An ms-swift checkpoint (it holds args.json) is merged with ``swift export``. One written by
train_lora_peft.py is merged with PEFT: the merged weights and config come from the model, and
every other file (tokenizer, processor, chat template, generation config) is copied from the base
checkpoint as it is, so extraction renders and stops exactly as with the base model.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from pipeline_logging import log_step_start

WEIGHT_SUFFIXES = (".safetensors", ".bin", ".pt", ".pth", ".gguf")


def checkpoint_trainer(checkpoint: Path) -> str:
    """swift or peft, from the files the trainer left in the checkpoint."""
    if (checkpoint / "args.json").is_file():
        return "swift"
    if (checkpoint / "adapter_config.json").is_file():
        return "peft"
    raise ValueError(f"neither args.json (ms-swift) nor adapter_config.json (PEFT) in {checkpoint}")


def base_files(base: Path) -> list[Path]:
    """The files of the base checkpoint a merged model keeps: all but the weights and config."""
    return sorted(
        path for path in base.iterdir()
        if path.is_file() and not path.name.startswith(".")
        and path.name != "config.json"
        and not path.name.endswith(WEIGHT_SUFFIXES)
        and not path.name.endswith(".safetensors.index.json")
    )


def merge_peft(checkpoint: Path, target: Path) -> None:
    import torch
    from peft import PeftModel
    from transformers import AutoModelForImageTextToText

    adapter = json.loads((checkpoint / "adapter_config.json").read_text(encoding="utf-8"))
    base = Path(adapter["base_model_name_or_path"])
    if not base.is_dir():
        raise ValueError(f"the base checkpoint of {checkpoint} is missing: {base}")
    model = AutoModelForImageTextToText.from_pretrained(base, dtype=torch.bfloat16)
    model = PeftModel.from_pretrained(model, checkpoint).merge_and_unload()
    model.save_pretrained(target)
    for path in base_files(base):
        shutil.copy2(path, target / path.name)


def find_best_checkpoint(training_dir: Path) -> tuple[Path, float | None]:
    """The checkpoint with the lowest eval_loss in the newest ms-swift run directory."""
    runs = sorted(
        (path for path in training_dir.glob("v*-*") if any(path.glob("checkpoint-*"))),
        key=lambda path: int(re.match(r"v(\d+)-", path.name).group(1)),
    )
    if not runs:
        raise ValueError(f"no ms-swift run with checkpoints under {training_dir}")
    run = runs[-1]
    checkpoints = sorted(run.glob("checkpoint-*"), key=lambda path: int(path.name.split("-")[1]))
    state = json.loads((checkpoints[-1] / "trainer_state.json").read_text(encoding="utf-8"))
    by_step = {path.name.split("-")[1]: path for path in checkpoints}
    losses = [
        (entry["eval_loss"], by_step[str(entry["step"])])
        for entry in state.get("log_history", [])
        if "eval_loss" in entry and str(entry.get("step")) in by_step
    ]
    if not losses:
        return checkpoints[-1], None
    loss, checkpoint = min(losses, key=lambda item: item[0])
    return checkpoint, loss


def merge_best(context, *, training_dir, output):
    training_dir = Path(training_dir).expanduser().resolve()
    target = Path(output).expanduser().resolve()
    checkpoint, loss = find_best_checkpoint(training_dir)
    trainer = checkpoint_trainer(checkpoint)
    log_step_start(context, "merge", checkpoint=checkpoint, eval_loss=loss, trainer=trainer,
                   output=target)
    if target.exists():
        raise ValueError(f"output already exists; choose a new directory: {target}")
    if trainer == "peft":
        merge_peft(checkpoint, target)
    else:
        subprocess.run(
            ["swift", "export", "--adapters", str(checkpoint), "--merge_lora", "true",
             "--output_dir", str(target)],
            check=True,
        )
    print(f"[MERGE] {target}\nAdd it to config models with backend: vllm to extract with it.",
          flush=True)
    return {"failure_count": 0}
