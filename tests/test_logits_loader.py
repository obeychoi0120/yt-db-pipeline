"""The logits processor FQCNs import with V1-only (<=0.28), both, and V2-only (>=0.34) vLLM."""

import importlib
import sys

import pytest

pytest.importorskip("vllm")

V1 = "vllm.v1.sample.logits_processor"
V2 = "vllm.v1.worker.gpu.sample.logits_processor.interface"
CLASSES = ("GeneratedTokenLogitsProcessor", "RepeatedLineStopLogitsProcessor")


def load(monkeypatch, missing):
    for name in missing:
        # None in sys.modules makes the import fail with ModuleNotFoundError(name=name).
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "extraction.backends.logits", raising=False)
    return importlib.import_module("extraction.backends.logits")


@pytest.mark.parametrize("missing, v1, v2", [
    ((), True, True),
    ((V1,), False, True),   # vLLM 0.34 removed the V1 interface
    ((V2,), True, False),   # vLLM 0.28 and earlier
])
def test_processors_subclass_every_installed_interface(monkeypatch, missing, v1, v2):
    logits = load(monkeypatch, missing)
    for name in CLASSES:
        cls = getattr(logits, name)
        if v1:
            assert issubclass(cls, importlib.import_module(V1).LogitsProcessor)
        else:
            assert logits.V1LogitsProcessor is None
        if v2:
            assert issubclass(cls, importlib.import_module(V2).LogitsProcessor)
        else:
            assert logits.V2LogitsProcessor is None
        assert callable(cls.validate_params)


def test_a_vllm_without_either_interface_fails_clearly(monkeypatch):
    with pytest.raises(ImportError, match="neither the V1 nor the V2"):
        load(monkeypatch, (V1, V2))
