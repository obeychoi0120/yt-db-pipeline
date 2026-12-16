#!/usr/bin/env bash
# 실행: bash run_script.sh (conda 환경은 아래 MAIN_ENV, FT_ENV로 스크립트가 바꿉니다)
# 돌릴 줄만 남기고 나머지는 앞에 #을 붙여 주석 처리하세요.
# 모든 단계는 다시 실행하면 끝난 부분을 건너뜁니다.
#
# 분할 사용: val은 프롬프트 개선(2~4단계), train·val은 LoRA 학습(5단계),
# test는 최종 평가(6단계)에서만 봅니다. 프롬프트를 고칠 때 test 결과를 보지 마세요.
cd "$(dirname "$0")"
export PYTHONPATH=src
# bash로 실행한 스크립트에서 conda activate를 쓰려면 conda 셸 함수를 먼저 불러와야 합니다.
eval "$(conda shell.bash hook)"
# 한 단계가 실패하면 그 자리에서 멈춥니다(실패한 단계의 결과로 다음 단계를 돌리지 않도록).
set -e

MAIN_ENV=vc_cloud   # 준비·추출·채점·평가 환경 (requirements-main.txt, requirements-scoring.txt)
FT_ENV=gemma_ft     # LoRA 학습·병합 환경 (requirements-finetune.txt)
conda activate $MAIN_ENV

RUN_ID=R01
PROMPT=prompts/scene_graph_v8_2.md
# 채점 Judge: vllm-sr 서버의 d3는 첫 줄, GPU마다 d3를 직접 올리려면 둘째 줄,
# Gemini Decisions API(GPU 불필요, 장면당 약 1원)는 셋째 줄. Judge를 바꾸면 기존 점수는 다시 채점됩니다.
#   서버 실행 (다른 터미널): vllm-sr serve vllm-sr/d3-mini -e -dp 4 --device-ids 0,1,2,3 --startup-timeout 7200
JUDGE="--d3-server http://localhost:8899"
# JUDGE=""
# JUDGE="--judge gemini"

# 1. Preparation: manifest, 분할, 다운로드, 키프레임
python -m preparation make-split
python -m preparation download-videos
python -m preparation extract-keyframes

# 2. Extraction: 교사(Gemini)는 전체(학습 정답과 평가 기준), 학생(Gemma)은 val
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemini
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemma4_e2b --split val
# (선택) 영상별 UMD 소분류: Gemini Decisions API(cloud.gemini_api의 API 키)
# python -m extraction classify-umd-categories --run-id $RUN_ID

# 3. Scoring: 교사는 전체(5단계 점수 필터에 필요), 비교와 보고서는 val
python -m scoring judge-precision --run-id $RUN_ID --target gemini $JUDGE
python -m scoring judge-precision --run-id $RUN_ID --target gemma4_e2b --split val $JUDGE
python -m scoring judge-recall --run-id $RUN_ID --targets gemini gemma4_e2b --split val $JUDGE
python -m scoring report --run-id $RUN_ID --targets gemini gemma4_e2b --split val

# 4. 프롬프트 개선: 3단계 val 보고서를 보고 수동으로 진행. 고친 프롬프트는 새 RUN_ID로 2단계부터 다시

# 5-1. LoRA 데이터: train·val의 교사 장면 중 점수 0.7 미만은 제외
python -m finetuning build-dataset --run-id $RUN_ID --schema $PROMPT --min-scene-score 0.7
python -m finetuning model-view --model gemma4_e2b --output artifacts/runs/$RUN_ID/models/gemma4_e2b_view

# 5-2. LoRA 학습과 병합: ms-swift가 있는 FT_ENV에서 실행
#   GPU는 CUDA_VISIBLE_DEVICES 또는 train_lora.sh의 --gpus 0,1로 정합니다(vllm-sr이 쓰는 GPU는 빼기).
conda activate $FT_ENV
MODEL_VIEW=artifacts/models/gemma4_e2b_view
TRAIN_DATA=artifacts/runs/$RUN_ID/sft/train.jsonl
VAL_DATA=artifacts/runs/$RUN_ID/sft/val.jsonl
LORA_DIR=artifacts/runs/$RUN_ID/lora/gemma4_e2b
bash src/finetuning/train_lora.sh --model $MODEL_VIEW --train-data $TRAIN_DATA --val-data $VAL_DATA --output-dir $LORA_DIR --epochs 3
python -m finetuning merge --training-dir $LORA_DIR --output artifacts/models/gemma4_e2b_lora
conda activate $MAIN_ENV

# 6. 최종 평가 (test): 먼저 config.yaml의 extraction.models에 gemma4_e2b_lora를 추가
#   (gemma4_e2b와 같은 설정에 path만 병합한 모델 디렉터리로)
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemma4_e2b --split test
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemma4_e2b_lora --split test
python -m scoring judge-precision --run-id $RUN_ID --target gemma4_e2b --split test $JUDGE
python -m scoring judge-precision --run-id $RUN_ID --target gemma4_e2b_lora --split test $JUDGE
python -m scoring judge-recall --run-id $RUN_ID --targets gemini gemma4_e2b gemma4_e2b_lora --split test $JUDGE
python -m scoring report --run-id $RUN_ID --targets gemma4_e2b gemma4_e2b_lora --split test
python -m scoring calc-f1-agreement --run-id $RUN_ID --students gemma4_e2b gemma4_e2b_lora --split test

