"""Shared retrieval with separate method-choice and parameter evidence views."""

from __future__ import annotations

import math
import re
from collections import Counter
from copy import deepcopy
from typing import Any, Literal

from app.domains.assembly.software_knowledge import explain_settings
from app.knowledge.assembly_cases import (
    AssemblyKnowledge,
    Observation,
    canonical_tool,
    json_size,
)


def _measurement_groups(
    measurements: list[dict[str, Any]], sample_names: set[str]
) -> list[dict[str, Any]]:
    """Group by evaluated objects and basis; keep per-metric qualifications."""
    groups: list[dict[str, Any]] = []
    contexts: list[dict[str, Any]] = []
    for measurement in measurements:
        context: dict[str, Any] = {
            key: deepcopy(measurement[key])
            for key in ("objects", "basis", "attribution")
            if key in measurement
        }
        metric = {
            key: deepcopy(measurement[key])
            for key in ("metric", "value", "context", "assessment")
            if key in measurement
        }
        if context not in contexts:
            contexts.append(context)
            view = deepcopy(context)
            if "objects" in view:
                view["objects"] = [
                    "; ".join(
                        part
                        for i, part in enumerate(label.split("; "))
                        if i == 0 or len(sample_names) != 1 or part not in sample_names
                    )
                    for label in view["objects"]
                ]
            groups.append({**view, "metrics": []})
        metrics = groups[contexts.index(context)]["metrics"]
        if metric not in metrics:
            metrics.append(metric)
    for group in groups:
        metrics = group["metrics"]
        for key in ("context", "assessment"):
            if key in metrics[0] and all(
                key in m and m[key] == metrics[0][key] for m in metrics
            ):
                group[key] = metrics[0][key]
                for metric in metrics:
                    del metric[key]
    return groups


def _case_observations(case: dict[str, Any]) -> list[dict[str, Any]]:
    comparisons = case["match"]["comparisons"]
    # Each scalar appears once. Comparisons carry the case value plus the
    # state fallback, while unpaired observations retain their source scope.
    compared = {
        (
            c["name"],
            c["unit"],
            c["platform"],
            c.get("case_state", c["state"]),
            c["case_value"],
        )
        for c in comparisons
    }
    return [
        {
            key: o[key]
            for key in (
                "name",
                "value",
                "unit",
                "platform",
                "state",
                "origin",
                "object_id",
            )
            if o.get(key) is not None
        }
        for o in case["observations"]
        if (o["name"], o["unit"], o["platform"], o["state"], o["value"]) not in compared
    ]


def _case_match(case: dict[str, Any]) -> dict[str, Any]:
    """The current values are already in facts, and differences in comparisons."""
    match = case["match"]
    return {
        "comparisons": [
            {
                k: c[k]
                for k in (
                    "name",
                    "case_value",
                    "unit",
                    "platform",
                    "state",
                    "case_state",
                    "state_weight",
                    "similarity",
                )
                if c.get(k) is not None
            }
            for c in match["comparisons"]
        ],
        "platform_differences": list(match["platform_differences"]),
    }


def _case_limitations(case: dict[str, Any]) -> list[str]:
    """Keep scientific qualifications for method choice, excluding audit logs."""
    content = case["content"]
    limitations = list(content.get("normalization_notes", {}).values())
    for gap in content.get("gaps", []):
        kind = gap.get("kind")
        if kind in {"conflict", "ambiguous_link", "missing_link"} and gap.get("issue"):
            limitations.append(gap["issue"])
        elif kind in {
            "scope_limit",
            "missing_source",
            "missing_fact",
        }:
            limitations.append(
                "Extraction has explicit scope limits; unreported facts remain unknown."
            )
    if reason := case["match"].get("transfer_limit"):
        limitations.append(reason)
    return list(dict.fromkeys(limitations))


