"""PEFT LoRA path (train_lora.sh --trainer peft): records, label masking and the merge choice."""

import json

import pytest

from finetuning.dataset import IMAGE_TAG, build_record
from finetuning.merge import base_files, checkpoint_trainer
from finetuning.train_lora_peft import (
    IGNORE_INDEX,
    answer_window,
    check_transformers,
    encode,
    pad_tokens,
    record_conversation,
    target_pattern,
    within_length,
)
from finetuning import train_lora_peft

import re


class FakeTokenizer:
    """One token per character; image placeholders expand to three tokens each."""

    def __call__(self, text, add_special_tokens=False):
        return {"input_ids": [ord(char) for char in text]}


class FakeProcessor:
    tokenizer = FakeTokenizer()

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False):
        text = "<s>"
        for message in messages:
            if message["role"] == "user":
                text += "U:" + "".join(
                    "@" if part["type"] == "image" else part["text"] for part in message["content"]
                ) + ";"
            else:
                text += "A:" + message["content"] + ";"
        return text + ("A:" if add_generation_prompt else "")

    def __call__(self, text, images=(), add_special_tokens=False, return_tensors=None):
        ids = [ord(char) for char in text[0].replace("@", "@@@")]
        return {"input_ids": [ids], "attention_mask": [[1] * len(ids)],
                "pixel_values": f"{len(images)} images"}


class FakeImage:
    def close(self):
        pass


def record(prompt="describe", answer="cat", images=("a.png", "b.png")):
    return build_record(prompt, answer, list(images), "Sports_001", 3)


def test_image_tag_matches_the_dataset():
    assert train_lora_peft.IMAGE_TAG == IMAGE_TAG


def test_record_becomes_images_then_prompt():
    paths, user, answer = record_conversation(record())
    assert paths == ["a.png", "b.png"] and answer == "cat"
    assert user == [{"role": "user", "content": [
        {"type": "image"}, {"type": "image"}, {"type": "text", "text": "describe"},
    ]}]


def test_record_with_wrong_image_tags_is_rejected():
    broken = record()
    broken["images"].append("c.png")
    with pytest.raises(ValueError, match="3 <image> tags"):
        record_conversation(broken)
    late = record(prompt="describe <image> again")
    with pytest.raises(ValueError, match="followed by the prompt"):
        record_conversation(late)


def test_labels_cover_the_answer_and_turn_end_only():
    sample = encode(FakeProcessor(), record(), image_loader=lambda path: FakeImage())
    text = "".join(chr(token) for token in sample["input_ids"])
    assert text == "<s>U:@@@@@@describe;A:cat;"
    trained = [chr(token) for token in sample["labels"] if token != IGNORE_INDEX]
    assert "".join(trained) == "cat;"
    assert len(sample["labels"]) == len(sample["input_ids"])
    assert sample["labels"][:-4] == [IGNORE_INDEX] * (len(text) - 4)
    assert sample["pixel_values"] == "2 images"


def test_template_that_does_not_keep_the_prompt_as_prefix_is_rejected():
    class Reordering(FakeProcessor):
        def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False):
            text = super().apply_chat_template(messages, tokenize, add_generation_prompt)
            return text if add_generation_prompt else "!" + text

    with pytest.raises(ValueError, match="prefix"):
        encode(Reordering(), record(), image_loader=lambda path: FakeImage())


def test_padding_and_answer_window():
    samples = [
        {"input_ids": [1, 2, 3, 4, 5], "attention_mask": [1] * 5,
         "labels": [IGNORE_INDEX] * 3 + [4, 5]},
        {"input_ids": [1, 2, 3], "attention_mask": [1] * 3, "labels": [IGNORE_INDEX, 2, 3]},
    ]
    padded = pad_tokens(samples, pad_id=0)
    assert padded["input_ids"][1] == [1, 2, 3, 0, 0]
    assert padded["attention_mask"][1] == [1, 1, 1, 0, 0]
    assert padded["labels"][1] == [IGNORE_INDEX, 2, 3, IGNORE_INDEX, IGNORE_INDEX]
    # The earliest answer token is at index 1; nothing can be cut before index 0.
    assert answer_window(padded) == 0
    late = pad_tokens(samples[:1], pad_id=0)
    # Answer starts at index 3: keep the logits from index 2, which predict it.
    assert answer_window(late) == 3
    assert late["labels"] == [[IGNORE_INDEX, 4, 5]]


def test_longer_than_max_length_is_dropped():
    records = ["a", "b", "c"]
    assert within_length(records, [10, 30, 20], 20) == (["a", "c"], 1)
    assert within_length(records, [10, 30, 20], None) == (records, 0)


def test_lora_targets_only_language_model_layers():
    pattern = re.compile(target_pattern(["all-linear"]))
    assert pattern.match("model.language_model.layers.0.self_attn.q_proj")
    assert pattern.match("model.language_model.layers.27.mlp.down_proj")
    assert not pattern.match("model.visual.blocks.0.attn.proj")
    assert not pattern.match("model.visual.merger.linear_fc1")
    assert not pattern.match("lm_head")
    only_q = re.compile(target_pattern(["q_proj"]))
    assert only_q.match("model.language_model.layers.3.self_attn.q_proj")
    assert not only_q.match("model.language_model.layers.3.self_attn.v_proj")


def test_transformers_with_the_wrong_rope_is_refused():
    for version in ("5.17.0", "5.19.0", "5.20.2"):
        with pytest.raises(RuntimeError, match="RoPE"):
            check_transformers("cohere_compass", version)
    for version in ("5.16.1", "5.21.0"):
        check_transformers("cohere_compass", version)
    check_transformers("gemma4", "5.19.0")
    # An environment whose transformers lacks the model (the ms-swift one, 5.14.1).
    with pytest.raises(RuntimeError, match="no model type 'cohere_compass'.*northmicro_ft"):
        check_transformers("cohere_compass", "5.14.1", known={"gemma4": "Gemma4Config"})
    check_transformers("cohere_compass", "5.16.1", known={"cohere_compass": "CohereCompassConfig"})


def test_merge_tool_follows_the_checkpoint(tmp_path):
    swift = tmp_path / "swift"
    swift.mkdir()
    (swift / "args.json").write_text("{}")
    (swift / "adapter_config.json").write_text("{}")
    peft = tmp_path / "peft"
    peft.mkdir()
    (peft / "adapter_config.json").write_text("{}")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert checkpoint_trainer(swift) == "swift"
    assert checkpoint_trainer(peft) == "peft"
    with pytest.raises(ValueError, match="adapter_config.json"):
        checkpoint_trainer(empty)


def test_merged_model_keeps_the_base_tokenizer_and_processor_files(tmp_path):
    for name in ("config.json", "model.safetensors", "model.safetensors.index.json",
                 "tokenizer.json", "tokenizer_config.json", "chat_template.jinja",
                 "generation_config.json", "preprocessor_config.json", ".gitattributes"):
        (tmp_path / name).write_text(json.dumps({}))
    (tmp_path / ".cache").mkdir()
    assert [path.name for path in base_files(tmp_path)] == [
        "chat_template.jinja", "generation_config.json", "preprocessor_config.json",
        "tokenizer.json", "tokenizer_config.json",
    ]
