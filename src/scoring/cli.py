from __future__ import annotations

import argparse
import sys

from pipeline_runtime import RunContext


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score scene graphs with a decision model (d3 or the Gemini Decisions API)."
    )
    parser.add_argument("step", choices=("score", "coverage", "report"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--target", help="score: the extracted model whose graphs are scored.")
    parser.add_argument("--targets", nargs="+",
                        help="coverage/report: the extracted models to compare.")
    parser.add_argument("--judge", choices=("d3", "gemini"), default="d3",
                        help="score/coverage: the decision model that judges. d3 runs locally "
                             "(or on --d3-server); gemini calls the Gemini Decisions API "
                             "(extraction.decision_model, cloud.gemini_api.api_key).")
    parser.add_argument("--split", choices=("train", "val", "test"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--force", action="store_true", help="score: score every scene again.")
    parser.add_argument("--d3-server", metavar="URL",
                        help="score/coverage: send d3 questions to a vllm-sr server "
                             "(e.g. http://localhost:8899) instead of loading d3 on each GPU.")
    args = parser.parse_args(argv)
    try:
        if args.judge == "gemini" and args.d3_server:
            raise ValueError("--d3-server is for --judge d3; drop it with --judge gemini")
        if args.step == "score" and not args.target:
            raise ValueError("score requires --target")
        if args.step != "score" and not args.targets:
            raise ValueError(f"{args.step} requires --targets")
        context = RunContext.load(args.run_id)
        if args.step == "score":
            from scoring.steps import score_graphs

            result = score_graphs(context, target=args.target, split=args.split, limit=args.limit,
                                  force=args.force, judge=args.judge,
                                  d3_server=args.d3_server)
        elif args.step == "coverage":
            from scoring.coverage import coverage

            result = coverage(context, targets=args.targets or [], split=args.split,
                              limit=args.limit, judge=args.judge, d3_server=args.d3_server)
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
