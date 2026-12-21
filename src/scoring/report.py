"""Aggregate scene scores to videos and models, and write a Markdown report."""

from __future__ import annotations

import json

import numpy as np

from artifact_io import atomic_write_json, read_json, read_jsonl
from pipeline_logging import log_step_start
from scoring.claims import EXTRA_UNITS, ROLES, UNITS

# The score columns of every table: the four units, then each role on its own, then the
# distinctiveness of entities and actions (v11 graphs). Role is the mean over the three roles.
COLUMNS = (*UNITS, *ROLES, *EXTRA_UNITS)
COLUMN_LABELS = {"context": "Context", "entity": "Entity", "action": "Action-Actor",
                 "role": "Role", "target": "Target", "tool": "Tool", "place": "Place",
                 "entity_distinct": "Entity-Distinct", "action_distinct": "Action-Distinct"}


def score_header(first: str) -> list[str]:
    """The header rows of a table with one column per score."""
    return [f"| {first} | " + " | ".join(COLUMN_LABELS[column] for column in COLUMNS) + " |",
            "| --- | " + " | ".join("---" for _ in COLUMNS) + " |"]


def scene_score(row: dict, column: str) -> float | None:
    """One scene's score in a column: a unit's stored score, or the mean of one role's claims."""
    if column not in ROLES:
        return (row["scores"].get(column) or {}).get("score")
    values = [claim["effective"] for claim in row["claims"]
              if claim.get("unit") == "role" and claim["kind"] == column
              and claim.get("effective") is not None]
    return sum(values) / len(values) if values else None


def load_rows(directory) -> list[dict]:
    return [row for path in sorted(directory.glob("*.jsonl")) for row in read_jsonl(path)]


def video_means(rows, value) -> dict[str, float]:
    """content_id -> mean of value(row) over the video's scenes that have one."""
    grouped: dict[str, list[float]] = {}
    for row in rows:
        number = value(row)
        if number is not None:
            grouped.setdefault(row["content_id"], []).append(number)
    return {cid: sum(values) / len(values) for cid, values in grouped.items()}


def bootstrap_interval(values, *, samples=2000, seed=0, alpha=0.05):
    """Mean with a percentile interval from resampling videos."""
    values = np.asarray(list(values), dtype=float)
    if not len(values):
        return None
    mean = float(values.mean())
    if len(values) < 2:
        return {"mean": mean, "low": None, "high": None, "videos": int(len(values))}
    rng = np.random.default_rng(seed)
    means = values[rng.integers(0, len(values), size=(samples, len(values)))].mean(axis=1)
    low, high = np.quantile(means, [alpha / 2, 1 - alpha / 2])
    return {"mean": mean, "low": float(low), "high": float(high), "videos": int(len(values))}


def split_content_ids(context, split) -> set[str] | None:
    """Videos of one split, or None for every video."""
    if split is None:
        return None
    from preparation.manifest import read_splits

    return {cid for cid, name in read_splits(context.splits_path).items() if name == split}


def saved_judge(directory) -> str | None:
    """The judge that made the scores of one directory, as scoring_identity.json names it."""
    path = directory / "scoring_identity.json"
    return (read_json(path).get("judge") if path.is_file() else None) or None


def judge_label(names) -> str:
    """The judges of a report in one phrase; "Judge" when none of them is recorded."""
    known = list(dict.fromkeys(name for name in names if name))
    return ", ".join(known) if known else "Judge"


