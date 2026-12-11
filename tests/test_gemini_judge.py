import base64
from types import SimpleNamespace

import pytest

from scoring import cli
from scoring.d3_client import judge_backend, judge_name
from scoring.gemini_judge import GeminiJudgePool, answer_dict
from scoring.questions import claim_score

CONFIG = {
    "cloud": {"gemini_api": {"api_key": "key"}},
    "extraction": {"decision_model": {"model_id": "gemini-decision-9", "threads": 2}},
}
CHOICE = {"type": "choice", "instructions": "Visible?", "criteria": {"supported": "yes"}}
SCORE = {"type": "score", "instructions": "Central?", "criteria": ["no", "some", "main"]}


class FakeClient:
    """Answers every question it is asked; the ids in `skip` get no answer."""

    def __init__(self, *, skip=(), fail_on=None, **_):
        self.calls, self.input_tokens = [], 0
        self.skip, self.fail_on = set(skip), fail_on

    def decide(self, input, questions):
        self.calls.append((input, questions))
        if self.fail_on and self.fail_on in input[-1]["text"]:
            raise RuntimeError("boom")
        self.input_tokens += 100
        answers = {}
        for key, item in questions.items():
            if key in self.skip:
                continue
            if item["type"] == "score":
                answers[key] = SimpleNamespace(
                    choice=None, score=1.5, probabilities={"0": 0.0, "1": 0.5, "2": 0.5})
            else:
                answers[key] = SimpleNamespace(
                    choice="supported", score=None,
                    probabilities={"supported": 0.8, "contradicted": 0.1, "cannot_tell": 0.1})
        return SimpleNamespace(answers=answers, usage=SimpleNamespace(total_input_tokens=100))


def pool_events(tasks, **client_options):
    context = SimpleNamespace(config=CONFIG)
    clients, events = [], []

    def factory(**kwargs):
        clients.append(FakeClient(**client_options, **kwargs))
        return clients[-1]

    with GeminiJudgePool(context, client_factory=factory, log=lambda _: None) as pool:
        pool.run(tasks, events.append)
    return clients[0], {event["task_id"]: event for event in events}


def test_one_request_per_scene_with_api_safe_ids(tmp_path):
    frame = tmp_path / "0.png"
    frame.write_bytes(b"\x89PNG0")
    questions = {"medium": CHOICE, "topic:0": SCORE, "foil:entity:0": CHOICE}
    client, events = pool_events([
        {"task_id": "v:0", "state": "the state", "images": [str(frame)], "questions": questions},
    ])

    (sent_input, sent_questions), = client.calls
    assert list(sent_questions) == ["q0", "q1", "q2"]
    assert list(sent_questions.values()) == list(questions.values())
    image, text = sent_input
    assert image["type"] == "image" and base64.b64decode(image["data"]) == frame.read_bytes()
    assert text == {"type": "text", "text": "the state"}

    event = events["v:0"]
    assert set(event["answers"]) == set(questions) and event["input_tokens"] == 100
    entity = {"kind": "entity", "value": "a dog"}
    assert claim_score(entity, event["answers"]["foil:entity:0"]) == {"p": 0.8, "abstain": 0.1}
    assert claim_score({"kind": "topic", "value": "t"}, event["answers"]["topic:0"]) == {"p": 0.75}


def test_text_only_task_sends_no_image():
    client, events = pool_events([{"task_id": "m|v|0", "state": "a graph", "questions": {"0": CHOICE}}])
    assert client.calls[0][0] == [{"type": "text", "text": "a graph"}]
    assert events["m|v|0"]["answers"]["0"]["choice"] == "supported"


def test_a_failed_request_is_an_error_event_and_the_rest_go_on():
    tasks = [{"task_id": name, "state": name, "questions": {"a": CHOICE}} for name in ("bad", "good")]
    _, events = pool_events(tasks, fail_on="bad")
    assert events["bad"]["error"] == "RuntimeError: boom" and "answers" not in events["bad"]
    assert "error" not in events["good"]


def test_a_missing_answer_scores_as_unknown():
    _, events = pool_events(
        [{"task_id": "t", "state": "s", "questions": {"a": CHOICE, "b": CHOICE}}], skip={"q1"})
    answer = events["t"]["answers"]["b"]
    assert answer == answer_dict(None) and answer["error"] == "no_answer"
    assert claim_score({"kind": "entity", "value": "x"}, answer)["p"] is None


