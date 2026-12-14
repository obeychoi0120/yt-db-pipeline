#!/bin/bash
#
# LoRA fine-tuning of the student with ms-swift.
#
# Run inside the conda env that has ms-swift (requirements-finetune.txt):
#   bash src/finetuning/train_lora.sh \
#       --model <model view> --train-data <run>/sft/train.jsonl --val-data <run>/sft/val.jsonl \
#       --output-dir <run>/lora/<model> [--epochs 3] [-- extra swift sft args...]
#
# Gemma: --model must be the directory made by `python -m finetuning model-view`, so that the
# image token budget is the same as in extraction. With keyframe_size, build the dataset with
# `build-dataset --student <model>` so that it holds the resized frames.
#
# VisionPsy2 (Qwen3.5 family): --model is the checkpoint itself; the image tokens follow the
# image size, so the dataset must come from `build-dataset --student <model>` (frames already
# cut to keyframe_crop). Pass the model type, the template and the device's context length:
#   --model-type qwen3_5 --template qwen3_5 --max-length 3072
# ms-swift drops a sample longer than --max-length. The qwen3_5 template writes the empty
# think block the checkpoint's chat template pre-fills, so training matches extraction.
#
# North-Micro-Vision (cohere_compass): ms-swift has no model type for it, so it trains with
# PEFT (src/finetuning/train_lora_peft.py) in the env of requirements-finetune-peft.txt.
# The data comes from `build-dataset --student northmicro` as for VisionPsy2:
#   --trainer peft --model-type cohere_compass --max-length 3072
# The PEFT trainer renders the checkpoint's own chat template (--template is not used) and
# writes the same checkpoint layout, so `python -m finetuning merge` works the same way.
#
# The script stops before training when --model-type is not the checkpoint's own model_type
# (config.json), or when the training images are not a size the checkpoint reads as they are.
#
# GPUs: --gpus 0,1 (default: CUDA_VISIBLE_DEVICES, else every GPU). With several GPUs each
# gets its own process (DDP, NPROC_PER_NODE). One process seeing several GPUs would split the
# model across them (device_map auto), which ms-swift's Gemma 4 forward does not support:
# "Expected all tensors to be on the same device". The global batch stays 16 for any count.
#
# Optional: --trainer (swift or peft; swift), --model-type (gemma4), --template
# (gemma4_nothinking, the ms-swift default for E2B; a local directory name cannot select it),
# --lora-rank (16), --lora-alpha (32), --target-modules (all-linear), --learning-rate (1e-4),
# --max-retries (3), --max-length (tokens per sample; none by default), --per-device-batch (2;
# the global batch stays 16 through gradient accumulation).
# all-linear with the vision tower and aligner frozen adapts the language model's linear
# layers only. Plain names such as "q_proj v_proj" also match Gemma 4 vision/audio layers
# (Gemma4ClippableLinear), which PEFT cannot wrap.

set -e

MODEL_PATH=""
TRAIN_DATA=""
VAL_DATA=""
OUTPUT_DIR=""
NUM_EPOCHS=3
TRAINER=swift
MODEL_TYPE=gemma4
TEMPLATE=gemma4_nothinking
LORA_RANK=16
LORA_ALPHA=32
TARGET_MODULES="all-linear"
LEARNING_RATE=1e-4
MAX_RETRIES=3
MAX_LENGTH=""
GPUS="${CUDA_VISIBLE_DEVICES:-}"
PER_DEVICE_BATCH=2
GLOBAL_BATCH=16
EXTRA_ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --model) MODEL_PATH="$2"; shift 2 ;;
        --train-data) TRAIN_DATA="$2"; shift 2 ;;
        --val-data) VAL_DATA="$2"; shift 2 ;;
        --output-dir) OUTPUT_DIR="$2"; shift 2 ;;
        --epochs) NUM_EPOCHS="$2"; shift 2 ;;
        --trainer) TRAINER="$2"; shift 2 ;;
        --model-type) MODEL_TYPE="$2"; shift 2 ;;
        --template) TEMPLATE="$2"; shift 2 ;;
        --lora-rank) LORA_RANK="$2"; shift 2 ;;
        --lora-alpha) LORA_ALPHA="$2"; shift 2 ;;
        --target-modules) TARGET_MODULES="$2"; shift 2 ;;
        --learning-rate) LEARNING_RATE="$2"; shift 2 ;;
        --max-retries) MAX_RETRIES="$2"; shift 2 ;;
        --max-length) MAX_LENGTH="$2"; shift 2 ;;
        --per-device-batch) PER_DEVICE_BATCH="$2"; shift 2 ;;
        --gpus) GPUS="$2"; shift 2 ;;
        --) shift; EXTRA_ARGS=("$@"); break ;;
        *) echo "[ERROR] unknown argument: $1"; exit 1 ;;
    esac
