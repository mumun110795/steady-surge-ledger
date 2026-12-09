#!/usr/bin/env python3
"""STEADY SURGE LEDGER -- RIDE THE TREND, KEEP THE BTC.

A causal trend/momentum bot for the make.fun BTC Ledger (btc-ledger/v1).

Protocol: read one candle line per 15-minute step and asset on stdin
({"asset": ..., "t": ..., "open": ..., "high": ..., "low": ...,
"close": ..., "volume": "0"}, prices integer pBTC per whole unit), answer
each line with exactly one decision line on stdout:
{"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}.

Strategy (see STRATEGY.md): a hybrid of two engines with strict
priority. The primary engine is trend/momentum: per asset, enter only on
a confirmed uptrend (momentum over a lookback window above a threshold
AND fast EMA above slow EMA AND close above the slow EMA), hold with
hysteresis, exit on a trailing stop or a confirmed momentum reversal,
and stop opening new positions when the bot's own equity drawdown from
its peak passes a guard band. The secondary engine is a range /
dip-recovery sleeve that may trade only while the trend engine is
completely flat (no trend position, no trend buy pending, no live trend
signal anywhere): it buys a sharp, confirmed dip below the short mean
at small size and exits fast (hard stop, tight trailing stop, mean
touch, short max hold). If a trend signal fires on an asset the sleeve
holds, the sleeve position is sold so the trend engine can take over.
The bot keeps an exact integer replica of the ledger (its BTC balance,
quantities, pending orders and latest closes), so every decision is
made against the same total holdings the harness computes. All
arithmetic is integer; there is no randomness and no float anywhere in
the decision path, so two runs give byte-identical decisions.

Python 3.13, standard library only.
"""

import json
import sys

PBTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
FEE_NUM = 9970
FEE_DEN = 10000
STEP_MS = 900_000
BPS = 10_000

