"""Read-only, reproducible proposals from completed running volume.

No model, subprocess, network, or database writes. The existing importer and
workspace still validate, preview, and explicitly approve every proposal.
"""
from __future__ import annotations

import copy
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Mapping

from garmin_data_hub.exports.forever.calendar_builder import build_calendar
from garmin_data_hub.services.baseline_plan_builder import normalize_baseline_distance
from garmin_data_hub.services.coaching_packet import TRAINING_PLAN_UPDATE_CONTRACT, TRAINING_PLAN_UPDATE_VERSION
from garmin_data_hub.services.training_policy import normalize_policy_sessions, maffetone_hr_cap

ENGINE_VERSION = "python_rules.v1"
WEEKLY_PROGRESSION = 1.05
RACE_KM = {"5K": 5, "10K": 10, "10M": 16.09344, "HM": 21.0975,
           "20M": 32.18688, "MAR": 42.195, "50K": 50, "50M": 80.4672,
           "100K": 100, "100M": 160.9344}


class PythonPlanGenerationError(ValueError):
    """Inputs cannot support an automatic proposal."""


class PythonPlanCancelledError(PythonPlanGenerationError):
    pass


@dataclass(frozen=True)
class PythonPlanGenerationResult:
    response_json: str


def _capacity(history, as_of):
    """Use four completed calendar weeks, including genuine zero-run weeks."""
    current_monday = as_of - timedelta(days=as_of.weekday())
    first = current_monday - timedelta(weeks=4)
    if date.fromisoformat(history["window_start"]) > first:
        return None, "Four complete calendar weeks are required for volume adjustments."
    if history.get("data_quality", {}).get("training_history_availability") != "available":
        return None, "Garmin history is unavailable; the baseline has not been personalized."
    weeks = {row["week_start"]: row for row in history.get("run_weeks", [])}
    selected = [weeks.get((first + timedelta(weeks=i)).isoformat(), {}) for i in range(4)]
    if any(row.get("missing_duration") for row in selected):
        return None, "Some completed runs have no usable duration; volume adjustments were skipped."
    active = sum(bool(row.get("runs")) for row in selected)
    runs = sum(row.get("runs", 0) for row in selected)
    if active < 2 or runs < 4:
        return None, "Fewer than four runs across two completed weeks; volume adjustments were skipped."
    minutes = [row.get("duration_minutes", 0.0) for row in selected]
    recent_mean = sum(minutes[-2:]) / 2
    if recent_mean <= 0:
        raise PythonPlanGenerationError(
            "No runs in the last two complete weeks. Review a return-to-running baseline before updating the plan."
        )
    anchor = min(sum(minutes) / 4, recent_mean) * WEEKLY_PROGRESSION
    return anchor, (
        f"Completed weekly running minutes: {', '.join(f'{m:.1f}' for m in minutes)}. "
        f"Initial weekly ceiling: {anchor:.1f} minutes (105% of the lower of the four-week and two-week averages)."
    )


def _baseline(context):
    athlete, event = context["athlete"], context["event"]
    window = context["current_plan"]
    days = build_calendar(
        start_iso=window["window_start"], end_iso=window["window_end"], race_iso=event["event_date"],
        run_days_per_week=event["run_days_per_week"], age=athlete["age"],
        race_distance=normalize_baseline_distance(event["distance"]),
        long_run_day=context["training_constraints"].get("preferred_long_session_day") or "Saturday",
        training_method=context["training_constraints"]["training_method"],
    )
    result = []
    for day in days:
        session = normalize_policy_sessions([day])[0]
        result.append({
            "date": day.iso_date, "sport": session.sport, "phase": session.phase,
            "workout": session.workout, "intensity": session.intensity, "flags": list(session.flags),
            "notes": day.notes, "duration_minutes": session.duration_minutes,
            "distance_km": session.distance_km, "tss": session.tss,
        })
        if session.intensity == "race":
            result[-1]["workout"] = f"{event['distance']} Race"
            result[-1]["distance_km"] = RACE_KM[normalize_baseline_distance(event["distance"])]
    return result


