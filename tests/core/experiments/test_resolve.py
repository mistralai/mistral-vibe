from __future__ import annotations

from typing import Any

import pytest

from vibe.core.experiments import resolve
from vibe.core.experiments.active import DEFAULT_VARIANTS, ExperimentName
from vibe.core.experiments.models import EvalResponse


def _resp(features: dict[str, Any]) -> EvalResponse:
    return EvalResponse.model_validate({"features": features})


def test_variant_or_none_force_beats_default() -> None:
    r = _resp({
        ExperimentName.SYSTEM_PROMPT.value: {
            "defaultValue": "cli",
            "rules": [{"force": "explore"}],
        }
    })
    assert resolve.variant_or_none(r, ExperimentName.SYSTEM_PROMPT) == "explore"


def test_variant_or_none_falls_back_to_default() -> None:
    r = _resp({ExperimentName.SYSTEM_PROMPT.value: {"defaultValue": "explore"}})
    assert resolve.variant_or_none(r, ExperimentName.SYSTEM_PROMPT) == "explore"


def test_variant_or_none_absent_or_no_response_is_none() -> None:
    assert resolve.variant_or_none(_resp({}), ExperimentName.SYSTEM_PROMPT) is None
    assert resolve.variant_or_none(None, ExperimentName.SYSTEM_PROMPT) is None


def test_variant_falls_back_to_code_default() -> None:
    assert (
        resolve.variant(None, ExperimentName.SYSTEM_PROMPT)
        == DEFAULT_VARIANTS[ExperimentName.SYSTEM_PROMPT]
    )


def test_config_variants_drops_baseline_keeps_typed_deviation() -> None:
    r = _resp({
        ExperimentName.SYSTEM_PROMPT.value: {"defaultValue": "cli"},  # baseline
        ExperimentName.SMART_APPROVE.value: {"defaultValue": True},  # deviation (bool)
        ExperimentName.MODEL_CATALOG_FILTER.value: {
            "defaultValue": {}
        },  # baseline ({})
    })
    assert resolve.config_variants(r) == {ExperimentName.SMART_APPROVE.value: True}


def test_config_variants_returns_typed_object() -> None:
    payload = {"default": "glm-5-2"}
    r = _resp({ExperimentName.MODEL_CATALOG_FILTER.value: {"defaultValue": payload}})
    assert resolve.config_variants(r) == {
        ExperimentName.MODEL_CATALOG_FILTER.value: payload
    }


def test_assignments_projects_in_experiment_track() -> None:
    r = _resp({
        ExperimentName.MODEL_CATALOG_FILTER.value: {
            "defaultValue": {},
            "rules": [
                {
                    "force": {"hide": []},
                    "tracks": [
                        {
                            "experiment": {"key": "exp-key"},
                            "result": {
                                "variationId": 1,
                                "value": {"hide": []},
                                "inExperiment": True,
                                "hashAttribute": "userId",
                                "hashValue": "u1",
                                "featureId": ExperimentName.MODEL_CATALOG_FILTER.value,
                            },
                        }
                    ],
                }
            ],
        }
    })
    a = resolve.assignments(r)
    assert len(a) == 1
    assert a[0].experiment_id == ExperimentName.MODEL_CATALOG_FILTER.value
    assert a[0].experiment_name == "exp-key"
    assert a[0].in_experiment is True


def test_assignments_excludes_not_in_experiment() -> None:
    r = _resp({
        ExperimentName.SYSTEM_PROMPT.value: {
            "defaultValue": "cli",
            "rules": [
                {
                    "force": "explore",
                    "tracks": [
                        {"experiment": {"key": "e"}, "result": {"inExperiment": False}}
                    ],
                }
            ],
        }
    })
    assert resolve.assignments(r) == []


def test_filter_to_known_drops_unknown_features() -> None:
    r = _resp({
        "unknown_feature": {"defaultValue": 1},
        ExperimentName.SYSTEM_PROMPT.value: {"defaultValue": "cli"},
    })
    assert set(resolve.filter_to_known(r).features) == {
        ExperimentName.SYSTEM_PROMPT.value
    }


def test_system_prompt_behavior_assignment_is_labelled_by_digest() -> None:
    prompt = "You are a test prompt.\n" * 200
    r = _resp({
        ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: {
            "defaultValue": "",
            "rules": [
                {
                    "force": prompt,
                    "tracks": [
                        {
                            "experiment": {"key": "exp-key"},
                            "result": {
                                "variationId": 1,
                                "value": prompt,
                                "inExperiment": True,
                            },
                        }
                    ],
                }
            ],
        }
    })

    [assignment] = resolve.assignments(r)

    assert assignment.variation_name == resolve.digest(prompt)
    assert assignment.variation_name.startswith("sha256:")
    assert len(assignment.variation_name) < 30


