"""LoRA fine-tuning with PEFT, for a student that ms-swift does not support (North-Micro-Vision).

Run it through ``train_lora.sh --trainer peft``, which checks the checkpoint, picks the GPUs and
the run directory, and resumes after a crash.

It reads the records ``build-dataset --student <model>`` writes and renders them with the
checkpoint's own chat template, the one the vLLM extraction backend uses, so the model trains on
the prompt it is asked with: the images first, then the prompt, in one user turn. The loss covers
the answer and the end-of-turn token after it. LoRA adapts the language model's linear layers;
the vision tower and its merger stay frozen (ms-swift's all-linear with freeze_vit and
freeze_aligner).

Checkpoints go to ``<run dir>/checkpoint-<step>`` with trainer_state.json, the layout ms-swift
writes, so ``python -m finetuning merge`` picks the one with the lowest eval_loss.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# finetuning.dataset.IMAGE_TAG; not imported so that this env needs no pipeline dependencies.
IMAGE_TAG = "<image>"
IGNORE_INDEX = -100
# Per-token inputs, padded per batch; every other processor output is stacked along dim 0.
TOKEN_KEYS = ("input_ids", "attention_mask", "mm_token_type_ids", "token_type_ids")
LINEAR_NAMES = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
# transformers releases that run cohere_compass with the wrong text RoPE layout; the model's
# answers fall to near chance (huggingface/transformers#49715, fixed in 5.21).
BROKEN_ROPE = {"cohere_compass": ((5, 17), (5, 21))}


def check_transformers(model_type: str, version: str, known=None) -> None:
    """Refuse a transformers that cannot build the model, or builds it with a known bug.

    ``known`` holds the model types this transformers has (CONFIG_MAPPING_NAMES); without
    the model's type, AutoProcessor falls back to a bare tokenizer and training fails late.
    """
    if known is not None and model_type not in known:
        raise RuntimeError(
            f"transformers {version} has no model type {model_type!r}; run in the environment "
            "with requirements-finetune-peft.txt (northmicro_ft), not the ms-swift one"
        )
    span = BROKEN_ROPE.get(model_type)
    if span is None:
        return
    release = tuple(int(part) for part in version.split(".")[:2])
    if span[0] <= release < span[1]:
        raise RuntimeError(
            f"transformers {version} runs {model_type} with the wrong text RoPE "
            "(huggingface/transformers#49715); install requirements-finetune-peft.txt (5.16.x)"
        )


def target_pattern(names: list[str]) -> str:
    """A PEFT target_modules regex over the language model's decoder layers only."""
    if names == ["all-linear"]:
        names = list(LINEAR_NAMES)
    alternatives = "|".join(sorted(set(names)))
    return rf"^model\.language_model\.layers\.\d+\..*\b({alternatives})$"


def record_conversation(record: dict) -> tuple[list[str], list[dict], str]:
    """The image paths, the user turn (images, then the prompt) and the answer of one record."""
    messages = record.get("messages") or []
    label = f"{record.get('content_id')} scene {record.get('scene_idx')}"
    if [message.get("role") for message in messages] != ["user", "assistant"]:
        raise ValueError(f"{label}: a record must be one user turn and one assistant turn")
    paths = list(record.get("images") or [])
    content = messages[0]["content"]
    head = IMAGE_TAG * len(paths)
    prompt = content[len(head):]
    if not content.startswith(head) or IMAGE_TAG in prompt:
        raise ValueError(
            f"{label}: the user turn must be {len(paths)} {IMAGE_TAG} tags followed by the prompt"
        )
    user = [{"type": "image"} for _ in paths] + [{"type": "text", "text": prompt}]
    return paths, [{"role": "user", "content": user}], messages[1]["content"]


def load_image(path: str):
    """As the extraction backend loads a keyframe (extraction.evidence.load_images)."""
    from PIL import Image

    with Image.open(path) as image:
        return image.convert("RGB")


