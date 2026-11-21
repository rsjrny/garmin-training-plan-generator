"""NiceGUI application with local Python training-plan updates."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from garmin_data_hub.db.migrate import apply_schema
from garmin_data_hub.db.sqlite import connect_sqlite
from garmin_data_hub.paths import default_db_path, schema_sql_path
from garmin_data_hub.services.plan_persistence import (
    PlanPersistenceError,
    StalePlanWriteError,
)
from garmin_data_hub.ui_nicegui.data import cancel_all_sync_jobs
from garmin_data_hub.ui_nicegui.layout import render_shell
from garmin_data_hub.ui_nicegui.pages import register_core_pages
from garmin_data_hub.ui_nicegui.ask_coach import register_ask_coach_page
from garmin_data_hub.ui_nicegui.workspace import (
    GenerationJob,
    ProposalReview,
    WorkspaceContext,
    build_workspace_packet,
    create_database_snapshot,
    load_workspace_context,
    persist_workspace_preferences,
    review_proposal,
    save_review_to_database,
    validate_workspace_context,
)


class _LocalSecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Prevent browser embedding and common content-type confusion attacks."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


def _configure_local_web_security(app: Any, core: Any, *, port: int) -> None:
    """Restrict the local desktop server's hosts, origins, and framing."""
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost"],
    )
    app.add_middleware(_LocalSecurityHeadersMiddleware)
    core.sio.eio.cors_allowed_origins = [
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
    ]


def _workout_rows(review: ProposalReview) -> list[dict[str, Any]]:
    return [
        {
            "date": item.iso_date,
            "sport": item.sport.replace("_", " ").title(),
            "phase": item.phase,
            "workout": item.workout,
            "intensity": item.intensity.title(),
            "duration_min": item.duration_minutes,
            "distance_km": item.distance_km,
            "tss": item.tss,
            "flags": ", ".join(item.flags),
            "notes": item.notes,
        }
        for item in review.plan.workouts
    ]


def _macro_rows(review: ProposalReview) -> list[dict[str, Any]]:
    return [target.to_dict() for target in review.plan.nutrition_targets]


def _grid(rows: list[dict[str, Any]], *, height: str = "24rem") -> None:
    from nicegui import ui

    if not rows:
        ui.label("No rows to display.").classes("text-grey-7")
        return
    columns = [
        {
            "headerName": key.replace("_", " ").title(),
            "field": key,
            "sortable": True,
            "filter": True,
            "resizable": True,
            "wrapText": key in {"notes", "Current", "Proposed"},
            "autoHeight": key in {"notes", "Current", "Proposed"},
        }
        for key in rows[0]
    ]
    ui.aggrid(
        {
            "columnDefs": columns,
            "rowData": rows,
            "pagination": len(rows) > 25,
            "paginationPageSize": 25,
            "defaultColDef": {"minWidth": 110},
        }
    ).classes("w-full").style(f"height: {height}")


