"""H100 equivalent: per-model raw PoC weight over an H100 benchmark reference.

Official memo:
https://github.com/gonka-ai/gonka-docs/blob/main/docs/dashboard-maintainer-memo-h100-equivalent.md

    H100 equivalent for a model = raw PoC weight for the model / reference PoC per H100
    Network H100 equivalent     = sum over models
    Reference PoC per H100      = (nonces_per_min_8gpu / 8) * (PoC window seconds / 60)
    PoC window seconds          = (poc_stage_duration + poc_exchange_duration) * 5.41

This replaces the v0.2.16 median method, whose denominator swung with outlier
hosts (and produced no value at all when fewer than three H100 hosts qualified).
"""

import asyncio
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping

# H100 rows of the September 2026 Prefill PoC benchmarks (`nonces_per_min_8gpu`),
# keyed by on-chain model id:
# https://github.com/gonka-ai/gonka/blob/7359540a39097e1c31d0aefc217a792b22f22f4e/proposals/multi-model-poc/data/snapshot-2026-09-23/benchmarks_8gpu.csv
# When regular PoC moves to Decode, these must be swapped for the Decode benchmarks.
PREFILL_H100_NONCES_PER_MIN_8GPU: Dict[str, float] = {
    "zai-org/GLM-5.3-Flash": 1775,
    "MiniMaxAI/MiniMax-M2.7": 4736,
    "deepseek-ai/DeepSeek-V4-Flash-0731": 3072,
}

BENCHMARK_GPU_COUNT = 8
SECONDS_PER_MINUTE = 60
# Seconds per block the chain assumes when normalizing `poc_weight`.
POC_WINDOW_SECONDS_PER_BLOCK = 5.41

CALCULATION_METHOD = "per-model raw poc_weight / H100 Prefill benchmark reference, summed"
REFERENCE_MODEL = "H100"


class H100EquivalentUnavailable(Exception):
    """The H100 equivalent cannot be published for this epoch."""


@dataclass(frozen=True)
class ModelH100Equivalent:
    model_id: str
    raw_poc_weight: int
    reference_poc_per_h100: float
    h100_equivalent: float


def poc_window_seconds(epoch_params: Mapping[str, Any]) -> float:
    """Expected PoC duration the chain normalizes `poc_weight` against."""
    try:
        blocks = int(epoch_params["poc_stage_duration"]) + int(epoch_params.get("poc_exchange_duration") or 0)
    except (KeyError, TypeError, ValueError) as e:
        raise H100EquivalentUnavailable(f"Invalid epoch params for PoC window: {e}") from e
    if blocks <= 0:
        raise H100EquivalentUnavailable(f"Non-positive PoC window ({blocks} blocks)")
    return blocks * POC_WINDOW_SECONDS_PER_BLOCK


def reference_poc_per_h100(nonces_per_min_8gpu: float, window_seconds: float) -> float:
    return (nonces_per_min_8gpu / BENCHMARK_GPU_COUNT) * (window_seconds / SECONDS_PER_MINUTE)


def sum_raw_poc_weight(model_epoch_group_data: Mapping[str, Any]) -> int:
    """Sum `validation_weights[].ml_nodes[].poc_weight` of a model subgroup."""
    return sum(
        int(ml_node.get("poc_weight") or 0)
        for vw in model_epoch_group_data.get("validation_weights") or []
        for ml_node in vw.get("ml_nodes") or []
    )


def compute_model_equivalents(
    raw_poc_weights: Mapping[str, int],
    window_seconds: float,
    benchmarks: Mapping[str, float] = PREFILL_H100_NONCES_PER_MIN_8GPU,
) -> List[ModelH100Equivalent]:
    """Convert per-model raw PoC totals to H100 equivalents.

    A model with zero weight contributes zero; a model with positive weight and
    no benchmark makes the whole figure unpublishable rather than understated.
    """
    missing = [m for m, w in raw_poc_weights.items() if w > 0 and m not in benchmarks]
    if missing:
        raise H100EquivalentUnavailable(f"No H100 benchmark for model(s): {', '.join(sorted(missing))}")

    results = []
    for model_id, raw in raw_poc_weights.items():
        if raw <= 0:
            results.append(ModelH100Equivalent(model_id, 0, 0.0, 0.0))
            continue
        reference = reference_poc_per_h100(benchmarks[model_id], window_seconds)
        results.append(ModelH100Equivalent(model_id, raw, reference, raw / reference))
    return results


async def calculate_h100_equivalent(client, epoch_index: int) -> Dict[str, Any]:
    """Network H100 equivalent for an epoch (0 = current effective epoch)."""
    if epoch_index == 0:
        epoch_data = await client.get_current_epoch_group_data()
    else:
        epoch_data = await client.get_epoch_group_data(epoch_index)

    group = (epoch_data or {}).get("epoch_group_data") or {}
    model_ids = group.get("sub_group_models") or []
    if not model_ids:
        raise H100EquivalentUnavailable(f"No model subgroups for epoch {epoch_index}")
    actual_epoch_index = int(group.get("epoch_index", epoch_index))

    model_responses = await asyncio.gather(
        *(client.get_epoch_group_data_by_model(actual_epoch_index, m) for m in model_ids)
    )
    raw_poc_weights = {}
    for model_id, resp in zip(model_ids, model_responses):
        model_group = (resp or {}).get("epoch_group_data") or {}
        # An unknown subgroup comes back as an empty default group, not an error.
        if model_group.get("model_id") != model_id:
            raise H100EquivalentUnavailable(
                f"Model subgroup {model_id} not available for epoch {actual_epoch_index}"
            )
        raw_poc_weights[model_id] = sum_raw_poc_weight(model_group)

    poc_start = int(group.get("poc_start_block_height") or 0)
    params_resp = await client.get_inference_params(height=poc_start or None)
    window = poc_window_seconds(((params_resp or {}).get("params") or {}).get("epoch_params") or {})

    models = compute_model_equivalents(raw_poc_weights, window)
    return {
        # Unrounded on purpose: round only for display.
        "h100_baseline": sum(m.h100_equivalent for m in models),
        "epoch_index": actual_epoch_index,
        "poc_window_seconds": window,
        "reference_model": REFERENCE_MODEL,
        "calculation_method": CALCULATION_METHOD,
        "models": [
            {
                "model_id": m.model_id,
                "raw_poc_weight": m.raw_poc_weight,
                "reference_poc_per_h100": m.reference_poc_per_h100,
                "h100_equivalent": m.h100_equivalent,
            }
            for m in models
        ],
    }
