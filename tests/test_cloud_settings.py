"""cloud.vertex_api and cloud.gemini_api: one place for the Google Cloud connections."""

from pathlib import Path

import pytest

from extraction.decision_model_api import decision_settings
from pipeline_runtime import ConfigError, RunContext

GEMINI = {"backend": "gemini", "model_id": "gemini-x", "threads": 4}
VLLM = {"backend": "vllm", "path": "/models/m"}


def context(config):
    return RunContext(Path("."), None, config, Path("artifacts"))


def models_config(models, cloud=None):
    config = {"extraction": {"models": models}}
    if cloud is not None:
        config["cloud"] = cloud
    return config


def test_gemini_models_take_the_vertex_connection():
    vertex = {"project_id": "p", "location": "global"}
    settings = context(models_config({"g": GEMINI}, {"vertex_api": vertex})).model_settings("g")
    assert settings == {**vertex, **GEMINI}
    # Same keys in the same order as when each entry carried project_id and location.
    assert list(settings)[:2] == ["project_id", "location"]


def test_vllm_models_need_no_cloud_section():
    assert context(models_config({"v": VLLM})).model_settings("v") == VLLM


def test_gemini_model_without_vertex_api_fails():
    with pytest.raises(ConfigError, match="cloud.vertex_api is missing"):
        context(models_config({"g": GEMINI})).model_settings("g")


def test_vertex_keys_left_in_a_model_entry_point_to_cloud():
    entry = {**GEMINI, "project_id": "p", "location": "global"}
    config = models_config({"g": entry}, {"vertex_api": {"project_id": "p"}})
    with pytest.raises(ConfigError, match="moved to cloud.vertex_api"):
        context(config).model_settings("g")


class Config:
    def __init__(self, config):
        self.config = config


def test_decision_settings_join_the_model_and_the_gemini_api_key():
    settings = decision_settings(Config({
        "cloud": {"gemini_api": {"api_key": " k "}},
        "extraction": {"decision_model": {"threads": 3}},
    }))
    assert settings == {"model_id": "gemini-decision-1", "threads": 3, "api_key": "k"}


@pytest.mark.parametrize("config, message", [
    ({"extraction": {"iab": {"api_key": "k"}}}, "extraction.iab moved"),
    ({"cloud": {"gemini_api": {"api_key": "k"}},
      "extraction": {"decision_model": {"api_key": "k"}}}, "moved to cloud.gemini_api"),
    ({"extraction": {"decision_model": {}}}, "cloud.gemini_api.api_key is missing"),
    ({"cloud": {"gemini_api": {"api_key": "k"}},
      "extraction": {"decision_model": {"threads": 0}}}, "threads"),
])
def test_decision_settings_reject_old_or_bad_settings(config, message):
    with pytest.raises(ValueError, match=message):
        decision_settings(Config(config))
