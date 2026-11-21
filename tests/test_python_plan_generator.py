from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
import json
import threading

import pytest

from garmin_data_hub.services.coaching_packet import build_coaching_packet
from garmin_data_hub.services.python_plan_generator import (
    generate_plan_with_python, PythonPlanCancelledError, PythonPlanGenerationError,
)
from garmin_data_hub.services.ai_plan_import import parse_chatgpt_plan
from garmin_data_hub.services.plan_persistence import (
    save_imported_plan, StalePlanWriteError,
)


@pytest.fixture
def packet(db_conn):
    db_conn.execute("ALTER TABLE activity ADD COLUMN distance_meters REAL")
    # Four complete weeks at 160 minutes/week, plus non-running work which
    # must not inflate the running ceiling.
    for i in range(4):
        for j in range(4):
            day = date(2026, 10, 5) + timedelta(weeks=i, days=j)
            db_conn.execute("INSERT INTO activity(activity_id,start_time_gmt,activity_type,elapsed_duration_seconds,distance_meters) VALUES (?,?,?,?,?)",
                            (i*4+j+1, day.isoformat()+"T12:00:00Z", "running", 2400, 6000))
    db_conn.execute("INSERT INTO activity(activity_id,start_time_gmt,activity_type,elapsed_duration_seconds,distance_meters) VALUES (100,'2026-10-10T12:00:00Z','cycling',36000,100000)")
    db_conn.commit()
    path = db_conn.execute("PRAGMA database_list").fetchone()[2]
    return build_coaching_packet(path, as_of="2026-11-03", plan_start="2026-11-04",
        lookback_days=56, plan_horizon_days=84, recent_activity_limit=1,
        plan_context={"age": 42, "run_days_per_week": 4, "distance": "10K", "long_run_day": "Saturday"})


def test_baseline_uses_full_history_and_is_valid_read_only_deterministic(packet, db_conn, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("Python planning invoked a subprocess"))
    before = db_conn.total_changes
    result = generate_plan_with_python(packet)
    assert result == generate_plan_with_python(packet)
    assert db_conn.total_changes == before
    plan = parse_chatgpt_plan(result.response_json, minimum_strength_sessions_per_week=1)
    assert len(plan.day_plans) == 84
    assert plan.analysis.avg_weekly_hours == pytest.approx(1.33, abs=.01)
    assert "160.0, 160.0, 160.0, 160.0" in plan.analysis.notes
    assert "168.0 minutes" in plan.analysis.notes
    assert "Adjusted 0 future runs" not in plan.rationale
    assert plan.workouts[-1].intensity == "race"


def test_repeated_adjustment_keeps_same_workouts_and_protected_sessions(packet):
    first = json.loads(generate_plan_with_python(packet).response_json)
    second_packet = deepcopy(packet)
    second_packet["context"]["current_plan"]["sessions"] = first["workouts"]
    second = json.loads(generate_plan_with_python(second_packet).response_json)
    assert first["workouts"] == second["workouts"]
    for workout in first["workouts"]:
        if workout["phase"] in {"Taper", "Race"} or workout["sport"] in {"strength", "rest"}:
            assert "volume adjusted" not in workout["workout"]


def test_missing_history_holds_existing_schedule(packet):
    first = json.loads(generate_plan_with_python(packet).response_json)
    packet["context"]["current_plan"]["sessions"] = first["workouts"]
    packet["context"]["training_history"]["data_quality"]["training_history_availability"] = "unavailable_before_first_garmin_sync"
    result = json.loads(generate_plan_with_python(packet).response_json)
    assert result["workouts"] == first["workouts"]
    assert any("unavailable" in warning for warning in result["warnings"])


def test_incomplete_durations_skip_adjustment(packet):
    packet["context"]["training_history"]["run_weeks"][0]["missing_duration"] = True
    result = json.loads(generate_plan_with_python(packet).response_json)
    assert "Adjusted 0 future runs" in result["rationale"]
    assert any("no usable duration" in w for w in result["warnings"])


def test_two_empty_weeks_require_manual_return_plan(packet):
    packet["context"]["training_history"]["run_weeks"] = packet["context"]["training_history"]["run_weeks"][:2]
    with pytest.raises(PythonPlanGenerationError, match="No runs in the last two"):
        generate_plan_with_python(packet)