def test_the_gemini_judge_is_named_by_its_model_id():
    context = SimpleNamespace(config=CONFIG)
    assert judge_name(context, {}, judge="gemini", server=None) == "gemini-decision-9"
    assert judge_backend(judge="gemini", server=None) == "gemini-api"
    assert judge_backend(judge="d3", server="http://h") == "http://h"
    assert judge_backend(judge="d3", server=None) == "in-process"


@pytest.mark.parametrize("argv, message", [
    (["judge-precision", "--run-id", "T"], "judge-precision requires --target"),
    (["judge-recall", "--run-id", "T"], "judge-recall requires --targets"),
    (["calc-f1-agreement", "--run-id", "T"], "calc-f1-agreement requires --students"),
    (["report", "--run-id", "T"], "report requires --targets"),
    (["judge-precision", "--run-id", "T", "--target", "gemini", "--judge", "gemini",
      "--d3-server", "http://localhost:8899"], "--d3-server is for --judge d3"),
])
def test_cli_checks_flags(argv, message, capsys):
    assert cli.main(argv) == 1
    assert message in capsys.readouterr().err


def test_cli_no_longer_takes_model(capsys):
    with pytest.raises(SystemExit):
        cli.main(["judge-precision", "--run-id", "T", "--model", "gemini"])
    assert "unrecognized arguments: --model" in capsys.readouterr().err


def test_the_step_log_shows_only_the_settings_of_the_judge_in_use():
    from scoring.steps import DEFAULTS, logged_settings

    context = SimpleNamespace(config=CONFIG)
    settings = {**DEFAULTS, "d3_path": "/models/d3"}
    d3_keys = {"d3_path", "batch_size", "server_model", "server_concurrency"}

    gemini = logged_settings(context, settings, judge="gemini", server=None)
    assert gemini["threads"] == 2 and not d3_keys & set(gemini)
    assert gemini["foil_seed"] == 42

    server = logged_settings(context, settings, judge="d3", server="http://h")
    assert d3_keys & set(server) == {"server_model", "server_concurrency"}
    local = logged_settings(context, settings, judge="d3", server=None)
    assert d3_keys & set(local) == {"d3_path", "batch_size"}


class Unavailable(Exception):
    status_code = 503


class BadRequest(Exception):
    status_code = 400


class FlakyDecisions:
    """Raises the queued errors in turn, then answers."""

    def __init__(self, errors):
        self.errors, self.calls = list(errors), 0

    def create(self, **_):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return SimpleNamespace(answers={}, usage=SimpleNamespace(total_input_tokens=7))


def decision_client(monkeypatch, errors):
    from extraction import decision_model_api as api

    waits = []
    monkeypatch.setattr(api.time, "sleep", waits.append)
    decisions = FlakyDecisions(errors)
    client = api.DecisionClient(api_key="k", model_id="m", client=SimpleNamespace(decisions=decisions))
    return client, decisions, waits


def test_an_unavailable_service_is_asked_again(monkeypatch):
    client, decisions, waits = decision_client(monkeypatch, [Unavailable(), Unavailable()])
    client.decide([], {"q": CHOICE})
    assert decisions.calls == 3 and waits == [2, 5] and client.input_tokens == 7


def test_retries_end_and_a_bad_request_is_never_retried(monkeypatch):
    from extraction.decision_model_api import UNAVAILABLE_RETRY_DELAYS_SECONDS as delays

    client, decisions, waits = decision_client(monkeypatch, [Unavailable()] * 10)
    with pytest.raises(Unavailable):
        client.decide([], {"q": CHOICE})
    assert decisions.calls == len(delays) + 1 and waits == list(delays)

    client, decisions, waits = decision_client(monkeypatch, [BadRequest()])
    with pytest.raises(BadRequest):
        client.decide([], {"q": CHOICE})
    assert decisions.calls == 1 and waits == []


def test_a_rate_limited_request_waits_once_then_fails(monkeypatch):
    class RateLimited(Exception):
        status_code = 429

    client, decisions, waits = decision_client(monkeypatch, [RateLimited()])
    client.decide([], {"q": CHOICE})
    assert decisions.calls == 2 and waits == [30]

    client, decisions, waits = decision_client(monkeypatch, [RateLimited(), RateLimited()])
    with pytest.raises(RateLimited):
        client.decide([], {"q": CHOICE})
    assert decisions.calls == 2
