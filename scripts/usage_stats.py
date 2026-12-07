"""Aggregate usage statistics from the claude-gemini-mcp SQLite task database.

Opens the database strictly read-only and prints aggregate counts/metrics only
(never task titles, specs, repository names, filesystem paths, or feedback text).
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import statistics
import sys
from typing import Any

DEFAULT_DB_PATH = Path.home() / ".claude-gemini-mcp" / "state.db"
FINAL_STATUSES = ("merged", "approved", "kept", "discarded", "rejected")
APPROVED_STATUSES = frozenset({"merged", "approved"})
EVALUATED_AC_STATUSES = frozenset({"pass", "fail"})
SUPPORTED_LANGS = ("es", "en")
STATUS_LABELS_ES: dict[str, tuple[str, str]] = {
    "merged": ("fusionada", "fusionadas"),
    "approved": ("aprobada", "aprobadas"),
    "kept": ("conservada", "conservadas"),
    "discarded": ("descartada", "descartadas"),
    "rejected": ("rechazada", "rechazadas"),
}


def _parse_iso(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _date_only(ts: Any) -> str | None:
    dt = _parse_iso(ts)
    if dt is not None:
        return dt.date().isoformat()
    if isinstance(ts, str) and len(ts) >= 10:
        candidate = ts[:10]
        try:
            date.fromisoformat(candidate)
            return candidate
        except ValueError:
            return None
    return None


def _normalize_repo_key(repo_path: Any) -> str | None:
    if not isinstance(repo_path, str) or not repo_path.strip():
        return None
    normalized = repo_path.strip().replace("\\", "/").rstrip("/")
    return normalized.lower()


def _extract_outer_rounds(data: dict[str, Any]) -> int:
    outer_round = data.get("outer_round")
    if isinstance(outer_round, int) and outer_round > 0:
        return outer_round
    metrics = data.get("metrics")
    if isinstance(metrics, dict):
        rounds_used = metrics.get("rounds_used")
        if isinstance(rounds_used, int) and rounds_used > 0:
            return rounds_used
    history = data.get("history")
    if isinstance(history, list):
        rounds = {
            entry.get("round")
            for entry in history
            if isinstance(entry, dict) and isinstance(entry.get("round"), int)
        }
        if rounds:
            return len(rounds)
    return 0


def _extract_inner_iterations(data: dict[str, Any]) -> int:
    history = data.get("history")
    if isinstance(history, list):
        return len(history)
    metrics = data.get("metrics")
    if isinstance(metrics, dict):
        iterations_used = metrics.get("iterations_used")
        if isinstance(iterations_used, int) and iterations_used >= 0:
            return iterations_used
    return 0


def _extract_wall_time_s(data: dict[str, Any]) -> float | None:
    metrics = data.get("metrics")
    if isinstance(metrics, dict):
        started = _parse_iso(metrics.get("started_at"))
        finished = _parse_iso(metrics.get("finished_at"))
        if started is not None and finished is not None:
            delta = (finished - started).total_seconds()
            if delta >= 0:
                return delta
        duration_s = metrics.get("duration_s")
        if isinstance(duration_s, (int, float)) and duration_s > 0:
            return float(duration_s)

    history = data.get("history")
    if isinstance(history, list):
        starts = [
            dt
            for entry in history
            if isinstance(entry, dict)
            and (dt := _parse_iso(entry.get("started_at"))) is not None
        ]
        finishes = [
            dt
            for entry in history
            if isinstance(entry, dict)
            and (dt := _parse_iso(entry.get("finished_at"))) is not None
        ]
        if starts and finishes:
            delta = (max(finishes) - min(starts)).total_seconds()
            if delta >= 0:
                return delta
        durations = [
            float(entry["duration_s"])
            for entry in history
            if isinstance(entry, dict)
            and isinstance(entry.get("duration_s"), (int, float))
            and entry["duration_s"] > 0
        ]
        if durations:
            return sum(durations)
    return None


def _format_duration(seconds: float) -> str:
    total = round(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _status_label(status: str, count: int, lang: str) -> str:
    if lang == "es":
        forms = STATUS_LABELS_ES.get(status)
        if forms is not None:
            return forms[0] if count == 1 else forms[1]
    return status


def _format_status_counts(counts: Counter[str], total: int, lang: str = "es") -> str:
    if not counts or total == 0:
        return "ninguna" if lang == "es" else "none"
    ordered_keys = [s for s in FINAL_STATUSES if counts.get(s, 0) > 0]
    ordered_keys.extend(sorted(s for s in counts if s not in FINAL_STATUSES and counts[s] > 0))
    parts = [
        f"{counts[k]} {_status_label(k, counts[k], lang)} ({100.0 * counts[k] / total:.1f}%)"
        for k in ordered_keys
    ]
    return ", ".join(parts)


def collect_stats(db_path: Path, *, include_in_progress: bool = False) -> dict[str, Any]:
    """Read tasks from SQLite in read-only mode and compute aggregate metrics."""
    resolved = db_path.expanduser().resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute("SELECT status, repo_path, data FROM tasks").fetchall()

    tasks: list[tuple[str, str | None, dict[str, Any]]] = []
    for raw_status, repo_path, raw_data in rows:
        data = json.loads(raw_data) if isinstance(raw_data, str) else {}
        if not isinstance(data, dict):
            data = {}
        status = raw_status if isinstance(raw_status, str) and raw_status else str(data.get("status", "unknown"))
        if not include_in_progress and status not in FINAL_STATUSES:
            continue
        repo_key = _normalize_repo_key(repo_path if repo_path else data.get("repo_path"))
        tasks.append((status, repo_key, data))

    total_tasks = len(tasks)
    dates: list[str] = []
    status_counts: Counter[str] = Counter()
    approved_rounds: list[int] = []
    inner_iterations: list[int] = []
    wall_times_s: list[float] = []
    ac_types: Counter[str] = Counter()
    distinct_repos: set[str] = set()

    for status, repo_key, data in tasks:
        status_counts[status] += 1
        if repo_key is not None:
            distinct_repos.add(repo_key)

        created_date = _date_only(data.get("created_at")) or _date_only(data.get("updated_at"))
        if created_date is not None:
            dates.append(created_date)

        if status in APPROVED_STATUSES:
            rounds = _extract_outer_rounds(data)
            if rounds > 0:
                approved_rounds.append(rounds)

        inner_iterations.append(_extract_inner_iterations(data))

        wall_s = _extract_wall_time_s(data)
        if wall_s is not None:
            wall_times_s.append(wall_s)

        acs = data.get("acceptance_criteria")
        if isinstance(acs, list):
            for ac in acs:
                if not isinstance(ac, dict):
                    continue
                if ac.get("status") in EVALUATED_AC_STATUSES:
                    ac_type = ac.get("type")
                    if isinstance(ac_type, str) and ac_type:
                        ac_types[ac_type] += 1

    approved_count = len(approved_rounds)
    round1_approved = sum(1 for r in approved_rounds if r == 1)
    evaluated_acs = sum(ac_types.values())

    return {
        "total_tasks": total_tasks,
        "include_in_progress": include_in_progress,
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
        "status_counts": status_counts,
        "approved_count": approved_count,
        "round1_approved": round1_approved,
        "round1_share_pct": (100.0 * round1_approved / approved_count) if approved_count else None,
        "median_outer_rounds": statistics.median(approved_rounds) if approved_rounds else None,
        "mean_outer_rounds": statistics.mean(approved_rounds) if approved_rounds else None,
        "median_inner_iterations": statistics.median(inner_iterations) if inner_iterations else None,
        "wall_time_samples": len(wall_times_s),
        "median_wall_time_s": statistics.median(wall_times_s) if wall_times_s else None,
        "evaluated_acs": evaluated_acs,
        "command_acs": ac_types.get("command", 0),
        "review_acs": ac_types.get("review", 0),
        "distinct_repos": len(distinct_repos),
    }


def _metric_rows(stats: dict[str, Any], lang: str = "es") -> list[tuple[str, str]]:
    if lang not in SUPPORTED_LANGS:
        raise ValueError(f"Unsupported language: {lang}")

    is_es = lang == "es"
    total = stats["total_tasks"]
    first_date = stats["first_date"]
    last_date = stats["last_date"]
    if first_date and last_date:
        sep = "a" if is_es else "to"
        date_span = first_date if first_date == last_date else f"{first_date} {sep} {last_date}"
        total_val = f"{total} ({date_span})"
    else:
        total_val = str(total)

    if is_es:
        tasks_label = "Total de tareas" if stats["include_in_progress"] else "Tareas finalizadas"
        status_label = "Desglose de estado" if stats["include_in_progress"] else "Estado final"
    else:
        tasks_label = "Total tasks" if stats["include_in_progress"] else "Finalized tasks"
        status_label = "Status breakdown" if stats["include_in_progress"] else "Final status"
    status_val = _format_status_counts(stats["status_counts"], total, lang=lang)

    median_word = "mediana" if is_es else "median"
    mean_word = "media" if is_es else "mean"

    if stats["approved_count"]:
        r1_val = f"{stats['round1_approved']}/{stats['approved_count']} ({stats['round1_share_pct']:.1f}%)"
        rounds_val = (
            f"{stats['median_outer_rounds']:.1f} {median_word} / "
            f"{stats['mean_outer_rounds']:.2f} {mean_word}"
        )
    else:
        r1_val = "n/a"
        rounds_val = "n/a"

    if stats["median_inner_iterations"] is not None:
        inner_val = f"{stats['median_inner_iterations']:.1f} {median_word}"
    else:
        inner_val = "n/a"

    if stats["median_wall_time_s"] is not None:
        n_timed = stats["wall_time_samples"]
        if is_es:
            timed_noun = "tarea" if n_timed == 1 else "tareas"
            timed_note = f"{n_timed} {timed_noun} con métricas de tiempo"
        else:
            timed_note = f"{n_timed} tasks with timing metrics"
        wall_val = f"{_format_duration(stats['median_wall_time_s'])} {median_word} ({timed_note})"
    else:
        wall_val = "n/a"

    eval_acs = stats["evaluated_acs"]
    if eval_acs:
        cmd_pct = 100.0 * stats["command_acs"] / eval_acs
        rev_pct = 100.0 * stats["review_acs"] / eval_acs
        ac_val = f"{eval_acs} ({cmd_pct:.1f}% command, {rev_pct:.1f}% review)"
    else:
        ac_val = "0"

    if is_es:
        return [
            (tasks_label, total_val),
            (status_label, status_val),
            ("Aprobadas en la ronda 1", r1_val),
            ("Rondas externas (aprobadas)", rounds_val),
            ("Iteraciones internas por tarea", inner_val),
            ("Tiempo por tarea", wall_val),
            ("Criterios de aceptación evaluados", ac_val),
            ("Repositorios distintos", str(stats["distinct_repos"])),
        ]

    return [
        (tasks_label, total_val),
        (status_label, status_val),
        ("Approved in round 1", r1_val),
        ("Outer rounds (approved)", rounds_val),
        ("Inner iterations per task", inner_val),
        ("Wall time per task", wall_val),
        ("Acceptance criteria evaluated", ac_val),
        ("Distinct repositories", str(stats["distinct_repos"])),
    ]


def format_plain(stats: dict[str, Any], lang: str = "es") -> str:
    rows = _metric_rows(stats, lang=lang)
    width = max(len(label) for label, _ in rows)
    return "\n".join(f"{label:<{width}} : {value}" for label, value in rows)


def format_markdown(
    stats: dict[str, Any],
    snapshot_date: str | None = None,
    lang: str = "es",
) -> str:
    if lang not in SUPPORTED_LANGS:
        raise ValueError(f"Unsupported language: {lang}")

    today = snapshot_date or date.today().isoformat()
    if lang == "es":
        lines = [
            "## Uso real",
            "",
            f"Instantánea generada el {today} con `python scripts/usage_stats.py --markdown`.",
            "",
            "| Métrica | Valor |",
            "| --- | --- |",
        ]
    else:
        lines = [
            "## Real usage",
            "",
            f"Snapshot generated on {today} with `python scripts/usage_stats.py --markdown`.",
            "",
            "| Metric | Value |",
            "| --- | --- |",
        ]
    for label, value in _metric_rows(stats, lang=lang):
        lines.append(f"| {label} | {value} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print aggregate usage statistics from a claude-gemini-mcp SQLite database (read-only)."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to state.db (default: ~/.claude-gemini-mcp/state.db)",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Output a Markdown section suitable for README.md",
    )
    parser.add_argument(
        "--include-in-progress",
        action="store_true",
        help="Include active/non-final tasks in the aggregates",
    )
    parser.add_argument(
        "--lang",
        choices=SUPPORTED_LANGS,
        default="es",
        help="Output language for headings and labels (default: es)",
    )
    args = parser.parse_args(argv)

    db_path = args.db.expanduser().resolve()
    if not db_path.is_file():
        print("Error: database file not found.", file=sys.stderr)
        return 1

    try:
        stats = collect_stats(db_path, include_in_progress=args.include_in_progress)
    except sqlite3.Error as exc:
        print(f"Error reading database: {exc}", file=sys.stderr)
        return 1

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.markdown:
        print(format_markdown(stats, lang=args.lang))
    else:
        print(format_plain(stats, lang=args.lang))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