def encode(processor, record: dict, image_loader=load_image) -> dict:
    """Token ids, labels and image inputs of one record; labels mask the prompt."""
    paths, user, answer = record_conversation(record)
    prompt_text = processor.apply_chat_template(user, tokenize=False, add_generation_prompt=True)
    full_text = processor.apply_chat_template(
        user + [{"role": "assistant", "content": answer}], tokenize=False
    )
    if not full_text.startswith(prompt_text):
        raise ValueError("the chat template does not render the prompt as a prefix of the turn")
    suffix_ids = list(
        processor.tokenizer(full_text[len(prompt_text):], add_special_tokens=False)["input_ids"]
    )
    images = [image_loader(path) for path in paths]
    try:
        inputs = processor(
            text=[full_text], **({"images": images} if images else {}),
            add_special_tokens=False, return_tensors="pt",
        )
    finally:
        for image in images:
            image.close()
    ids = [int(value) for value in inputs["input_ids"][0]]
    # The answer follows a special token, so it tokenizes the same alone as in the turn.
    if not suffix_ids or ids[-len(suffix_ids):] != suffix_ids:
        raise ValueError(
            f"{record.get('content_id')} scene {record.get('scene_idx')}: the answer tokens are "
            "not the end of the rendered turn"
        )
    sample = {key: value for key, value in inputs.items() if key not in TOKEN_KEYS}
    for key in TOKEN_KEYS:
        if key in inputs:
            sample[key] = [int(value) for value in inputs[key][0]]
    sample["labels"] = [IGNORE_INDEX] * (len(ids) - len(suffix_ids)) + suffix_ids
    return sample


def pad_tokens(samples: list[dict], pad_id: int) -> dict[str, list[list[int]]]:
    """Right-pad the per-token inputs of a batch to its longest sample."""
    width = max(len(sample["input_ids"]) for sample in samples)
    fill = {"input_ids": pad_id, "labels": IGNORE_INDEX}
    return {
        key: [sample[key] + [fill.get(key, 0)] * (width - len(sample[key])) for sample in samples]
        for key in (*TOKEN_KEYS, "labels")
        if key in samples[0]
    }


def answer_window(padded: dict[str, list[list[int]]]) -> int:
    """Cut the labels to the last positions that hold an answer token, and return how many.

    The model then computes logits for those positions only (logits_to_keep): a 262K-token
    vocabulary over the whole prompt does not fit a 24 GB GPU, and the prompt has no loss.
    The window starts one position before the earliest answer token, whose logits predict it;
    the causal LM loss shifts the cut labels as it shifts whole ones. 0 keeps every position.
    """
    labels = padded["labels"]
    width = len(labels[0])
    starts = [next((i for i, value in enumerate(row) if value != IGNORE_INDEX), width)
              for row in labels]
    keep = width - min(starts) + 1
    if keep >= width:
        return 0
    padded["labels"] = [row[width - keep:] for row in labels]
    return keep


class Collator:
    def __init__(self, pad_id: int):
        self.pad_id = pad_id

    def __call__(self, samples: list[dict]) -> dict:
        import torch

        padded = pad_tokens(samples, self.pad_id)
        keep = answer_window(padded)
        batch = {key: torch.tensor(value) for key, value in padded.items()}
        for key in samples[0]:
            if key not in batch:
                batch[key] = torch.cat([sample[key] for sample in samples])
        if keep:
            batch["logits_to_keep"] = keep
        return batch


class SftDataset:
    """Map-style dataset that encodes a record when it is read (images are not kept)."""

    def __init__(self, records: list[dict], processor):
        self.records = records
        self.processor = processor

    def __len__(self):
        return len(self.records)

    def __getitem__(self, index):
        return encode(self.processor, self.records[index])