done

for name in MODEL_PATH TRAIN_DATA VAL_DATA OUTPUT_DIR; do
    if [ -z "${!name}" ]; then
        echo "[ERROR] --model, --train-data, --val-data and --output-dir are required"
        exit 1
    fi
done
[ -d "$MODEL_PATH" ] || { echo "[ERROR] model directory not found: $MODEL_PATH"; exit 1; }
for path in "$TRAIN_DATA" "$VAL_DATA"; do
    [ -s "$path" ] || { echo "[ERROR] dataset missing or empty: $path"; exit 1; }
done
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "$TRAINER" in
    swift)
        # The pip package named "swift" is OpenStack Swift, not ms-swift: never auto-install it.
        command -v swift >/dev/null 2>&1 \
            || { echo "[ERROR] 'swift' (ms-swift) not found; activate its env"; exit 1; } ;;
    peft)
        python -c "import peft, transformers" 2>/dev/null \
            || { echo "[ERROR] peft not found; activate the env of requirements-finetune-peft.txt"; exit 1; } ;;
    *) echo "[ERROR] --trainer must be swift or peft: $TRAINER"; exit 1 ;;
esac
read -r -a TARGET_MODULE_LIST <<< "$TARGET_MODULES"
LENGTH_ARGS=()
if [ -n "$MAX_LENGTH" ]; then
    if [ "$TRAINER" = peft ]; then LENGTH_ARGS=(--max-length "$MAX_LENGTH")
    else LENGTH_ARGS=(--max_length "$MAX_LENGTH"); fi
fi

# The checkpoint decides what is trained, whatever its directory is called: stop when it is
# not the model the arguments name, or when its processor would resize the training images.
python - "$MODEL_PATH" "$MODEL_TYPE" "$TRAIN_DATA" <<'PY' || exit 1
import json, sys
from pathlib import Path

model_path, model_type, train_data = sys.argv[1:]
config_path = Path(model_path) / "config.json"
if not config_path.is_file():
    sys.exit(f"[ERROR] no config.json in the model directory: {model_path}")
config = json.loads(config_path.read_text(encoding="utf-8"))
actual = config.get("model_type")
resolved = Path(model_path).resolve()
weights = sorted(Path(model_path).glob("*.safetensors"))
if weights:
    resolved = weights[0].resolve().parent
if actual != model_type:
    sys.exit(
        f"[ERROR] --model-type is {model_type} but the checkpoint is {actual}: {resolved}\n"
        f"        Pass --model-type {actual} with its template, or the checkpoint you meant. "
        "A directory made by `python -m finetuning model-view` is the Gemma checkpoint "
        "whatever its name."
    )
vision = config.get("vision_config") or {}
unit = (vision.get("patch_size") or 0) * (vision.get("spatial_merge_size") or 0)
if unit:
    with open(train_data, encoding="utf-8") as handle:
        images = json.loads(handle.readline()).get("images") or []
    if images:
        from PIL import Image

        with Image.open(images[0]) as image:
            width, height = image.size
        if width % unit or height % unit:
            sys.exit(
                f"[ERROR] the training images are {width}x{height}, which a {actual} checkpoint "
                f"resizes to a multiple of {unit}: {images[0]}\n"
                "        Build the dataset with `python -m finetuning build-dataset --student "
                "<model>` so that it holds the frames made for this model (keyframe_crop, "
                "keyframe_size)."
            )
print(f"checkpoint={resolved} model_type={actual}")
PY

[ -n "$GPUS" ] || GPUS=$(nvidia-smi --query-gpu=index --format=csv,noheader | paste -sd, -)
GPU_COUNT=$(echo "$GPUS" | tr ',' '\n' | grep -c .)
[ "$GPU_COUNT" -ge 1 ] || { echo "[ERROR] no GPU to train on"; exit 1; }
export CUDA_VISIBLE_DEVICES="$GPUS"
if [ "$GPU_COUNT" -gt 1 ]; then
    export NPROC_PER_NODE="$GPU_COUNT"
else
    unset NPROC_PER_NODE
fi
GRAD_ACCUM=$(( (GLOBAL_BATCH + PER_DEVICE_BATCH * GPU_COUNT - 1) / (PER_DEVICE_BATCH * GPU_COUNT) ))

echo "trainer=$TRAINER model=$MODEL_PATH type=$MODEL_TYPE train=$TRAIN_DATA val=$VAL_DATA out=$OUTPUT_DIR epochs=$NUM_EPOCHS"
echo "gpus=$GPUS processes=$GPU_COUNT batch=$PER_DEVICE_BATCH x $GPU_COUNT x $GRAD_ACCUM (accumulation)"

