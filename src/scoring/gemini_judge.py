"""The Gemini Decisions API as the scoring judge, in place of a d3 model.

One request carries one scene: its keyframes, the state text and every question. The input is
billed once per request however many questions it has. The events given to ``on_result`` have
the shape of D3ServerPool's, so the same code turns the answers into scores.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from extraction.decision_model_api import DecisionClient, decision_settings, image_blocks

BACKEND = "gemini-api"


def request_ids(questions: dict) -> dict[str, str]:
    """Request id -> question id. The API takes only [A-Za-z0-9_-] ids; ours contain ':'."""
    return {f"q{index}": key for index, key in enumerate(questions)}


def answer_dict(answer) -> dict:
    """An SDK answer as the dict a d3 model returns for the same question."""
    if answer is None:
        return {"error": "no_answer", "message": "the API returned no answer to this question"}
    probabilities = dict(getattr(answer, "probabilities", None) or {})
    score = getattr(answer, "score", None)
    if score is not None:
        return {"type": "score", "score": float(score), "probabilities": probabilities}
    choice = getattr(answer, "choice", None)
    if choice is None or not probabilities:
        return {"error": "no_answer", "message": f"unusable answer (choice={choice!r})"}
    return {"type": "choice", "choice": choice, "probabilities": probabilities}


class GeminiJudgePool:
    def __init__(self, context, *, client_factory=DecisionClient, log=print):
        settings = decision_settings(context)
        self.model_id = settings["model_id"]
        self.concurrency = settings["threads"]
        self.client = client_factory(api_key=settings["api_key"], model_id=self.model_id)
        self.requests = 0
        self._log = log
        self._executor = ThreadPoolExecutor(max_workers=self.concurrency)

    def _ask(self, task: dict) -> dict:
        ids = request_ids(task["questions"])
        try:
            response = self.client.decide(
                [*image_blocks(task.get("images") or ()), {"type": "text", "text": task["state"]}],
                {request_id: task["questions"][key] for request_id, key in ids.items()},
            )
        except Exception as exc:  # one failed scene never stops the others
            return {"kind": "result", "task_id": task["task_id"],
                    "error": f"{type(exc).__name__}: {exc}"[:500]}
        answers = getattr(response, "answers", None) or {}
        return {
            "kind": "result", "task_id": task["task_id"],
            "answers": {key: answer_dict(answers.get(request_id))
                        for request_id, key in ids.items()},
            "input_tokens": getattr(getattr(response, "usage", None), "total_input_tokens", None),
        }

    def run(self, tasks, on_result):
        """Keep `concurrency` requests in flight; on_result(event) per finished task."""
        self._log(f"[gemini] judge {self.model_id} ({self.concurrency} requests in flight)")
        iterator = iter(tasks)
        inflight = set()
        while True:
            while len(inflight) < self.concurrency:
                task = next(iterator, None)
                if task is None:
                    break
                inflight.add(self._executor.submit(self._ask, task))
            if not inflight:
                break
            done, inflight = wait(inflight, return_when=FIRST_COMPLETED)
            for future in done:
                self.requests += 1
                on_result(future.result())
        self._log(f"[gemini] input_tokens={self.client.input_tokens} over "
                  f"{self.requests} request(s)")

    def close(self):
        self._executor.shutdown(wait=True, cancel_futures=True)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._executor.shutdown(wait=exc_type is None, cancel_futures=True)
