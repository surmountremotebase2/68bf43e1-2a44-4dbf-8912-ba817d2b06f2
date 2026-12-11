import pandas as pd
import math

from surmount.base_class import Strategy, TargetAllocation
from surmount.logging import log



class TradingStrategy(Strategy):

    def __init__(self):

        self.base_weights = {
            "BND": 0.22,
            "IEF": 0.15,
            "BIL": 0.10,
            "SCHP": 0.10,
            "BNDX": 0.08,
            "SPLV": 0.10,
            "VTI": 0.10,
            "VXUS": 0.05,
            "GLD": 0.10,
        }


        # Rotation parameters
        self.ROTATION_ASSETS = ["QQQ", "GLD", "BIL"]

        self.RATIO_FAST_EMA = 5
        self.RATIO_SLOW_SMA = 50
        self.TREND_SMA = 300

        # Volatility sizing parameters
        self.VOL_LOOKBACK = 64
        self.VOL_ANNUALIZATION = 252

        self.TARGET_VOL_CONTRIBUTION = 0.08
        self.MIN_VOL_FLOOR = 0.05
        self.MAX_TILT_WEIGHT = 0.40

        self.tickers = list(dict.fromkeys(
            list(self.base_weights.keys()) + self.ROTATION_ASSETS
        ))
        self.data_list = []

    @property
    def assets(self):
        return self.tickers

    @property
    def interval(self):
        return "1day"

    @property
    def data(self):
        return self.data_list

    def _base_allocation(self):
        return dict(self.base_weights)

    def _extract_prices(self, ohlcv):

        records = []

        for bar in ohlcv:
            row = {}

            for ticker in self.ROTATION_ASSETS:
                try:
                    price = float(bar[ticker]["close"])

                    if not math.isfinite(price) or price <= 0:
                        row[ticker] = float("nan")
                    else:
                        row[ticker] = price

                except (KeyError, TypeError, ValueError):
                    row[ticker] = float("nan")

            records.append(row)

        if not records:
            return None

        prices = pd.DataFrame(records)
        prices = prices.replace(
            [float("inf"), float("-inf")], float("nan")
        )

        # All three rotation assets must have aligned observations.
        prices = prices.dropna()

        return prices

    def _select_rotation_asset(self, prices):

        qqq = prices["QQQ"]
        gld = prices["GLD"]

        # Relative strength ratio
        ratio = qqq / gld

        # Trend and relative momentum indicators
        qqq_sma300 = qqq.rolling(
            window=self.TREND_SMA
        ).mean()

        gld_sma300 = gld.rolling(
            window=self.TREND_SMA
        ).mean()

        ratio_sma50 = ratio.rolling(
            window=self.RATIO_SLOW_SMA
        ).mean()

        ratio_ema5 = ratio.ewm(
            span=self.RATIO_FAST_EMA,
            adjust=False,
            min_periods=self.RATIO_FAST_EMA
        ).mean()

        # Latest completed observation
        qqq_last = qqq.iloc[-1]
        gld_last = gld.iloc[-1]

        qqq_trend = qqq_sma300.iloc[-1]
        gld_trend = gld_sma300.iloc[-1]

        ratio_fast = ratio_ema5.iloc[-1]
        ratio_slow = ratio_sma50.iloc[-1]

        values = [
            qqq_trend,
            gld_trend,
            ratio_fast,
            ratio_slow
        ]

        if not all(math.isfinite(float(x)) for x in values):
            return "BIL"

        # Original dual-condition rotation logic
        if (
            ratio_fast > ratio_slow
            and qqq_last > qqq_trend
        ):
            return "QQQ"

        elif (
            ratio_fast < ratio_slow
            and gld_last > gld_trend
        ):
            return "GLD"

        return "BIL"

    def _realized_volatility(self, prices, ticker):

        # 64 daily returns require at least 65 closing prices.
        close = prices[ticker].astype(float)

        returns = close.pct_change().dropna().tail(
            self.VOL_LOOKBACK
        )

        if len(returns) < self.VOL_LOOKBACK:
            return None

        volatility = (
            returns.std(ddof=1)
            * math.sqrt(self.VOL_ANNUALIZATION)
        )

        if not math.isfinite(float(volatility)):
            return None

        return float(volatility)

    def _calculate_tilt_weight(self, realized_vol):

        if realized_vol is None:
            return 0.0

        adjusted_vol = max(
            realized_vol,
            self.MIN_VOL_FLOOR
        )

        tilt = (
            self.TARGET_VOL_CONTRIBUTION / adjusted_vol
        )

        return min(
            self.MAX_TILT_WEIGHT,
            max(0.0, tilt)
        )

    def _combine_allocations(self, selected_asset, tilt):

        base = self._base_allocation()

        # Reduce all strategic allocations proportionally.
        final = {
            ticker: weight * (1.0 - tilt)
            for ticker, weight in base.items()
        }

        # Add the tactical overlay to the selected ETF.
        final[selected_asset] = (
            final.get(selected_asset, 0.0) + tilt
        )

        # Include all strategy assets in the output.
        for ticker in self.ROTATION_ASSETS:
            final.setdefault(ticker, 0.0)

        return final

    def run(self, data):

        ohlcv = data.get("ohlcv", [])

        # Keep the strategic portfolio invested during warm-up.
        if len(ohlcv) < self.TREND_SMA:
            return TargetAllocation(
                self._base_allocation()
            )

        prices = self._extract_prices(ohlcv)

        if prices is None or len(prices) < self.TREND_SMA:
            return TargetAllocation(
                self._base_allocation()
            )

        # Determine tactical rotation.
        selected_asset = self._select_rotation_asset(prices)

        # Calculate volatility of the selected ETF.
        realized_vol = self._realized_volatility(
            prices,
            selected_asset
        )

        if realized_vol is None:
            log(
                "Invalid volatility calculation. "
                "Returning strategic allocation."
            )

            return TargetAllocation(
                self._base_allocation()
            )

        # Calculate volatility-adjusted tactical weight.
        tilt = self._calculate_tilt_weight(realized_vol)

        # Combine strategic and tactical allocations.
        final_allocation = self._combine_allocations(
            selected_asset,
            tilt
        )

        log(
            f"Rotation: {selected_asset} | "
            f"Realized Volatility (64d): {realized_vol:.2%} | "
            f"Tactical Tilt: {tilt:.2%} | "
            f"Final Allocation: {final_allocation}"
        )

        return TargetAllocation(final_allocation)