def model_summary(context, model, split=None) -> dict:
    directory = context.scoring_dir(model)
    rows = load_rows(directory)
    selected = split_content_ids(context, split)
    if selected is not None:
        rows = [row for row in rows if row["content_id"] in selected]
    if not rows:
        where = f" in the {split} split" if split else ""
        raise RuntimeError(f"no scores for {model}{where}; run python -m scoring judge-precision first")
    # Count the extracted scenes of the same videos; scoring_identity.json only describes
    # the last scoring call, which may have covered another split.
    from scoring.steps import usable_scenes

    stored = usable = 0
    scene_dir = context.scene_dir(model)
    for path in sorted(scene_dir.glob("*.jsonl")):
        if selected is None or path.stem in selected:
            graphs, count = usable_scenes(path)
            stored, usable = stored + count, usable + len(graphs)
    summary = {
        "judge": saved_judge(directory),
        "scored_scenes": len(rows),
        "stored_scene_rows": stored,
        "usable_scenes": usable,
        "units": {}, "per_video": {},
    }
    for column in COLUMNS:
        per_video = video_means(rows, lambda row: scene_score(row, column))
        summary["per_video"][column] = per_video
        summary["units"][column] = bootstrap_interval(per_video.values())
    claims = [claim for row in rows for claim in row["claims"]]
    abstain = [claim["abstain"] for claim in claims if "abstain" in claim]
    summary["claims"] = len(claims)
    summary["claims_per_scene"] = len(claims) / len(rows)
    summary["abstain_mean"] = sum(abstain) / len(abstain) if abstain else None
    # Each role on its own: p is the judge's answer, effective also counts the action and actor.
    summary["roles"] = {}
    for role in ROLES:
        scored = [claim for claim in claims
                  if claim["kind"] == role and claim["unit"] == "role" and claim.get("p") is not None]
        if scored:
            effective = [claim["effective"] for claim in scored if claim.get("effective") is not None]
            summary["roles"][role] = {
                "count": len(scored), "mean_p": sum(c["p"] for c in scored) / len(scored),
                "mean_effective": sum(effective) / len(effective) if effective else None,
                "abstain": sum(c.get("abstain", 0.0) for c in scored) / len(scored),
            }
    # Topics with a capital letter: v11 asks for lowercase kinds, never a title, brand or person.
    topics = [claim["value"] for claim in claims if claim["kind"] == "topic"]
    capital = sum(any(letter.isupper() for letter in topic) for topic in topics)
    summary["capital_topics"] = {"topics": len(topics), "capital": capital,
                                 "ratio": capital / len(topics) if topics else None}
    summary["foils"] = {}
    for kind in ("entity", "action"):
        values = [f["p"] for row in rows for f in row["foils"]
                  if f["kind"] == kind and f.get("p") is not None]
        if values:
            summary["foils"][kind] = {
                "count": len(values), "mean_p": sum(values) / len(values),
                "accepted": sum(v >= 0.5 for v in values) / len(values),
            }
    lowest = sorted(
        ((claim["effective"], row["content_id"], row["scene_idx"], claim)
         for row in rows for claim in row["claims"]
         # a routine action is expected to score low on distinctiveness; it is not a wrong claim
         if claim.get("effective") is not None and claim["unit"] not in EXTRA_UNITS),
        key=lambda item: item[0],
    )[:15]
    summary["lowest_claims"] = [
        {"content_id": cid, "scene_idx": idx, "kind": claim["kind"], "effective": round(score, 3),
         "text": claim_text(claim)}
        for score, cid, idx, claim in lowest
    ]
    return summary


def claim_text(claim: dict) -> str:
    """One claim as the report shows it: an entity with its attributes, an action with its
    actor, a role with its action."""
    if claim["kind"] == "entity" and claim.get("attributes"):
        return f"{claim['value']} ({'; '.join(claim['attributes'])})"
    if claim["kind"] == "action":
        # Scores made before roles were claims of their own keep the roles on the action.
        roles = [f"{role}: {claim[role]}" for role in ROLES if claim.get(role)]
        return " / ".join([claim.get("actor") or "unknown", str(claim["value"]), *roles])
    if claim["kind"] in ROLES:
        return " / ".join([claim.get("actor") or "unknown", str(claim.get("action")),
                           f"{claim['kind']}: {claim['value']}"])
    return str(claim["value"])


def paired_difference(first, second) -> dict:
    """Per-column mean difference (first - second) over the videos both models scored."""
    result = {}
    for unit in COLUMNS:
        a, b = first["per_video"][unit], second["per_video"][unit]
        shared = sorted(set(a) & set(b))
        result[unit] = bootstrap_interval([a[cid] - b[cid] for cid in shared])
    return result


def _cell(interval, signed=False):
    if interval is None:
        return "–"
    sign = "+" if signed else ""
    text = f"{interval['mean']:{sign}.3f}"
    if interval["low"] is not None:
        text += f" ({interval['low']:{sign}.3f} ~ {interval['high']:{sign}.3f})"
    return text


