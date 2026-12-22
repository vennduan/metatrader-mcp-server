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
from typing import Any, Dict, List, Optional

from .account import MT5AccountStateProvider, StaticAccountStateProvider
from .breaker import Breaker
from .config import AppConfig, load_config
from .errors import ConfigError, ExecutionGuardError, LLMConfigurationError, QuantCrossError
from .execution.base import ExecutionAdapter
from .execution.dryrun import DryRunExecutionAdapter
from .execution.mt5 import MT5ExecutionAdapter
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


def _check_demo_guards(config: AppConfig) -> None:
    """Apply the guards that must pass before a real (demo) environment.

    Runs *before* the terminal is contacted: an operator that does not pass
    the dry-run gate never gets as far as opening a session.
    """
    breaker = Breaker(config.breaker)
    if config.breaker.enabled:
        breaker.require_clear(context="demo trading")

    if config.execution.live and not config.execution.i_understand_live_risk:
        raise ExecutionGuardError(
            "refusing to start: execution.live is true but "
            "execution.i_understand_live_risk is not set in the config file"
        )

    gate = config.demo_gate
    report = collect_stats(gate.stats_dir)
    ok, messages = evaluate_demo_gate(report, gate)
    if not ok:
        if not gate.skip_allowed:
            raise ExecutionGuardError(
                "demo gate not satisfied: " + "; ".join(messages)
            )
        print(
            "WARNING: demo gate skipped by configuration - " + "; ".join(messages),
            file=sys.stderr,
        )
    else:
        print(f"demo gate: {'; '.join(messages)}", file=sys.stderr)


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

    if isinstance(adapter, MT5ExecutionAdapter):
        # The gates are checked before the terminal is contacted.
        _check_demo_guards(config)
        adapter.start()
        try:
            account_provider = MT5AccountStateProvider(adapter.client, config)
            price_provider = MT5PriceProvider(adapter.client)
        except Exception:
            adapter.stop()
            raise
    elif Breaker(config.breaker).is_tripped():
        print(
            "WARNING: the drawdown breaker is tripped - trading is disabled until a human "
            f"clears {config.breaker.state_file}",
            file=sys.stderr,
        )

    pipeline = QuantCrossPipeline(
        config=config,
        clients=clients,
        adapter=adapter,
        price_provider=price_provider,
        account_provider=account_provider,
        portfolio=PortfolioState(),
        breaker=Breaker(config.breaker),
        logger=writer,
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
        "--config",
        default=argparse.SUPPRESS,
        help="path to the TOML config file (may also be given before the sub command)",
    )
    run_parser.set_defaults(func=run)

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
