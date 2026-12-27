"""MT5 execution adapter.

Three hard guards are evaluated when the adapter starts:

1. Live trading is a triple gate: ``live = true`` requires
   ``i_understand_live_risk = true`` in the config AND the owner's written
   authorization file (``live_authorization_file``, containing the marker
   ``AUTHORIZED_FOR_LIVE_TRADING``). Any one missing refuses to start.
2. The connected account MUST be a demo account
   (``ACCOUNT_TRADE_MODE_DEMO``, which is **0** - contest is 1 and real is 2).
   Contest and real accounts are rejected before a single order is sent, each
   with its own message.

The adapter reuses the MT5 capabilities that already exist in this repository
(``metatrader_client`` for the connection and the account information); the
order itself is sent here so that the filling mode is resolved explicitly and
recorded in the structured log.

Filling modes
--------------
``ORDER_FILLING_*`` are *order* enum values (``FOK`` is ``0``) and must never
be used in a bit test. The supported modes of a symbol are reported by
``symbol_info().filling_mode`` as a ``SYMBOL_FILLING_*`` bit mask
(``FOK`` = 1, ``IOC`` = 2, ``RETURN`` = 4). The adapter prefers FOK and
downgrades to RETURN / IOC when the broker rejects the mode with retcode
10030; the mode that was finally used ends up in the log.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import AppConfig
from ..errors import ExecutionError, ExecutionGuardError
from .base import ExecutionAdapter, ExecutionResult, OrderIntent

AccountFactory = Callable[[AppConfig], Any]
OrderSender = Callable[["MT5ExecutionAdapter", OrderIntent], Dict[str, Any]]

#: ``ACCOUNT_TRADE_MODE_*`` of the MetaTrader5 API (read from the package at
#: runtime when it is available):
#: ``ACCOUNT_TRADE_MODE_DEMO = 0``, ``ACCOUNT_TRADE_MODE_CONTEST = 1``,
#: ``ACCOUNT_TRADE_MODE_REAL = 2``.
ACCOUNT_TRADE_MODE_DEMO = 0
ACCOUNT_TRADE_MODE_CONTEST = 1
ACCOUNT_TRADE_MODE_REAL = 2


def trade_mode_constants() -> Tuple[int, int, int]:
    """Return the (demo, contest, real) trade mode constants of the API."""
    try:
        import MetaTrader5 as mt5

        return (
            int(getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", ACCOUNT_TRADE_MODE_DEMO)),
            int(getattr(mt5, "ACCOUNT_TRADE_MODE_CONTEST", ACCOUNT_TRADE_MODE_CONTEST)),
            int(getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", ACCOUNT_TRADE_MODE_REAL)),
        )
    except Exception:  # pragma: no cover - the package is optional offline
        return (
            ACCOUNT_TRADE_MODE_DEMO,
            ACCOUNT_TRADE_MODE_CONTEST,
            ACCOUNT_TRADE_MODE_REAL,
        )


def demo_account_error(trade_mode: Optional[int], server: Optional[str], login: Any) -> Optional[str]:
    """Return why the account may not be traded, or ``None`` when it is a demo.

    Only ``ACCOUNT_TRADE_MODE_DEMO`` is accepted. A contest account and a
    real account get their own message - they are different risks.
    """
    demo, contest, real = trade_mode_constants()
    if trade_mode == demo:
        return None
    if trade_mode == contest:
        return (
            f"refusing to start: account {login} is a CONTEST account "
            f"(trade_mode={trade_mode}, server={server}); only demo accounts "
            "(ACCOUNT_TRADE_MODE_DEMO) are allowed"
        )
    if trade_mode == real:
        return (
            f"refusing to start: account {login} is a REAL account "
            f"(trade_mode={trade_mode}, server={server}); only demo accounts "
            "(ACCOUNT_TRADE_MODE_DEMO) are allowed"
        )
    return (
        f"refusing to start: account {login} has an unknown trade_mode "
        f"({trade_mode}, server={server}); only demo accounts "
        "(ACCOUNT_TRADE_MODE_DEMO) are allowed"
    )

#: ``SYMBOL_FILLING_*`` bit mask of ``symbol_info().filling_mode``.
SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2
SYMBOL_FILLING_RETURN = 4

#: Trade server return codes we react on.
TRADE_RETCODE_DONE = 10009
TRADE_RETCODE_INVALID_FILL = 10030
TRADE_RETCODE_AUTOTRADE_DISABLED = 10027

#: Marker the owner's written live-trading authorization file must contain.
LIVE_AUTHORIZATION_MARKER = "AUTHORIZED_FOR_LIVE_TRADING"


def live_authorization_error(path: str) -> Optional[str]:
    """Return why the written live-trading authorization is missing, or ``None``.

    The third live gate: ``live = true`` and ``i_understand_live_risk = true``
    are not enough - the owner's written authorization must exist as a file
    and contain :data:`LIVE_AUTHORIZATION_MARKER`.
    """
    from pathlib import Path

    if not path:
        return (
            "refusing to start: execution.live is true but no written owner "
            "authorization is configured (set execution.live_authorization_file "
            "to the authorization document)"
        )
    authorization = Path(path)
    if not authorization.is_file():
        return (
            "refusing to start: execution.live is true but the written owner "
            f"authorization file does not exist: {authorization}"
        )
    try:
        content = authorization.read_text(encoding="utf-8")
    except OSError as exc:
        return (
            "refusing to start: execution.live is true but the written owner "
            f"authorization file cannot be read ({exc}): {authorization}"
        )
    if LIVE_AUTHORIZATION_MARKER not in content:
        return (
            "refusing to start: execution.live is true but the written owner "
            f"authorization file does not contain {LIVE_AUTHORIZATION_MARKER}: "
            f"{authorization}"
        )
    return None


AUTOTRADE_HINT = (
    "AutoTrading is disabled by the client (retcode 10027). The MetaTrader 5 "
    "terminal refuses to execute orders while Algo Trading is off: open the "
    "terminal, click the Algo Trading button in the toolbar (it must show "
    "'Algo Trading is enabled') and run the command again. This is not "
    "retried automatically."
)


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
    # An explicit path is only forwarded when it is set and points at a file:
    # the API auto-detects the terminal otherwise (and an explicit path with
    # a space fails with -10003 on some installations).
    path = os.environ.get(execution.path_env, "")
    if path and os.path.isfile(path):
        client_config["path"] = path

    return MT5Client(client_config)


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
        self.order_sender = order_sender
        self.client: Any = None
        self.account = AccountSnapshot()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Connect to the terminal and enforce the safety guards."""
        execution = self.config.execution

        # Guard 1: live trading is a triple gate - explicit acknowledgement
        # in the config AND the owner's written authorization file.
        if execution.live and not execution.i_understand_live_risk:
            raise ExecutionGuardError(
                "refusing to start: execution.live is true but "
                "execution.i_understand_live_risk is not set in the config file"
            )
        if execution.live:
            authorization_error = live_authorization_error(
                execution.live_authorization_file
            )
            if authorization_error:
                raise ExecutionGuardError(authorization_error)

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
        refusal = demo_account_error(
            trade_mode, self.account.server, self.account.login
        )
        if refusal:
            raise ExecutionGuardError(refusal)

        # Guard 3: the terminal must be on the account the credentials belong
        # to - otherwise a running terminal on another account would be used.
        expected_login = os.environ.get(execution.login_env, "")
        if expected_login and int(expected_login) != int(self.account.login or 0):
            raise ExecutionGuardError(
                f"refusing to start: the terminal is logged into account "
                f"{self.account.login}, but the configured credentials belong to a "
                "different account"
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
        sender = self.order_sender or (
            lambda adapter, order: adapter._send_order(order)
        )
        try:
            response = sender(self, intent)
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

    # ------------------------------------------------------- order mechanics
    def _send_order(self, intent: OrderIntent) -> Dict[str, Any]:
        """Send the order to the terminal and resolve the filling mode."""
        import MetaTrader5 as mt5

        execution = self.config.execution
        modes = resolve_filling_modes(intent.symbol)
        attempts: List[Dict[str, Any]] = []

        for name, enum in modes:
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": intent.symbol,
                "volume": intent.volume,
                "type": mt5.ORDER_TYPE_BUY if intent.direction == "long" else mt5.ORDER_TYPE_SELL,
                "price": intent.price,
                "sl": intent.stop_loss or 0.0,
                "tp": intent.take_profit or 0.0,
                "deviation": execution.deviation,
                "magic": intent.magic,
                "comment": intent.comment,
                "type_filling": enum,
            }
            result = mt5.order_send(request)
            if result is None:
                code, description = mt5.last_error()
                raise ExecutionError(
                    f"order_send failed for {intent.symbol}: {code} {description}"
                )

            retcode = int(getattr(result, "retcode", -1))
            attempts.append({"filling": name, "retcode": retcode})

            if retcode == TRADE_RETCODE_DONE:
                return {
                    "success": True,
                    "message": (
                        f"{intent.order_type} {intent.volume} {intent.symbol} at "
                        f"{getattr(result, 'price', intent.price)} "
                        f"(filling {name}, order {getattr(result, 'order', None)}, "
                        f"deal {getattr(result, 'deal', None)})"
                    ),
                    "filling": name,
                    "retcode": retcode,
                    "order": getattr(result, "order", None),
                    "deal": getattr(result, "deal", None),
                    "price": getattr(result, "price", intent.price),
                    "volume": getattr(result, "volume", intent.volume),
                    "attempts": attempts,
                }

            if retcode == TRADE_RETCODE_AUTOTRADE_DISABLED:
                # Not a transient failure: the terminal has to be switched on.
                raise ExecutionError(AUTOTRADE_HINT)

            if retcode == TRADE_RETCODE_INVALID_FILL and name != modes[-1][0]:
                # Unsupported filling mode: downgrade and try the next one.
                continue

            return {
                "success": False,
                "message": (
                    f"order rejected (retcode {retcode}, filling {name}): "
                    f"{getattr(result, 'comment', '')}".strip()
                ),
                "filling": name,
                "retcode": retcode,
                "attempts": attempts,
            }

        return {
            "success": False,
            "message": "no supported filling mode was accepted by the broker",
            "attempts": attempts,
        }

    # --------------------------------------------------------------- closing
    def list_positions(self, magic: Optional[int] = None) -> List[Dict[str, Any]]:
        """Return the open positions, optionally filtered by magic number."""
        import MetaTrader5 as mt5

        positions = mt5.positions_get() or []
        result = []
        for position in positions:
            item = {
                "ticket": int(getattr(position, "ticket", 0)),
                "symbol": getattr(position, "symbol", ""),
                "type": "long" if int(getattr(position, "type", 0)) == 0 else "short",
                "volume": float(getattr(position, "volume", 0.0)),
                "price_open": float(getattr(position, "price_open", 0.0)),
                "price_current": float(getattr(position, "price_current", 0.0)),
                "sl": float(getattr(position, "sl", 0.0)),
                "tp": float(getattr(position, "tp", 0.0)),
                "profit": float(getattr(position, "profit", 0.0)),
                "magic": int(getattr(position, "magic", 0)),
                "comment": getattr(position, "comment", ""),
                "time_open": _iso_time(getattr(position, "time", 0)),
            }
            if magic is None or item["magic"] == magic:
                result.append(item)
        return result

    def close_position(self, ticket: int) -> Dict[str, Any]:
        """Close one position with an opposite ``TRADE_ACTION_DEAL``."""
        import MetaTrader5 as mt5

        positions = mt5.positions_get(ticket=ticket) or []
        if not positions:
            raise ExecutionError(f"position {ticket} does not exist")
        position = positions[0]

        symbol = position.symbol
        volume = float(position.volume)
        is_long = int(position.type) == mt5.POSITION_TYPE_BUY
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise ExecutionError(f"no tick for {symbol}")
        price = float(tick.bid if is_long else tick.ask)
        closing_type = mt5.ORDER_TYPE_SELL if is_long else mt5.ORDER_TYPE_BUY

        execution = self.config.execution
        modes = resolve_filling_modes(symbol)
        attempts: List[Dict[str, Any]] = []

        for name, enum in modes:
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": volume,
                "type": closing_type,
                "position": int(position.ticket),
                "price": price,
                "deviation": execution.deviation,
                "magic": execution.magic,
                "comment": "quant_cross_close",
                "type_filling": enum,
            }
            result = mt5.order_send(request)
            if result is None:
                code, description = mt5.last_error()
                raise ExecutionError(
                    f"close order_send failed for {symbol}: {code} {description}"
                )

            retcode = int(getattr(result, "retcode", -1))
            attempts.append({"filling": name, "retcode": retcode})

            if retcode == TRADE_RETCODE_DONE:
                return {
                    "success": True,
                    "ticket": int(position.ticket),
                    "symbol": symbol,
                    "volume": volume,
                    "price": price,
                    "filling": name,
                    "retcode": retcode,
                    "order": getattr(result, "order", None),
                    "deal": getattr(result, "deal", None),
                    "attempts": attempts,
                }

            if retcode == TRADE_RETCODE_AUTOTRADE_DISABLED:
                raise ExecutionError(AUTOTRADE_HINT)

            if retcode == TRADE_RETCODE_INVALID_FILL and name != modes[-1][0]:
                continue

            return {
                "success": False,
                "ticket": int(position.ticket),
                "message": (
                    f"close rejected (retcode {retcode}, filling {name}): "
                    f"{getattr(result, 'comment', '')}".strip()
                ),
                "filling": name,
                "retcode": retcode,
                "attempts": attempts,
            }

        return {
            "success": False,
            "ticket": int(position.ticket),
            "message": "no supported filling mode was accepted by the broker",
            "attempts": attempts,
        }


