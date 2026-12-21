# yt-db-pipeline

직접 수집한 YouTube 영상에서 장면 그래프를 추출하고, Gemini(교사)의 출력으로 학생 모델(Gemma 4 E2B, VisionPsy2-850M, North-Micro-Vision)을 LoRA 학습하는 파이프라인입니다. HGVRec의 추출 코드를 바탕으로 만들었습니다.

| 단계 | 하는 일 | 명령 |
| --- | --- | --- |
| 1. Preparation | 영상 목록 → manifest, 영상 단위 분할, 다운로드, 30초 창마다 키프레임 6장(640×360, 0·5·10…25초) | `python -m preparation …` |
| 2. Extraction | Gemini(Vertex AI) 또는 로컬 vLLM 모델로 장면별 Context·Entities·Actions 그래프 생성 | `python -m extraction …` |
| 3. Scoring | 그래프를 주장 단위로 나눠 d3 Decision 모델이 키프레임과 대조 | `python -m scoring …` |
| 4. 프롬프트 개선 | 수동. 3단계 보고서를 근거로 `prompts/`를 고치고 `prompts/update_note.md`에 기록 | – |
| 5. LoRA | 교사 그래프로 SFT 데이터 생성, ms-swift 또는 PEFT 학습, best 체크포인트 병합 | `python -m finetuning …`, `src/finetuning/train_lora.sh` |
| 6. 평가 | 학습 전·후 학생과 교사를 Judge 점수, 교사 일치도, 형식 건전성으로 비교 | `python -m scoring calc-f1-agreement` |

## 설치

```bash
conda create -n vc_cloud python=3.12 -y
conda activate vc_cloud
conda install -c conda-forge ffmpeg -y
pip install -r requirements-scoring.txt   # requirements-main.txt 포함
```

