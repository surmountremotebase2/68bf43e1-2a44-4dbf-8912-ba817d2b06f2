import math
import pandas as pd

from surmount.base_class import Strategy, TargetAllocation


class TradingStrategy(Strategy):

    def __init__(self):

        # --------------------------------------------------
        # Strategic allocation: defensive portfolio
        # --------------------------------------------------

        self.base_weights = {
            "BIL": 0.30,
            "SHY": 0.20,
            "IEF": 0.10,
            "BND": 0.10,
            "GLD": 0.10,
            "SPLV": 0.10,
            "VTI": 0.05,
            "VXUS": 0.05,
        }

        # --------------------------------------------------
        # Tactical rotation
        # --------------------------------------------------

        self.ROTATION_ASSETS = ["QQQ", "GLD", "BIL"]

        self.RATIO_FAST_EMA = 10
        self.RATIO_SLOW_SMA = 100
        self.TREND_SMA = 200
        self.SIGNAL_CONFIRMATION = 5

        # --------------------------------------------------
        # Tactical volatility sizing
        # --------------------------------------------------

        self.TILT_VOL_LOOKBACK = 126
        self.VOL_ANNUALIZATION = 252

        self.TARGET_TILT_VOL = 0.035
        self.MIN_TILT_VOL = 0.10
        self.MAX_TILT_WEIGHT = 0.15
        self.TILT_STEP = 0.05

        # --------------------------------------------------
        # Portfolio-level volatility control
        # --------------------------------------------------

        self.PORTFOLIO_VOL_LOOKBACK = 126
        self.TARGET_PORTFOLIO_VOL = 0.05
        self.RISK_SCALE_STEP = 0.05

        # --------------------------------------------------
        # Data configuration
        # --------------------------------------------------

        self.tickers = list(dict.fromkeys(
            list(self.base_weights.keys())
            + self.ROTATION_ASSETS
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

    # ======================================================
    # PRICE EXTRACTION
    # ======================================================

    def _extract_prices(self, ohlcv):

        records = []

        for bar in ohlcv:

            row = {}

            for ticker in self.tickers:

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
            [float("inf"), float("-inf")],
            float("nan")
        )

        return prices

    # ======================================================
    # ROTATION SIGNAL
    # ======================================================

    def _select_rotation_asset(self, prices):

        signal_prices = prices[["QQQ", "GLD"]].dropna()

        if len(signal_prices) < self.TREND_SMA:
            return "BIL"

        qqq = signal_prices["QQQ"]
        gld = signal_prices["GLD"]

        ratio = qqq / gld

        qqq_sma = qqq.rolling(
            window=self.TREND_SMA
        ).mean()

        gld_sma = gld.rolling(
            window=self.TREND_SMA
        ).mean()

        ratio_sma = ratio.rolling(
            window=self.RATIO_SLOW_SMA
        ).mean()

        ratio_ema = ratio.ewm(
            span=self.RATIO_FAST_EMA,
            adjust=False,
            min_periods=self.RATIO_FAST_EMA
        ).mean()

        if len(ratio) < self.SIGNAL_CONFIRMATION:
            return "BIL"

        # Require persistent relative-strength confirmation.
        qqq_confirmation = (
            ratio_ema.tail(self.SIGNAL_CONFIRMATION)
            >
            ratio_sma.tail(self.SIGNAL_CONFIRMATION)
        ).all()

        gld_confirmation = (
            ratio_ema.tail(self.SIGNAL_CONFIRMATION)
            <
            ratio_sma.tail(self.SIGNAL_CONFIRMATION)
        ).all()

        qqq_last = qqq.iloc[-1]
        gld_last = gld.iloc[-1]

        qqq_trend = qqq_sma.iloc[-1]
        gld_trend = gld_sma.iloc[-1]

        values = [
            qqq_last,
            gld_last,
            qqq_trend,
            gld_trend,
            ratio_ema.iloc[-1],
            ratio_sma.iloc[-1],
        ]

        if not all(
            math.isfinite(float(x))
            for x in values
        ):
            return "BIL"

        if qqq_confirmation and qqq_last > qqq_trend:
            return "QQQ"

        if gld_confirmation and gld_last > gld_trend:
            return "GLD"

        return "BIL"

    # ======================================================
    # TACTICAL VOLATILITY
    # ======================================================

    def _realized_volatility(self, prices, ticker):

        close = prices[ticker].dropna().astype(float)

        returns = close.pct_change().dropna().tail(
            self.TILT_VOL_LOOKBACK
        )

        if len(returns) < self.TILT_VOL_LOOKBACK:
            return None

        volatility = (
            returns.std(ddof=1)
            * math.sqrt(self.VOL_ANNUALIZATION)
        )

        if not math.isfinite(float(volatility)):
            return None

        return float(volatility)

    def _calculate_tilt_weight(self, selected_asset, prices):

        # BIL is the defensive rotation outcome.
        if selected_asset == "BIL":
            return self.MAX_TILT_WEIGHT

        realized_vol = self._realized_volatility(
            prices,
            selected_asset
        )

        if realized_vol is None:
            return 0.0

        # Avoid allocating to an exceptionally volatile asset.
        if realized_vol >= 0.60:
            return 0.0

        adjusted_vol = max(
            realized_vol,
            self.MIN_TILT_VOL
        )

        raw_weight = (
            self.TARGET_TILT_VOL / adjusted_vol
        )

        # Discretise the allocation to reduce daily turnover.
        weight = (
            round(raw_weight / self.TILT_STEP)
            * self.TILT_STEP
        )

        return min(
            self.MAX_TILT_WEIGHT,
            max(0.0, weight)
        )

    # ======================================================
    # COMBINE STRATEGIC AND TACTICAL ALLOCATIONS
    # ======================================================

    def _combine_allocations(self, selected_asset, tilt):

        final = {
            ticker: weight * (1.0 - tilt)
            for ticker, weight in self.base_weights.items()
        }

        final[selected_asset] = (
            final.get(selected_asset, 0.0) + tilt
        )

        for ticker in self.ROTATION_ASSETS:
            final.setdefault(ticker, 0.0)

        return final

    # ======================================================
    # PORTFOLIO-LEVEL VOLATILITY CONTROL
    # ======================================================

    def _portfolio_volatility(self, returns, weights, scale):

        # All non-BIL positions are scaled proportionally.
        risk_return = 0.0
        risk_weight = 0.0

        for ticker, weight in weights.items():

            if ticker == "BIL":
                continue

            risk_weight += weight

            risk_return += (
                weight * returns[ticker]
            )

        # BIL receives the residual allocation.
        bil_weight = 1.0 - (scale * risk_weight)

        portfolio_returns = (
            scale * risk_return
            + bil_weight * returns["BIL"]
        )

        return float(
            portfolio_returns.std(ddof=1)
            * math.sqrt(self.VOL_ANNUALIZATION)
        )

    def _apply_portfolio_volatility_control(
        self,
        prices,
        weights
    ):

        required_assets = list(weights.keys())

        if "BIL" not in required_assets:
            return weights

        # Calculate aligned returns across the complete portfolio.
        returns = (
            prices[required_assets]
            .astype(float)
            .pct_change()
            .replace(
                [float("inf"), float("-inf")],
                float("nan")
            )
            .dropna()
            .tail(self.PORTFOLIO_VOL_LOOKBACK)
        )

        if len(returns) < self.PORTFOLIO_VOL_LOOKBACK:
            return weights

        # First test the unscaled portfolio.
        current_vol = self._portfolio_volatility(
            returns,
            weights,
            1.0
        )

        if not math.isfinite(current_vol):
            return weights

        # No additional de-risking required.
        if current_vol <= self.TARGET_PORTFOLIO_VOL:
            return weights

        # Test the 100% BIL portfolio.
        cash_vol = self._portfolio_volatility(
            returns,
            weights,
            0.0
        )

        if cash_vol > self.TARGET_PORTFOLIO_VOL:
            return {
                ticker: (1.0 if ticker == "BIL" else 0.0)
                for ticker in weights
            }

        # Find the maximum risk exposure consistent
        # with the estimated portfolio volatility target.
        low = 0.0
        high = 1.0

        for _ in range(25):

            mid = (low + high) / 2.0

            estimated_vol = self._portfolio_volatility(
                returns,
                weights,
                mid
            )

            if estimated_vol <= self.TARGET_PORTFOLIO_VOL:
                low = mid
            else:
                high = mid

        # Round down to reduce unnecessary allocation changes.
        scale = (
            math.floor(
                (low + 1e-12) / self.RISK_SCALE_STEP
            )
            * self.RISK_SCALE_STEP
        )

        scale = max(0.0, min(1.0, scale))

        adjusted = {}

        for ticker, weight in weights.items():

            if ticker == "BIL":
                continue

            adjusted[ticker] = weight * scale

        adjusted["BIL"] = (
            1.0 - sum(adjusted.values())
        )

        return adjusted

    # ======================================================
    # MAIN STRATEGY
    # ======================================================

    def run(self, data):

        ohlcv = data.get("ohlcv", [])

        # Preserve the strategic allocation during warm-up.
        if len(ohlcv) < self.TREND_SMA:
            return TargetAllocation(
                self._base_allocation()
            )

        prices = self._extract_prices(ohlcv)

        if prices is None:
            return TargetAllocation(
                self._base_allocation()
            )

        signal_prices = prices[["QQQ", "GLD"]].dropna()

        if len(signal_prices) < self.TREND_SMA:
            return TargetAllocation(
                self._base_allocation()
            )

        # Select the tactical rotation asset.
        selected_asset = self._select_rotation_asset(
            prices
        )

        # Calculate tactical allocation.
        tilt = self._calculate_tilt_weight(
            selected_asset,
            prices
        )

        # Combine strategic and tactical allocations.
        allocation = self._combine_allocations(
            selected_asset,
            tilt
        )

        # Apply portfolio-level risk control.
        allocation = self._apply_portfolio_volatility_control(
            prices,
            allocation
        )

        # Final normalisation and safety check.
        total_weight = sum(allocation.values())

        if (
            not math.isfinite(total_weight)
            or total_weight <= 0
        ):
            return TargetAllocation(
                self._base_allocation()
            )

        allocation = {
            ticker: max(0.0, weight / total_weight)
            for ticker, weight in allocation.items()
        }

        return TargetAllocation(allocation)

    def _base_allocation(self):
        return dict(self.base_weights)