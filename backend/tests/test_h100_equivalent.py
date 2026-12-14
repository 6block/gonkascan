"""Unit tests for the per-model PoC H100 equivalent (no network)."""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from backend.h100_equivalent import (  # noqa: E402
    H100EquivalentUnavailable,
    calculate_h100_equivalent,
    compute_model_equivalents,
    poc_window_seconds,
    reference_poc_per_h100,
    sum_raw_poc_weight,
)

GLM = "zai-org/GLM-5.3-Flash"
MINIMAX = "MiniMaxAI/MiniMax-M2.7"
DEEPSEEK = "deepseek-ai/DeepSeek-V4-Flash-0731"

EPOCH_PARAMS = {"poc_stage_duration": "35", "poc_exchange_duration": "0"}
# Worked example from the official memo (epoch 476).
EPOCH_476_RAW = {GLM: 872_489, MINIMAX: 1_700_642, DEEPSEEK: 798_627}


def model_group(model_id: str, weights_by_host: list) -> dict:
    return {
        "epoch_group_data": {
            "model_id": model_id,
            "validation_weights": [
                {"member_address": f"gonka{i}", "ml_nodes": [{"node_id": str(j), "poc_weight": str(w)} for j, w in enumerate(ws)]}
                for i, ws in enumerate(weights_by_host)
            ],
        }
    }


class FakeClient:
    def __init__(self, model_groups: dict, epoch_params: dict = EPOCH_PARAMS, epoch_index: int = 476):
        self.model_groups = model_groups
        self.epoch_params = epoch_params
        self.epoch_index = epoch_index
        self.params_height = None

    def _root(self) -> dict:
        return {
            "epoch_group_data": {
                "epoch_index": str(self.epoch_index),
                "poc_start_block_height": "7000000",
                "sub_group_models": list(self.model_groups),
            }
        }

    async def get_current_epoch_group_data(self) -> dict:
        return self._root()

    async def get_epoch_group_data(self, epoch_index: int) -> dict:
        return self._root()

    async def get_epoch_group_data_by_model(self, epoch_index: int, model_id: str) -> dict:
        return self.model_groups[model_id]

    async def get_inference_params(self, height=None) -> dict:
        self.params_height = height
        return {"params": {"epoch_params": self.epoch_params}}


def test_poc_window_is_stage_plus_exchange_blocks_times_block_seconds():
    assert poc_window_seconds(EPOCH_PARAMS) == pytest.approx(189.35)
    assert poc_window_seconds({"poc_stage_duration": "35", "poc_exchange_duration": "5"}) == pytest.approx(216.4)


def test_poc_window_rejects_missing_or_zero_duration():
    with pytest.raises(H100EquivalentUnavailable):
        poc_window_seconds({})
    with pytest.raises(H100EquivalentUnavailable):
        poc_window_seconds({"poc_stage_duration": "0", "poc_exchange_duration": "0"})


def test_reference_poc_per_h100_matches_memo_glm_example():
    assert reference_poc_per_h100(1775, 189.35) == pytest.approx(700.20, abs=0.01)


def test_sum_raw_poc_weight_adds_every_ml_node_across_hosts():
    group = model_group(GLM, [[100, 50], [25], []])["epoch_group_data"]
    assert sum_raw_poc_weight(group) == 175


def test_sum_raw_poc_weight_tolerates_missing_fields():
    assert sum_raw_poc_weight({}) == 0
    assert sum_raw_poc_weight({"validation_weights": [{"ml_nodes": None}, {"ml_nodes": [{}]}]}) == 0


def test_epoch_476_matches_memo_worked_example():
    by_model = {m.model_id: m for m in compute_model_equivalents(EPOCH_476_RAW, 189.35)}

    assert by_model[GLM].h100_equivalent == pytest.approx(1246.06, abs=0.01)
    assert by_model[MINIMAX].h100_equivalent == pytest.approx(910.28, abs=0.01)
    assert by_model[DEEPSEEK].h100_equivalent == pytest.approx(659.02, abs=0.01)
    assert sum(m.h100_equivalent for m in by_model.values()) == pytest.approx(2815.36, abs=0.01)


def test_zero_weight_model_without_benchmark_contributes_zero():
    results = compute_model_equivalents({GLM: 700, "new/model": 0}, 189.35)
    assert [m.h100_equivalent for m in results if m.model_id == "new/model"] == [0.0]


def test_positive_weight_model_without_benchmark_is_unpublishable():
    with pytest.raises(H100EquivalentUnavailable, match="new/model"):
        compute_model_equivalents({GLM: 700, "new/model": 1}, 189.35)


def test_calculate_sums_models_and_reads_params_at_poc_start_height():
    client = FakeClient({m: model_group(m, [[w]]) for m, w in EPOCH_476_RAW.items()})

    result = asyncio.run(calculate_h100_equivalent(client, 476))

    assert result["h100_baseline"] == pytest.approx(2815.36, abs=0.01)
    assert result["epoch_index"] == 476
    assert result["poc_window_seconds"] == pytest.approx(189.35)
    assert [m["model_id"] for m in result["models"]] == list(EPOCH_476_RAW)
    assert client.params_height == 7000000


def test_calculate_fails_when_a_model_subgroup_is_missing():
    groups = {GLM: model_group(GLM, [[700]]), MINIMAX: {"epoch_group_data": {"model_id": "", "validation_weights": []}}}

    with pytest.raises(H100EquivalentUnavailable, match=MINIMAX):
        asyncio.run(calculate_h100_equivalent(FakeClient(groups), 476))


def test_calculate_fails_when_epoch_has_no_model_subgroups():
    with pytest.raises(H100EquivalentUnavailable):
        asyncio.run(calculate_h100_equivalent(FakeClient({}), 476))
