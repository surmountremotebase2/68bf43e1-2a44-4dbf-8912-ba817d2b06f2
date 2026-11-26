import numpy as np
import pandas as pd
from surmount.base_class import Strategy, TargetAllocation
from surmount.technical_indicators import VWAP
from surmount.logging import log


class TradingStrategy(Strategy):
    """
    Weekly Volatility-Targeted ETF Momentum/Trend Strategy.

    Logic:
    1. Rebalances once a week (every 5 trading days on a 1-day interval).
    2. Filters out any ETF trading below its 210-day VWAP.
    3. Sizes the remaining active basket using inverse-volatility weighting
       and scales total exposure to target an annualized portfolio volatility of 5%.
    4. Caps total allocation at 1.0 (unlevered, remaining weight stays in cash)
       and ensures the sum of allocations is strictly between 0 and 1.
    """

    def __init__(self):
        # Deduplicate tickers while preserving order ("RSP" appeared twice in the prompt list)
        raw_tickers = [
            "VT",
            "RSP",
            "AGGH",
            "VCRB",
            "DBC",
            "BIL",
            "GLD",
            "EEMS",
            "XSVM",
            "RSP",
            "SMH",
            "XLV",
            "XLK",
        ]
        self.tickers = list(dict.fromkeys(raw_tickers))

        # Strategy parameters
        self.vwap_length = 210
        self.vol_lookback = 60          # ~3 months of daily returns for realized vol estimation
        self.target_annual_vol = 0.05   # 5% annualized target volatility
        self.rebalance_days = 5         # Weekly rebalance (every 5 trading bars)

        # State tracking for weekly rebalancing
        self._last_rebalance_date = None
        self._bars_since_rebalance = 0
        self._current_allocations = {ticker: 0.0 for ticker in self.tickers}

    @property
    def assets(self):
        """Defines the universe of ETFs traded by the strategy."""
        return self.tickers

    @property
    def interval(self):
        """Uses daily bars so 210 periods correspond to 210 trading days."""
        return "1day"

    @property
    def data(self):
        """No external fundamental/alternative data required beyond OHLCV."""
        return []

    def _should_rebalance(self, ohlcv_data):
        """
        Determines whether a weekly rebalance should occur on the current bar.
        Uses timestamps if available (rebalancing on the first trading day of a new ISO week),
        falling back to a 5-bar counter.
        """
        if not ohlcv_data:
            return False

        latest_bar = ohlcv_data[-1]
        # Extract date string from any available ticker record in the latest bar
        sample_date = None
        for ticker in self.tickers:
            if ticker in latest_bar and "date" in latest_bar[ticker]:
                sample_date = latest_bar[ticker]["date"]
                break

        if sample_date is not None:
            try:
                current_dt = pd.to_datetime(sample_date)
                if self._last_rebalance_date is None:
                    self._last_rebalance_date = current_dt
                    return True

                # Trigger rebalance when entering a new calendar week
                current_week = (current_dt.isocalendar().year, current_dt.isocalendar().week)
                last_week = (
                    self._last_rebalance_date.isocalendar().year,
                    self._last_rebalance_date.isocalendar().week,
                )
                if current_week != last_week:
                    self._last_rebalance_date = current_dt
                    return True
                return False
            except Exception:
                pass

        # Fallback: rebalance every 5 trading days
        if self._bars_since_rebalance == 0 or self._bars_since_rebalance >= self.rebalance_days:
            self._bars_since_rebalance = 1
            return True

        self._bars_since_rebalance += 1
        return False

    def run(self, data):
        """
        Executes the strategy on each time step and returns a TargetAllocation object.
        """
        ohlcv = data.get("ohlcv", [])

        # Guard against empty or insufficient history for 210-day VWAP
        if not ohlcv or len(ohlcv) < self.vwap_length:
            log(f"Insufficient OHLCV history ({len(ohlcv)}/{self.vwap_length} bars). Holding cash.")
            return TargetAllocation({ticker: 0.0 for ticker in self.tickers})

        # Hold existing target weights between weekly rebalances
        if not self._should_rebalance(ohlcv):
            return TargetAllocation(self._current_allocations)

        active_etfs = []
        close_series_map = {}

        # Step 1: Filter ETFs that are at or above their 210-day VWAP
        for ticker in self.tickers:
            # Verify latest bar has valid price data for this ticker
            if ticker not in ohlcv[-1] or ohlcv[-1][ticker].get("close") is None:
                continue

            current_close = float(ohlcv[-1][ticker]["close"])
            vwap_values = VWAP(ticker, ohlcv, length=self.vwap_length)

            if not vwap_values or vwap_values[-1] is None or np.isnan(vwap_values[-1]):
                log(f"Skipping {ticker}: 210-day VWAP unavailable.")
                continue

            latest_vwap = float(vwap_values[-1])

            # Keep only ETFs trading above their 210-day VWAP
            if current_close > latest_vwap:
                # Extract historical closes for covariance/volatility estimation
                closes = [
                    bar[ticker]["close"]
                    for bar in ohlcv[-(self.vol_lookback + 1) :]
                    if ticker in bar and bar[ticker].get("close") is not None
                ]
                if len(closes) >= 20:
                    active_etfs.append(ticker)
                    close_series_map[ticker] = pd.Series(closes, dtype=float)
            else:
                log(f"Removed {ticker}: close ({current_close:.2f}) < 210d VWAP ({latest_vwap:.2f}).")

        # If no ETF passes the 210-day VWAP filter, allocate 100% to cash (0 weights)
        if not active_etfs:
            log("No ETFs above 210-day VWAP. Moving 100% to cash.")
            self._current_allocations = {ticker: 0.0 for ticker in self.tickers}
            return TargetAllocation(self._current_allocations)

        # Step 2: Estimate realized volatility and portfolio covariance
        returns_df = pd.DataFrame(close_series_map).pct_change().dropna()

        if returns_df.empty or len(returns_df) < 10:
            log("Insufficient return observations for volatility calculation. Holding cash.")
            self._current_allocations = {ticker: 0.0 for ticker in self.tickers}
            return TargetAllocation(self._current_allocations)

        # Annualized asset volatilities (252 trading days/year)
        asset_vols = returns_df.std() * np.sqrt(252)
        # Replace zero or near-zero volatilities (e.g., BIL) with a small floor to prevent division by zero
        asset_vols = asset_vols.replace(0.0, np.nan).fillna(0.005).clip(lower=0.005)

        # Inverse-volatility initial weights across the active basket
        inv_vols = 1.0 / asset_vols
        base_weights = inv_vols / inv_vols.sum()

        # Annualized covariance matrix of active ETFs to account for cross-asset correlation
        cov_matrix = returns_df.cov() * 252
        w_vec = base_weights.reindex(cov_matrix.columns).fillna(0.0).values
        portfolio_variance = float(np.dot(w_vec.T, np.dot(cov_matrix.values, w_vec)))
        portfolio_vol = np.sqrt(max(portfolio_variance, 1e-8))

        # Step 3: Scale basket exposure to hit the 5% annualized volatility target
        vol_scalar = self.target_annual_vol / portfolio_vol

        # Cap leverage at 1.0 so total allocation stays within [0, 1]
        vol_scalar = min(vol_scalar, 1.0)

        new_allocations = {ticker: 0.0 for ticker in self.tickers}
        for ticker in active_etfs:
            weight = float(base_weights.get(ticker, 0.0) * vol_scalar)
            new_allocations[ticker] = max(0.0, round(weight, 6))

        # Safety normalization check to guarantee sum is strictly <= 1.0
        total_weight = sum(new_allocations.values())
        if total_weight > 1.0:
            for ticker in new_allocations:
                new_allocations[ticker] = round(new_allocations[ticker] / total_weight, 6)

        self._current_allocations = new_allocations
        log(
            f"Weekly rebalance complete | Active ETFs: {len(active_etfs)}/{len(self.tickers)} | "
            f"Est. Basket Vol: {portfolio_vol:.2%} | Scalar: {vol_scalar:.2f} | "
            f"Total Invested: {sum(self._current_allocations.values()):.2%}"
        )

        return TargetAllocation(self._current_allocations)