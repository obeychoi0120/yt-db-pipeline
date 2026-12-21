from __future__ import annotations

from artifact_io import atomic_write_json, read_json
from evaluation.agreement import (
    OUTSIDE, compare_graphs, empty_agreement, label_metrics, link_f1,
)
from extraction.step_support import visual_rows
from pipeline_logging import log_step_start
from scoring.claims import label_options
from scoring.report import (
    COLUMN_LABELS, COLUMNS, bootstrap_interval, judge_label, model_summary, video_means,
)
from scoring.steps import usable_scenes

DEFAULTS = {"match_threshold": 0.8}
FIELDS = (
    ("topics_f1", "topics F1", lambda r: r["topics"]["f1"]),
    ("entities_f1", "Entity F1", lambda r: r["entities"]["f1"]),
    ("actions_f1", "Action F1", lambda r: r["actions"]["f1"]),
    ("action_actor_f1", "Action-Actor F1", lambda r: r["action_actor"]["f1"]),
    ("role_f1", "Role F1", lambda r: link_f1(r["role"])),
)
# Each role link on its own; Role F1 above counts the three together.
ROLE_FIELDS = (
    ("target_f1", "Target F1", lambda r: link_f1(r["target"])),
    ("tool_f1", "Tool F1", lambda r: link_f1(r["tool"])),
    ("place_f1", "Place F1", lambda r: link_f1(r["place"])),
)


def evaluation_settings(context) -> dict:
    return {**DEFAULTS, **(context.config.get("evaluation") or {})}


def _cell(interval):
    if interval is None:
        return "–"
    text = f"{interval['mean']:.3f}"
    if interval["low"] is not None:
        text += f" ({interval['low']:.3f} ~ {interval['high']:.3f})"
    return text


def _number(value):
    return "–" if value is None else f"{value:.3f}"


def label_fields(allowed) -> tuple:
    """Agreement columns of the Context labels the teacher's graphs have."""
    return tuple((label, f"{label} 일치", lambda r, label=label: r.get(label))
                 for label in allowed)


def label_section(teacher, students, agreement, allowed, *, confusions=5) -> list[str]:
    """Label accuracy against the teacher, scene by scene, with per-label scores.

    ``allowed`` maps each Context label of the teacher's graphs to its listed values.
    """
    labels = tuple(allowed)
    lines = [
        f"## {'·'.join(labels)} 정확도", "",
        "교사의 값을 정답으로 본 장면 단위 값입니다. 학생 그래프가 없는 장면은 오답으로 셉니다. "
        "정확도는 값이 그대로 같은 비율입니다. 값별 F1과 macro-F1은 프롬프트 목록의 값으로 계산하며, "
        f"목록에 없는 값은 `{OUTSIDE}` 한 줄로 묶고 macro-F1에서 뺍니다.", "",
        "| 모델 | 장면 | " + " | ".join(f"{f} 정확도 | {f} macro-F1" for f in labels) + " |",
        "| --- | --- | " + " | ".join("--- | ---" for _ in labels) + " |",
    ]
    for model in students:
        items = agreement[model]["labels"]
        lines.append(f"| {model} | {items[labels[0]]['scenes']} | " + " | ".join(
            f"{_number(items[f]['accuracy'])} | {_number(items[f]['macro_f1'])}" for f in labels
        ) + " |")
    lines.append("")
    for field in labels:
        lines += [f"### {field} 값별 F1", "",
                  "| 값 | 교사 장면 | " + " | ".join(students) + " |",
                  "| --- | --- | " + " | ".join("---" for _ in students) + " |"]
        used = {label for model in [teacher, *students]
                for label in agreement[model]["labels"][field]["labels"]}
        names = [label for label in allowed[field] if label in used]
        names += [OUTSIDE] if OUTSIDE in used else []
        reference = agreement[teacher]["labels"][field]["labels"]
        for label in names:
            cells = [agreement[m]["labels"][field]["labels"].get(label) for m in students]
            lines.append(f"| {label} | {reference.get(label, {}).get('support', 0)} | "
                         + " | ".join("–" if c is None else f"{c['f1']:.3f}" for c in cells) + " |")
        lines.append("")
        for model in students:
            top = agreement[model]["labels"][field]["confusions"][:confusions]
            if top:
                lines.append(f"`{model}`의 잦은 {field} 오답 (교사 → 학생): " + ", ".join(
                    f"{c['teacher']} → {c['student']} {c['count']}" for c in top))
        lines.append("")
    return lines


