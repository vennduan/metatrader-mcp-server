"""Statistics over the dry-run logs.

Two consumers:

* ``python -m quant_cross --stats`` prints per model signal counts, win rate
  and expectancy (weekly view) aggregated from the dry-run JSONL logs;
* the demo gate refuses to start a real environment unless the dry-run
  history satisfies the configured thresholds.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import DemoGateConfig


@dataclass
class ModelStats:
    """Aggregated numbers for one model."""

    model: str
    signals: int = 0
    produced: int = 0
    wins: int = 0
    losses: int = 0
    pending: int = 0
    r_multiples: List[float] = field(default_factory=list)
    weeks: Dict[str, Dict[str, int]] = field(default_factory=dict)

    @property
    def resolved(self) -> int:
        return self.wins + self.losses

    @property
    def win_rate(self) -> Optional[float]:
        if self.resolved == 0:
            return None
        return self.wins / self.resolved

    @property
    def expectancy(self) -> Optional[float]:
        if not self.r_multiples:
            return None
        return sum(self.r_multiples) / len(self.r_multiples)

    def to_log_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model,
            "signals": self.signals,
            "produced": self.produced,
            "wins": self.wins,
            "losses": self.losses,
            "pending": self.pending,
            "resolved": self.resolved,
            "win_rate": self.win_rate,
            "expectancy": self.expectancy,
            "weeks": {week: dict(values) for week, values in sorted(self.weeks.items())},
        }


@dataclass
class StatsReport:
    """Everything the ``--stats`` command prints."""

    models: Dict[str, ModelStats] = field(default_factory=dict)
    rounds: int = 0
    executed: int = 0
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    source_dir: str = ""

    @property
    def coverage_weeks(self) -> float:
        if not self.first_ts or not self.last_ts:
            return 0.0
        try:
            start = _parse_ts(self.first_ts)
            end = _parse_ts(self.last_ts)
        except ValueError:
            return 0.0
        return max(0.0, (end - start).total_seconds() / (7 * 24 * 3600))

    def to_log_dict(self) -> Dict[str, Any]:
        return {
            "source_dir": self.source_dir,
            "rounds": self.rounds,
            "executed": self.executed,
            "coverage_weeks": self.coverage_weeks,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "models": {name: stats.to_log_dict() for name, stats in self.models.items()},
        }


def _parse_ts(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso_week(value: Optional[str]) -> str:
    """ISO week label (``2026-W52``) of a timestamp - the weekly reporting bucket."""
    if not value:
        return "unknown"
    try:
        parsed = _parse_ts(value)
    except ValueError:
        return "unknown"
    year, week, _ = parsed.isocalendar()
    return f"{year}-W{week:02d}"


def _iter_records(stats_dir: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    if not stats_dir.exists():
        return records
    for path in sorted(stats_dir.glob("*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue
    return records


def _count_closure(report: StatsReport, record: Dict[str, Any]) -> None:
    """Fold a paper trade closure into the per model statistics."""
    ts = record.get("ts")
    status = record.get("status")
    r_multiple = record.get("r_multiple")
    models = record.get("models") or []
    for model in models:
        stats = report.models.setdefault(model, ModelStats(model=model))
        stats.pending = max(0, stats.pending - 1)
        bucket = stats.weeks.setdefault(_iso_week(ts), {"signals": 0, "wins": 0, "losses": 0})
        if status == "win":
            stats.wins += 1
            bucket["wins"] += 1
        elif status == "loss":
            stats.losses += 1
            bucket["losses"] += 1
        if isinstance(r_multiple, (int, float)):
            stats.r_multiples.append(float(r_multiple))


def collect_stats(stats_dir: str | Path) -> StatsReport:
    """Aggregate the dry-run logs found in ``stats_dir``."""
    directory = Path(stats_dir)
    records = _iter_records(directory)
    report = StatsReport(source_dir=str(directory))

    for record in records:
        if record.get("kind") == "guard":
            # the guard decision is written as the first line of the log
            continue
        if record.get("kind") == "closure":
            _count_closure(report, record)
            continue
        report.rounds += 1
        ts = record.get("ts")
        if ts:
            if report.first_ts is None or ts < report.first_ts:
                report.first_ts = ts
            if report.last_ts is None or ts > report.last_ts:
                report.last_ts = ts

        executed = record.get("outcome") == "executed"
        if executed:
            report.executed += 1

        result = record.get("result") or {}
        status = result.get("status")
        r_multiple = result.get("r_multiple")

        strategies = record.get("strategies") or {}
        for model, payload in strategies.items():
            stats = report.models.setdefault(model, ModelStats(model=model))
            if not payload.get("ok"):
                continue
            stats.produced += 1
            if not executed:
                continue
            stats.signals += 1
            week = _iso_week(ts)
            bucket = stats.weeks.setdefault(week, {"signals": 0, "wins": 0, "losses": 0})
            bucket["signals"] += 1
            if status == "win":
                stats.wins += 1
                bucket["wins"] += 1
            elif status == "loss":
                stats.losses += 1
                bucket["losses"] += 1
            else:
                stats.pending += 1
            if isinstance(r_multiple, (int, float)):
                stats.r_multiples.append(float(r_multiple))

    return report


def evaluate_demo_gate(report: StatsReport, gate: DemoGateConfig) -> Tuple[bool, List[str]]:
    """Check the dry-run history against the demo gate thresholds."""
    messages: List[str] = []

    if not gate.enabled:
        messages.append("demo gate disabled in the configuration")
        return True, messages

    total_signals = report.executed
    if total_signals < gate.min_signals:
        messages.append(f"only {total_signals} dry-run signals, need >= {gate.min_signals}")

    coverage = report.coverage_weeks
    if coverage < gate.min_weeks:
        messages.append(f"dry-run history covers {coverage:.2f} weeks, need >= {gate.min_weeks}")

    if gate.require_positive:
        for name, stats in sorted(report.models.items()):
            win_rate = stats.win_rate
            expectancy = stats.expectancy
            if win_rate is None or expectancy is None:
                messages.append(f"{name}: no resolved dry-run outcomes yet")
                continue
            if win_rate <= 0:
                messages.append(f"{name}: win rate {win_rate:.3f} is not positive")
            if expectancy <= 0:
                messages.append(f"{name}: expectancy {expectancy:.3f} is not positive")

    ok = not messages
    if ok:
        messages.append(
            f"demo gate passed: {total_signals} signals over {coverage:.2f} weeks"
        )
    return ok, messages


def format_stats_report(report: StatsReport) -> str:
    """Human readable table used by the CLI."""
    lines = [
        f"source     : {report.source_dir}",
        f"rounds     : {report.rounds} (executed {report.executed})",
        f"coverage   : {report.coverage_weeks:.2f} weeks "
        f"({report.first_ts or '-'} .. {report.last_ts or '-'})",
        "",
        f"{'model':<12}{'signals':>9}{'produced':>10}{'wins':>6}{'losses':>8}"
        f"{'pending':>9}{'win_rate':>10}{'expectancy':>12}",
    ]
    for name, stats in sorted(report.models.items()):
        win_rate = "-" if stats.win_rate is None else f"{stats.win_rate:.3f}"
        expectancy = "-" if stats.expectancy is None else f"{stats.expectancy:.3f}"
        lines.append(
            f"{name:<12}{stats.signals:>9}{stats.produced:>10}{stats.wins:>6}"
            f"{stats.losses:>8}{stats.pending:>9}{win_rate:>10}{expectancy:>12}"
        )
    return "\n".join(lines)
