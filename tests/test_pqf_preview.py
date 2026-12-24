"""Exercise the developer-only dual-track preview without live model calls."""

import json
from copy import deepcopy

import pytest

from app.domains.assembly.constants import HIFIASM_METHOD
from app.llm.parameters.assembly.response import parameter_schema
from app.stages.assembly.parameters.catalog import load_parameter_catalog
from scripts.pqf_preview import TRACKS, build_preview, compare, summarize
from tests.test_assembly_parameter_request import _initial_request
from tests.test_assembly_parameter_transport import _args


@pytest.fixture
def request_body():
    _, dto = _initial_request()
    dto["kmer_spectrum"] = {
        "pacbio_hifi": {
            "k": 21,
            "main_depth": 124,
            "main_height": 1200,
            "contiguous_half_max_depth_interval": [110, 140],
            "height_over_main_by_depth": {"124": 1.0},
        }
    }
    dto.pop("proposal_mode")
    proposal = parameter_schema(dto, load_parameter_catalog(HIFIASM_METHOD))
    return {
        "model": "offline",
        "temperature": 0,
        "messages": [
            {"role": "system", "content": "V5"},
            {"role": "user", "content": json.dumps(dto)},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "submit_recommendation",
                    "strict": True,
                    "parameters": {
                        "required": list(TRACKS),
                        "properties": {k: proposal for k in TRACKS},
                    },
                },
            }
        ],
    }


def test_only_system_message_changes(request_body):
    original = deepcopy(request_body)
    output = build_preview(request_body)
    assert request_body == original
    system = output["messages"][0]["content"]
    assert "pre-assembly" in system and "free of the low-risk constraint" in system
    assert "missing_info set to []" in system
    output["messages"][0]["content"] = "V5"
    assert output == original


def test_historical_b_configurations(request_body):
    base = dict(
        bloom_filter_bits=0, hom_cov=124, purge_level=1, duplicate_overlap_min_reads=3
    )
    runs = []
    for alt in (
        dict(purge_level=2),
        dict(kmer_length=61, minimizer_window=41),
        dict(purge_level=2),
    ):
        args = {"recommended": _args(base), "exploratory": _args({**base, **alt})}
        call = {
            "type": "function",
            "function": {
                "name": "submit_recommendation",
                "arguments": json.dumps(args),
            },
        }
        runs.append(
            compare(
                request_body,
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {"tool_calls": [call]},
                        }
                    ]
                },
            )
        )
    summary = summarize(runs)["summary"]
    assert summary["clean_pairs"] == summary["distinct_pairs"] == 3
    assert summary["recommended"]["most_frequent_count"] == 3
    assert summary["exploratory"]["unique_configurations"] == 2
    assert summary["exploratory"]["mean_overrides"] == pytest.approx(14 / 3)
    assert runs[0]["delta"]["changed"]["purge_level"] == {
        "recommended": 1,
        "exploratory": 2,
    }
    assert runs[1]["delta"]["added"] == {"kmer_length": 61, "minimizer_window": 41}


def test_fewer_changes_and_equal_settings_are_reported_without_ranking(request_body):
    args = {
        "recommended": _args({"hom_cov": 124, "purge_level": 1}),
        "exploratory": _args({"purge_level": 1}),
    }
    result = compare(request_body, args)
    assert result["delta"]["withdrawn"] == {"hom_cov": 124}
    assert result["distinct"]
    args["recommended"] = _args(
        {"purge_level": 1, "purge_similarity": 0.75, "fast_mode": False}
    )
    result = compare(request_body, args)
    assert not result["distinct"] and not result["clean"]
    assert result["recommended"]["explicit_defaults"] == [
        "fast_mode",
        "purge_similarity",
    ]
    assert result["recommended"]["parameters"]["fast_mode"] is False


@pytest.mark.parametrize("name", TRACKS)
@pytest.mark.parametrize(
    "bad",
    [
        {"minimizer_window": 256},
        {"max_overlap_diff_final": 0.05},
        {"purge_level": None},
        {"threads": 5},
    ],
)
def test_invalid_either_track_is_labelled(request_body, name, bad):
    args = {k: _args({}) for k in TRACKS}
    args[name] = _args(bad)
    with pytest.raises(ValueError, match=name):
        compare(request_body, args)