def health(context, model) -> dict | None:
    path = context.scene_dir(model) / "generation_stats.json"
    return read_json(path) if path.is_file() else None


def compare(context, *, teacher, students, split=None, limit=None, encoder=None):
    settings = evaluation_settings(context)
    threshold = settings["match_threshold"]
    log_step_start(context, "calc-f1-agreement", teacher=teacher, students=students,
                   match_threshold=threshold, output_dir=context.reports_dir,
                   **({"split": split} if split else {}), **({"limit": limit} if limit else {}))
    if encoder is None:
        from evaluation.encoder import TextEncoder

        encoder = TextEncoder(context.step_path("evaluation", "bge_path"))
    visuals = visual_rows(context, split=split, limit=limit)
    models = [teacher, *students]
    agreement = {}
    # One prompt wrote all of the teacher's graphs, so the first one tells its Context labels.
    allowed = None
    for visual in visuals:
        reference, _ = usable_scenes(context.scene_dir(teacher) / f"{visual['content_id']}.jsonl")
        if reference:
            allowed = label_options(next(iter(reference.values())))
            break
    if allowed is None:
        raise RuntimeError(f"no teacher scenes to compare for {teacher}")
    fields = (*label_fields(allowed), *FIELDS)
    for student in models:  # the teacher against itself checks the measure (must be 1)
        rows, labels = [], {field: [] for field in allowed}
        for visual in visuals:
            cid = visual["content_id"]
            reference, _ = usable_scenes(context.scene_dir(teacher) / f"{cid}.jsonl")
            graphs, _ = usable_scenes(context.scene_dir(student) / f"{cid}.jsonl")
            for scene_idx, graph in sorted(reference.items()):
                row = (compare_graphs(graphs[scene_idx], graph, encoder.encode, threshold=threshold)
                       if scene_idx in graphs else empty_agreement(graph))
                rows.append({"content_id": cid, "scene_idx": scene_idx, **row})
                for field in allowed:
                    labels[field].append((graph[field], graphs[scene_idx].get(field)
                                          if scene_idx in graphs else None))
        if not rows:
            raise RuntimeError(f"no teacher scenes to compare for {teacher}")
        agreement[student] = {
            "scenes": len(rows), "missing": sum(bool(row.get("missing")) for row in rows),
            "fields": {key: bootstrap_interval(video_means(rows, value).values())
                       for key, _, value in (*fields, *ROLE_FIELDS)},
            "links": {role: {key: sum(row[role][key] for row in rows)
                             for key in ("matched", "student", "teacher")}
                      for role in ("target", "tool", "place")},
            "labels": {field: label_metrics(pairs, allowed[field]) for field, pairs in labels.items()},
        }
    lines = [
        f"# LoRA 평가 보고서 ({context.run_id})", "",
        f"교사 `{teacher}`의 사용 가능 장면을 기준으로 비교했습니다"
        + (f" (split: {split})." if split else "."),
        "괄호는 영상 단위 bootstrap 95% 구간입니다(영상 2개 미만이면 생략).", "",
        "## 교사 일치도", "",
        f"topics·엔티티·행동은 BGE 임베딩 유사도 {threshold} 이상인 쌍을 일대일로 짝지어 계산했습니다. "
        "학생에게 사용 가능한 그래프가 없는 장면은 일치 0으로 넣었습니다. "
        "Action F1은 행동 문구만 맞춘 값이고, Action-Actor F1은 actor 엔티티까지 서로 짝이어야 "
        "맞은 것으로 셉니다. Role F1은 target·tool·place 연결을 합친 값으로, 행동 문구가 맞고 "
        "그 역할의 엔티티가 서로 짝일 때만 맞은 것으로 셉니다.", "",
        "| 모델 | 장면 | 그래프 없음 | " + " | ".join(label for _, label, _ in fields) + " |",
        "| --- | --- | --- | " + " | ".join("---" for _ in fields) + " |",
    ]
    for model in models:
        item = agreement[model]
        lines.append(f"| {model} | {item['scenes']} | {item['missing']} | "
                     + " | ".join(_cell(item["fields"][key]) for key, _, _ in fields) + " |")
    lines += ["", f"`{teacher}` 행은 교사를 자기 자신과 비교한 값으로, 측정이 맞게 동작하면 모두 1입니다.", "",
              "### 역할별 F1", "",
              "역할 연결 하나(행동과 그 target, tool, place)를 단위로 본 값입니다. 교사와 학생 "
              "모두 그 역할이 없는 장면은 평균에서 뺍니다. 연결 수는 교사와 학생이 그 역할을 "
              "채운 행동의 수, 일치는 그중 서로 맞은 수입니다.", "",
              "| 모델 | " + " | ".join(f"{label} | 일치 / 학생 / 교사"
                                      for _, label, _ in ROLE_FIELDS) + " |",
              "| --- | " + " | ".join("--- | ---" for _ in ROLE_FIELDS) + " |"]
    for model in models:
        item = agreement[model]
        cells = []
        for (key, _, _), role in zip(ROLE_FIELDS, ("target", "tool", "place")):
            count = item["links"][role]
            cells.append(f"{_cell(item['fields'][key])} | "
                         f"{count['matched']} / {count['student']} / {count['teacher']}")
        lines.append(f"| {model} | " + " | ".join(cells) + " |")
    lines.append("")
    lines += label_section(teacher, students, agreement, allowed)
    lines += ["## 형식 건전성", "",
              "| 모델 | 전체 | 성공 | 반복 중단 | 파싱 실패 | 토큰 한도 | 오류 |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    stats = {model: health(context, model) for model in models}
    for model in models:
        s = stats[model]
        lines.append(f"| {model} | –  | – | – | – | – | – |" if s is None else
                     f"| {model} | {s['total']} | {s['success']} | {s['repeat_occurred']} | "
                     f"{s['parse_failed']} | {s['token_limit']} | {s['error']} |")
    lines += ["", "형식 건전성은 마지막 추출 실행 전체의 집계이며 split으로 나누지 않은 값입니다.", ""]
    scores = {}
    for model in models:
        try:
            scores[model] = model_summary(context, model, split)
        except (RuntimeError, OSError):
            scores[model] = None
    judge = judge_label(s["judge"] for s in scores.values() if s)
    lines += ["## Judge 정밀도", "", f"Judge `{judge}`가 그래프의 주장을 키프레임과 대조한 값입니다. "
              "교사와의 일치가 아니라 화면과 맞는 정도이므로 교사 행도 1이 아닙니다.", ""]
    if any(scores.values()):
        lines += ["| 모델 | 채점한 장면 | " + " | ".join(COLUMN_LABELS[u] for u in COLUMNS) + " |",
                  "| --- | --- | " + " | ".join("---" for _ in COLUMNS) + " |"]
        for model in models:
            s = scores[model]
            lines.append(f"| {model} | – | " + " | ".join("–" for _ in COLUMNS) + " |" if s is None else
                         f"| {model} | {s['scored_scenes']} | "
                         + " | ".join(_cell(s["units"][unit]) for unit in COLUMNS) + " |")
        lines += ["", "Judge 정밀도는 `python -m scoring judge-precision`으로 채점해 둔 장면 중 "
                  + (f"{split} 분할" if split else "전체") + "의 값입니다."]
    else:
        lines.append("채점 결과가 없습니다. `python -m scoring judge-precision --target <모델>`을 먼저 실행하세요.")
    lines.append("")
    name = "evaluation_" + "__".join(models) + (f"_{split}" if split else "")
    context.reports_dir.mkdir(parents=True, exist_ok=True)
    (context.reports_dir / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
    for summary in scores.values():
        if summary:
            summary.pop("per_video", None)
    atomic_write_json(
        context.reports_dir / f"{name}.json",
        {"teacher": teacher, "split": split, "match_threshold": threshold,
         "agreement": agreement, "health": stats, "judge": judge, "judge_scores": scores},
        durable=True,
    )
    print(f"[F1-AGREEMENT] {context.reports_dir / (name + '.md')}", flush=True)
    return {"failure_count": 0, "agreement": agreement}