- 확인한 조합: torch 2.13.0+cu130, transformers 5.19.0, vllm 0.32.0, yt-dlp 2026.10.26, google-genai 3.6.1, accelerate 1.16.0.
- LoRA 학습은 별도 환경에 [requirements-finetune.txt](requirements-finetune.txt)를 설치해 실행합니다. VisionPsy2를 학습하려면 그 안의 `qwen_vl_utils`와 `decord`가 필요합니다.
- North-Micro-Vision의 LoRA 학습은 또 다른 환경(`northmicro_ft`)에 [requirements-finetune-peft.txt](requirements-finetune-peft.txt)를 설치해 실행합니다. ms-swift 4.6.1이 이 모델을 지원하지 않아 PEFT로 학습하고, transformers는 5.16.x로 고정합니다(5.17.0~5.20.x는 이 모델의 RoPE가 잘못되어 출력이 무너집니다, huggingface/transformers#49715). 확인한 조합: torch 2.13.0+cu130, transformers 5.16.1, peft 0.22.0.
- Gemini는 `gcloud auth application-default login`으로 인증합니다.
- IAB 분류(`extract-iab-gt`), 세그먼트 분류(`extract-segment-gt`), UMD 분류(`classify-umd-categories`)만 Gemini API 키를 씁니다. Decisions API가 Vertex AI에 없기 때문입니다. Cloud Console의 사용자 인증 정보에서 API 제한을 "Gemini API"로 둔 키를 만들어 `config.yaml`의 `cloud.gemini_api.api_key`에 넣습니다.

모든 명령은 저장소 루트에서 `PYTHONPATH=src`로 실행합니다(`pip install -e .`을 했다면 생략).

## 설정

```bash
cp config.example.yaml config.yaml
```

| 키 | 내용 |
| --- | --- |
| `cloud.vertex_api` | Vertex AI 접속 정보(`project_id`, `location`). `backend: gemini`인 생성 모델이 모두 같이 씀 |
| `cloud.gemini_api` | Gemini Developer API 키(`api_key`, `config.yaml`에만 둠). IAB·세그먼트·UMD 분류(Decisions API)가 같이 씀 |
| `preparation.video_list` | `make-split`이 읽는 영상 목록(`--csv-file`로 바꿀 수 있음). `Name`, `URL` 열이 있는 CSV(다른 열은 무시, 예: `data/video_list_umd_1000_261127.csv`)나 `Category_001.mp4 https://…` 줄로 된 TXT. 번호는 카테고리마다 001부터 세고, TXT의 `[Category]` 헤더는 없어도 된다. 예전 `001_Category001 https://…` 형식도 읽는다 |
| `preparation.data_root` | 내려받은 영상(`videos/`)과 메타데이터(`metadata/`)를 둘 위치. `download-videos --fhd`의 1080p 영상은 `videos_1080p/`, `metadata_1080p/`에 따로 둠 |
| `preparation.download` | 선호 해상도(`height`, 기본 360), 쿠키 파일 경로, 대기 시간 |
| `extraction.umd` | UMD 분류용(`classify-umd-categories`). `classes`(분류표 CSV), `max_frames`(영상당 보낼 키프레임 수, 기본 50), `low_confidence`(경고 기준, 기본 0.3), `threads`(동시에 분류할 영상 수, 기본 8). 모델은 `extraction.decision_model`, API 키는 `cloud.gemini_api`를 같이 씀 |
| `preparation.download.proxy`, `ca_cert_file`, `no_check_certificates` | 사내망용. 프록시 주소와 프록시의 CA 인증서를 주거나, 인증서 검사를 끕니다(`SSL: CERTIFICATE_VERIFY_FAILED`가 날 때) |
| `extraction.models.<이름>` | `--model`로 고르는 생성 모델. `backend: vllm`(로컬 체크포인트 `path`) 또는 `backend: gemini`(접속 정보는 `cloud.vertex_api`) |
| `extraction.models.<이름>.mm_processor_kwargs` | vLLM 모델의 이미지 처리 인자. Gemma는 `max_soft_tokens: 140`(키프레임당 120토큰) |
| `extraction.models.<이름>.image_resolution` | 그 모델이 읽을 키프레임 크기 `[가로, 세로]`(vLLM·Gemini 공통). 추출과 LoRA 데이터(`--student`)가 `keyframes/<가로>_<세로>/`를 읽습니다. 빼면 `extraction.visual_evidence.image_resolution`을 씁니다. 추출 크기와 다르면 `crop-keyframes`(가운데 자르기)나 `resize-keyframes`(리사이즈)로 먼저 만들어 둡니다. VisionPsy2와 North-Micro-Vision은 `crop-keyframes`로 자른 `[640, 352]`(키프레임당 220토큰)입니다. Gemma(`max_soft_tokens`)는 어떤 이미지든 토큰 예산을 채우도록 다시 리사이즈하므로, 추출 크기가 아니면 그 예산이 그대로 두는 크기만 받습니다. 140이면 `[768, 384]`(128토큰)이나 `[720, 432]`(135토큰)이고, `[720, 384]`는 다시 768×384가 되어 거부됩니다. 거부 메시지에 쓸 수 있는 크기를 알려 줍니다. 예전 `keyframe_crop`·`keyframe_size`는 이 키로 바꿔야 합니다 |
| `extraction.visual_evidence.image_resolution` | `extract-keyframes`가 뽑는 크기. Judge·IAB·세그먼트·UMD 단계와, `image_resolution`을 정하지 않은 모델이 이 키프레임을 읽습니다 |
| `extraction.models.<이름>.vllm` | 그 모델에만 적용할 vLLM 값. `extraction.vllm` 위에 덮어씁니다. VisionPsy2는 기기 Context Length에 맞춘 `max_model_len: 3072` |
| `extraction.models.<이름>.scene_max_new_tokens` | 모델별 장면당 출력 토큰 한도 |
| `extraction.models.<이름>.threads` | Gemini 모델의 동시 요청 수(기본 32) |
| `scoring.d3_path` | d3 Judge 체크포인트 경로. `--d3-server`나 `--judge gemini`만 쓰면 없어도 됩니다 |
| `evaluation.bge_path` | 교사 일치도에 쓰는 BGE 인코더 경로 |
| `extraction.decision_model` | IAB·세그먼트·UMD 분류(Decisions API)용. `model_id`(기본 `gemini-decision-1`), `threads`(동시에 분류할 장면 수, 기본 16) |

`YT_DB_PIPELINE_CONFIG=/path/to/other.yaml`로 다른 설정 파일을 쓸 수 있습니다.

## 실행

```bash
export PYTHONPATH=src
RUN_ID=R01_v8_2
PROMPT=prompts/scene_graph_v8_2.md
JUDGE="--d3-server http://localhost:8899"   # GPU마다 d3를 올리려면 JUDGE="", Gemini Decisions API는 JUDGE="--judge gemini"

# 1. Preparation (Run과 무관하게 한 번)
python -m preparation make-split            # 목록을 읽어 manifest.csv와 splits.csv를 씀 (--csv-file로 다른 목록)
python -m preparation download-videos       # --fhd: 1080p를 videos_1080p/에 따로 받음 (1080p가 없는 영상은 건너뜀), --limit-per-genre N: 장르마다 N개까지만
python -m preparation extract-keyframes     # --width W --height H: 설정의 image_resolution 대신 이 크기로 추출 (keyframes/<W>_<H>/)

# 2. Extraction: 교사는 전체, 학생은 val (프롬프트 개선용)
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemini
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemma4_e2b --split val

# (선택) 장면별 IAB Content Taxonomy 3.1 라벨. 메인 파이프라인과 무관하며 --split을 빼면 전체
python -m extraction extract-iab-gt --run-id $RUN_ID --taxonomy "data/IAB_content_taxonomy_3.1_tier1,2.csv"
# (선택) 장면별 TV 장르 세그먼트 라벨. 설정은 extraction.decision_model과 cloud.gemini_api를 같이 씀
python -m extraction extract-segment-gt --run-id $RUN_ID --segments data/audience_collectives_segment_repository.csv
# (선택) 영상별 UMD 소분류. 키프레임을 최대 50장 골라 한 요청에 보냄 (--classes를 빼면 extraction.umd.classes)
python -m extraction classify-umd-categories --run-id $RUN_ID

# 3. Scoring: 교사는 전체(5단계 점수 필터에 필요), 비교와 보고서는 val
python -m scoring judge-precision --run-id $RUN_ID --target gemini $JUDGE
python -m scoring judge-precision --run-id $RUN_ID --target gemma4_e2b --split val $JUDGE
python -m scoring judge-recall --run-id $RUN_ID --targets gemini gemma4_e2b --split val $JUDGE
python -m scoring report --run-id $RUN_ID --targets gemini gemma4_e2b --split val

# 5. LoRA
python -m finetuning build-dataset --run-id $RUN_ID --schema $PROMPT --min-scene-score 0.7
python -m finetuning model-view --model gemma4_e2b --output /path/to/gemma4_e2b_view
conda activate gemma_ft
bash src/finetuning/train_lora.sh --model /path/to/gemma4_e2b_view \
    --train-data artifacts/runs/$RUN_ID/sft/train.jsonl --val-data artifacts/runs/$RUN_ID/sft/val.jsonl \
    --output-dir artifacts/runs/$RUN_ID/lora/gemma4_e2b --epochs 3
python -m finetuning merge --training-dir artifacts/runs/$RUN_ID/lora/gemma4_e2b --output /path/to/gemma4_e2b_lora
conda activate vc_cloud

# 6. 최종 평가 (test): config.yaml의 extraction.models에 gemma4_e2b_lora(backend: vllm, 병합 모델 path)를 추가한 뒤
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemma4_e2b --split test
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model gemma4_e2b_lora --split test
python -m scoring judge-precision --run-id $RUN_ID --target gemma4_e2b --split test $JUDGE
python -m scoring judge-precision --run-id $RUN_ID --target gemma4_e2b_lora --split test $JUDGE
python -m scoring calc-f1-agreement --run-id $RUN_ID --students gemma4_e2b gemma4_e2b_lora --split test
```

VisionPsy2-850M을 학생으로 쓸 때는 `gemma4_e2b` 줄 대신 아래 줄을 씁니다. 교사 추출과 채점은 같습니다.

```bash
PROMPT=prompts/scene_graph_v10.md           # 기기 Context Length 3,072에 들어가는 프롬프트
python -m preparation crop-keyframes --from 640_360 --width 640 --height 352    # extract-keyframes 뒤에 한 번
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model visionpsy2 --split val

python -m finetuning build-dataset --run-id $RUN_ID --schema $PROMPT --student visionpsy2 --min-scene-score 0.7
conda activate gemma_ft
bash src/finetuning/train_lora.sh --model /path/to/VisionPsy2-850M --model-type qwen3_5 --template qwen3_5 \
    --train-data artifacts/runs/$RUN_ID/sft/visionpsy2/train.jsonl --val-data artifacts/runs/$RUN_ID/sft/visionpsy2/val.jsonl \
    --output-dir artifacts/runs/$RUN_ID/lora/visionpsy2 --epochs 3 --max-length 3072
python -m finetuning merge --training-dir artifacts/runs/$RUN_ID/lora/visionpsy2 --output /path/to/visionpsy2_lora
conda activate vc_cloud
```

North-Micro-Vision-Instruct를 학생으로 쓸 때는 같은 640×352 프레임과 v10 프롬프트를 쓰고, 학습만 `--trainer peft`로 돌립니다.

```bash
PROMPT=prompts/scene_graph_v10.md
python -m preparation crop-keyframes --from 640_360 --width 640 --height 352    # VisionPsy2용으로 이미 했으면 생략
python -m extraction extract-graph-scenes --run-id $RUN_ID --schema $PROMPT --model northmicro --split val

python -m finetuning build-dataset --run-id $RUN_ID --schema $PROMPT --student northmicro --min-scene-score 0.7
conda activate northmicro_ft
bash src/finetuning/train_lora.sh --trainer peft --model /path/to/North-Micro-Vision-Instruct --model-type cohere_compass \
    --train-data artifacts/runs/$RUN_ID/sft/northmicro/train.jsonl --val-data artifacts/runs/$RUN_ID/sft/northmicro/val.jsonl \
    --output-dir artifacts/runs/$RUN_ID/lora/northmicro --epochs 3 --max-length 3072
python -m finetuning merge --training-dir artifacts/runs/$RUN_ID/lora/northmicro --output /path/to/northmicro_lora
conda activate vc_cloud
```

- 모든 단계는 다시 실행하면 끝난 부분을 건너뜁니다. 처음부터 다시 하려면 `--force`를 씁니다.
- `--split train|val|test`와 `--limit N`으로 대상 영상을 줄일 수 있습니다. 키프레임이 준비되지 않은 영상은 건너뜁니다.
- `extract-iab-gt`는 장면의 키프레임을 Gemini Decisions API에 보내 IAB 카테고리를 고릅니다. 한 질문의 선택지가 255개로 제한되므로 Tier 1(37개)에서 시작해 고른 카테고리의 하위 항목으로 한 단계씩 내려가고, 맞는 하위 항목이 없다는 답이 나오거나 더 내려갈 곳이 없으면 멈춥니다. 기본으로 쓰는 `data/IAB_content_taxonomy_3.1_tier1,2.csv`는 전체 분류표(`data/IAB_content_taxonomy_3.1_converted.csv`)에서 Tier 1·2만 남긴 것이라 Tier 2까지만 분류합니다(장면당 1~2회 호출). Tier는 Parent 열로 정하므로, Tier 열과 Parent 열이 어긋난 두 행(Public Radio, Horse Racing)은 Parent 기준인 Tier 2로 남겼습니다. Tier 4까지 분류하려면 전체 분류표를 `--taxonomy`로 넘깁니다. 장면 그래프를 쓰지 않으므로 `extract-graph-scenes`보다 먼저 돌려도 됩니다. 분류표나 `model_id`가 바뀌면 기존 라벨을 지우고 다시 만듭니다.
- `extract-segment-gt`는 같은 방식으로 세그먼트 표의 Segment Name 가운데 하나를 고릅니다. 표의 세그먼트 전부(31개)와 `none`을 한 질문의 선택지로 내므로 장면당 1회 호출합니다. 일반 장르와 더 구체적인 장르가 모두 맞으면(`Sports`와 `Baseball`, `Drama`와 `Crime Drama`) 구체적인 쪽을, 맞는 장르가 없으면 `none`을 고르게 합니다. 선택지 문구는 Segment Name이고, Audience Definition의 "who watch X contents"가 이름과 다르면 `Action (action or adventure)`처럼 X를 붙입니다. 표나 `model_id`가 바뀌면 기존 라벨을 지우고 다시 만듭니다.
- `classify-umd-categories`(선택)는 영상의 키프레임 전체에서 처음과 끝을 포함해 균등 간격으로 최대 `max_frames`장(기본 50)을 골라, 한 요청에 Gemini Decisions API로 보냅니다. 50장이면 4분 10초까지는 5초 간격 그대로이고, 그보다 긴 영상은 간격이 넓어집니다. 질문은 하나이고, 선택지는 분류표의 소분류 232개 전부와 `none`입니다. 이름의 대분류(`Sports_001`의 `Sports`)는 모델에 주지 않으며, 선택지 문구는 `Law (Action and Thriller)`처럼 소속 대분류를 괄호로 붙입니다. 키프레임은 디스크의 PNG를 그대로 보냅니다. 분류표, `model_id`, `max_frames`가 바뀌면 기존 라벨을 지우고 다시 만듭니다. 키프레임이 없는 영상은 건너뛰고, 실패한 영상만 다음 실행에서 다시 묻습니다. 다른 단계는 이 결과를 쓰지 않습니다.
- 키프레임은 30초 창을 6등분한 각 구간의 시작(0, 5, 10, …, 25초)에서 뽑습니다. 영상 끝에서 잘린 마지막 창도 같은 간격입니다(65초 영상이면 마지막 창은 60초 한 장). 예전에는 구간 가운데(2.5, 7.5, …초)였습니다. 타임스탬프 JSON이 달라지므로 다음 `extract-keyframes`에서 모든 영상이 자동으로 다시 추출되고, 예전 PNG(`0002_5.png` 등)는 지워지지 않고 남습니다. 어느 단계도 그 파일을 읽지 않으니 필요 없으면 직접 지우세요. 예전 키프레임으로 만든 그래프·점수·라벨이 있는 Run은 새 키프레임과 섞이지 않도록 새 `RUN_ID`로 추출부터 다시 돌립니다.
- `extract-keyframes --width W --height H`는 `extraction.visual_evidence.image_resolution` 대신 그 크기로 뽑아 `keyframes/<W>_<H>/`에 둡니다. 하나만 주면 나머지는 설정값입니다. 비율이 다르면 잘라내지 않고 검은 여백을 넣으며, 원본은 `videos/`의 영상입니다(`videos_1080p/`는 쓰지 않음). 이 키프레임으로 그래프를 추출하려면 모델의 `image_resolution`을, 채점·라벨까지 바꾸려면 `extraction.visual_evidence.image_resolution`을 같은 값으로 바꿉니다.
- `crop-keyframes --from <W0>_<H0> --width W --height H`는 `keyframes/<W0>_<H0>/` 키프레임의 가운데를 그 크기로 잘라 `keyframes/<W>_<H>/`에 둡니다. `--from`을 빼면 `image_resolution` 키프레임을 자릅니다. 뽑은 프레임과 자른 프레임이 같은 `keyframes/` 아래에 크기 이름으로만 구분되므로, 같은 크기를 `extract-keyframes`(여백 추가)와 `crop-keyframes`(잘라내기) 양쪽으로 만들지 마세요(640×360 → 640×352면 위아래 4픽셀씩). 크기를 바꾸지 않고 자르기만 하며, 영상을 다시 디코딩하지 않습니다. 모델별 `image_resolution`이 같은 값인 모델만 이 프레임을 읽습니다. 이미 있는 프레임은 건너뛰고 `--force`로 다시 자릅니다.
- `resize-keyframes --from <W0>_<H0> --width W --height H`는 `keyframes/<W0>_<H0>/` 키프레임을 그 크기로 리사이즈해(bicubic, Gemma 이미지 프로세서와 같은 필터) `keyframes/<W>_<H>/`에 둡니다. 비율이 달라지면 늘이거나 줄이고, 자르지 않습니다. 모델별 `image_resolution`이 같은 값인 모델만 이 프레임을 읽습니다. 같은 크기를 `crop-keyframes`와 `resize-keyframes` 양쪽으로 만들지 마세요. 이미 있는 프레임은 건너뛰고 `--force`로 다시 만듭니다.
- VisionPsy2는 이미지 크기가 토큰 수를 정하므로(32×32픽셀당 1토큰) `model-view`가 필요 없습니다. `build-dataset --student visionpsy2`가 잘라 낸 프레임 경로로 `sft/visionpsy2/`를 만들고, 학습은 원본 체크포인트에 `--model-type qwen3_5 --template qwen3_5`로 돌립니다. `-- --max_length 3072`를 주면 ms-swift가 기기 Context Length를 넘는 샘플을 제외합니다. `--student` 없이 돌린 `build-dataset`은 지금처럼 `sft/`에 `image_resolution` 키프레임 경로로 씁니다.
- North-Micro-Vision(`cohere_compass`)도 이미지 토큰 규칙이 같아 VisionPsy2와 같은 프레임을 읽고 `model-view`가 필요 없습니다. `train_lora.sh --trainer peft`는 [train_lora_peft.py](src/finetuning/train_lora_peft.py)를 돌립니다. 체크포인트의 chat template을 그대로 써서 추출과 같은 프롬프트로 학습하고, 정답과 턴 종료 토큰에만 손실을 겁니다. LoRA는 언어 모델의 선형층에만 붙고 비전 인코더는 고정입니다. 하이퍼파라미터 기본값과 체크포인트 폴더 구조는 ms-swift 경로와 같아서 `merge`는 같은 명령입니다(체크포인트에 `args.json`이 있으면 `swift export`, 없으면 PEFT로 병합하고 토크나이저·프로세서 파일은 원본에서 그대로 복사). L4 24GB에서 batch 2에 약 11GB를 씁니다.
- LoRA 데이터는 `sft/<학생>/`, 학습 출력은 `lora/<학생>/`에 둡니다(예: `sft/northmicro/`, `lora/northmicro/`). 예전의 `sft_<학생>/`은 더 읽지 않으니 `sft/<학생>/`으로 옮기세요.
- `make-split`은 영상 목록을 읽어 `manifest.csv`(content_id, url)를 다시 쓰고 분할을 배정합니다. 따로 manifest를 만드는 단계는 없습니다. 목록을 고쳤으면 `make-split`만 다시 돌리면 됩니다.
- `splits.csv`가 있으면 기존 배정은 바뀌지 않고 새 영상만 배정됩니다. 목록에서 뺀 영상은 manifest와 splits에서 함께 빠집니다.
- 분할은 용도를 나눠 씁니다. val은 프롬프트 개선, train·val은 LoRA 학습, test는 최종 평가에만 씁니다. 프롬프트를 고칠 때 test 결과를 보지 않습니다.
- `$JUDGE`는 채점 Judge입니다. `JUDGE="--d3-server http://localhost:8899"`이면 vLLM Semantic Router 서버의 d3에 질문을 보내고, `JUDGE=""`이면 GPU마다 d3를 직접 올립니다. 서버는 다른 터미널에서 먼저 띄웁니다: `vllm-sr serve vllm-sr/d3-mini -e -dp 4 --device-ids 0,1,2,3 --startup-timeout 7200`. 같은 d3 가중치이므로 두 방식은 채점 결과를 서로 재사용합니다(서버의 요청 배치로 확률이 거의 같은 판정 일부가 바뀔 수 있습니다).
- `JUDGE="--judge gemini"`이면 GPU 없이 Gemini Decisions API(`extraction.decision_model`의 `model_id`·`threads`, `cloud.gemini_api.api_key`)가 채점합니다. 장면 하나가 요청 하나이고 키프레임은 질문 수와 관계없이 한 번만 과금되어, 키프레임 6장에 질문 13개 안팎이면 장면당 입력 약 8,000 토큰입니다(`gemini-decision-1` 기준 약 1원). 실행이 끝나면 쓴 입력 토큰 합계를 출력합니다. d3와 Gemini의 점수는 서로 비교할 수 없으므로, Judge를 바꾸면 그 대상의 기존 점수를 지우고 다시 채점합니다. 비교할 대상은 모두 같은 Judge로 채점하세요.
- `train_lora.sh`는 GPU마다 학습 프로세스를 하나씩 띄웁니다(DDP). 쓸 GPU는 `--gpus 0,1`로 정하고, 빼면 `CUDA_VISIBLE_DEVICES`, 그것도 없으면 전체 GPU를 씁니다. vllm-sr이 쓰는 GPU는 빼고 지정하세요. GPU 수와 관계없이 전체 batch는 16입니다.
- 채점 값은 세 가지이고 서로 다른 것을 잽니다. **Judge 정밀도**(`judge-precision`)는 그래프의 주장이 키프레임과 맞을 확률의 평균이고, **Judge 재현율**(`judge-recall`)은 비교한 모델들이 맞게 말한 내용을 그 모델의 그래프가 담은 정도입니다. 둘 다 Judge가 낸 확률의 평균이라 맞은 개수의 비율은 아닙니다. **교사 일치 F1**(`calc-f1-agreement`)은 Judge 없이 교사 그래프를 정답으로 놓고 맞은 개수로 계산하며, 교사 자신은 항상 1입니다.
- `scoring report`와 `scoring calc-f1-agreement`의 `--split`은 그 분할의 영상만 집계합니다. 빼면 채점한 장면 전체를 합칩니다.
- `scoring calc-f1-agreement` 보고서의 "교사 일치도"는 교사 그래프를 정답으로 보고 topics·엔티티·행동을 BGE 임베딩으로 짝지어 낸 F1입니다. Action F1은 행동 문구만, Action-Actor F1은 actor 엔티티까지 짝이어야 맞은 것으로 셉니다. Role F1과 역할별(Target·Tool·Place) F1은 행동 문구가 맞고 그 역할의 엔티티가 서로 짝일 때만 맞은 것으로 세며, 양쪽 모두 그 역할이 없는 장면은 평균에서 뺍니다.
- `scoring calc-f1-agreement` 보고서의 "medium·format 정확도"는 교사의 medium·format을 정답으로 본 장면 단위 정확도와 macro-F1, 값별 F1, 자주 틀리는 조합(교사 → 학생)입니다. 정확도는 값이 그대로 같은 비율이고, 값별 F1과 macro-F1은 프롬프트 목록의 값으로만 계산합니다(목록 밖의 값은 `(목록 밖)` 한 줄로 묶음). 학생 그래프가 없는 장면은 오답으로 셉니다. "교사 일치도" 표의 medium·format 일치는 같은 값을 영상별로 평균한 것입니다.

## 산출물

```text
<data_root>/videos/<content_id>.mp4, metadata/<content_id>.json
<data_root>/videos_1080p/<content_id>.mp4, metadata_1080p/<content_id>.json   # download-videos --fhd
artifacts/preparation/manifest.csv, splits.csv
artifacts/preparation/keyframes/640_360/<content_id>/<SSSS>.png   # 초 4자리, 소수가 있으면 <SSSS>_<십분의 일초>.png
artifacts/preparation/keyframes/640_352/<content_id>/<SSSS>.png   # crop-keyframes --from 640_360 --width 640 --height 352
artifacts/preparation/keyframes/768_384/<content_id>/<SSSS>.png   # resize-keyframes --from 640_360 --width 768 --height 384
artifacts/preparation/source_assets/<content_id>/timestamp_fixed_30s.json
artifacts/runs/<RUN_ID>/extraction/graph_<모델>/<content_id>.jsonl
artifacts/runs/<RUN_ID>/extraction/scene_iab_taxonomy/<content_id>.jsonl
artifacts/runs/<RUN_ID>/extraction/segment_gt/<content_id>.jsonl
artifacts/runs/<RUN_ID>/extraction/video_umd_class/labels.jsonl, labels.csv
artifacts/runs/<RUN_ID>/scoring/graph_<모델>/<content_id>.jsonl
artifacts/runs/<RUN_ID>/sft/{train,val}.jsonl
artifacts/runs/<RUN_ID>/sft/<학생>/{train,val}.jsonl   # build-dataset --student
artifacts/runs/<RUN_ID>/lora/<학생>/v<N>-<시각>/checkpoint-*   # train_lora.sh --output-dir
artifacts/runs/<RUN_ID>/reports/*.md
```

장면 행은 `content_id, scene_idx, tokens, warning, scene_graph`입니다. `scene_graph`는 `medium, format, topics, entities[{id,name,attributes}], actions[{actor,action,target,tool,place}]`입니다. v11 프롬프트부터는 `medium`이 없고 `format`에 이전 medium의 값(`live_action` 등)이 들어갑니다. 파싱에 실패하면 원문 텍스트가 `PARSE_FAILED` 태그와 함께 들어갑니다.

IAB 라벨 행은 `content_id, scene_idx, iab_id, iab_name, iab_path, confidence, tiers[{tier,id,name,confidence,top}]`입니다. `iab_id`는 분류표의 Unique ID, `iab_path`는 Tier 1부터의 이름, `confidence`는 마지막으로 고른 Tier의 확률, `top`은 그 Tier에서 확률이 높은 3개입니다. 하위 항목이 없다는 답으로 멈췄으면 그 확률이 `stop_confidence`에 들어가고, 실패한 장면은 `error`만 가집니다.

UMD 라벨 행(`labels.jsonl`, 영상당 한 행)은 `content_id, query_category, pred_umd_categories, warning, frames_total, frames_used`입니다. `query_category`는 영상 이름에서 온 대분류, `pred_umd_categories`는 확률이 높은 순으로 소분류(UMD category) 상위 5개와 그 확률(`none`도 들어갈 수 있음), `warning`은 가장 높은 확률이 `low_confidence`(기본 0.3) 미만이면 `LOW_CONFIDENCE`, 아니면 `null`입니다. `frames_total`은 영상의 키프레임 수, `frames_used`는 실제로 보낸 수입니다. 실패한 영상은 `error`를 가지고 `pred_umd_categories`가 `null`입니다. `labels.csv`는 같은 내용을 `Baseball:0.62; Softball:0.21; …`처럼 한 칸에 적은 검토용 파일입니다. `warning`은 실행할 때마다 지금의 기준으로 다시 계산하므로, 기준을 바꿔도 모델에 다시 묻지 않습니다.

세그먼트 라벨 행은 `content_id, scene_idx, segment_id, segment, confidence, probabilities`입니다. `segment`는 고른 Segment Name, `segment_id`는 그 이름을 소문자와 밑줄로 바꾼 선택지 id, `confidence`는 고른 선택지의 확률, `probabilities`는 `none`을 포함한 모든 선택지의 확률(높은 순)입니다. `none`을 골랐으면 `segment_id`와 `segment`가 `null`이고, 실패한 장면은 `error`만 가집니다.

## Scoring이 재는 것

| 단위 | 주장 | 질문 형태 | 점수 |
| --- | --- | --- | --- |
| Context | medium, format | 프롬프트의 값 중 선택 | 그래프가 고른 값의 확률 |
| Context | topic | 없음 / 부수적 / 주제 척도 | 기대값 ÷ 2 |
| Entity | 엔티티 하나 (속성 포함) | 지지 / 불일치 / 판단 불가 | "지지" 확률 |
| Action | 행동 하나 (actor가 그 동작을 하는가) | 지지 / 불일치 / 판단 불가 | "지지" 확률 × actor 엔티티 점수 |
| Role | 행동의 target, tool, place 하나씩 | 지지 / 불일치 / 판단 불가 | "지지" 확률 × 그 행동의 점수 |

- 속성은 엔티티 질문에 합쳐 묻습니다. 속성 하나가 틀리면 그 엔티티 전체의 점수가 낮아집니다.
- 역할은 행동과 따로 묻습니다. 대상이나 장소가 틀려도 동작이 맞으면 Action 점수는 유지되고, 어느 역할이 틀렸는지가 Role에 드러납니다. Role은 그 행동의 점수(행동 확률 × actor 점수)를 넘지 못합니다. 보고서의 점수 표는 `Context | Entity | Action-Actor | Role | Target | Tool | Place` 열로 나옵니다. Action-Actor는 Action 단위의 점수, Role은 세 역할을 합친 평균, Target·Tool·Place는 역할별 평균입니다.
- 역할이 `none`이거나 `unknown`이면 묻지 않습니다.
- 질문 수는 장면당 역할 수만큼 늘어납니다(R02 기준 장면당 약 3개). Gemini Decisions API는 키프레임을 요청당 한 번만 과금하므로 입력 토큰이 수 % 늘고, d3는 질문마다 키프레임을 다시 읽으므로 채점 시간이 질문 수에 비례해 늘어납니다.
- 예전 채점(`d3-claims/v2`까지)은 역할을 행동 질문 하나에 합쳐 물었습니다. 그 점수와는 Action의 뜻이 달라 비교할 수 없고, 다시 채점하면 기존 점수 파일은 지워집니다.
- 다른 영상에서 가져온 미끼 엔티티(장면당 1개)로 Judge의 오탐률을 함께 잽니다.
- 재현율은 비교한 모델들의 검증된 주장을 모은 합집합을 기준으로 합니다. 사람이 만든 정답이 아닙니다.

## d3에게 주는 질문

질문 문장은 [questions.py](src/scoring/questions.py), 주장을 나누는 방식은 [claims.py](src/scoring/claims.py)에 있습니다. 질문 문장이나 선택지를 바꾸면 이 절도 함께 고쳐 주세요.

### 한 장면의 요청

장면 하나가 d3 요청 하나입니다. 요청에는 키프레임 6장, 아래 상태 문장, 그 장면의 질문 전부가 들어갑니다. d3는 질문마다 키프레임과 상태 문장을 함께 읽고, 선택지마다 확률을 돌려줍니다.

```text
The images are chronological keyframes sampled from one 30-second segment of a video. Judge only what is visible in these keyframes.
```

### 질문 종류

| 질문 | 개수 | 문장 | 선택지 | 점수 |
| --- | --- | --- | --- | --- |
| medium | 1 | `What is the medium of this segment?` | `live_action`, `animation`, `gameplay`, `screen_recording`, `mixed`, `unknown` | 그래프가 고른 값의 확률 |
| format | 1 | `What is the presentation format of this segment?` | `demonstration`, `explanation`, `review`, `narrative`, `highlights`, `performance`, `interview`, `other`, `unknown` | 그래프가 고른 값의 확률 |
| topic | topic마다 | `How central is this topic to the segment: "{topic}"?` | 3단계 척도: `Not shown in the segment` / `Shown but incidental` / `A main subject of the segment` | 기대값 ÷ 2 (0, 0.5, 1) |
| 엔티티 | 엔티티마다 | 속성이 없으면 `Is this visible in at least one keyframe: {이름}?`<br>속성이 있으면 `Is this visible in at least one keyframe, matching the whole description: {이름} ({속성}; {속성})?` | 판정 3개 | `supported` 확률 |
| 행동 | 행동마다 | 아래 여러 줄 문장 | 판정 3개 | `supported` 확률 × actor 엔티티 점수 |
| 역할 | 행동의 target·tool·place마다 | 아래 여러 줄 문장 | 판정 3개 | `supported` 확률 × 그 행동의 점수 |
| 미끼 엔티티 | 장면당 1 | 엔티티 질문과 같은 문장. 이름은 다른 영상의 엔티티에서 뽑음 | 판정 3개 | 점수에 넣지 않고 오탐률로만 집계 |

행동 질문은 actor와 동작만 묻습니다.

```text
Do the keyframes show this actor doing this action?
Actor: {actor 이름 (속성; 속성)}
Action: "{행동}"
```

역할 질문은 그래프가 엔티티를 지정한 역할마다 하나씩 만듭니다. 역할이 `none`이거나 `unknown`이면 만들지 않습니다. 마지막 줄은 역할에 따라 `Is this what the action is done to`(target), `Is this the tool or means used for the action`(tool), `Is this the place where the action happens`(place)로 시작합니다.

```text
The keyframes may show this action:
Actor: {actor 이름 (속성; 속성)}
Action: "{행동}"
Is this what the action is done to: {target 이름 (속성; 속성)}?
```

**판정 3개**는 엔티티, 행동, 역할, 미끼 질문에서 같습니다.

| 키 | 선택지 설명 |
| --- | --- |
| `supported` | `Yes, the keyframes show this` |
| `contradicted` | `No, the keyframes show this is wrong or absent` |
| `cannot_tell` | `The keyframes do not show enough to decide` |

- 점수는 `supported` 확률을 씁니다. `cannot_tell` 확률은 기권 확률로 따로 보고합니다.
- medium과 format의 선택지에는 각 값의 설명(예: `live_action`: `Real people, objects or places filmed with a camera`)이 함께 들어갑니다. 설명 문장은 [claims.py](src/scoring/claims.py)의 `MEDIA`, `FORMATS`에 있습니다.
- medium이나 format이 목록에 없는 값이면 질문하지 않고 0점을 줍니다.
- 엔티티와 actor는 `이름 (속성; 속성)` 형식으로 적어 같은 이름의 엔티티를 구분합니다.

### 예시

아래 그래프 하나에서 질문 10개가 만들어집니다(그래프 주장 9개 + 미끼 1개).

```text
[Context]
medium: live_action
format: demonstration
topics: salmon sashimi; knife work
[Entities]
actor_1: woman; striped apron
target_1: salmon fillet; raw
tool_1: long knife
[Actions]
actor_1 - slicing thinly - target_1; tool_1; unknown
actor_1 - plating - target_1; none; unknown
```

| 주장 ID | 질문 |
| --- | --- |
| `medium` | `What is the medium of this segment?` (정답 후보 `live_action`) |
| `format` | `What is the presentation format of this segment?` (정답 후보 `demonstration`) |
| `topic:0` | `How central is this topic to the segment: "salmon sashimi"?` |
| `topic:1` | `How central is this topic to the segment: "knife work"?` |
| `entity:actor_1` | `Is this visible in at least one keyframe, matching the whole description: woman (striped apron)?` |
| `entity:target_1` | `Is this visible in at least one keyframe, matching the whole description: salmon fillet (raw)?` |
| `entity:tool_1` | `Is this visible in at least one keyframe: long knife?` |
| `action:0` | `Do the keyframes show this actor doing this action?`<br>`Actor: woman (striped apron)`<br>`Action: "slicing thinly"` |
| `role:0:target` | `The keyframes may show this action:`<br>`Actor: woman (striped apron)`<br>`Action: "slicing thinly"`<br>`Is this what the action is done to: salmon fillet (raw)?` |
| `role:0:tool` | `The keyframes may show this action:`<br>`Actor: woman (striped apron)`<br>`Action: "slicing thinly"`<br>`Is this the tool or means used for the action: long knife?` |
| `action:1` | `Do the keyframes show this actor doing this action?`<br>`Actor: woman (striped apron)`<br>`Action: "plating"` |
| `role:1:target` | `The keyframes may show this action:`<br>`Actor: woman (striped apron)`<br>`Action: "plating"`<br>`Is this what the action is done to: salmon fillet (raw)?` |
| `foil:entity:0` | `Is this visible in at least one keyframe: elephant?` (다른 영상에서 뽑은 이름) |

`action:0`의 place는 `unknown`, `action:1`의 tool은 `none`, place는 `unknown`이라 그 역할 질문은 없습니다.

### 구별성 질문 (v11 그래프만)

`medium`이 없는 v11 그래프에는 엔티티와 행동마다 질문이 하나씩 더 붙습니다. 화면에 보이는지와 따로 묻고 Entity·Action 점수에 곱하지 않으며, 보고서의 `Entity-Distinct`, `Action-Distinct` 열이 됩니다.

| 주장 ID | 질문 | 선택지 |
| --- | --- | --- |
| `distinct:entity:actor_1` | `Does this take part in what happens or set this segment apart, or is it a background item seen in almost any video, such as a wall, floor or table: woman (striped apron)?` | `distinctive` / `background` |
| `distinct:action:0` | `Does this action tell what this segment is about, or is it a routine act seen in almost any video, such as talking, looking, gesturing, holding or walking?`<br>`Actor: woman (striped apron)`<br>`Action: "slicing thinly"`<br>`Target: salmon fillet (raw)` | `distinctive` / `routine` |

점수는 `distinctive` 확률입니다. `judge-recall`은 이 점수가 `scoring.distinct_threshold`(기본 0.5) 미만인 엔티티와 행동을 기준에서 뺍니다.

### 재현율 질문 (`scoring judge-recall`)

재현율은 키프레임을 쓰지 않습니다. 대상 모델의 그래프를 텍스트로 상태에 넣고, 기준 항목마다 질문합니다.

- 상태: `This is a scene graph extracted from one 30-second video segment:` 다음 줄부터 그래프 텍스트(ID 형식)
- 질문: `Does the graph include {항목}? Count the same thing worded differently as included.`
  - `{항목}`은 `the entity: {이름}`, `the topic: {topic}`, `the action: {actor 이름} {행동}` 중 하나입니다.
- 선택지: `covered` (`Yes, the graph contains it or a clear equivalent`) / `missing` (`No, the graph does not contain it`)
- 점수: `covered` 확률
- 요약은 분할마다 따로 저장합니다(`scoring/coverage/summary_val.json`, `summary_test.json`, 분할 없이 돌리면 `summary.json`). `scoring report`는 같은 `--split`으로 만든 요약만 재현율 표에 씁니다. 그 분할로 `scoring judge-recall`을 돌린 적이 없으면 재현율 표는 나오지 않습니다.

## 프롬프트

파서는 [scene_graph_v8_2.md](prompts/scene_graph_v8_2.md)(ID 형식)와 [scene_graph_v9_base.md](prompts/scene_graph_v9_base.md)(이름 형식)를 기준으로 합니다. Context는 `format`·`topics` 두 줄(v11)과 그 앞에 `medium` 줄이 있는 세 줄(v10 이하)을 모두 읽습니다. 프롬프트를 바꾸면 [prompts/update_note.md](prompts/update_note.md)를 함께 갱신합니다. 학습과 추론은 같은 프롬프트와 같은 이미지 입력(모델별 `image_resolution`, Gemma는 `max_soft_tokens`도)을 써야 하므로, `build-dataset`은 교사 추출에 쓴 프롬프트와 다르면 중단합니다. LoRA 정답은 그 프롬프트의 예시와 같은 형식으로 씁니다(v8_2는 ID, v9_base는 `; tool: …; place: …` 라벨, v9_short·v10은 라벨 없는 고정 두 칸 `; tool; place`).

## 테스트

```bash
python -m pytest
ruff check src tests
```
