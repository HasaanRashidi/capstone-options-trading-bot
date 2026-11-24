"""Paper-only guards (ER-05 / CR-09): refuse anything that looks like live trading."""
from __future__ import annotations

from typing import Dict

from spx_bot.core.config import EnvSettings

IBKR_PAPER_PORTS = {7497, 4002}   # TWS paper, IB Gateway paper
IBKR_LIVE_PORTS = {7496, 4001}    # TWS live,  IB Gateway live


class LiveTradingBlocked(RuntimeError):
    """Raised whenever anything suggests a live (real-money) connection."""


def assert_paper_environment(env: EnvSettings, broker_kind: str) -> None:
    """Refuse to start unless the configuration is unambiguously paper (ER-05)."""
    if env.trading_mode != "paper":
        raise LiveTradingBlocked(
            f"TRADING_MODE='{env.trading_mode}'. This bot only runs with TRADING_MODE=paper.")
    if broker_kind == "ibkr_paper":
        if env.ibkr_port in IBKR_LIVE_PORTS:
            raise LiveTradingBlocked(
                f"IBKR_PORT={env.ibkr_port} is a LIVE trading port. Use 7497 (TWS paper) or 4002 (Gateway paper).")
        if env.ibkr_port not in IBKR_PAPER_PORTS:
            raise LiveTradingBlocked(
                f"IBKR_PORT={env.ibkr_port} is not a known paper port {sorted(IBKR_PAPER_PORTS)}.")
        if env.ibkr_account_id and not env.ibkr_account_id.upper().startswith("DU"):
            raise LiveTradingBlocked("IBKR_ACCOUNT_ID must be a paper account (IDs start with 'DU').")
    elif broker_kind != "paper_sim":
        raise LiveTradingBlocked(f"Unknown broker kind '{broker_kind}'.")


def assert_paper_account(account_info: Dict) -> None:
    """Second check after connecting: the broker itself must report paper."""
    acct = str(account_info.get("account_id", ""))
    if not account_info.get("is_paper", False) or not acct.upper().startswith("DU"):
        raise LiveTradingBlocked(f"Connected account '{acct}' is not confirmed as a paper account.")