def _workouts(context):
    """Keep existing sessions/rest dates; use templates only for an empty plan."""
    window = context["current_plan"]
    existing = [copy.deepcopy(w) for w in window.get("sessions", [])
                if window["window_start"] <= w["date"] <= window["window_end"]]
    if not existing:
        return _baseline(context), True
    # Older baseline rows may lack type/phase metadata. Infer those using the
    # same policy normalizer, without replacing their calendar or prescriptions.
    for workout in existing:
        session = normalize_policy_sessions([workout])[0]
        workout.update(sport=session.sport, intensity=session.intensity,
                       duration_minutes=session.duration_minutes)
        if not workout.get("phase"):
            days_left = (date.fromisoformat(context["event"]["event_date"]) - date.fromisoformat(workout["date"])).days
            workout["phase"] = "Race" if session.intensity == "race" else "Taper" if days_left <= 20 else "Base"
        workout.setdefault("notes", "")
        if workout["intensity"] == "race" and workout["date"] == context["event"]["event_date"]:
            if not workout.get("distance_km") and not workout.get("duration_minutes"):
                # Older offline baselines saved a race label without numeric
                # metrics. Use known event distance rather than estimating time.
                workout["distance_km"] = RACE_KM[normalize_baseline_distance(context["event"]["distance"])]
    return existing, False


def _nutrition(day, sessions):
    active = [w for w in sessions if w["sport"] != "rest"]
    minutes = sum(w.get("duration_minutes") or 0 for w in active)
    kind = ("race" if any(w["intensity"] == "race" for w in active) else
            "long" if minutes >= 90 else
            "hard" if any(w["intensity"] == "hard" for w in active) else
            "moderate" if any(w["intensity"] == "moderate" for w in active) else
            "easy" if active else "rest")
    carb = {"rest": (3, 5), "easy": (3, 5), "moderate": (4, 6),
            "hard": (5, 7), "long": (5, 7), "race": (5, 7)}[kind]
    return {
        "date": day, "day_type": kind,
        "carbohydrate_g_per_kg_min": carb[0], "carbohydrate_g_per_kg_max": carb[1],
        "protein_g_per_kg_min": 1.4, "protein_g_per_kg_max": 1.8,
        "fat_g_per_kg_min": 0.8, "fat_g_per_kg_max": 1.2,
        "during_training_carbohydrate_g_per_hour_min": 30 if minutes >= 90 else None,
        "during_training_carbohydrate_g_per_hour_max": 60 if minutes >= 90 else None,
        "notes": "General template by scheduled demand; dietary and medical notes are not interpreted.",
    }


