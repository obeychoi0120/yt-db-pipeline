from __future__ import annotations

import argparse
import sys

from pipeline_runtime import RunContext

PRECISION, RECALL, AGREEMENT = "judge-precision", "judge-recall", "calc-f1-agreement"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score scene graphs: precision and recall with a decision model (d3 or the "
                    "Gemini Decisions API), and F1 agreement with the teacher's graphs."
    )
    parser.add_argument("step", choices=(PRECISION, RECALL, AGREEMENT, "report"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--target",
                        help=f"{PRECISION}: the extracted model whose graphs are scored.")
    parser.add_argument("--targets", nargs="+",
                        help=f"{RECALL}/report: the extracted models to compare.")
    parser.add_argument("--teacher", default="gemini",
                        help=f"{AGREEMENT}: the model whose graphs are the reference.")
    parser.add_argument("--students", nargs="+",
                        help=f"{AGREEMENT}: the models compared with the teacher.")
    parser.add_argument("--judge", choices=("d3", "gemini"), default="d3",
                        help=f"{PRECISION}/{RECALL}: the decision model that judges. d3 runs locally "
                             "(or on --d3-server); gemini calls the Gemini Decisions API "
                             "(extraction.decision_model, cloud.gemini_api.api_key).")
    parser.add_argument("--split", choices=("train", "val", "test"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--force", action="store_true", help=f"{PRECISION}: score every scene again.")
    parser.add_argument("--d3-server", metavar="URL",
                        help=f"{PRECISION}/{RECALL}: send d3 questions to a vllm-sr server "
                             "(e.g. http://localhost:8899) instead of loading d3 on each GPU.")
    args = parser.parse_args(argv)
    try:
        if args.judge == "gemini" and args.d3_server:
            raise ValueError("--d3-server is for --judge d3; drop it with --judge gemini")
        if args.step == PRECISION and not args.target:
            raise ValueError(f"{PRECISION} requires --target")
        if args.step in (RECALL, "report") and not args.targets:
            raise ValueError(f"{args.step} requires --targets")
        if args.step == AGREEMENT and not args.students:
            raise ValueError(f"{AGREEMENT} requires --students")
        context = RunContext.load(args.run_id)
        if args.step == PRECISION:
            from scoring.steps import score_graphs

            result = score_graphs(context, target=args.target, split=args.split, limit=args.limit,
                                  force=args.force, judge=args.judge,
                                  d3_server=args.d3_server)
        elif args.step == RECALL:
            from scoring.coverage import coverage

            result = coverage(context, targets=args.targets or [], split=args.split,
                              limit=args.limit, judge=args.judge, d3_server=args.d3_server)
        elif args.step == AGREEMENT:
            from evaluation.steps import compare

            result = compare(context, teacher=args.teacher, students=args.students,
                             split=args.split, limit=args.limit)
        else:
            from scoring.report import write_report

            result = write_report(context, targets=args.targets, split=args.split)
        if result.get("failure_count", 0):
            raise RuntimeError(f"{result['failure_count']} scene(s) failed; rerun to retry")
    except KeyboardInterrupt:
        print(f"[INTERRUPTED] {args.step}", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[FAILED] {args.step}: {exc}", file=sys.stderr)
        return 1
    return 0
