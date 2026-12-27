"""Command line interface for quant_cross.

    python -m quant_cross run --config config.toml --once
    python -m quant_cross run --config config.toml --loop 10 --interval 60
    python -m quant_cross --stats --config config.toml

Every round is printed as one JSON object and appended to a JSONL file under
``logs/quant_cross/`` (logs are not committed).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .account import MT5AccountStateProvider, StaticAccountStateProvider
from .breaker import Breaker
from .config import AppConfig, load_config
from .errors import ConfigError, ExecutionGuardError, LLMConfigurationError, QuantCrossError
from .execution.base import ExecutionAdapter
from .execution.dryrun import DryRunExecutionAdapter
from .execution.mt5 import MT5ExecutionAdapter, live_authorization_error
from .llm.base import LLMClient
from .llm.mock import MockLLMClient
from .llm.openai_compat import OpenAICompatibleClient
from .pipeline import QuantCrossPipeline
from .portfolio import PortfolioState
from .pricing import FixedPriceProvider, MT5PriceProvider, ReplayPriceProvider
from .stats import collect_stats, evaluate_demo_gate, format_stats_report


def build_clients(config: AppConfig) -> Dict[str, LLMClient]:
    """Instantiate the LLM clients described by the configuration."""
    clients: Dict[str, LLMClient] = {}
    for name, settings in config.llm.items():
        if settings.provider == "mock":
            if settings.mock_response_files:
                responses = [
                    Path(path).read_text(encoding="utf-8") for path in settings.mock_response_files
                ]
                clients[name] = MockLLMClient(name=name, responses=responses)
            elif settings.mock_response_file:
                clients[name] = MockLLMClient.from_file(
                    name=name, path=settings.mock_response_file
                )
            else:
                response = settings.mock_response or "{}"
                clients[name] = MockLLMClient(name=name, responses=[response])
        else:
            clients[name] = OpenAICompatibleClient(
                name=name,
                base_url=settings.base_url,
                model=settings.model,
                api_key_env=settings.api_key_env,
                temperature=settings.temperature,
                timeout=settings.timeout,
            )
    return clients


def build_adapter(config: AppConfig, *, log_path: Optional[Path] = None) -> ExecutionAdapter:
    """Instantiate the execution adapter described by the configuration."""
    if config.execution.mode == "dryrun":
        # the pipeline writes the round records (including the execution result),
        # the adapter only keeps the intents in memory
        return DryRunExecutionAdapter()
    return MT5ExecutionAdapter(config=config)


def _log_writer(log_path: Path):
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def write(record: Dict[str, Any]) -> None:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    return write


@dataclass
class GuardInfo:
    """What the demo gate decided before the run started (audit trail)."""

    mode: str = "dryrun"
    demo_gate_overridden: bool = False
    gate_passed: bool = True
    signals: int = 0
    coverage_weeks: float = 0.0
    messages: List[str] = field(default_factory=list)

    def to_log_dict(self) -> Dict[str, Any]:
        return {
            "kind": "guard",
            "ts": datetime.now(timezone.utc).isoformat(),
            "mode": self.mode,
            "demo_gate_overridden": self.demo_gate_overridden,
            "demo_gate_passed": self.gate_passed,
            "signals": self.signals,
            "coverage_weeks": round(self.coverage_weeks, 4),
            "messages": list(self.messages),
        }


def _check_demo_guards(config: AppConfig, *, allow_unseasoned: bool = False) -> GuardInfo:
    """Apply the guards that must pass before a real (demo) environment.

    Runs *before* the terminal is contacted: an operator that does not pass
    the dry-run gate never gets as far as opening a session.

    The gate can be overridden with ``--allow-unseasoned-demo`` (or
    ``[demo_gate] allow_unseasoned = true``). The override is an explicit,
    auditable "I know the sample is too small" - it is only honoured for a
    **demo** environment and it never grants live trading.

    Returns:
        GuardInfo: the decision, written to the log as its first record.
    """
    breaker = Breaker(config.breaker)
    if config.breaker.enabled:
        breaker.require_clear(context="demo trading")

    # Live trading is a triple gate: the explicit acknowledgement AND the
    # owner's written authorization file - the unseasoned override can never
    # grant either of them.
    if config.execution.live and not config.execution.i_understand_live_risk:
        raise ExecutionGuardError(
            "refusing to start: execution.live is true but "
            "execution.i_understand_live_risk is not set in the config file"
        )
    if config.execution.live:
        authorization_error = live_authorization_error(
            config.execution.live_authorization_file
        )
        if authorization_error:
            raise ExecutionGuardError(authorization_error)

    gate = config.demo_gate
    report = collect_stats(gate.stats_dir)
    ok, messages = evaluate_demo_gate(report, gate)
    info = GuardInfo(
        mode=config.execution.mode,
        demo_gate_overridden=False,
        gate_passed=ok,
        signals=report.executed,
        coverage_weeks=report.coverage_weeks,
        messages=list(messages),
    )

    if ok:
        print(f"demo gate: {'; '.join(messages)}", file=sys.stderr)
        return info

    override_requested = allow_unseasoned or gate.allow_unseasoned
    if config.execution.live:
        raise ExecutionGuardError(
            "demo gate not satisfied and live trading cannot be overridden: "
            + "; ".join(messages)
        )
    if not override_requested:
        if not gate.skip_allowed:
            raise ExecutionGuardError(
                "demo gate not satisfied: " + "; ".join(messages)
            )
        print(
            "WARNING: demo gate skipped by configuration - " + "; ".join(messages),
            file=sys.stderr,
        )
        info.demo_gate_overridden = True
        return info

    # Explicit, auditable override: loud warning on stderr and in the log.
    warning = (
        "WARNING: THE DEMO GATE WAS OVERRIDDEN - the dry-run history is too short "
        f"({info.signals} signals over {info.coverage_weeks:.2f} weeks, "
        f"required {gate.min_signals} over {gate.min_weeks} weeks): "
        + "; ".join(messages)
    )
    print(warning, file=sys.stderr)
    info.demo_gate_overridden = True
    info.messages = list(messages) + ["demo gate overridden on explicit request"]
    return info


def run(args: argparse.Namespace) -> int:
    """Execute the ``run`` sub command."""
    config = load_config(args.config)

    log_dir = Path(config.general.log_dir) / "quant_cross"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    log_path = log_dir / f"{stamp}.jsonl"
    writer = _log_writer(log_path)

    clients = build_clients(config)
    adapter = build_adapter(config, log_path=log_path)

    account_provider = StaticAccountStateProvider(config)
    price_provider = FixedPriceProvider(config)
    if config.pricing.price_series.get(config.general.symbol):
        # a configured price series lets the dry-run close paper trades offline
        price_provider = ReplayPriceProvider(config)

    guard_info = GuardInfo(mode=config.execution.mode)

    if isinstance(adapter, MT5ExecutionAdapter):
        # The gates are checked before the terminal is contacted.
        guard_info = _check_demo_guards(
            config, allow_unseasoned=bool(getattr(args, "allow_unseasoned_demo", False))
        )
        # the guard decision is the first line of the log file - it is written
        # before the terminal is contacted so the audit trail survives a failed
        # start
        writer(guard_info.to_log_dict())
        adapter.start()
        try:
            account_provider = MT5AccountStateProvider(adapter.client, config)
            price_provider = MT5PriceProvider(adapter.client)
        except Exception:
            adapter.stop()
            raise
    elif getattr(args, "allow_unseasoned_demo", False):
        print(
            "note: --allow-unseasoned-demo is ignored in dryrun mode - the demo gate "
            'only applies to execution.mode = "demo"',
            file=sys.stderr,
        )

    if Breaker(config.breaker).is_tripped():
        print(
            "WARNING: the drawdown breaker is tripped - trading is disabled until a human "
            f"clears {config.breaker.state_file}",
            file=sys.stderr,
        )

    if not isinstance(adapter, MT5ExecutionAdapter):
        # the guard decision is the first line of the log file
        writer(guard_info.to_log_dict())

    pipeline = QuantCrossPipeline(
        config=config,
        clients=clients,
        adapter=adapter,
        price_provider=price_provider,
        account_provider=account_provider,
        portfolio=PortfolioState(),
        breaker=Breaker(config.breaker),
        logger=writer,
        guard_info=guard_info,
    )

    rounds = 1 if args.once else max(0, args.loop)
    exit_code = 0
    try:
        for index in range(rounds):
            result = pipeline.run_round()
            print(json.dumps(result.to_log_dict(), ensure_ascii=False, default=str))
            if hasattr(price_provider, "advance"):
                price_provider.advance()
            if result.outcome == "failed":
                exit_code = 1
            if not args.once and index < rounds - 1:
                time.sleep(args.interval)
    finally:
        adapter.stop()

    print(f"logs written to {log_path}", file=sys.stderr)
    return exit_code


def close(args: argparse.Namespace) -> int:
    """Execute the ``close`` sub command: close the positions of this bot.

    Closing reduces risk, so the dry-run evidence gate does not apply - the
    demo account guard and the live acknowledgement of the adapter still do.
    """
    config = load_config(args.config)
    adapter = MT5ExecutionAdapter(config=config)
    adapter.start()
    report: Dict[str, Any] = {}
    try:
        magic = args.magic if args.magic is not None else config.execution.magic
        before = adapter.list_positions(magic=magic)
        closes = []
        for position in before:
            if args.ticket is not None and position["ticket"] != args.ticket:
                continue
            closes.append(adapter.close_position(position["ticket"]))
        after = adapter.list_positions(magic=magic)
        after_all = adapter.list_positions(magic=None)
        report = {
            "magic": magic,
            "positions_before": before,
            "closes": closes,
            "positions_after": after,
            "open_count_after": len(after),
            "open_count_after_all": len(after_all),
            "positions_after_all": after_all,
        }
    finally:
        adapter.stop()

    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    if report.get("open_count_after") != 0 or report.get("open_count_after_all") != 0:
        print(
            "error: positions are still open "
            f"(magic {report.get('magic')}: {report.get('open_count_after')}, "
            f"all: {report.get('open_count_after_all')})",
            file=sys.stderr,
        )
        return 1
    return 0


def e2e(args: argparse.Namespace) -> int:
    """Execute the ``e2e`` sub command: one round, then close and assert flat.

    The last step is fixed: the positions of this bot are closed and the
    command only succeeds when ``positions_get()`` is empty afterwards.
    """
    run_args = argparse.Namespace(
        config=args.config,
        once=True,
        loop=0,
        interval=0,
        allow_unseasoned_demo=getattr(args, "allow_unseasoned_demo", False),
    )
    run_code = run(run_args)

    close_args = argparse.Namespace(config=args.config, ticket=None, magic=None)
    close_code = close(close_args)

    if close_code != 0:
        print("error: the e2e round did not end flat", file=sys.stderr)
        return close_code
    return run_code


def stats(args: argparse.Namespace) -> int:
    """Execute the ``--stats`` sub command."""
    config = load_config(args.config)
    report = collect_stats(config.demo_gate.stats_dir)
    print(format_stats_report(report))
    ok, messages = evaluate_demo_gate(report, config.demo_gate)
    print("")
    print(f"demo gate: {'PASS' if ok else 'FAIL'}")
    for message in messages:
        print(f"  - {message}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m quant_cross",
        description="Dual-model cross validation trading pipeline (phase 1, dry run).",
    )
    parser.add_argument("--config", default="config.toml", help="path to the TOML config file")
    parser.add_argument(
        "--stats",
        action="store_true",
        help="print per model signal statistics instead of running rounds",
    )

    subparsers = parser.add_subparsers(dest="command")
    run_parser = subparsers.add_parser("run", help="run trading rounds")
    mode = run_parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="run exactly one round")
    mode.add_argument("--loop", type=int, default=0, help="run N rounds")
    run_parser.add_argument("--interval", type=int, default=60, help="seconds between rounds")
    run_parser.add_argument(
        "--allow-unseasoned-demo",
        action="store_true",
        help=(
            "start a demo environment even though the dry-run gate is not satisfied "
            "(demo only, never for live trading; prints a loud warning and is "
            "recorded in the run log)"
        ),
    )
    run_parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to the TOML config file (may also be given before the sub command)",
    )
    run_parser.set_defaults(func=run)

    e2e_parser = subparsers.add_parser(
        "e2e",
        help="one round on the demo account, then close and assert that no position is left",
    )
    e2e_parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to the TOML config file (may also be given before the sub command)",
    )
    e2e_parser.add_argument(
        "--allow-unseasoned-demo",
        action="store_true",
        help="same as for the run sub command (demo only)",
    )
    e2e_parser.set_defaults(func=e2e)

    close_parser = subparsers.add_parser(
        "close", help="close the open positions of this bot (demo account)"
    )
    close_parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to the TOML config file (may also be given before the sub command)",
    )
    close_parser.add_argument("--ticket", type=int, default=None, help="close only this ticket")
    close_parser.add_argument(
        "--magic",
        type=int,
        default=None,
        help="only close positions with this magic number (default: the configured one)",
    )
    close_parser.set_defaults(func=close)

    stats_parser = subparsers.add_parser("stats", help="print per model statistics")
    stats_parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to the TOML config file (may also be given before the sub command)",
    )
    stats_parser.set_defaults(func=stats)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.stats:
            return stats(args)
        if getattr(args, "command", None) is None:
            parser.print_help()
            return 2
        return args.func(args)
    except (ConfigError, LLMConfigurationError, ExecutionGuardError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except QuantCrossError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
