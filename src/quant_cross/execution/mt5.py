"""MT5 execution adapter.

Two hard guards are evaluated when the adapter starts:

1. ``live = true`` requires ``i_understand_live_risk = true`` in the config.
   Both must be present - one without the other refuses to start.
2. The connected account MUST be a demo account (``trade_mode == 1``).
   Real and contest accounts are rejected before a single order is sent.

The adapter reuses the MT5 capabilities that already exist in this repository
(``metatrader_client``); it does not talk to the terminal directly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from ..config import AppConfig
from ..errors import ExecutionError, ExecutionGuardError
from .base import ExecutionAdapter, ExecutionResult, OrderIntent

AccountFactory = Callable[[AppConfig], Any]
OrderSender = Callable[["MT5ExecutionAdapter", OrderIntent], Dict[str, Any]]

DEMO_TRADE_MODE = 1


def default_client_factory(config: AppConfig) -> Any:
    """Build an ``MT5Client`` from the environment (imported lazily)."""
    try:
        from metatrader_client import MT5Client
    except ImportError as exc:  # MetaTrader5 is a Windows only package
        raise ExecutionError(
            f"the MetaTrader5 Python package is not available: {exc}"
        ) from exc

    execution = config.execution
    login = os.environ.get(execution.login_env, "")
    password = os.environ.get(execution.password_env, "")
    server = os.environ.get(execution.server_env, "")
    if not (login and password and server):
        raise ExecutionError(
            "MT5 credentials missing: set "
            f"{execution.login_env}/{execution.password_env}/{execution.server_env}"
        )

    client_config: Dict[str, Any] = {
        "login": int(login),
        "password": password,
        "server": server,
    }
    path = os.environ.get(execution.path_env, "")
    if path:
        client_config["path"] = path

    return MT5Client(client_config)


def default_order_sender(adapter: "MT5ExecutionAdapter", intent: OrderIntent) -> Dict[str, Any]:
    """Send the order through the existing ``metatrader_client`` order layer."""
    from metatrader_client.order import send_order
    from metatrader_client.types import TradeRequestActions

    execution = adapter.config.execution
    response = send_order(
        adapter.client,
        action=TradeRequestActions.DEAL,
        order_type=intent.order_type,
        symbol=intent.symbol,
        volume=intent.volume,
        price=intent.price,
        stop_loss=intent.stop_loss or 0.0,
        take_profit=intent.take_profit or 0.0,
        comment=intent.comment,
        magic=intent.magic,
        deviation=execution.deviation,
    )
    return response


@dataclass
class AccountSnapshot:
    """What the adapter knows about the connected account."""

    login: Optional[int] = None
    trade_mode: Optional[int] = None
    equity: Optional[float] = None
    server: Optional[str] = None


class MT5ExecutionAdapter(ExecutionAdapter):
    """Place market orders in MetaTrader 5 (demo accounts only in phase 1)."""

    mode = "mt5"

    def __init__(
        self,
        *,
        config: AppConfig,
        client_factory: Optional[AccountFactory] = None,
        order_sender: Optional[OrderSender] = None,
    ) -> None:
        self.config = config
        self.client_factory = client_factory or default_client_factory
        self.order_sender = order_sender or default_order_sender
        self.client: Any = None
        self.account = AccountSnapshot()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Connect to the terminal and enforce the safety guards."""
        execution = self.config.execution

        # Guard 1: live trading needs an explicit acknowledgement.
        if execution.live and not execution.i_understand_live_risk:
            raise ExecutionGuardError(
                "refusing to start: execution.live is true but "
                "execution.i_understand_live_risk is not set in the config file"
            )

        self.client = self.client_factory(self.config)
        try:
            connected = self.client.connect()
        except Exception as exc:
            raise ExecutionError(f"failed to connect to MetaTrader 5: {exc}") from exc
        if connected is False:
            raise ExecutionError("failed to connect to MetaTrader 5 terminal")

        account_info = self.client.account.get_account_info()
        trade_mode = account_info.get("trade_mode")
        self.account = AccountSnapshot(
            login=account_info.get("login"),
            trade_mode=trade_mode,
            equity=account_info.get("equity"),
            server=account_info.get("server"),
        )

        # Guard 2: only demo accounts may be traded.
        if trade_mode != DEMO_TRADE_MODE:
            raise ExecutionGuardError(
                f"refusing to start: account {self.account.login} is not a demo account "
                f"(trade_mode={trade_mode}); only demo accounts are allowed"
            )

    def stop(self) -> None:
        """Disconnect from the terminal."""
        if self.client is not None:
            try:
                self.client.disconnect()
            finally:
                self.client = None

    # -------------------------------------------------------------- execution
    def execute(self, intent: OrderIntent) -> ExecutionResult:
        """Send one market order."""
        if self.client is None:
            raise ExecutionError("MT5 adapter is not started")
        try:
            response = self.order_sender(self, intent)
        except ExecutionError:
            raise
        except Exception as exc:
            return ExecutionResult(
                ok=False,
                mode=self.mode,
                detail=f"order failed: {exc}",
                intent=intent,
            )

        success = bool(response.get("success"))
        message = str(response.get("message", ""))
        return ExecutionResult(
            ok=success,
            mode=self.mode,
            detail=message or ("order sent" if success else "order rejected"),
            intent=intent,
            response=response if isinstance(response, dict) else {"response": str(response)},
        )
