"""Generate a local Python proposal, or apply a previously reviewed proposal."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from garmin_data_hub.paths import default_db_path
from garmin_data_hub.services.ai_plan_import import PlanImportError
from garmin_data_hub.services.plan_persistence import PlanPersistenceError
from garmin_data_hub.services.python_plan_generator import generate_plan_with_python
from garmin_data_hub.ui_nicegui.workspace import (
    build_workspace_packet, load_workspace_context, review_proposal, save_review_to_database,
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=default_db_path(), help="Existing Garmin database")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="Write a proposal JSON file for review; leave the calendar unchanged")
    mode.add_argument("--apply-proposal", type=Path, help="Apply this previously reviewed JSON proposal after validation and stale-state checks")
    args = parser.parse_args(argv)
    try:
        if not args.db.is_file():
            raise FileNotFoundError("The configured Garmin database does not exist.")
        context = load_workspace_context(args.db, sandboxed=False)
        packet = build_workspace_packet(context)
        response = (args.apply_proposal.read_text(encoding="utf-8") if args.apply_proposal
                    else generate_plan_with_python(packet).response_json)
        review = review_proposal(context, packet, response)
        print(review.plan.analysis.notes)
        print(review.plan.rationale)
        for warning in review.warnings:
            print(f"Warning: {warning}")
        print(json.dumps(list(review.changes), indent=2, ensure_ascii=False))
        if not review.can_apply:
            raise ValueError("Proposal rejected: " + "; ".join(review.errors))
        if args.apply_proposal:
            result = save_review_to_database(context, review)
            print(f"{result.status}: {result.workout_count} sessions; audit #{result.plan_import_id}")
        else:
            if args.output.resolve() == args.db.resolve():
                raise ValueError("The proposal output must differ from the database path.")
            args.output.write_text(response + "\n", encoding="utf-8")
            print(f"Proposal saved to {args.output}. The calendar is unchanged.")
    except (OSError, sqlite3.Error, PlanImportError, PlanPersistenceError, ValueError) as exc:
        parser.exit(1, f"Plan update failed: {exc}\n")


if __name__ == "__main__":
    main()
