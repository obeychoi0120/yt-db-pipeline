"""Loaded inside vLLM GPU workers only; CPU/Windows entrypoints stay importable.

vLLM has had two logits processor interfaces: V1 (vllm.v1.sample.logits_processor, removed in
vLLM 0.34) and V2 (vllm.v1.worker.gpu.sample.logits_processor, added in 0.29). Each class below
subclasses whichever are installed, so the same FQCN works with either loader.
"""

import importlib

from extraction.backends.logits_penalty import GeneratedTokenPenalty, GeneratedTokenPenaltyV2
from extraction.backends.logits_repeat import RepeatedLineStop, RepeatedLineStopV2


def _optional(module: str):
    """The LogitsProcessor of one interface, or None when this vLLM has no such package."""
    try:
        return importlib.import_module(module).LogitsProcessor
    except ModuleNotFoundError as exc:
        # Only a missing interface package is expected; do not hide failures inside one.
        if not exc.name or not (module == exc.name or module.startswith(exc.name + ".")):
            raise
        return None


V1LogitsProcessor = _optional("vllm.v1.sample.logits_processor")
V2LogitsProcessor = _optional("vllm.v1.worker.gpu.sample.logits_processor.interface")
if V1LogitsProcessor is None and V2LogitsProcessor is None:
    raise ImportError("this vLLM has neither the V1 nor the V2 logits processor interface")
BASES = tuple(base for base in (V1LogitsProcessor, V2LogitsProcessor) if base is not None)


class _Dispatch:
    """The constructor selects the loader's state contract: V1 passes is_pin_memory, V2 does not.

    The V1 implementation is always a base so both loaders find validate_params on the class.
    """

    V2_IMPL = None

    def __init__(self, vllm_config, device, is_pin_memory=None):
        self.v2 = None
        if is_pin_memory is None:
            # V2 passes its request state where V1 passes the device.
            self.v2 = self.V2_IMPL(vllm_config, device)
        else:
            super().__init__(vllm_config, device, is_pin_memory)

    def add_request(self, req_idx, sampling_params):
        return self.v2.add_request(req_idx, sampling_params)

    def apply_staged_writes(self):
        self.v2.apply_staged_writes()

    def apply(self, logits, ctx=None):
        if self.v2 is not None:
            return self.v2.apply(logits, ctx)
        return super().apply(logits)


class GeneratedTokenLogitsProcessor(_Dispatch, GeneratedTokenPenalty, *BASES):
    V2_IMPL = GeneratedTokenPenaltyV2


class RepeatedLineStopLogitsProcessor(_Dispatch, RepeatedLineStop, *BASES):
    V2_IMPL = RepeatedLineStopV2