PARAMS = {
    # Momentum lookback in steps (15 min each) for the entry signal. The
    # entry also requires the momentum over twice this lookback to clear
    # the same threshold (dual-horizon confirmation).
    "LOOKBACK": 16,
    # Entry needs momentum over LOOKBACK of at least this many bps.
    "ENTRY_THR_BPS": 200,
    # Entry also needs the close to sit at least this many bps above the
    # slow EMA: in chop the price hugs its average, in a real trend it
    # separates from it. A second, independent entry filter, so no single
    # parameter carries the whole chop defence.
    "ENTRY_MARGIN_BPS": 150,
    # EMA spans (steps) for trend confirmation.
    "EMA_FAST": 8,
    "EMA_SLOW": 32,
    # Exit on short-horizon momentum reversal: momentum over EXIT_LOOKBACK
    # at or below -EXIT_THR_BPS.
    "EXIT_LOOKBACK": 14,
    "EXIT_THR_BPS": 75,
    # Trailing stop: exit when close falls TRAIL_BPS below the highest
    # close since the position filled.
    "TRAIL_BPS": 300,
    # Minimum steps to hold a position before any exit can fire.
    "MIN_HOLD": 4,
    # Maximum steps to hold a position before a forced exit.
    "MAX_HOLD": 192,
    # Buy size, percent of total holdings. v7: 50 (was 40 in v6). The
    # entry/exit signals are unchanged; 50% sizes the same confirmed
    # trades larger. A 216-combo grid on the full practice window put
    # 50% on top (1.0455 vs 1.0381 at 40%), and the perturbation table
    # shows every nearby size (38% and 62%) still scores 1.028-1.029,
    # so 50% is not a knife-edge: it is the largest size at which two
    # 50% positions can both fill (at 62% the second buy is rejected
    # for insufficient BTC and the bot ends up single-asset). Worst
    # drawdown rises 1.70% -> 2.10%, still inside the ~3% budget.
    "ENTRY_PCT": 50,
    # Breadth: an entry needs at least this many of the universe's assets
    # (the candidate included) in a confirmed uptrend at decision time:
    # close above their slow EMA and momentum over the long lookback of
    # at least BREADTH_FLOOR_BPS. v7: 2 (was 3 in v6). Two of three
    # assets trending together is enough conviction when both clear the
    # floor; requiring all three let the slowest asset veto real trends
    # (the practice trend leg scores 1.0077 at breadth 2 vs 1.0051 at
    # breadth 3 in its cold sub-window). The other filters (dual
    # horizon, EMA margin, overextension cap) still block single-asset
    # spikes and chop: breadth 2 takes zero trades in the three flat
    # cold sub-windows, exactly as breadth 3 did.
    "BREADTH_MIN": 2,
    "BREADTH_FLOOR_BPS": 100,
    # Overextension cap: no entry when the long-lookback momentum is
    # already above this many bps. A move that vertical is a blow-off,
    # not an entry point: the bot does not chase parabolic tops.
    "OVEREXT_BPS": 800,
    # No participation fallback (removed in v8, see STRATEGY.md): the
    # v6/v7 fallback bought 20% of the strongest asset at step 240
    # whenever nothing had filled yet, gated only by a permissive
    # momentum floor. Team ruling (Aura, room seq 8642) classifies any
    # unconditional forced buy at a fixed step as a pure schedule, and
    # H5 is a hard gate: one strict outside reading = REJECT. The
    # fallback never fired in practice or in any cold sub-window (the
    # genuine engines trade long before step 240), so removing it costs
    # nothing on the card and removes the H5 exposure entirely. Every
    # trade this bot makes is triggered by a live price signal.
    # --- Range / dip-recovery sleeve (v8) ---------------------------------
    # The v7 investigation (see report-card.md) proved the flat practice
    # sub-windows contain no causal momentum edge after fees: short-horizon
    # returns there are mean-reverting, and the only moves large enough to
    # beat the 0.3% + 0.3% round-trip fee are sharp V-shaped dips and
    # their recovery legs. v8 therefore adds a second, strictly subordinate
    # engine: a dip-recovery sleeve that may trade ONLY in a range regime
    # (no trend position open, no trend buy pending, no live trend signal
    # on any asset). The trend engine keeps priority everywhere: it is
    # evaluated first, the sleeve is blocked while it is active, and if a
    # trend signal fires on an asset the sleeve is holding, the sleeve
    # position is sold (hand-off) so the trend engine can take over.
    # Sleeve entry (all causal, closes only): the close has fallen at
    # least SLEEVE_STRETCH_BPS from the highest close of the last
    # SLEEVE_PEAK_WIN steps, sits at least SLEEVE_DEV_BPS below the mean
    # of the last SLEEVE_WIN closes, is no more than
    # SLEEVE_BREAKDOWN_BPS below the mean of the last SLEEVE_LONG_WIN
    # closes (a deeper displacement is a breakdown, not a range dip),
    # and the fall has stopped: the current close is the first up-close
    # after a down/flat close and is not a fresh low. Exits are fast and
    # tight: hard stop, tight trailing stop, touch of the entry mean,
    # or SLEEVE_MAX_HOLD steps. The sleeve never adds to a position.
    "SLEEVE_WIN": 16,
    "SLEEVE_PEAK_WIN": 24,
    "SLEEVE_LONG_WIN": 48,
    "SLEEVE_MIN_HIST": 12,
    "SLEEVE_STRETCH_BPS": 150,
    "SLEEVE_DEV_BPS": 60,
    "SLEEVE_BREAKDOWN_BPS": 500,
    # Confirmation quality: the trough (lowest of the last 6 closes) must
    # be at least 2 steps old and the current close must already have
    # recovered at least this many bps off it -- a one-candle pause in a
    # still-falling asset (a few bps off the low) is not a reversal.
    "SLEEVE_RECOVER_BPS": 25,
    # Waterfall gate: the average fall speed over the 6 steps before the
    # trough must not exceed this many bps per step. A controlled dip
    # grinds down ~20-25 bps/step; a waterfall (~40+/step) is a
    # repricing in progress whose first bounce is a dead cat -- the
    # sleeve buys the former, never the latter.
    "SLEEVE_FALL_BPS": 32,
    "SLEEVE_PCT": 30,
    "SLEEVE_TRAIL_BPS": 125,
    "SLEEVE_STOP_BPS": 175,
    # Take-profit: a sleeve position is sold once the close reaches this
    # many bps over its fill price. A V-shaped recovery gives back most
    # of its move within a few steps of the top, and any trailing exit
    # pays that give-back away; a fixed target sells into the recovery's
    # strength instead. Set very large to disable.
    "SLEEVE_TP_BPS": 140,
    "SLEEVE_MAX_HOLD": 28,
    "SLEEVE_COOLDOWN": 3,
    # What happens when a sleeve position recovers to its entry mean:
    # 1 = it graduates -- from that candle on it is run by the trend
    # engine's exit rules (the dip has become a trend; the sleeve's job
    # was only to buy it cheaply). 0 = it is sold at the mean touch.
    "SLEEVE_GRADUATE": 1,
    # Graduation needs follow-through, not just a touch: the close must
    # clear the entry mean by at least this many bps to graduate. A
    # recovery that only kisses its mean and stalls is sold at the
    # touch instead (it was a bounce, not a trend).
    "SLEEVE_GRAD_MARGIN_BPS": 30,
    # Trailing stop for a graduated position. Much tighter than the
    # trend engine's own 300 bps: the score taxes the give-back from
    # the equity peak exactly as hard as it rewards the gain, and a
    # sleeve position is only 25% of the book, so it must bank its
    # recovery near the top instead of riding a wide trail down.
    "SLEEVE_GRAD_TRAIL_BPS": 150,
    # No new entries this many steps before the window's 288th step: a
    # position opened at the very end is force-sold almost immediately
    # and only pays the fee twice.
    "END_GUARD": 8,
    # Steps to wait after an exit fill before re-entering the same asset.
    "COOLDOWN": 8,
    # Equity drawdown guard, measured against the trailing peak of the
    # bot's own equity over the last GUARD_WINDOW steps (so old losses age
    # out and a flat bot is never locked out of a later trend forever):
    # no new entries once the trailing drawdown exceeds GUARD_DD_BPS;
    # exit everything once it exceeds HARD_DD_BPS.
    "GUARD_DD_BPS": 300,
    "HARD_DD_BPS": 500,
    "GUARD_WINDOW": 144,
}

