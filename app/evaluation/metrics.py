"""Performance figures that do not subtract costs already embedded in fill prices."""

from __future__ import annotations

from decimal import Decimal


def _decimal(value) -> Decimal:
    return Decimal(str(value or "0"))


def max_drawdown(values: list) -> Decimal | None:
    """Same peak-to-trough ratio used by the existing portfolio performance report."""
    equities = [_decimal(value) for value in values if value not in (None, "")]
    if len(equities) < 2:
        return None
    peak = equities[0]
    worst = Decimal(0)
    for equity in equities:
        peak = max(peak, equity)
        if peak > 0:
            worst = min(worst, (equity - peak) / peak)
    return worst


def daily_return(start, end, open_start: int, open_end: int, equity_start=None, equity_end=None):
    """Use equity when it exists. Cash alone is a return only while the account is flat.

    A buy reduces cash without being a loss, so an open position does not get a cash return.
    """
    if equity_start not in (None, "") and equity_end not in (None, "") and _decimal(equity_start) != 0:
        return (_decimal(equity_end) - _decimal(equity_start)) / _decimal(equity_start)
    if open_start == 0 and open_end == 0 and start not in (None, "") and _decimal(start) != 0:
        return (_decimal(end) - _decimal(start)) / _decimal(start)
    return None


def summarize_trades(trades: list[dict]) -> dict:
    """Realized PnL already includes the worsened fill price and one commission deduction.

    slippage_cost is the fill-versus-reference difference and overlaps spread_cost.
    Neither column is an extra cash charge, so neither is subtracted again.
    """
    realized = Decimal(0)
    slippage = Decimal(0)
    spread = Decimal(0)
    commission = Decimal(0)
    wins: list[Decimal] = []
    losses: list[Decimal] = []
    loss_streak = 0
    max_loss_streak = 0
    hold = Decimal(0)
    for trade in trades:
        pnl = _decimal(trade.get("realized_pnl"))
        realized += pnl
        slippage += _decimal(trade.get("slippage_cost"))
        spread += _decimal(trade.get("spread_cost"))
        commission += _decimal(trade.get("commission"))
        hold += _decimal(trade.get("hold_seconds"))
        if pnl > 0:
            wins.append(pnl)
            loss_streak = 0
        elif pnl < 0:
            losses.append(pnl)
            loss_streak += 1
            max_loss_streak = max(max_loss_streak, loss_streak)
        else:
            loss_streak = 0
    gross_win = sum(wins, Decimal(0))
    gross_loss = sum(losses, Decimal(0))
    count = len(trades)
    return {
        "trade_count": count,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": None if count == 0 else len(wins) / count,
        "average_win": None if not wins else gross_win / len(wins),
        "average_loss": None if not losses else gross_loss / len(losses),
        "profit_factor": None if gross_loss == 0 else gross_win / abs(gross_loss),
        "max_loss_streak": max_loss_streak,
        "average_hold_seconds": None if count == 0 else hold / count,
        "realized_pnl": realized,
        "slippage_cost": slippage,
        "spread_cost": spread,
        "commission": commission,
        "disclosed_costs": slippage + spread + commission,
        "pnl_after_costs": realized,
        "statistically_sufficient": count >= 30,
    }