@pytest.mark.parametrize(
    ("result", "expected_label"),
    [({"key": "0", "variationId": 0}, "0"), ({"variationId": 0}, "0")],
)
def test_blank_system_prompt_behavior_arm_still_counts_as_an_exposure(
    result: dict[str, Any], expected_label: str
) -> None:
    r = _resp({
        ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: {
            "defaultValue": "",
            "rules": [
                {
                    "force": "",
                    "tracks": [
                        {
                            "experiment": {"key": "exp-key"},
                            "result": {**result, "value": "", "inExperiment": True},
                        }
                    ],
                }
            ],
        }
    })

    [assignment] = resolve.assignments(r)

    assert assignment.experiment_id == ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value
    assert assignment.variation_name == expected_label


def test_loggable_variants_digest_only_the_system_prompt_behavior() -> None:
    prompt = "You are a test prompt."
    model_prompts = {"mistral-large-4-0": "Be concise."}
    variants = {
        ExperimentName.SYSTEM_PROMPT.value: "cli_ml4_2026-10_v2",
        ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: prompt,
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: model_prompts,
    }

    assert resolve.loggable_variants(variants) == {
        ExperimentName.SYSTEM_PROMPT.value: "cli_ml4_2026-10_v2",
        ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: resolve.digest(prompt),
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: resolve.digest(
            '{"mistral-large-4-0": "Be concise."}'
        ),
    }


def test_model_system_prompts_assignment_is_labelled_by_deterministic_digest() -> None:
    prompt_a = {"b-model": "Second.", "a-model": "First."}
    prompt_b = {"a-model": "First.", "b-model": "Second."}

    def eval_for(payload: dict[str, str]) -> resolve.ExperimentAssignment:
        r = _resp({
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                "defaultValue": {},
                "rules": [
                    {
                        "force": payload,
                        "tracks": [
                            {
                                "experiment": {"key": "exp-model-prompts"},
                                "result": {
                                    "variationId": 1,
                                    "value": payload,
                                    "inExperiment": True,
                                },
                            }
                        ],
                    }
                ],
            }
        })
        [assignment] = resolve.assignments(r)
        return assignment

    assignment_a = eval_for(prompt_a)
    assignment_b = eval_for(prompt_b)

    assert assignment_a.variation_name == assignment_b.variation_name
    assert assignment_a.variation_name.startswith("sha256:")
    assert "First." not in assignment_a.variation_name


@pytest.mark.parametrize(
    ("result", "expected_label"),
    [({"key": "0", "variationId": 0}, "0"), ({"variationId": 0}, "0")],
)
def test_empty_model_system_prompts_arm_still_counts_as_an_exposure(
    result: dict[str, Any], expected_label: str
) -> None:
    r = _resp({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
            "defaultValue": {},
            "rules": [
                {
                    "force": {},
                    "tracks": [
                        {
                            "experiment": {"key": "exp-model-prompts"},
                            "result": {**result, "value": {}, "inExperiment": True},
                        }
                    ],
                }
            ],
        }
    })

    [assignment] = resolve.assignments(r)

    assert assignment.experiment_id == ExperimentName.MODEL_SYSTEM_PROMPTS.value
    assert assignment.variation_name == expected_label


def test_loggable_variants_keeps_empty_model_system_prompts_unhashed() -> None:
    for empty in ({}, "{}", "   "):
        variants: dict[str, object] = {ExperimentName.MODEL_SYSTEM_PROMPTS.value: empty}
        assert resolve.loggable_variants(variants) == {
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: empty
        }


def test_model_system_prompts_json_string_matches_dict_digest_and_empty_exposure() -> (
    None
):
    as_dict = {"a-model": "First.", "b-model": "Second."}
    as_json_string = '{"b-model": "Second.", "a-model": "First."}'

    assert resolve.loggable_variants({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: as_json_string
    }) == resolve.loggable_variants({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: as_dict
    })

    def eval_assignment(value: object) -> resolve.ExperimentAssignment:
        r = _resp({
            ExperimentName.MODEL_SYSTEM_PROMPTS.value: {
                "defaultValue": {},
                "rules": [
                    {
                        "force": value,
                        "tracks": [
                            {
                                "experiment": {"key": "exp-model-prompts"},
                                "result": {
                                    "key": "0",
                                    "variationId": 0,
                                    "value": value,
                                    "inExperiment": True,
                                },
                            }
                        ],
                    }
                ],
            }
        })
        [assignment] = resolve.assignments(r)
        return assignment

    assert (
        eval_assignment(as_json_string).variation_name
        == eval_assignment(as_dict).variation_name
    )
    assert eval_assignment("{}").variation_name == "0"

    malformed = "not-valid-json-prompt-secret"
    logged_malformed = resolve.loggable_variants({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: malformed
    })
    assert logged_malformed[ExperimentName.MODEL_SYSTEM_PROMPTS.value] == (
        resolve.digest(malformed)
    )


def test_config_variants_drops_empty_model_system_prompts_and_keeps_non_empty() -> None:
    empty_resp = _resp({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {"defaultValue": {}}
    })
    non_empty = {"mistral-large-4-0": "Prefer small diffs."}
    populated_resp = _resp({
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: {"defaultValue": non_empty}
    })

    assert resolve.config_variants(empty_resp) == {}
    assert resolve.config_variants(populated_resp) == {
        ExperimentName.MODEL_SYSTEM_PROMPTS.value: non_empty
    }