def _iso_time(timestamp: float) -> Optional[str]:
    """Format an MT5 timestamp as an ISO-8601 UTC string."""
    if not timestamp:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).isoformat()


def resolve_filling_modes(symbol: str) -> List[Tuple[str, int]]:
    """Return the filling modes supported by ``symbol``, best candidate first.

    ``ORDER_FILLING_*`` are enum values (``FOK`` is ``0``) and are never used
    in a bit test; the broker reports the supported modes as a
    ``SYMBOL_FILLING_*`` bit mask on ``symbol_info().filling_mode``.
    """
    import MetaTrader5 as mt5

    info = mt5.symbol_info(symbol)
    mask = int(getattr(info, "filling_mode", 0)) if info is not None else 0

    modes: List[Tuple[str, int]] = []
    if mask & SYMBOL_FILLING_FOK:
        modes.append(("FOK", mt5.ORDER_FILLING_FOK))
    if mask & SYMBOL_FILLING_RETURN:
        modes.append(("RETURN", mt5.ORDER_FILLING_RETURN))
    if mask & SYMBOL_FILLING_IOC:
        modes.append(("IOC", mt5.ORDER_FILLING_IOC))

    if not modes:
        # The broker did not report a usable mask: try the common modes and
        # let the server reject the ones it does not support.
        modes = [
            ("FOK", mt5.ORDER_FILLING_FOK),
            ("RETURN", mt5.ORDER_FILLING_RETURN),
            ("IOC", mt5.ORDER_FILLING_IOC),
        ]
    return modes