def project_method_choice_case(case: dict[str, Any]) -> dict[str, Any]:
    """Project an audit case for method choice; never forward its content blob."""
    content = case["content"]
    sample_names = {s["name"] for s in content.get("samples", [])}
    traits = [
        value
        for sample in content.get("samples", [])
        for value in [sample["name"], *sample.get("context", [])]
    ]
    if content.get("sample_context"):
        traits.append(content["sample_context"])
    reported = content.get("reported_measurements", [])
    observations = _measurement_groups(reported, sample_names)
    # Method choice also needs unnormalized groups (e.g. combined coverage).
    observations.extend(_case_observations(case))
    roles = case["route_roles"]
    return {
        "case_id": case["case_id"],
        "method": {
            key: case["method"][key]
            for key in ("tool", "version", "mode")
            if case["method"].get(key) is not None
        },
        "operation": {
            key: deepcopy(content[key])
            for key in ("action", "condition", "method_label", "inputs", "outputs")
            if content.get(key)
        },
        "material": {
            "sample_traits": list(dict.fromkeys(traits)),
            "platforms": list(case["input_platforms"]),
            "observations": observations,
        },
        "execution_status": case["execution_status"],
        "route_role": roles[0] if len(roles) == 1 else list(roles),
        "outcomes": _measurement_groups(
            [{"attribution": "unknown", **m} for m in content.get("outcomes", [])],
            sample_names,
        ),
        "match": {**_case_match(case), "missing": list(case["match"]["missing"])},
        "limitations": _case_limitations(case),
    }


def project_parameter_case(
    case: dict[str, Any], *, target_method: str
) -> dict[str, Any]:
    """Keep source-native settings as context, never translate them to L2 keys."""
    if not target_method:
        raise ValueError("parameter projection requires a target tool")
    content = case["content"]
    method = case["method"]
    same_tool = canonical_tool(method["tool"]) == canonical_tool(target_method)
    source = {k: method[k] for k in ("tool", "version", "mode") if method.get(k)}
    source["settings"] = list(method["settings"])
    if not same_tool and case["setting_explanations"]["settings"]:
        source["setting_explanations"] = {
            "settings": {
                native: {
                    key: spec[key]
                    for key in ("meaning", "notes", "value_type")
                    if spec.get(key)
                }
                for native, spec in case["setting_explanations"]["settings"].items()
            },
            "scope": case["setting_explanations"]["scope"],
        }

    samples = list(dict.fromkeys(s["name"] for s in content.get("samples", [])))
    # Preserve evaluated objects and attribution. Downstream polishing or
    # scaffolding metrics cannot be attributed to the assembler settings.
    outcomes = _measurement_groups(
        [
            {
                key: m[key]
                for key in ("metric", "value", "objects", "basis", "attribution")
                if key in m
            }
            for m in content.get("outcomes", [])
            if m.get("attribution") == "direct_output"
        ],
        set(samples),
    )
    return {
        "case_id": case["case_id"],
        "source_method": source,
        "target_method": target_method,
        "relation": "same_tool" if same_tool else "cross_method",
        "execution_status": case["execution_status"],
        "route_roles": list(case["route_roles"]),
        "material": {
            "samples": samples,
            "platforms": list(case["input_platforms"]),
            "observations": _case_observations(case),
        },
        "outcomes": outcomes,
        "match": _case_match(case),
    }


def project_assembly_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """The single prompt projection used by both request builders and budgeting."""
    purpose = evidence["purpose"]
    if purpose == "parameters":
        cases = [
            project_parameter_case(case, target_method=evidence["target_method"])
            for case in evidence["cases"]
        ]
        view: dict[str, Any] = {"cases": cases}
        if any(case["relation"] == "cross_method" for case in cases):
            view["limitations"] = [
                "Cross-method settings are references only. Please do not directly map "
                "source names or values to the target tool."
            ]
        return view
    if purpose != "method_choice":
        raise ValueError("unknown evidence purpose")
    return {
        "purpose": purpose,
        "stage": evidence["stage"],
        "task": evidence["task"],
        "cases": [project_method_choice_case(case) for case in evidence["cases"]],
        "limitations": list(evidence["limitations"]),
    }


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z0-9_-]+|[\u4e00-\u9fff]", text.casefold()))