def create_ui(db_path: Path, *, sandboxed: bool) -> None:
    """Register the primary NiceGUI application against the selected database."""
    from nicegui import run, ui

    register_core_pages(db_path, sandboxed=sandboxed)
    from garmin_data_hub.ui_nicegui.recovery import register_recovery_page
    register_recovery_page(db_path, sandboxed=sandboxed)
    from garmin_data_hub.ui_nicegui.race_browse import register_race_browse_page
    register_race_browse_page(db_path,sandboxed=sandboxed)
    from garmin_data_hub.ui_nicegui.seasons import register_seasons_page

    register_seasons_page(db_path, sandboxed=sandboxed)
    register_ask_coach_page(db_path, sandboxed=sandboxed)

    @ui.page("/coach")
    def python_workspace() -> None:
        context_holder: dict[str, WorkspaceContext] = {
            "value": load_workspace_context(db_path, sandboxed=sandboxed)
        }
        job = GenerationJob()
        state: dict[str, Any] = {
            "packet": None,
            "review": None,
            "handled_generation_state": "idle",
        }

        render_shell("Single-event Coach", db_path, sandboxed=sandboxed)

        with ui.column().classes("gdh-page"):
            if sandboxed:
                with ui.card().classes("gdh-card w-full bg-amber-1 text-amber-10"):
                    with ui.row().classes("items-center gap-3"):
                        ui.icon("science")
                        ui.label(
                            "Sandbox mode: this interface uses a SQLite snapshot. "
                            "Applying a plan changes only the prototype database, "
                            "never the live app."
                        )
            else:
                with ui.card().classes("gdh-card w-full bg-red-1 text-red-10"):
                    with ui.row().classes("items-center gap-3"):
                        ui.icon("warning")
                        ui.label(
                            "LIVE DATABASE MODE: approved plans will update the "
                            "active database."
                        )

            ui.label("Single-event Coach").classes("text-3xl font-bold text-slate-900")
            ui.label(
                "Analyze completed runs with local Python rules, validate, "
                "review exact changes, and explicitly approve before saving."
            ).classes("text-slate-600")

            context = context_holder["value"]
            ui.label("This coach uses single-event settings. It does not edit the selected yearly plan’s settings or events.").classes("text-sm break-words")
            ui.link("Edit single-event settings", "/plan?workflow=single")
            ui.link("Return to yearly planning", "/plan")
            with ui.row().classes("w-full gap-3 flex-wrap"):
                for label, value, icon in (
                    ("Plan start", context.plan_start.isoformat(), "calendar_today"),
                    ("Event date", context.event_date.isoformat(), "flag"),
                    ("Distance", context.distance, "straighten"),
                    ("Run days/week", str(context.run_days_per_week), "repeat"),
                    ("History", f"{context.lookback_weeks} weeks", "history"),
                ):
                    with ui.card().classes("gdh-card gdh-metric p-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon(icon).classes("text-blue-7")
                            ui.label(label).classes("text-xs uppercase text-grey-7")
                        ui.label(value).classes("text-xl font-semibold")

            validation_errors = validate_workspace_context(context)
            if validation_errors:
                with ui.card().classes("gdh-card w-full bg-red-1"):
                    ui.label("Complete the single-event settings on Plan first:").classes(
                        "font-semibold text-red-9"
                    )
                    for message in validation_errors:
                        ui.label(f"• {message}").classes("text-red-9")

            tabs = ui.tabs().classes("w-full")
            with tabs:
                configure_tab = ui.tab("Configure & Generate", icon="tune")
                review_tab = ui.tab("Review & Apply", icon="fact_check")

            with ui.tab_panels(tabs, value=configure_tab).classes(
                "gdh-card w-full bg-white"
            ):
                with ui.tab_panel(configure_tab):
                    ui.label("Coaching preferences").classes("text-xl font-semibold")
                    ui.label(
                        "These fields are saved to the local database when "
                        "generation starts. Python rules retain these notes for review; they do not interpret them."
                    ).classes("text-sm text-grey-7")
                    preference_inputs: dict[str, Any] = {}
                    labels = {
                        "injuries_or_limitations": "Injuries or limitations",
                        "scheduling_notes": "Scheduling notes",
                        "strength_equipment": "Strength equipment",
                        "strength_experience": "Strength experience",
                        "dietary_preferences": "Dietary preferences",
                        "allergies_or_intolerances": "Allergies or intolerances",
                        "gi_considerations": "GI considerations",
                    }
                    with ui.grid(columns=2).classes("w-full gap-3"):
                        for key, label in labels.items():
                            preference_inputs[key] = ui.textarea(
                                label,
                                value=context.preferences.get(key, ""),
                            ).props("outlined autogrow").classes("w-full")
                    lookback = ui.select(
                        [4, 8, 12, 16, 24, 52],
                        value=context.lookback_weeks,
                        label="Training-history window (weeks)",
                    ).props("outlined").classes("w-72")

                    with ui.card().classes("gdh-card w-full bg-slate-50"):
                        ui.label("Python training updates").classes("text-lg font-semibold")
                        ui.label(
                            "Runs locally without AI or a sign-in. Four complete weeks of running "
                            "history set the volume ceiling. Review every change before applying."
                        ).classes("text-sm text-grey-7")
                        status_label = ui.label("Ready to analyze completed runs.").classes("font-medium")
                        elapsed_label = ui.label("Elapsed: 0:00").classes("text-sm text-grey-7")
                        progress = ui.linear_progress(value=0).props("indeterminate")
                        progress.set_visibility(False)
                        with ui.row().classes("gap-2"):
                            generate_button = ui.button(
                                "Analyze runs & generate proposal", icon="analytics"
                            ).props("color=primary")
                            generate_button.set_enabled(not validation_errors)
                            cancel_button = ui.button("Cancel", icon="stop", color="negative")
                            cancel_button.set_visibility(False)

                with ui.tab_panel(review_tab):
                    @ui.refreshable
                    def render_review() -> None:
                        review: ProposalReview | None = state.get("review")
                        if review is None:
                            ui.label(
                                "Generate a proposal to review its plan, policy "
                                "results, macros, and database changes."
                            ).classes("text-grey-7 p-4")
                            return

                        ui.label("Change summary").classes("text-xl font-semibold")
                        ui.label(review.plan.rationale or "No rationale returned.").classes(
                            "text-base"
                        )
                        with ui.row().classes("w-full gap-3 flex-wrap"):
                            for label, value in (
                                ("Plan days", len(review.plan.day_plans)),
                                ("Sessions", len(review.plan.workouts)),
                                ("Changed dates", len(review.changes)),
                                ("Policy errors", len(review.errors)),
                            ):
                                with ui.card().classes("gdh-card gdh-metric p-3"):
                                    ui.label(label).classes("text-xs uppercase text-grey-7")
                                    ui.label(str(value)).classes("text-2xl font-semibold")

                        if review.errors:
                            with ui.card().classes("gdh-card w-full bg-red-1"):
                                ui.label("Cannot apply").classes("font-bold text-red-9")
                                for message in review.errors:
                                    ui.label(f"• {message}").classes("text-red-9")
                        if review.warnings:
                            with ui.expansion("Warnings", icon="warning").classes(
                                "w-full bg-amber-1 rounded-lg"
                            ):
                                for message in review.warnings:
                                    ui.label(f"• {message}")

                        detail_tabs = ui.tabs().classes("w-full")
                        with detail_tabs:
                            changes = ui.tab("Database changes")
                            workouts = ui.tab("Daily plan")
                            macros = ui.tab("Macro schedule")
                            guidance = ui.tab("Guidance")
                        with ui.tab_panels(detail_tabs, value=changes).classes("w-full"):
                            with ui.tab_panel(changes):
                                _grid(list(review.changes))
                            with ui.tab_panel(workouts):
                                _grid(_workout_rows(review), height="30rem")
                            with ui.tab_panel(macros):
                                _grid(_macro_rows(review), height="30rem")
                            with ui.tab_panel(guidance):
                                ui.label("Strength").classes("font-semibold")
                                for item in review.plan.strength_guidance:
                                    ui.label(f"• {item}")
                                ui.label("Nutrition").classes("font-semibold mt-3")
                                for item in review.plan.nutrition_guidance:
                                    ui.label(f"• {item}")

                        acknowledgement = ui.checkbox(
                            "I reviewed the changes, warnings, and replacement range."
                        )
                        apply_button = ui.button(
                            (
                                "Apply to prototype database"
                                if context_holder["value"].sandboxed
                                else "Apply to live database"
                            ),
                            icon="save",
                        ).props("color=positive")
                        apply_button.set_enabled(review.can_apply)

                        def apply_plan() -> None:
                            if not acknowledgement.value:
                                ui.notify("Check the review acknowledgement first.", color="warning")
                                return
                            try:
                                result = save_review_to_database(
                                    context_holder["value"], review
                                )
                            except StalePlanWriteError as exc:
                                ui.notify(str(exc), color="negative", multi_line=True)
                            except (PlanPersistenceError, OSError, ValueError) as exc:
                                ui.notify(
                                    f"The plan was not saved: {exc}",
                                    color="negative",
                                    multi_line=True,
                                )
                            else:
                                ui.notify(
                                    f"Saved import #{result.plan_import_id}: "
                                    f"{result.workout_count} sessions.",
                                    color="positive",
                                )

                        apply_button.on("click", apply_plan)

                    render_review()

            async def start_generation() -> None:
                nonlocal context
                if job.snapshot().state in {"running", "cancelling"}:
                    return
                preferences = {
                    key: str(element.value or "")
                    for key, element in preference_inputs.items()
                }
                try:
                    context = persist_workspace_preferences(
                        context_holder["value"],
                        preferences,
                        lookback_weeks=int(lookback.value),
                    )
                    context_holder["value"] = context
                    packet = build_workspace_packet(context)
                    job.start(
                        packet,
                        reviewer=lambda response: review_proposal(
                            context, packet, response
                        ),
                    )
                except sqlite3.Error:
                    ui.notify(
                        "Workspace preferences could not be saved; "
                        "generation was not started.",
                        color="negative",
                    )
                    return
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    ui.notify(str(exc), color="negative", multi_line=True)
                    return
                state["packet"] = packet
                state["review"] = None
                state["handled_generation_state"] = "running"
                render_review.refresh()
                status_label.text = "Python is analyzing runs and generating a proposal…"
                generate_button.disable()
                cancel_button.set_visibility(True)
                progress.set_visibility(True)

            def cancel_generation() -> None:
                if job.cancel():
                    status_label.text = "Cancelling generation…"
                    cancel_button.disable()

            generate_button.on("click", start_generation)
            cancel_button.on("click", cancel_generation)

            def poll_generation() -> None:
                snapshot = job.snapshot()
                minutes, seconds = divmod(int(snapshot.elapsed_seconds), 60)
                elapsed_label.text = f"Elapsed: {minutes}:{seconds:02d}"
                if snapshot.state in {"running", "cancelling"}:
                    return
                if state.get("handled_generation_state") == snapshot.state:
                    return
                state["handled_generation_state"] = snapshot.state
                progress.set_visibility(False)
                cancel_button.set_visibility(False)
                cancel_button.enable()
                if snapshot.state == "completed" and snapshot.review:
                    state["review"] = snapshot.review
                    status_label.text = "Proposal ready for review."
                    tabs.set_value(review_tab)
                    render_review.refresh()
                elif snapshot.state == "rejected":
                    status_label.text = snapshot.error or "Python proposal rejected."
                    ui.notify(status_label.text, color="negative", multi_line=True)
                elif snapshot.state == "cancelled":
                    status_label.text = "Generation cancelled; nothing was saved."
                elif snapshot.state == "failed":
                    status_label.text = "Generation failed; nothing was saved."
                    ui.notify(snapshot.error or "Unknown Python planning failure", color="negative")
                generate_button.set_enabled(not validate_workspace_context(context_holder["value"]))

            ui.timer(0.5, poll_generation)


def _prepare_database(args: argparse.Namespace) -> tuple[Path, bool]:
    source = Path(args.source_db or default_db_path())
    source.parent.mkdir(parents=True, exist_ok=True)
    use_snapshot = (bool(args.sandbox) or bool(args.preview_db)) and not args.live_db
    if use_snapshot:
        target = Path(
            args.preview_db
            or source.parent / "nicegui-preview" / "garmin-preview.db"
        )
        return create_database_snapshot(source, target), True
    conn = connect_sqlite(source)
    try:
        apply_schema(conn, schema_sql_path())
    finally:
        conn.close()
    return source, False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run Garmin Data Hub")
    parser.add_argument("--source-db", help="SQLite database to use")
    parser.add_argument("--preview-db", help="Sandbox snapshot destination")
    parser.add_argument(
        "--sandbox",
        action="store_true",
        help="Use a copied database rather than the live database",
    )
    parser.add_argument(
        "--live-db",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open in the default browser instead of a native window",
    )
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args(argv)

    try:
        from nicegui import app, core, ui
    except ImportError as exc:  # pragma: no cover - environment guidance
        raise SystemExit(
            "NiceGUI is not installed. Run: pip install -e .[nicegui]"
        ) from exc

    db_path, sandboxed = _prepare_database(args)
    _configure_local_web_security(app, core, port=args.port)
    create_ui(db_path, sandboxed=sandboxed)
    app.on_shutdown(cancel_all_sync_jobs)
    ui.run(
        title="Garmin Data Hub",
        host="127.0.0.1",
        native=not args.browser,
        reload=False,
        port=args.port,
        show=True,
    )


if __name__ in {"__main__", "__mp_main__"}:
    main()