def generate_plan_with_python(packet: Mapping[str, Any], *, cancel_event=None, progress_callback=None):
    """Return the existing versioned proposal contract, ready for local review.

    The four-week anchor is absolute, so rerunning with unchanged history never
    repeatedly multiplies a reduced plan. Existing planned progression is kept
    within a ceiling that rises at most 5% per seven-day block. No intensity or
    threshold increases are inferred from pace, heart rate, or missing data.
    """
    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise PythonPlanCancelledError("Python generation was cancelled.")
    check_cancel()
    context = packet["context"]
    athlete, event, history = context["athlete"], context["event"], context["training_history"]
    start = date.fromisoformat(context["current_plan"]["window_start"])
    end = date.fromisoformat(context["current_plan"]["window_end"])
    as_of = date.fromisoformat(packet["as_of_date"])
    if start <= as_of or not 0 <= (end - start).days < 366:
        raise PythonPlanGenerationError("Choose a future plan window of 1 to 366 days.")
    anchor, evidence = _capacity(history, as_of)
    workouts, baseline = _workouts(context)
    warnings = ["Python rules do not interpret free-text preferences or infer recovery, injury status, or new heart-rate thresholds."]
    if anchor is None:
        warnings.append(evidence)
    by_week = defaultdict(list)
    for workout in workouts:
        check_cancel()
        by_week[(date.fromisoformat(workout["date"]) - start).days // 7].append(workout)
    changed = 0
    for week, sessions in sorted(by_week.items()):
        check_cancel()
        runs = [w for w in sessions if w["sport"] == "run" and w["intensity"] != "race"]
        if anchor is None or not runs:
            continue
        if any(w["duration_minutes"] is None for w in runs):
            warnings.append(f"Week {week + 1}: unknown running duration; automatic adjustment skipped.")
            continue
        total = sum(w["duration_minutes"] for w in runs)
        if total <= 0:
            continue
        # Partial windows have proportionally smaller ceilings. Taper/race and
        # today's sessions retain their prescriptions and count in the budget.
        days = min(7, (end - start).days + 1 - week * 7)
        ceiling = anchor * WEEKLY_PROGRESSION ** week * days / 7
        eligible = [w for w in runs if w["date"] > as_of.isoformat()
                    and w["phase"] not in {"Taper", "Race", "Recovery"}
                    and not set(w["flags"]) & {"TAPER", "RACE", "RECOVERY"}]
        adjustable = sum(w["duration_minutes"] for w in eligible)
        fixed = total - adjustable
        if total <= ceiling or not adjustable:
            continue
        if fixed >= ceiling:
            warnings.append(f"Week {week + 1}: protected sessions exceed the volume ceiling; review manually.")
            continue
        factor = (ceiling - fixed) / adjustable
        for workout in eligible:
            for field in ("duration_minutes", "distance_km", "tss"):
                if workout.get(field) is not None:
                    workout[field] = math.floor(workout[field] * factor * 100) / 100
            # Do not leave interval text prescribing the original, larger dose.
            workout["intensity"] = "easy"
            workout["workout"] = "Easy run (volume adjusted)"
            workout["notes"] = f"{workout['duration_minutes']:g} minutes easy. {ENGINE_VERSION}: week {week + 1} running ceiling {ceiling:.1f} minutes."
            if context["training_constraints"]["training_method"] == "maffetone":
                workout["notes"] += f" Keep HR at or below MAF cap: {maffetone_hr_cap(athlete['age'])} bpm."
            changed += 1
    grouped = defaultdict(list)
    for workout in workouts:
        grouped[workout["date"]].append(workout)
    nutrition = [_nutrition((start + timedelta(days=i)).isoformat(), grouped[(start + timedelta(days=i)).isoformat()])
                 for i in range((end - start).days + 1)]
    run_weeks = history.get("run_weeks", [])
    run_minutes = sum(w["duration_minutes"] for w in run_weeks)
    run_km = sum(w["distance_km"] for w in run_weeks)
    weeks = history["lookback_days"] / 7
    history_available = history.get("data_quality", {}).get("training_history_availability") == "available"
    duration_complete = not any(w.get("missing_duration") for w in run_weeks)
    source = "Created a rule-based baseline." if baseline else "Preserved the existing schedule, rest dates, strength sessions, taper, and race."
    response = {
        "contract": TRAINING_PLAN_UPDATE_CONTRACT, "version": TRAINING_PLAN_UPDATE_VERSION,
        "request_id": packet["request_id"], "active_plan_sha256": packet["active_plan_sha256"],
        "athlete": {key: athlete[key] for key in ("name", "age", "primary_sport", "hrmax_bpm", "lthr_bpm", "sodium_mg_per_hour", "notes")},
        "event": dict(event),
        "analysis": {"hrmax_observed_bpm": None, "hrmax_robust_bpm": None, "lthr_suggested_bpm": None,
                     "active_weeks": len(run_weeks) if history_available else None,
                     "avg_weekly_hours": round(run_minutes / 60 / weeks, 2) if history_available and duration_complete else None,
                     "avg_weekly_miles": round(run_km / 1.609344 / weeks, 2) if history_available else None,
                     "z2_fraction": None,
                     "notes": f"{ENGINE_VERSION}. {evidence}"},
        "workouts": sorted(workouts, key=lambda w: (w["date"], w["workout"])),
        "nutrition_targets": nutrition, "nutrition_guidance": [], "strength_guidance": [],
        "rationale": f"{source} Adjusted {changed} future runs to completed-volume ceilings; adjusted sessions use easy intensity. Planned progression can resume within a ceiling rising 5% per week. Macro templates follow scheduled demand.",
        "warnings": list(dict.fromkeys(warnings)),
    }
    check_cancel()
    return PythonPlanGenerationResult(json.dumps(response, sort_keys=True, allow_nan=False))
