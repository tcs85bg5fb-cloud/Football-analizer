"""Descriptive runner reporting; a successful request is not proof of fresh data."""
import json
import os
from pathlib import Path

KNOWN_SKIP_REASONS = frozenset({
    "CUP_EXCLUDED_FROM_TIPS", "NO_ODDSPAPI_MAPPING", "FIXTURE_KICKOFF_PASSED",
    "FIXTURE_NOT_PREMATCH", "MODEL_KICKOFF_PASSED", "NO_MARKET_SNAPSHOT",
})
CATEGORIES = ("skipped", "no_quotes", "quotes_model_skipped", "quotes_no_model",
              "model_zero_predictions", "predictions_saved", "error")


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid_worker_count")
    return value


def reason_code(value):
    return value if isinstance(value, str) and value in KNOWN_SKIP_REASONS else "UNKNOWN_SKIP_REASON"


def classify_result(result, fixture_id):
    if not isinstance(result, dict) or type(result.get("fixture_id")) is not int or result["fixture_id"] != fixture_id:
        raise ValueError("invalid_worker_fixture_result")
    skipped = result.get("skipped", False)
    model_skipped = result.get("model_skipped", False)
    if type(skipped) is not bool or type(model_skipped) is not bool:
        raise ValueError("invalid_worker_skip_flag")
    quotes = count(result.get("quotes", 0))
    model = result.get("model")
    if skipped:
        if quotes or model is not None or model_skipped:
            raise ValueError("inconsistent_skipped_result")
        return {"category": "skipped", "reason": reason_code(result.get("reason")),
                "quotes": 0, "predictions": 0, "shadow_predictions": 0}
    if "quotes" not in result:
        raise ValueError("missing_worker_quote_count")
    if model is not None and not isinstance(model, dict):
        raise ValueError("invalid_worker_model")
    if model_skipped and (model is not None or not quotes):
        raise ValueError("inconsistent_model_skip")
    if model is not None and not quotes:
        raise ValueError("model_without_quotes")
    predictions = count(model["saved_predictions"]) if model is not None else 0
    shadow = count(model.get("shadow_v4_saved_predictions", 0)) if model is not None else 0
    if not quotes:
        category = "no_quotes"
    elif model_skipped:
        category = "quotes_model_skipped"
    elif model is None:
        category = "quotes_no_model"
    elif not predictions:
        category = "model_zero_predictions"
    else:
        category = "predictions_saved"
    return {"category": category,
            "reason": reason_code(result.get("model_skip_reason")) if model_skipped else None,
            "quotes": quotes, "predictions": predictions, "shadow_predictions": shadow}


def new_direct():
    return dict(requested=0, ok=0, skipped=0, snapshot_skips=0, errors=0,
                quotes=0, predictions=0, shadow_predictions=0, d1_retries=0,
                d1_recovered=0, categories=dict.fromkeys(CATEGORIES, 0), reasons={})


def add_outcome(direct, outcome, retries=0):
    category = outcome["category"]
    if category not in CATEGORIES:
        raise ValueError("invalid_outcome_category")
    retries = count(retries)
    values = {k: count(outcome.get(k, 0)) for k in ("quotes", "predictions", "shadow_predictions")}
    direct["categories"][category] += 1
    direct["errors" if category == "error" else "skipped" if category == "skipped" else "ok"] += 1
    reason = outcome.get("reason")
    if reason:
        reason = reason_code(reason)
        direct["reasons"][reason] = direct["reasons"].get(reason, 0) + 1
        if reason == "NO_MARKET_SNAPSHOT":
            direct["snapshot_skips"] += 1
    for k, v in values.items():
        direct[k] += v
    direct["d1_retries"] += retries
    if retries and category != "error":
        direct["d1_recovered"] += 1


def coverage_status(direct):
    completed = sum(direct["categories"].values())
    if direct["errors"] or completed != direct["requested"]:
        return "INCOMPLETE"
    if not direct["requested"]:
        return "NO_TARGETS"
    if not direct["quotes"]:
        return "NO_QUOTES"
    if direct["skipped"] or any(direct["categories"][k] for k in ("no_quotes", "quotes_model_skipped", "quotes_no_model")):
        return "PARTIAL"
    return "QUOTES_REPORTED"  # not proof of quote freshness, uniqueness or completeness


def write_report(path, summary, outcome, finished_at, finish_acknowledged):
    # Allowlisted fields only; no provider payload, passwords, raw exceptions or team names.
    raw = summary.get("discovery")
    discovery = None if not isinstance(raw, dict) else {
        k: raw[k] for k in ("api_requests", "d1_unmapped_before", "candidate_matches", "mapped")
        if type(raw.get(k)) is int and raw[k] >= 0
    }
    raw_targets = summary.get("targets") or {}
    targets = {k: raw_targets[k] for k in ("window_days", "fixtures_total", "fixtures_mapped", "fixtures_unmapped")
               if type(raw_targets.get(k)) is int and raw_targets[k] >= 0}
    report = {"schema": "football_odds_run_v1", "github_run_id": os.getenv("GITHUB_RUN_ID"),
              "github_run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
              "mode": summary["mode"], "started_at": summary["started_at"], "finished_at": finished_at,
              "execution": outcome, "finish_acknowledged": finish_acknowledged,
              "coverage": coverage_status(summary["direct"]) if outcome == "OK" else "NOT_CONFIRMED",
              "targets": targets, "discovery": discovery, "direct": summary["direct"],
              "freshness_verified": False, "unique_recommendations_verified": False}
    dest = Path(path)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(dest)
    return report
