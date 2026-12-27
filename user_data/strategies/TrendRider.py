"""
TrendRider: hold the coin while it is in a daily uptrend, sit in USDT otherwise.

Rule:
- Enter when the last daily close is above its `sma_period`-day simple moving average.
- Exit when the last daily close falls below it.
- A hard stop-loss, kept on the exchange, caps the damage from a crash between daily closes.

Why this and not scalping: research/signal_study.py shows that common 5m-1h entry
signals on BTC/ETH have no edge large enough to cover Binance's 0.2% round-trip fee.
research/trend_study.py shows this daily rule beat buy-and-hold on both pairs, with
smaller drawdowns, in 2024-25 and on unseen 2026 data. Neighbouring SMA lengths
(20, 100) were also profitable, so the result does not hinge on one lucky setting.

It trades rarely (a few times per month per pair) and spends roughly half the time in cash.

Position size: each coin gets a fixed slice of the strategy's capital. Slices come from
"pair_weights" in the strategy's config file (e.g. BTC 25%, ETH 15%); coins not listed
there share the remainder equally. Without "pair_weights", capital is split evenly.

Loss limits, both set in the strategy's config file (research/drawdown_limit_study.py):
- "trade_share": the part of the capital that is traded at all, e.g. 0.5; the rest stays in USDT.
- "pause_at_drop": e.g. 0.20 stops new buys once the account is 20% below its peak, until BTC
  closes above its 200-day average again. The peak then restarts from the current balance.
  Open positions keep their normal exits, so the account can still fall further than this.
Checked once a day on completed daily candles, and remembered across restarts.
"""

import json
import logging
from datetime import date, datetime, timedelta

import talib.abstract as ta
from pandas import DataFrame, to_timedelta

from freqtrade.enums import RunMode
from freqtrade.persistence import Trade
from freqtrade.persistence.key_value_store import KeyValueStore
from freqtrade.strategy import IntParameter, IStrategy, informative


logger = logging.getLogger(__name__)