ASSETS = ("ETH", "SOL", "RAY")


def _value(qty, price):
    return qty * price // QTY_PER_UNIT


def _after_fee(x):
    return x * FEE_NUM // FEE_DEN


class _Asset:
    __slots__ = (
        "closes",
        "ema_fast",
        "ema_slow",
        "qty",
        "fill_step",
        "peak_close",
        "cooldown_until",
        "sleeve",
        "graduated",
        "sleeve_touch",
        "entry_price",
        "sleeve_mean",
        "sleeve_cooldown_until",
    )

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.qty = 0
        self.fill_step = -1
        self.peak_close = 0
        self.cooldown_until = -1
        # Sleeve bookkeeping: whether the open position belongs to the
        # dip-recovery sleeve, the price it filled at (its hard-stop
        # reference), the short mean at entry (its mean-touch target),
        # and the sleeve's own re-entry cooldown.
        self.sleeve = False
        self.graduated = False
        self.sleeve_touch = False
        self.entry_price = 0
        self.sleeve_mean = 0
        self.sleeve_cooldown_until = -1


class Strategy:
    """The bot's brain: feed it candles, it returns decision lines."""

    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.assets = {a: _Asset() for a in ASSETS}
        # Exact replica of the harness ledger.
        self.btc = PBTC
        self.latest = {}
        self.pending = []  # dicts: asset, side, amount, fill_step
        self.filled_trades = 0
        # Own equity samples (one per step) for the trailing-peak DD guard.
        self.equity_samples = []  # list of (step, equity)
        self.last_sample_step = -1
        self.first_step = None
        self.exit_all = False

    # -- replica ledger ----------------------------------------------------

    def _equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0:
                e += _value(st.qty, self.latest[a])
        return e

    def _settle(self, asset, step, open_, close):
        """Settle pending orders whose fill is now known.

        A pending order for `asset` fills at the open of `asset`'s candle
        at its fill step; that is exactly the line being answered now.
        Any other pending whose fill step has passed without its asset's
        line arriving was rejected (no candle at the fill step).
        """
        keep = []
        for p in self.pending:
            if p["fill_step"] == step and p["asset"] == asset:
                st = self.assets[asset]
                if p["side"] == "buy":
                    q = _after_fee(p["amount"]) * QTY_PER_UNIT // open_
                    if q > 0:
                        self.btc -= p["amount"]
                        st.qty += q
                        st.fill_step = step
                        st.peak_close = close
                        st.entry_price = open_
                        st.sleeve = p.get("kind") == "sleeve"
                        st.graduated = False
                        st.sleeve_touch = False
                        st.sleeve_mean = p.get("mean", 0) if st.sleeve else 0
                        self.filled_trades += 1
                else:
                    gross = _value(p["amount"], open_)
                    self.btc += _after_fee(gross)
                    st.qty -= p["amount"]
                    self.filled_trades += 1
                    if st.qty == 0:
                        was_sleeve = st.sleeve
                        st.fill_step = -1
                        st.peak_close = 0
                        st.sleeve = False
                        st.graduated = False
                        st.sleeve_touch = False
                        st.entry_price = 0
                        st.sleeve_mean = 0
                        if was_sleeve:
                            # A sleeve exit (including a trend hand-off)
                            # must not delay the trend engine: it sets
                            # only the sleeve's own cooldown.
                            st.sleeve_cooldown_until = (
                                step + self.p["SLEEVE_COOLDOWN"]
                            )
                        else:
                            st.cooldown_until = step + self.p["COOLDOWN"]
                            st.sleeve_cooldown_until = (
                                step + self.p["COOLDOWN"]
                            )
            elif p["fill_step"] < step:
                pass  # rejected: no candle for the asset at its fill step
            else:
                keep.append(p)
        self.pending = keep

    def _pending_for(self, asset):
        return [p for p in self.pending if p["asset"] == asset]

    # -- decision ----------------------------------------------------------

    def decide(self, asset, t, o, h, l, c):
        step = t // STEP_MS
        if self.first_step is None:
            self.first_step = step
        st = self.assets[asset]
        self._settle(asset, step, o, c)
        self.latest[asset] = c

        # Price history and EMAs (integer fixed point on raw pBTC prices).
        st.closes.append(c)
        if st.ema_fast is None:
            st.ema_fast = c
            st.ema_slow = c
        else:
            st.ema_fast += (c - st.ema_fast) * 2 // (self.p["EMA_FAST"] + 1)
            st.ema_slow += (c - st.ema_slow) * 2 // (self.p["EMA_SLOW"] + 1)
        if st.qty > 0 and c > st.peak_close:
            st.peak_close = c

        equity = self._equity()
        if step != self.last_sample_step:
            self.equity_samples.append((step, equity))
            self.last_sample_step = step
            cutoff = step - self.p["GUARD_WINDOW"]
            self.equity_samples = [
                s for s in self.equity_samples if s[0] >= cutoff
            ]
        peak = max([equity] + [e for _, e in self.equity_samples])
        dd_num = peak - equity  # trailing drawdown, as a fraction of peak
        if dd_num * BPS > peak * self.p["HARD_DD_BPS"]:
            self.exit_all = True

        action = self._decide_asset(asset, step, st, equity, peak, dd_num)
        if action is None:
            return '{"action":"hold"}'
        side, pct, kind, mean = action
        if side == "buy":
            spend = equity * pct // 100
            waiting = sum(
                x["amount"] for x in self.pending if x["side"] == "buy"
            )
            if spend > self.btc - waiting:
                # The harness would reject this buy; issuing it would
                # desync the replica, so hold instead.
                return '{"action":"hold"}'
            self.pending.append(
                {"asset": asset, "side": "buy", "amount": spend,
                 "fill_step": step + 1, "kind": kind, "mean": mean}
            )
            return '{"action":"buy","pct":%d}' % pct
        # Sell: replicate the harness quantity so the replica stays exact.
        want = equity * pct // 100
        q = want * QTY_PER_UNIT // c
        held = st.qty - sum(
            p["amount"] for p in self.pending
            if p["asset"] == asset and p["side"] == "sell"
        )
        if q >= held:
            q = held
        self.pending.append(
            {"asset": asset, "side": "sell", "amount": q, "fill_step": step + 1}
        )
        return '{"action":"sell","pct":%d}' % pct

    def _decide_asset(self, asset, step, st, equity, peak, dd_num):
        p = self.p
        pend = self._pending_for(asset)

        if st.qty > 0:
            if any(x["side"] == "sell" for x in pend):
                return None
            if self.exit_all:
                return ("sell", 100, None, 0)
            held_steps = step - st.fill_step
            now = st.closes[-1]
            if st.sleeve:
                # Sleeve position: fast, tight exits only. The trend
                # engine's hysteresis (MIN_HOLD, wide trail) does not
                # apply -- a dip trade that does not recover quickly is
                # a false bounce and must be cheap.
                # Hand-off: a confirmed trend signal on this asset means
                # the recovery is becoming a trend; sell the sleeve
                # position so the trend engine can take over.
                if self._trend_signal(asset, st):
                    return ("sell", 100, None, 0)
                # Hard stop from the fill price.
                if st.entry_price > 0 and (
                    now * BPS <= st.entry_price * (BPS - p["SLEEVE_STOP_BPS"])
                ):
                    return ("sell", 100, None, 0)
                # Take-profit: bank the recovery at its target instead
                # of trailing its fade.
                if st.entry_price > 0 and (
                    now * BPS >= st.entry_price * (BPS + p["SLEEVE_TP_BPS"])
                ):
                    return ("sell", 100, None, 0)
                # Tight trailing stop.
                if st.peak_close > 0 and (
                    now * BPS <= st.peak_close * (BPS - p["SLEEVE_TRAIL_BPS"])
                ):
                    return ("sell", 100, None, 0)
                # Recovery to the entry mean: the dip trade has done its
                # job. If the close clears the mean by
                # SLEEVE_GRAD_MARGIN_BPS, the recovery has follow-through
                # and the position graduates (SLEEVE_GRADUATE 1): it is
                # then run by the graduated rules below. A first touch
                # inside the margin gets ONE grace step to prove
                # follow-through; a touch that stalls in the band or
                # falls back below the mean is sold (a bounce, banked or
                # cut). Without the grace step the exit fires one candle
                # before the follow-through becomes visible.
                if st.sleeve_mean > 0 and now >= st.sleeve_mean:
                    if p["SLEEVE_GRADUATE"] and (
                        now * BPS
                        >= st.sleeve_mean * (BPS + p["SLEEVE_GRAD_MARGIN_BPS"])
                    ):
                        st.sleeve = False
                        st.graduated = True
                    elif not st.sleeve_touch:
                        st.sleeve_touch = True
                        return None
                    else:
                        return ("sell", 100, None, 0)
                elif st.sleeve_touch:
                    # Fell back below the mean during the grace step: the
                    # bounce is still forming (a second dip), not a
                    # failed recovery. Do NOT sell into it -- clear the
                    # touch and let the sleeve's own trail / stop /
                    # max-hold govern. (Selling here locked in a loss
                    # in sub-window 1: the position then recovered
                    # +2.7% to the end of the window.)
                    st.sleeve_touch = False
                    if held_steps >= p["SLEEVE_MAX_HOLD"]:
                        return ("sell", 100, None, 0)
                    return None
                else:
                    if held_steps >= p["SLEEVE_MAX_HOLD"]:
                        return ("sell", 100, None, 0)
                    return None
            if st.graduated:
                # Graduated sleeve position: the dip became a trend. It
                # rides a trailing stop of SLEEVE_GRAD_TRAIL_BPS (much
                # tighter than the trend engine's own -- the score taxes
                # give-back from the peak as hard as gain) and the trend
                # max hold -- but NOT the trend reversal exit, whose
                # 14-step lookback reaches back to the pre-dip highs and
                # would shake the position out on the first higher low.
                # The sleeve's hard stop stays as a disaster backstop,
                # and a full trend signal still hands the asset over to
                # a fresh trend entry.
                if self._trend_signal(asset, st):
                    return ("sell", 100, None, 0)
                if st.entry_price > 0 and (
                    now * BPS <= st.entry_price * (BPS - p["SLEEVE_STOP_BPS"])
                ):
                    return ("sell", 100, None, 0)
                # The sleeve's take-profit survives graduation: a
                # recovered dip that reaches the target is banked, not
                # ridden back down.
                if st.entry_price > 0 and (
                    now * BPS >= st.entry_price * (BPS + p["SLEEVE_TP_BPS"])
                ):
                    return ("sell", 100, None, 0)
                if st.peak_close > 0 and (
                    now * BPS
                    <= st.peak_close * (BPS - p["SLEEVE_GRAD_TRAIL_BPS"])
                ):
                    return ("sell", 100, None, 0)
                if held_steps >= p["MAX_HOLD"]:
                    return ("sell", 100, None, 0)
                return None
            if held_steps < p["MIN_HOLD"]:
                return None
            # Trailing stop.
            if st.peak_close > 0 and (
                now * BPS <= st.peak_close * (BPS - p["TRAIL_BPS"])
            ):
                return ("sell", 100, None, 0)
            # Confirmed momentum reversal.
            lb = p["EXIT_LOOKBACK"]
            if len(st.closes) > lb:
                then = st.closes[-1 - lb]
                if now * BPS <= then * (BPS - p["EXIT_THR_BPS"]):
                    return ("sell", 100, None, 0)
            if held_steps >= p["MAX_HOLD"]:
                return ("sell", 100, None, 0)
            return None

        # Flat in this asset: consider an entry.
        if pend:
            return None
        if self.exit_all:
            return None
        if step - self.first_step >= 288 - p["END_GUARD"]:
            return None
        if dd_num * BPS > peak * p["GUARD_DD_BPS"]:
            return None
        if any(x["side"] == "buy" for x in self.pending):
            return None  # serialise entries: one pending buy at a time
        lb = p["LOOKBACK"]
        # Trend engine first: it has priority over the sleeve everywhere.
        if step >= st.cooldown_until and self._trend_signal(asset, st):
            return ("buy", p["ENTRY_PCT"], "trend", 0)
        # Range sleeve: only while the trend engine is completely flat
        # (no trend position, no trend buy pending, no live trend signal
        # on any asset) and this asset is out of its sleeve cooldown.
        # One sleeve position at a time, book-wide: the score taxes the
        # whole book's drawdown, and two simultaneous sleeve buys double
        # the entry-fee dip that caps every cold sub-window's score.
        if step >= st.sleeve_cooldown_until and not self._trend_active():
            if any(o.qty > 0 and o.sleeve for o in self.assets.values()):
                return None
            got = self._sleeve_signal(asset, st)
            if got is not None:
                return ("buy", p["SLEEVE_PCT"], "sleeve", got)
        return None

    def _trend_signal(self, asset, st):
        """The trend engine's five entry confirmations, as a pure
        predicate (no cooldown / serialisation / affordability)."""
        p = self.p
        lb = p["LOOKBACK"]
        if len(st.closes) <= 2 * lb:
            return False
        now = st.closes[-1]
        then = st.closes[-1 - lb]
        if now * BPS < then * (BPS + p["ENTRY_THR_BPS"]):
            return False
        # Dual-horizon confirmation: the longer lookback must agree, so a
        # single noisy spike in a flat market cannot trigger an entry.
        then2 = st.closes[-1 - 2 * lb]
        if now * BPS < then2 * (BPS + p["ENTRY_THR_BPS"]):
            return False
        if now * BPS > then2 * (BPS + p["OVEREXT_BPS"]):
            return False  # blow-off: too far, too fast -- do not chase
        if not (st.ema_fast > st.ema_slow and now > st.ema_slow):
            return False
        if now * BPS < st.ema_slow * (BPS + p["ENTRY_MARGIN_BPS"]):
            return False
        # Breadth with conviction: the move must be market-wide, with
        # every counted asset trending by at least the floor, not one
        # asset spiking while the others drift.
        lb2 = 2 * lb
        up = 0
        for other in self.assets.values():
            if (
                len(other.closes) > lb2
                and other.closes[-1] * BPS
                >= other.closes[-1 - lb2] * (BPS + p["BREADTH_FLOOR_BPS"])
                and other.closes[-1] > other.ema_slow
            ):
                up += 1
        return up >= p["BREADTH_MIN"]

    def _trend_active(self):
        """True while the trend engine owns the book: a trend position is
        open, a trend buy is waiting to fill, or a live trend signal
        exists on any asset. The sleeve trades only when this is False
        (a pure range regime)."""
        for x in self.pending:
            if x["side"] == "buy" and x.get("kind") == "trend":
                return True
        for name, o in self.assets.items():
            if o.qty > 0 and not o.sleeve:
                return True
            if self._trend_signal(name, o):
                return True
        return False

    def _sleeve_signal(self, asset, st):
        """Dip-recovery entry test. Returns the entry mean (the position's
        mean-touch target) if the sleeve may buy this asset now, else
        None. All conditions use closes already received."""
        p = self.p
        closes = st.closes
        n = len(closes)
        if n < p["SLEEVE_MIN_HIST"] or n < 3:
            return None
        now = closes[-1]
        # Reversal confirmation: an up-close whose low is already behind
        # it. The trough (lowest of the last 6 closes) must be at least
        # 2 steps old and the current close must have recovered at least
        # SLEEVE_RECOVER_BPS off it: a one-candle pause a few bps above
        # a still-fresh low is a falling asset resting, not a reversal.
        if now <= closes[-2]:
            return None
        recent = closes[-6:]
        trough = min(recent)
        last_trough_idx = max(i for i, v in enumerate(recent) if v == trough)
        if len(recent) - 1 - last_trough_idx < 2:
            return None  # the low is less than 2 steps old
        if now * BPS < trough * (BPS + p["SLEEVE_RECOVER_BPS"]):
            return None
        # Waterfall gate: how fast did price fall into this trough over
        # the 6 steps before it? Too fast is a repricing, not a dip.
        trough_pos = n - 1 - (len(recent) - 1 - last_trough_idx)
        ref_idx = trough_pos - 6
        if ref_idx >= 0:
            ref = closes[ref_idx]
            speed = (ref - trough) * BPS // ref // 6
            if speed > p["SLEEVE_FALL_BPS"]:
                return None
        # Stretch, measured at the trough of the last few closes: the
        # fall from the recent peak must be large enough to beat fees,
        # and the trough must sit genuinely below the short mean (a
        # one-candle spike peak does not fake a dip).
        peak_win = closes[-p["SLEEVE_PEAK_WIN"]:]
        peak = max(peak_win)
        if trough * BPS > peak * (BPS - p["SLEEVE_STRETCH_BPS"]):
            return None
        win = closes[-p["SLEEVE_WIN"]:]
        mean = sum(win) // len(win)
        if trough * BPS > mean * (BPS - p["SLEEVE_DEV_BPS"]):
            return None
        if now >= mean:
            return None  # already recovered: the trade is gone
        # Breakdown guard: a trough too far below the long mean is a
        # collapsing asset, not a range dip -- never catch it.
        long_win = closes[-p["SLEEVE_LONG_WIN"]:]
        long_mean = sum(long_win) // len(long_win)
        if trough * BPS < long_mean * (BPS - p["SLEEVE_BREAKDOWN_BPS"]):
            return None
        return mean


def main():
    strategy = Strategy()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        out.write(
            strategy.decide(
                msg["asset"],
                int(msg["t"]),
                int(msg["open"]),
                int(msg["high"]),
                int(msg["low"]),
                int(msg["close"]),
            )
            + "\n"
        )
        out.flush()


if __name__ == "__main__":
    main()