def test_cancellation_produces_no_proposal(packet):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(PythonPlanCancelledError):
        generate_plan_with_python(packet, cancel_event=cancel)


def test_python_source_atomic_save_duplicate_and_stale_protection(packet, db_conn):
    path = db_conn.execute("PRAGMA database_list").fetchone()[2]
    response = generate_plan_with_python(packet).response_json
    plan = parse_chatgpt_plan(response, minimum_strength_sessions_per_week=1)
    result = save_imported_plan(path, plan, source="python_rules")
    assert result.applied
    assert db_conn.execute("SELECT source FROM plan_import_history").fetchone()[0] == "python_rules"
    assert json.loads(db_conn.execute("SELECT structure_json FROM planned_workout LIMIT 1").fetchone()[0])["source"] == "python_rules"
    assert save_imported_plan(path, plan, source="python_rules").duplicate
    changed = json.loads(response)
    changed["rationale"] += " New proposal."
    with pytest.raises(StalePlanWriteError):
        save_imported_plan(path, parse_chatgpt_plan(json.dumps(changed)), source="python_rules")


@pytest.mark.parametrize("method", ["eighty_twenty", "maffetone"])
def test_no_history_baseline_passes_existing_policy(packet, method):
    packet["context"]["training_constraints"]["training_method"] = method
    packet["context"]["training_history"]["run_weeks"] = []
    plan = parse_chatgpt_plan(generate_plan_with_python(packet).response_json,
                             minimum_strength_sessions_per_week=1, training_method=method)
    assert len(plan.day_plans) == 84


def test_existing_offline_baseline_adapts_with_known_race_distance(packet, db_conn):
    from garmin_data_hub.exports.master_export import generate_plan_data
    from garmin_data_hub.services.plan_persistence import save_generated_plan
    inputs, analysis, days, weeks = generate_plan_data(
        athlete_name="Athlete", age=42, lthr=None, hrmax=None, sodium_mg_per_hr_hot=None,
        event_name="10K", distance="10K", start_date_iso="2026-11-04", event_date_iso="2027-01-26",
        run_days_per_week=4, long_run_day="Saturday",
    )
    path = db_conn.execute("PRAGMA database_list").fetchone()[2]
    save_generated_plan(Path(path), inputs, analysis, days, weeks)
    packet = build_coaching_packet(path, as_of="2026-11-03", plan_start="2026-11-04",
        lookback_days=56, plan_horizon_days=84, include_plan_notes=True,
        plan_context={"age": 42, "run_days_per_week": 4, "distance": "10K", "long_run_day": "Saturday"})
    plan = parse_chatgpt_plan(generate_plan_with_python(packet).response_json,
                             minimum_strength_sessions_per_week=1)
    assert plan.workouts[-1].distance_km == 10
    assert plan.workouts[-1].intensity == "race"
    assert [w.iso_date for w in plan.workouts if w.sport == "rest"] == [d.iso_date for d in days if d.sport == "rest"]


def test_local_packet_preserves_exact_metrics_and_notes_without_exporting_notes(packet, db_conn):
    db_conn.execute("INSERT INTO planned_workout(scheduled_date,workout_name,description,planned_duration_s,planned_distance_m,planned_tss) VALUES ('2026-11-04','Easy run','Keep this note',1234.5,2345.6,12.345)")
    db_conn.commit()
    path = db_conn.execute("PRAGMA database_list").fetchone()[2]
    public = build_coaching_packet(path, as_of="2026-11-03", plan_start="2026-11-04")
    local = build_coaching_packet(path, as_of="2026-11-03", plan_start="2026-11-04", include_plan_notes=True)
    assert "Keep this note" not in json.dumps(public)
    session = local["context"]["current_plan"]["sessions"][0]
    assert session["duration_minutes"] == 1234.5 / 60
    assert session["distance_km"] == 2345.6 / 1000
    assert session["tss"] == 12.345
    assert session["notes"] == "Keep this note"


def test_past_and_today_windows_are_rejected(packet):
    packet["context"]["current_plan"]["window_start"] = packet["as_of_date"]
    with pytest.raises(PythonPlanGenerationError, match="future plan window"):
        generate_plan_with_python(packet)