# ---------------------------------------------------------------------------------------------
# VisionPsy2-850M을 학생으로 쓸 때: 위 gemma4_e2b 줄 대신 아래 줄을 씁니다(주석을 풀어서 실행).
#   config.yaml의 extraction.models에 visionpsy2(image_resolution: [640, 352])가 있어야 합니다.
#   교사(Gemini) 추출·채점은 위 2·3단계 그대로이고, 프롬프트는 기기 Context Length 3,072에
#   들어가는 prompts/scene_graph_v10.md를 씁니다.
#
# 1'. 640x360 키프레임의 위아래를 잘라 640x352 프레임을 만듭니다(extract-keyframes 뒤에 한 번).
# python -m preparation crop-keyframes --from 640_360 --width 640 --height 352
#
# 2'·3'. 학생 추출과 채점 (val)
# python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model visionpsy2 --split val
# python -m scoring judge-precision --run-id $RUN_ID --target visionpsy2 --split val $JUDGE
# python -m scoring judge-recall --run-id $RUN_ID --targets gemini visionpsy2 --split val $JUDGE
# python -m scoring report --run-id $RUN_ID --targets gemini visionpsy2 --split val
#
# 5'. LoRA: 데이터는 sft/visionpsy2/에 잘라 낸 프레임 경로로 만들어지고, model-view는 필요 없습니다.
# python -m finetuning build-dataset --run-id $RUN_ID --schema $PROMPT --student visionpsy2 --min-scene-score 0.7
# conda activate $FT_ENV
# VP2_MODEL=/path/to/models/VisionPsy2-850M
# VP2_DATA=artifacts/runs/$RUN_ID/sft/visionpsy2
# VP2_LORA_DIR=artifacts/runs/$RUN_ID/lora/visionpsy2
# bash src/finetuning/train_lora.sh --model $VP2_MODEL --model-type qwen3_5 --template qwen3_5 \
#     --train-data $VP2_DATA/train.jsonl --val-data $VP2_DATA/val.jsonl --output-dir $VP2_LORA_DIR \
#     --epochs 3 --max-length 3072
# python -m finetuning merge --training-dir $VP2_LORA_DIR --output artifacts/models/visionpsy2_lora
# conda activate $MAIN_ENV
#
# 6'. 최종 평가 (test): config.yaml에 visionpsy2_lora(visionpsy2와 같은 설정에 path만 병합 모델로)를 추가한 뒤
# python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model visionpsy2 --split test
# python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model visionpsy2_lora --split test
# python -m scoring judge-precision --run-id $RUN_ID --target visionpsy2 --split test $JUDGE
# python -m scoring judge-precision --run-id $RUN_ID --target visionpsy2_lora --split test $JUDGE
# python -m scoring judge-recall --run-id $RUN_ID --targets gemini visionpsy2 visionpsy2_lora --split test $JUDGE
# python -m scoring report --run-id $RUN_ID --targets visionpsy2 visionpsy2_lora --split test
# python -m scoring calc-f1-agreement --run-id $RUN_ID --students visionpsy2 visionpsy2_lora --split test

# ---------------------------------------------------------------------------------------------
# North-Micro-Vision-Instruct를 학생으로 쓸 때: VisionPsy2와 같은 640x352 프레임과 v10 프롬프트를 씁니다.
#   config.yaml의 extraction.models에 northmicro(image_resolution: [640, 352])가 있어야 합니다.
#   ms-swift가 지원하지 않아 LoRA는 PEFT로 학습합니다: requirements-finetune-peft.txt를 설치한 NM_ENV.
#
# 2'·3'. 학생 추출과 채점 (val)
# python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model northmicro --split val
# python -m scoring judge-precision --run-id $RUN_ID --target northmicro --split val $JUDGE
# python -m scoring judge-recall --run-id $RUN_ID --targets gemini northmicro --split val $JUDGE
# python -m scoring report --run-id $RUN_ID --targets gemini northmicro --split val
#
# 5'. LoRA
# python -m finetuning build-dataset --run-id $RUN_ID --schema $PROMPT --student northmicro --min-scene-score 0.7
# NM_ENV=northmicro_ft
# conda activate $NM_ENV
# NM_MODEL=/path/to/models/North-Micro-Vision-Instruct
# NM_DATA=artifacts/runs/$RUN_ID/sft/northmicro
# NM_LORA_DIR=artifacts/runs/$RUN_ID/lora/northmicro
# bash src/finetuning/train_lora.sh --trainer peft --model $NM_MODEL --model-type cohere_compass \
#     --train-data $NM_DATA/train.jsonl --val-data $NM_DATA/val.jsonl --output-dir $NM_LORA_DIR \
#     --epochs 3 --max-length 3072
# python -m finetuning merge --training-dir $NM_LORA_DIR --output artifacts/models/northmicro_lora
# conda activate $MAIN_ENV
#
# 6'. 최종 평가 (test): config.yaml에 northmicro_lora(northmicro와 같은 설정에 path만 병합 모델로)를 추가한 뒤
# python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model northmicro --split test
# python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model northmicro_lora --split test
# python -m scoring judge-precision --run-id $RUN_ID --target northmicro --split test $JUDGE
# python -m scoring judge-precision --run-id $RUN_ID --target northmicro_lora --split test $JUDGE
# python -m scoring judge-recall --run-id $RUN_ID --targets gemini northmicro northmicro_lora --split test $JUDGE
# python -m scoring report --run-id $RUN_ID --targets northmicro northmicro_lora --split test
# python -m scoring calc-f1-agreement --run-id $RUN_ID --students northmicro northmicro_lora --split test