def _size_weight(facts: dict[str, Any]) -> float:
    """Retrieval only. The survey producer owns adoption and withholding."""
    genome = facts.get("genome") or {}
    size = genome.get("effective_genome_size") or {}
    if (size.get("origin") or {}).get("kind") == "provided":
        return 1.0
    assessment = genome.get("survey_assessment") or {}
    if assessment.get("expert_verdict") == "supported":
        return 1.0
    if assessment.get("decision_reason") == "interval_midpoint":
        return 0.25
    return 0.5 if genome.get("estimate_confidence") == "low" else 1.0


def _species_pattern(facts: dict[str, Any]) -> re.Pattern[str] | None:
    """Prefer a full name in a sample label, not a genus or incidental citation."""
    name = (facts.get("species") or {}).get("scientific_name") or ""
    words = name.split()
    if len(words) < 2:
        return None
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)", re.I)


def _matches(
    query: list[Observation], observed: tuple[Observation, ...]
) -> dict[int, dict[str, Any]]:
    result = {}
    for index, q in enumerate(query):
        comparable = [
            o
            for o in observed
            if (o.name, o.unit, o.platform) == (q.name, q.unit, q.platform)
        ]
        case_state = q.state
        values = [o.value for o in comparable if o.state == case_state]
        # Papers often omit preprocessing status. Only direct read statistics
        # can use this weaker evidence; never bridge two known, different states.
        if (
            not values
            and q.platform in {"hifi", "ont"}
            and q.name in {"total_bases", "read_n50", "mean_read_length"}
            and q.state in {"raw", "filtered"}
        ):
            case_state = "unknown"
            values = [o.value for o in comparable if o.state == case_state]
        # Conflicting measurements do not become a best-of arbitrary choice.
        if len(set(values)) != 1:
            continue
        v = values[0]
        similarity = (
            float(q.value == v)
            if q.name == "ploidy"
            else max(0.0, 1 - abs(q.value - v) / max(abs(q.value), abs(v), 1e-12))
        )
        result[index] = {
            "name": q.name,
            "object_id": q.object_id,
            "similarity": similarity,
            "query_value": q.value,
            "case_value": v,
            "unit": q.unit,
            "platform": q.platform,
            "state": q.state,
        }
        if case_state != q.state:
            result[index].update(case_state=case_state, state_weight=0.5)
    return result


def _parameter_transfer_limit(
    matches: list[dict[str, Any]],
    *,
    direct: bool,
    species_match: bool,
    same_inputs: bool,
) -> str | None:
    """Qualify imperfect analogies without setting a quota for them."""
    for match in matches:
        if (
            match["name"] in {"ploidy", "coverage", "heterozygosity", "genome_size"}
            and match["similarity"] < 0.25
        ):
            return f"Large {match['name']} mismatch. Do not transfer settings directly."
    if not same_inputs:
        return "Input combination differs. Treat settings as context only."
    if species_match:
        return None
    if not matches:
        return "Text match only. No comparable measurements."
    if all(m["name"] == "total_bases" for m in matches):
        return "Only total bases comparable. Depth and genome similarity unknown."
    if not direct and all("case_state" in m for m in matches):
        return "Cross-method read statistics with unknown preprocessing."
    return None