def write_report(context, *, targets, split=None):
    models = list(targets)
    log_step_start(context, "report", targets=models, output_dir=context.reports_dir,
                   **({"split": split} if split else {}))
    summaries = {model: model_summary(context, model, split) for model in models}
    from scoring.coverage import summary_path

    coverage_path = summary_path(context, split)
    coverage = read_json(coverage_path) if coverage_path.is_file() else None
    # A summary without "split" was written when every split shared one file: whichever split
    # ran last is in it, so it is not shown.
    if coverage and ("split" not in coverage or coverage["split"] != split):
        coverage = None
    judges = {model: summary["judge"] for model, summary in summaries.items()}
    judge = judge_label(judges.values())
    lines = [
        f"# Judge 채점 보고서 ({context.run_id}" + (f", {split}" if split else "") + ")", "",
        f"Judge: `{judge}`", "",
        "장면 그래프를 주장 단위로 나눠 Judge가 키프레임과 대조한 결과입니다. "
        "Judge 정밀도는 주장이 화면과 맞을 확률의 평균이고(맞은 개수의 비율이 아닙니다), "
        "Judge 재현율은 모델들이 맞게 말한 내용을 그 모델의 그래프가 담은 정도입니다. "
        "교사 그래프와 비교한 F1은 `scoring calc-f1-agreement` 보고서에 따로 있습니다. "
        "엔티티는 속성까지 한 주장으로 묻습니다. "
        "행동(Action)은 actor가 그 동작을 하는지만 묻고 actor 엔티티의 점수를 곱했습니다. "
        "대상·도구·장소(Role)는 역할마다 따로 묻고 그 행동의 점수를 곱했습니다. "
        "Role은 세 역할을 합친 평균이고 Target·Tool·Place는 역할별 값입니다. "
        "Entity-Distinct와 Action-Distinct는 v11 그래프에만 있는 값으로, 그 엔티티나 행동이 "
        "어느 영상에나 있는 배경·흔한 동작이 아니라 이 장면을 구별하는 것일 확률의 평균입니다. "
        "화면에 보이는지와는 따로 묻고 Entity·Action 점수에 곱하지 않습니다. "
        "괄호는 영상 단위 bootstrap 95% 구간입니다(영상 2개 미만이면 생략).", "",
    ]
    if len(set(filter(None, judges.values()))) > 1:
        lines += ["**주의:** 모델마다 Judge가 다릅니다("
                  + ", ".join(f"{model}: {name or '기록 없음'}" for model, name in judges.items())
                  + "). Judge가 다른 점수는 서로 비교할 수 없습니다.", ""]
    lines += ["## Judge 정밀도", "", *score_header("모델")]
    for model, summary in summaries.items():
        lines.append(f"| {model} | " + " | ".join(_cell(summary["units"][u]) for u in COLUMNS) + " |")
    if any(summary["roles"] for summary in summaries.values()):
        lines += ["", "## 역할별 Judge 정밀도", "",
                  "판정 확률은 Judge가 그 역할 질문에 답한 값이고, 유효 점수는 여기에 행동과 actor의 "
                  "점수를 곱한 값입니다.", "",
                  "| 모델 | 역할 | 개수 | 평균 판정 확률 | 평균 유효 점수 | 평균 기권 확률 |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for model, summary in summaries.items():
            for role, item in summary["roles"].items():
                effective = ("–" if item["mean_effective"] is None
                             else f"{item['mean_effective']:.3f}")
                lines.append(f"| {model} | {role} | {item['count']} | {item['mean_p']:.3f} | "
                             f"{effective} | {item['abstain']:.3f} |")
    lines += ["", "## 대문자가 든 토픽", "",
              "v11은 토픽에 작품·브랜드·사람 이름을 쓰지 말고 소문자로 종류를 쓰게 합니다. "
              "대문자가 든 토픽의 비율로 이 규칙이 지켜지는지 봅니다(Judge 질문 없이 센 값).", "",
              "| 모델 | 토픽 수 | 대문자가 든 토픽 | 비율 |", "| --- | --- | --- | --- |"]
    for model, s in summaries.items():
        item = s["capital_topics"]
        ratio = "–" if item["ratio"] is None else f"{item['ratio']:.3f}"
        lines.append(f"| {model} | {item['topics']} | {item['capital']} | {ratio} |")
    lines += ["", "## 채점 범위", "",
              "| 모델 | 저장된 장면 | 사용 가능 장면 | 채점한 장면 | 장면당 주장 수 | 평균 기권 확률 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for model, s in summaries.items():
        abstain = "–" if s["abstain_mean"] is None else f"{s['abstain_mean']:.3f}"
        lines.append(f"| {model} | {s['stored_scene_rows']} | {s['usable_scenes']} | "
                     f"{s['scored_scenes']} | {s['claims_per_scene']:.1f} | {abstain} |")
    lines += ["", "사용 가능 장면은 파싱에 성공한 장면입니다. 파싱 실패 장면은 채점하지 않으므로, "
              "위 Judge 정밀도는 사용 가능 장면만의 값입니다.", "",
              "## 미끼 주장 (다른 영상에서 가져온 주장)", "",
              "| 모델 | 종류 | 개수 | 평균 지지 확률 | 0.5 이상 비율 |", "| --- | --- | --- | --- | --- |"]
    for model, s in summaries.items():
        for kind, foil in s["foils"].items():
            lines.append(f"| {model} | {kind} | {foil['count']} | {foil['mean_p']:.3f} | "
                         f"{foil['accepted']:.3f} |")
    lines += ["", "미끼는 맞지 않아야 하는 주장이므로 값이 낮을수록 Judge가 믿을 만합니다. "
              "우연히 실제로 화면에 있는 대상이 뽑힐 수 있어 0이 되지는 않습니다.", ""]
    differences = {}
    if len(models) >= 2:
        lines += ["## Judge 정밀도 차이 (같은 영상 쌍)", "", *score_header("비교")]
        for index, first in enumerate(models):
            for second in models[index + 1:]:
                diff = paired_difference(summaries[first], summaries[second])
                differences[f"{first} - {second}"] = diff
                lines.append(f"| {first} − {second} | "
                             + " | ".join(_cell(diff[u], signed=True) for u in COLUMNS) + " |")
        lines.append("")
    if coverage and set(models) <= set(coverage["models"]):
        lines += ["## Judge 재현율 (합집합 기준)", "",
                  f"비교한 모델들의 주장 중 유효 점수 {coverage['threshold']} 이상인 엔티티·행동·토픽을 "
                  "모아 기준으로 삼고, 각 모델의 그래프가 이를 담았는지 "
                  f"{coverage.get('judge') or 'Judge'}가 판정했습니다."
                  + (" v11 그래프에서는 구별성(Distinct) 점수가 "
                     f"{coverage['distinct_threshold']} 미만인 엔티티와 행동을 기준에서 뺐습니다."
                     if coverage.get("distinct_threshold") is not None else ""), "",
                  "| 모델 | 장면 수 | Judge 재현율 |", "| --- | --- | --- |"]
        for model in models:
            item = coverage["recall"][model]
            mean = "–" if item["mean"] is None else f"{item['mean']:.3f}"
            lines.append(f"| {model} | {item['scenes']} | {mean} |")
        lines.append("")
    for model, s in summaries.items():
        lines += [f"## 점수가 낮은 주장: {model}", "",
                  "| 영상 | 장면 | 종류 | 주장 | 유효 점수 |", "| --- | --- | --- | --- | --- |"]
        for claim in s["lowest_claims"]:
            text = claim["text"]
            lines.append(f"| {claim['content_id']} | {claim['scene_idx']} | {claim['kind']} | "
                         f"{text} | {claim['effective']:.3f} |")
        lines.append("")
    name = "scoring_" + "__".join(models) + (f"_{split}" if split else "")
    context.reports_dir.mkdir(parents=True, exist_ok=True)
    (context.reports_dir / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
    for summary in summaries.values():
        summary.pop("per_video")
    atomic_write_json(context.reports_dir / f"{name}.json",
                      {"models": summaries, "paired": differences, "coverage": coverage},
                      durable=True)
    print(f"[REPORT] {context.reports_dir / (name + '.md')}", flush=True)
    print(json.dumps({m: {u: s["units"][u] and round(s["units"][u]["mean"], 3) for u in COLUMNS}
                      for m, s in summaries.items()}), flush=True)
    return {"failure_count": 0}