def read_records(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def within_length(records: list[dict], lengths: list[int], max_length: int | None):
    """The records whose rendered turn fits max_length, as ms-swift drops longer samples."""
    if max_length is None:
        return records, 0
    kept = [record for record, length in zip(records, lengths) if length <= max_length]
    return kept, len(records) - len(kept)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True)
    parser.add_argument("--train-data", required=True)
    parser.add_argument("--val-data", required=True)
    parser.add_argument("--run-dir", required=True, help="where the checkpoints of this run go")
    parser.add_argument("--resume-from-checkpoint")
    parser.add_argument("--epochs", type=float, default=3)
    parser.add_argument("--lora-rank", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--lora-dropout", type=float, default=0.05)
    parser.add_argument("--target-modules", nargs="+", default=["all-linear"])
    parser.add_argument("--learning-rate", type=float, default=1e-4)
    parser.add_argument("--per-device-batch", type=int, default=2)
    parser.add_argument("--grad-accum", type=int, default=1)
    parser.add_argument("--max-length", type=int)
    parser.add_argument("--logging-steps", type=int, default=50)
    parser.add_argument("--max-steps", type=int, default=-1, help="for a smoke test")
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    import torch
    import transformers
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForImageTextToText, AutoProcessor, Trainer, TrainingArguments

    config = json.loads((Path(args.model) / "config.json").read_text(encoding="utf-8"))
    from transformers.models.auto.configuration_auto import CONFIG_MAPPING_NAMES

    check_transformers(config.get("model_type", ""), transformers.__version__,
                       known=CONFIG_MAPPING_NAMES)
    processor = AutoProcessor.from_pretrained(args.model)
    splits = {}
    for name, path in (("train", args.train_data), ("val", args.val_data)):
        records = read_records(path)
        lengths = [len(encode(processor, record)["input_ids"]) for record in records]
        kept, dropped = within_length(records, lengths, args.max_length)
        if not kept:
            raise RuntimeError(f"no {name} record fits --max-length {args.max_length}: {path}")
        print(f"[DATA] {name}: {len(kept)} records, {dropped} longer than --max-length dropped, "
              f"longest {max(lengths)} tokens", flush=True)
        splits[name] = SftDataset(kept, processor)

    model = AutoModelForImageTextToText.from_pretrained(
        args.model, dtype=torch.bfloat16, attn_implementation="sdpa"
    )
    model.config.use_cache = False
    model = get_peft_model(model, LoraConfig(
        r=args.lora_rank, lora_alpha=args.lora_alpha, lora_dropout=args.lora_dropout,
        target_modules=target_pattern(args.target_modules),
    ))
    if not any(".language_model." in name for name, _ in model.named_parameters()
               if "lora_" in name):
        raise RuntimeError("no LoRA layer was placed in the language model")
    model.print_trainable_parameters()

    run_dir = Path(args.run_dir)
    training = TrainingArguments(
        output_dir=str(run_dir),
        num_train_epochs=args.epochs,
        max_steps=args.max_steps,
        per_device_train_batch_size=args.per_device_batch,
        per_device_eval_batch_size=args.per_device_batch,
        gradient_accumulation_steps=args.grad_accum,
        learning_rate=args.learning_rate,
        lr_scheduler_type="cosine",
        warmup_steps=0.1,
        weight_decay=0.01,
        max_grad_norm=1.0,
        save_strategy="epoch" if args.max_steps < 0 else "steps",
        eval_strategy="epoch" if args.max_steps < 0 else "steps",
        save_steps=max(args.max_steps, 1),
        eval_steps=max(args.max_steps, 1),
        logging_steps=args.logging_steps,
        bf16=True,
        gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
        # PeftModel.forward takes **kwargs, so Trainer cannot find the labels by itself and
        # would report no eval_loss.
        label_names=["labels"],
        prediction_loss_only=True,
        remove_unused_columns=False,
        dataloader_num_workers=4,
        ddp_find_unused_parameters=False,
        report_to="none",
        seed=args.seed,
    )
    if training.process_index == 0:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "peft_train_args.json").write_text(json.dumps({
            **vars(args),
            "target_pattern": target_pattern(args.target_modules),
            "records": {name: len(dataset) for name, dataset in splits.items()},
            "versions": {"torch": torch.__version__, "transformers": transformers.__version__},
        }, indent=2) + "\n", encoding="utf-8")
    trainer = Trainer(
        model=model,
        args=training,
        train_dataset=splits["train"],
        eval_dataset=splits["val"],
        data_collator=Collator(processor.tokenizer.pad_token_id),
    )
    trainer.train(resume_from_checkpoint=args.resume_from_checkpoint)
    return 0


if __name__ == "__main__":
    sys.exit(main())