def retrieve_assembly_cases(
    knowledge: AssemblyKnowledge,
    query: dict[str, Any],
    *,
    purpose: Literal["method_choice", "parameters"],
    selected_method: str | None = None,
    selected_platforms: set[str] | None = None,
    adjustable_names: set[str] | None = None,
    limit: int = 5,
    max_chars: int = 32000,
) -> dict[str, Any]:
    if purpose not in {"method_choice", "parameters"}:
        raise ValueError("unknown retrieval purpose")
    if limit < 1 or max_chars < 256:
        raise ValueError("invalid evidence budget")
    observations = [
        Observation.model_validate(o) for o in query.get("observations", [])
    ]
    facts = query.get("facts") or {}
    size_weight = _size_weight(facts)
    weights = [
        size_weight
        if o.name == "genome_size" or (o.name == "coverage" and o.origin == "derived")
        else 1.0
        for o in observations
    ]
    species = _species_pattern(facts)
    platforms = selected_platforms or set(query.get("platforms", []))
    words = _tokens(query.get("text", ""))
    target = knowledge.software.get(selected_method or "", {}).get("tool", "")
    if purpose == "parameters" and not target:
        raise ValueError("parameter retrieval requires a known target method")
    target_specs = (
        knowledge.software.get(selected_method or "", {}).get("parameters", {})
        if purpose == "parameters"
        else {}
    )
    tunable = {
        key
        for key, spec in target_specs.items()
        if spec["adjustable_here"]
        and (adjustable_names is None or spec["name"] in adjustable_names)
    }
    rows: list[dict[str, Any]] = []
    for paper in knowledge.papers:
        for case in paper.cases:
            if purpose == "parameters" and not case.parameter_eligible:
                continue
            matches = _matches(observations, case.observations)
            material = (
                sum(
                    m["similarity"] * weights[i] * m.get("state_weight", 1.0)
                    for i, m in matches.items()
                )
                / len(observations)
                if observations
                else 0.0
            )
            # Access logs, source citations and downstream annotations are
            # irrelevant to the sample identity of a parameter precedent.
            text = (
                case.content
                if purpose == "method_choice"
                else {
                    k: case.content[k]
                    for k in ("action", "samples", "sample_context", "method_label")
                    if k in case.content
                }
            )
            tokens = _tokens(str(text) + " " + str(case.method))
            lexical = len(words & tokens) / math.sqrt(max(1, len(words) * len(tokens)))
            direct = bool(
                target and canonical_tool(case.method.tool) == canonical_tool(target)
            )
            # Same-tool status alone is insufficient evidence of relevance.
            if material <= 0 and lexical <= 0:
                continue
            # Size and depth derived from it are a single uncertain signal.
            weak_size_only = lexical == 0 and all(
                weights[i] < 1 for i, m in matches.items() if m["similarity"] > 0
            )
            species_match = species is not None and any(
                species.search(sample["name"])
                for sample in case.content.get("samples", [])
            )
            case_platforms = set(case.input_platforms)
            platform_overlap = len(platforms & case_platforms) / max(
                1, len(platforms | case_platforms)
            )
            exclusion = None
            explanations = None
            transfer_limit = None
            if purpose == "parameters":
                if direct and target_specs:
                    # Ignore known fixed-only commands, but retain prose-only settings.
                    explanations = explain_settings(case.method, knowledge.software)
                    flags = explanations["settings"]
                    if flags and tunable.isdisjoint(flags):
                        exclusion = "no_applicable_setting"
                transfer_limit = _parameter_transfer_limit(
                    list(matches.values()),
                    direct=direct,
                    species_match=species_match,
                    same_inputs=not platforms or case_platforms == platforms,
                )
            rows.append(
                {
                    "paper": paper,
                    "case": case,
                    "matches": matches,
                    "material": material,
                    "lexical": lexical,
                    "direct": direct,
                    "transfer_limit": transfer_limit,
                    "explanations": explanations,
                    "exclusion": exclusion,
                    "species_match": species_match,
                    "platform_overlap": platform_overlap,
                    "weak_size_only": weak_size_only,
                }
            )
    for row in rows:
        row["score"] = 0.0
    for metric in ("material", "lexical"):
        ranked = sorted(
            (r for r in rows if not r["exclusion"] and r[metric] > 0),
            key=lambda r: (-r[metric], r["case"].case_id),
        )
        # Equal component scores receive equal reciprocal ranks.
        previous, rank = None, 0
        for i, row in enumerate(ranked, 1):
            if row[metric] != previous:
                rank, previous = i, row[metric]
            # Pure reciprocal ranks erase uncertainty when size is the only
            # comparable observation. Preserve the weighted evidence magnitude.
            strength = row[metric] * (2 if metric == "material" else 1)
            row["score"] += strength / (10 + rank)
    for row in rows:
        if row["species_match"]:
            row["score"] += 1 / 11  # one first-place lexical match
        row["score"] *= 1 + 0.25 * row["platform_overlap"]
        if purpose == "parameters" and row["direct"]:
            row["score"] *= 1 + row["platform_overlap"]
    result: dict[str, Any] = {
        "purpose": purpose,
        "stage": "assembly",
        "task": "contig_assembly",
        "cases": [],
        "limitations": [
            "Cases and software knowledge inform a useful first recommendation; "
            "retrieval scores are not performance probabilities."
        ],
    }
    if purpose == "parameters":
        result["target_method"] = target
    trace: list[dict[str, Any]] = []
    groups: set[tuple[str, str]] = set()
    counts: Counter[str] = Counter()
    tool_counts: Counter[str] = Counter()
    weak_size_selected = False
    remaining = list(rows)
    while remaining:
        # Diversity is a modest preference, not an equal software quota.
        row = max(
            remaining,
            key=lambda r: (
                not r["exclusion"],
                not r["weak_size_only"],
                r["weak_size_only"] and r["platform_overlap"] > 0,
                not r["transfer_limit"],
                r["transfer_limit"] is not None
                and r["direct"]
                and r["platform_overlap"] == 1,
                purpose == "parameters" and r["direct"] and r["platform_overlap"] > 0,
                r["score"]
                / (
                    1
                    if purpose == "parameters" and r["direct"]
                    else 1 + 0.15 * tool_counts[canonical_tool(r["case"].method.tool)]
                ),
                r["material"],
                r["case"].case_id,
            ),
        )
        remaining.remove(row)
        paper, case = row["paper"], row["case"]
        group = (paper.paper_id, case.configuration_id)
        source = paper.independence_group or paper.paper_id
        decision = "selected"
        if row["exclusion"]:
            decision = row["exclusion"]
        elif len(result["cases"]) >= limit:
            decision = "limit"
        elif (
            purpose == "method_choice" and row["weak_size_only"] and weak_size_selected
        ):
            decision = "weak_size_only_limit"
        elif group in groups or counts[source] >= 2:
            decision = "shared_configuration_or_source_limit"
        else:
            card = {
                **case.model_dump(mode="json"),
                "paper_id": paper.paper_id,
                "paper": dict(paper.paper),
                "evidence_scope": paper.evidence_scope,
                "independence_group": paper.independence_group,
                "setting_explanations": row["explanations"]
                or explain_settings(case.method, knowledge.software),
                "match": {
                    "matched_features": [
                        m["name"]
                        for m in row["matches"].values()
                        if m["similarity"] > 0
                    ],
                    "differing_features": [
                        m["name"]
                        for m in row["matches"].values()
                        if m["similarity"] < 1
                    ],
                    "comparisons": list(row["matches"].values()),
                    "missing": [
                        q.name
                        for index, q in enumerate(observations)
                        if index not in row["matches"]
                    ],
                    "platform_differences": sorted(
                        set(case.input_platforms) ^ platforms
                    ),
                },
            }
            if row["transfer_limit"]:
                card["match"]["transfer_limit"] = row["transfer_limit"]
            tentative = {
                **result,
                "cases": [*result["cases"], card],
            }
            if json_size(project_assembly_evidence(tentative)) > max_chars:
                decision = "whole_case_budget"
            else:
                result = tentative
                groups.add(group)
                counts[source] += 1
                tool_counts[canonical_tool(case.method.tool)] += 1
                weak_size_selected |= row["weak_size_only"]
        trace.append(
            {
                "case_id": case.case_id,
                "material": row["material"],
                "lexical": row["lexical"],
                "genome_size_weight": size_weight,
                "species_match": row["species_match"],
                "platform_overlap": row["platform_overlap"],
                "weak_size_only": row["weak_size_only"],
                "score": row["score"],
                "decision": decision,
                **(
                    {"transfer_limit": row["transfer_limit"]}
                    if row["transfer_limit"]
                    else {}
                ),
            }
        )
    return {"evidence": result, "trace": trace, "query": query}