run_peft() {
    # One run directory per fresh start, named like ms-swift's (v<N>-<time>); a resumed run
    # keeps writing to the directory of its checkpoint.
    local run_dir resume_args=() launcher=(python)
    if [ -n "$1" ]; then
        run_dir=$(dirname "$1")
        resume_args=(--resume-from-checkpoint "$1")
        echo "[resume] $1"
    else
        local last
        last=$(find "$OUTPUT_DIR" -mindepth 1 -maxdepth 1 -type d -name 'v*-*' -printf '%f\n' \
            | sed -nE 's/^v([0-9]+)-.*/\1/p' | sort -n | tail -1)
        run_dir="$OUTPUT_DIR/v$(( ${last:--1} + 1 ))-$(date +%Y%m%d-%H%M%S)"
    fi
    [ "$GPU_COUNT" -gt 1 ] && launcher=(torchrun --standalone --nproc_per_node "$GPU_COUNT")
    PYTORCH_CUDA_ALLOC_CONF="${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}" \
    PYTHONPATH="$SRC_DIR${PYTHONPATH:+:$PYTHONPATH}" "${launcher[@]}" -m finetuning.train_lora_peft \
        --model "$MODEL_PATH" \
        --train-data "$TRAIN_DATA" \
        --val-data "$VAL_DATA" \
        --run-dir "$run_dir" \
        --epochs "$NUM_EPOCHS" \
        --lora-rank "$LORA_RANK" \
        --lora-alpha "$LORA_ALPHA" \
        --target-modules "${TARGET_MODULE_LIST[@]}" \
        --learning-rate "$LEARNING_RATE" \
        --per-device-batch "$PER_DEVICE_BATCH" \
        --grad-accum "$GRAD_ACCUM" \
        --seed 42 \
        "${LENGTH_ARGS[@]}" \
        "${resume_args[@]}" \
        "${EXTRA_ARGS[@]}"
}

run_sft() {
    if [ "$TRAINER" = peft ]; then run_peft "$1"; return; fi
    local resume_args=()
    [ -n "$1" ] && resume_args=(--resume_from_checkpoint "$1") && echo "[resume] $1"
    swift sft \
        --model "$MODEL_PATH" \
        --model_type "$MODEL_TYPE" \
        --template "$TEMPLATE" \
        --dataset "$TRAIN_DATA" \
        --val_dataset "$VAL_DATA" \
        --tuner_type lora \
        --lora_rank "$LORA_RANK" \
        --lora_alpha "$LORA_ALPHA" \
        --target_modules "${TARGET_MODULE_LIST[@]}" \
        --freeze_vit true \
        --freeze_aligner true \
        --learning_rate "$LEARNING_RATE" \
        --num_train_epochs "$NUM_EPOCHS" \
        --per_device_train_batch_size "$PER_DEVICE_BATCH" \
        --per_device_eval_batch_size 4 \
        --gradient_accumulation_steps "$GRAD_ACCUM" \
        --lr_scheduler_type cosine \
        --warmup_ratio 0.1 \
        --weight_decay 0.01 \
        --max_grad_norm 1.0 \
        --save_strategy epoch \
        --eval_strategy epoch \
        --logging_steps 50 \
        --output_dir "$OUTPUT_DIR" \
        --torch_dtype bfloat16 \
        --seed 42 \
        "${LENGTH_ARGS[@]}" \
        "${resume_args[@]}" \
        "${EXTRA_ARGS[@]}"
}

# If the process crashes, resume from the newest checkpoint written by THIS invocation.
mkdir -p "$OUTPUT_DIR"
START_MARK="$OUTPUT_DIR/.run_started_$$"
touch "$START_MARK"
trap 'rm -f "$START_MARK"' EXIT

attempt=0
while true; do
    LATEST=""
    if [ "$attempt" -gt 0 ]; then
        LATEST=$(find "$OUTPUT_DIR" -mindepth 2 -maxdepth 2 -type d -name 'checkpoint-*' \
            -newer "$START_MARK" -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -1 | cut -d' ' -f2-)
    fi
    if run_sft "$LATEST"; then break; fi
    attempt=$((attempt + 1))
    [ "$attempt" -ge "$MAX_RETRIES" ] && { echo "[ERROR] training failed $attempt times"; exit 1; }
    echo "[retry] swift sft failed (attempt $attempt); restarting in 10s"
    sleep 10
done

echo "Done. Merge the best checkpoint with:"
echo "  python -m finetuning merge --training-dir $OUTPUT_DIR --output <new model dir>"