class TrendRider(IStrategy):
    INTERFACE_VERSION = 3
    can_short = False
    # Checked hourly so unfilled orders are retried quickly; signals only change at the daily close.
    timeframe = "1h"
    # 1d SMA needs `sma_period` days of history: 1300 hours covers up to ~54 days.
    startup_candle_count = 1300
    process_only_new_candles = True

    minimal_roi = {"0": 100}
    # Disaster stop only. The daily trend exit normally fires long before this.
    stoploss = -0.15
    trailing_stop = False
    use_exit_signal = True
    exit_profit_only = False

    order_types = {
        "entry": "limit",
        "exit": "limit",
        "stoploss": "market",
        # Keeps a stop order on Binance so positions stay protected if this PC goes offline.
        "stoploss_on_exchange": True,
        "stoploss_on_exchange_interval": 60,
    }
    order_time_in_force = {"entry": "GTC", "exit": "GTC"}

    sma_period = IntParameter(20, 100, default=50, space="buy", optimize=False)

    # Buying resumes after a pause when this coin closes above its long-term average.
    market_pair = "BTC/USDT"
    market_sma_days = 200
    # Row in the bot's own trade database, so paper and live bots never share a peak.
    limit_state_key = "trendrider_loss_limit"

    @property
    def protections(self):
        # After a stop-loss, wait a day before buying the same pair again.
        return [{"method": "CooldownPeriod", "stop_duration_candles": 24}]

    def informative_pairs(self):
        return [(self.market_pair, "1d")]

    @informative("1d")
    def populate_indicators_1d(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["sma"] = ta.SMA(dataframe, timeperiod=self.sma_period.value)
        return dataframe

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[
            (dataframe["close_1d"] > dataframe["sma_1d"]) & (dataframe["volume"] > 0),
            ["enter_long", "enter_tag"],
        ] = (1, "daily_uptrend")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe["close_1d"] < dataframe["sma_1d"], ["exit_long", "exit_tag"]] = (
            1,
            "daily_downtrend",
        )
        return dataframe

    def custom_stake_amount(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_stake: float,
        min_stake: float | None,
        max_stake: float,
        leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        blocked = self._buying_blocked(current_time)
        if blocked:
            # The reason shows up in the dashboard's lock list. Once today's check is done nothing
            # changes before midnight UTC; until then, look again at the next hourly candle.
            until = current_time
            if self._limit.get("day") == (current_time - timedelta(days=1)).date().isoformat():
                until = current_time.replace(hour=23, minute=59, second=0, microsecond=0)
            self.lock_pair(pair, until, blocked)
            return 0
        weights: dict[str, float] = self.config.get("pair_weights") or {}
        if weights:
            others = [p for p in self.config["exchange"]["pair_whitelist"] if p not in weights]
            remaining = max(0.0, 1.0 - sum(weights.values()))
            weight = weights.get(pair, remaining / len(others) if others else 0.0)
            # Total capital at cost: open positions plus free balance (honours available_capital).
            stake = self.wallets.get_total_stake_amount() * weight
        else:
            stake = proposed_stake  # An equal slice per slot.
        stake = min(stake * self.config.get("trade_share", 1.0), max_stake)
        # Freqtrade tops small stakes up by at most 30%. Below that the trade is impossible, so
        # pause the pair until the next candle instead of re-checking (and logging) every loop.
        if min_stake and stake * 1.3 < min_stake:
            reason = f"slice {stake:.2f} USDT < Binance minimum {min_stake:.2f} USDT"
            # Freqtrade rounds the lock end up to the next candle, i.e. the next hour.
            self.lock_pair(pair, current_time, reason)
            if pair not in self._too_small_logged:
                self._too_small_logged.add(pair)
                logger.info(
                    f"{pair}: buy signal skipped, {reason}. Raise available_capital "
                    f"or remove small coins to trade it."
                )
            return 0
        self._too_small_logged.discard(pair)
        return stake

    def bot_start(self, **kwargs) -> None:
        self._too_small_logged: set[str] = set()
        share = self.config.get("trade_share", 1.0)
        if not 0 < share <= 1:
            raise ValueError(f"trade_share must be above 0 and at most 1, not {share}")
        drop = self.config.get("pause_at_drop")
        if drop is not None and not 0 < drop < 1:
            raise ValueError(f"pause_at_drop must be between 0 and 1 (0.20 = 20%), not {drop}")
        # day: last completed day checked; peak: highest account value; capital: the
        # available_capital the peak belongs to; paused: date the pause started, or None.
        self._limit: dict = {}
        if drop is not None and self._has_database:
            self._limit = json.loads(KeyValueStore.get_string_value(self.limit_state_key) or "{}")
            if self._limit.get("paused"):
                logger.warning(f"New buys are still paused since {self._limit['paused']}.")

    @property
    def _has_database(self) -> bool:
        return self.dp.runmode in (RunMode.LIVE, RunMode.DRY_RUN)

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        if self.config.get("pause_at_drop") is None:
            return
        yesterday = (current_time - timedelta(days=1)).date()
        if self._limit.get("day") == yesterday.isoformat():
            return
        market = self._completed_candles(self.market_pair, "1d", current_time)
        if market.empty or market["date"].iloc[-1].date() != yesterday:
            return  # The exchange has not published yesterday's candle yet; try again next loop.
        average = market["close"].tail(self.market_sma_days).mean()
        market_up = len(market) >= self.market_sma_days and market["close"].iloc[-1] > average
        self._update_loss_limit(yesterday, self._account_value(current_time), bool(market_up))

    def _update_loss_limit(self, day: date, value: float, market_up: bool) -> None:
        drop = self.config["pause_at_drop"]
        capital = self.config.get("available_capital", 0)
        old = self._limit
        # Changing available_capital is not a profit or a loss, so the peak moves with it.
        peak = old["peak"] + capital - old["capital"] if old else max(capital, value)
        peak = max(peak, value)
        paused = old.get("paused")
        message = None
        if paused and market_up:
            paused, peak = None, value
            message = (
                f"Buying again: BTC closed above its {self.market_sma_days}-day average on {day}. "
                f"The peak restarts at {value:.2f} USDT."
            )
        elif not paused and value <= peak * (1 - drop):
            paused = day.isoformat()
            message = (
                f"New buys paused on {day}: the account is at {value:.2f} USDT, {1 - value / peak:.0%} below "
                f"its peak of {peak:.2f}. They resume when BTC closes above its "
                f"{self.market_sma_days}-day average. Open positions keep their normal exits."
            )
        state = {"day": day.isoformat(), "peak": peak, "capital": capital, "paused": paused}
        if self._has_database:
            KeyValueStore.store_value(self.limit_state_key, json.dumps(state))
        self._limit = state
        if message:
            logger.warning(message)
            self.dp.send_msg(message, always_send=True)

    def _buying_blocked(self, current_time: datetime) -> str | None:
        """The reason new buys are blocked right now, or None."""
        if self.config.get("pause_at_drop") is None:
            return None
        if self._limit.get("paused"):
            return f"loss limit: buys paused since {self._limit['paused']}"
        # Just after midnight the last check is two days back until the new candle arrives.
        # Anything older means the check keeps failing, and then buying is not safe.
        oldest = (current_time - timedelta(days=2)).date().isoformat()
        if self._limit.get("day", "") < oldest:
            return "loss limit: could not check the account today"
        return None

    def _account_value(self, current_time: datetime) -> float:
        """Capital plus closed profit plus the open positions' profit at the latest price."""
        value = self.wallets.get_total_stake_amount()
        for trade in Trade.get_open_trades():
            candles = self._completed_candles(trade.pair, self.timeframe, current_time)
            value += trade.calc_profit(candles["close"].iloc[-1])
        return value

    def _completed_candles(self, pair: str, timeframe: str, current_time: datetime) -> DataFrame:
        if self._has_database:
            candles = self.dp.get_pair_dataframe(pair, timeframe)
        else:
            # In a backtest, get_pair_dataframe lags one step behind here (and shows the future
            # on the first step), so take the full history and cut it below.
            candles = self.dp.historic_ohlcv(pair, timeframe)
        if candles.empty:
            return candles
        return candles.loc[candles["date"] + to_timedelta(timeframe) <= current_time]
