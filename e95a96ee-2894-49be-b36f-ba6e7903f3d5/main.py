import math

from surmount.base_class import Strategy, TargetAllocation


class TradingStrategy(Strategy):
    """
    Weekly Volatility Targeting with 210-Day VWAP Filter

    Universe:
        VWCE, SXR8, AGGH, IEAC, IB01, SGLN, EIMI,
        WRLD, RSP, SMH, XLV, XLK

    Method:
        1. Rebalance every 5 trading sessions.
        2. Exclude ETFs trading below their 210-day VWAP.
        3. Equally weight the remaining ETFs.
        4. Estimate annualized portfolio volatility using
           the trailing 63 daily portfolio returns.
        5. Scale exposure to target 5% annualized volatility.
        6. Cap total allocation at 100% (no leverage).
        7. Return the same target allocation between rebalances.
    """

    def __init__(self):
        self.tickers = [
            "VWCE",
            "SXR8",
            "AGGH",
            "IEAC",
            "IB01",
            "SGLN",
            "EIMI",
            "WRLD",
            "RSP",
            "SMH",
            "XLV",
            "XLK",
        ]

        self.vwap_period = 210
        self.volatility_lookback = 63
        self.rebalance_period = 5

        self.target_volatility = 0.05
        self.annualization_factor = math.sqrt(252)

    @property
    def assets(self):
        return self.tickers

    @property
    def interval(self):
        return "1day"

    @property
    def data(self):
        return []

    def _get_vwap(self, ohlcv, ticker, end_index):
        """
        Calculate rolling 210-session VWAP using typical price:
            (High + Low + Close) / 3

        VWAP = Sum(Typical Price * Volume) / Sum(Volume)
        """

        start_index = end_index - self.vwap_period + 1

        if start_index < 0:
            return None

        price_volume_sum = 0.0
        volume_sum = 0.0

        try:
            for i in range(start_index, end_index + 1):
                bar = ohlcv[i][ticker]

                high = float(bar["high"])
                low = float(bar["low"])
                close = float(bar["close"])
                volume = float(bar["volume"])

                if not all(
                    math.isfinite(x)
                    for x in [high, low, close, volume]
                ):
                    return None

                if high <= 0 or low <= 0 or close <= 0 or volume <= 0:
                    return None

                typical_price = (high + low + close) / 3.0

                price_volume_sum += typical_price * volume
                volume_sum += volume

            if volume_sum <= 0:
                return None

            return price_volume_sum / volume_sum

        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def _get_daily_returns(self, ohlcv, ticker, end_index):
        """
        Calculate the trailing 63 daily close-to-close returns.
        """

        start_index = end_index - self.volatility_lookback

        if start_index < 0:
            return None

        returns = []

        try:
            previous_close = float(
                ohlcv[start_index][ticker]["close"]
            )

            if not math.isfinite(previous_close) or previous_close <= 0:
                return None

            for i in range(start_index + 1, end_index + 1):
                current_close = float(
                    ohlcv[i][ticker]["close"]
                )

                if (
                    not math.isfinite(current_close)
                    or current_close <= 0
                ):
                    return None

                daily_return = (
                    current_close / previous_close
                ) - 1.0

                returns.append(daily_return)
                previous_close = current_close

            if len(returns) != self.volatility_lookback:
                return None

            return returns

        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def _sample_std(self, values):
        """Sample standard deviation."""

        if len(values) < 2:
            return 0.0

        mean = sum(values) / len(values)

        variance = sum(
            (value - mean) ** 2
            for value in values
        ) / (len(values) - 1)

        return math.sqrt(max(variance, 0.0))

    def run(self, data):

        ohlcv = data.get("ohlcv", [])

        current_index = len(ohlcv) - 1

        required_history = max(
            self.vwap_period,
            self.volatility_lookback + 1
        )

        if current_index < required_history - 1:
            return TargetAllocation({})

        # Use the most recent scheduled weekly rebalance point.
        rebalance_index = (
            current_index -
            (current_index % self.rebalance_period)
        )

        # --------------------------------------------------
        # 1. Apply the 210-day VWAP filter.
        # --------------------------------------------------

        active_etfs = []

        for ticker in self.tickers:

            try:
                current_close = float(
                    ohlcv[rebalance_index][ticker]["close"]
                )

                vwap = self._get_vwap(
                    ohlcv,
                    ticker,
                    rebalance_index
                )

                if (
                    vwap is not None
                    and math.isfinite(current_close)
                    and current_close > 0
                    and current_close >= vwap
                ):
                    active_etfs.append(ticker)

            except (KeyError, IndexError, TypeError, ValueError):
                continue

        allocation = {
            ticker: 0.0
            for ticker in self.tickers
        }

        if not active_etfs:
            return TargetAllocation(allocation)

        # --------------------------------------------------
        # 2. Calculate historical returns for eligible ETFs.
        # --------------------------------------------------

        valid_returns = {}

        for ticker in active_etfs:

            returns = self._get_daily_returns(
                ohlcv,
                ticker,
                rebalance_index
            )

            if returns is not None:
                valid_returns[ticker] = returns

        active_etfs = list(valid_returns.keys())

        if not active_etfs:
            return TargetAllocation(allocation)

        # --------------------------------------------------
        # 3. Calculate equal-weight portfolio daily returns.
        # --------------------------------------------------

        number_of_assets = len(active_etfs)

        portfolio_returns = []

        for i in range(self.volatility_lookback):

            daily_portfolio_return = sum(
                valid_returns[ticker][i]
                for ticker in active_etfs
            ) / number_of_assets

            portfolio_returns.append(daily_portfolio_return)

        # --------------------------------------------------
        # 4. Estimate annualized realized portfolio volatility.
        # --------------------------------------------------

        daily_volatility = self._sample_std(
            portfolio_returns
        )

        annualized_volatility = (
            daily_volatility * self.annualization_factor
        )

        if (
            not math.isfinite(annualized_volatility)
            or annualized_volatility <= 0
        ):
            return TargetAllocation(allocation)

        # --------------------------------------------------
        # 5. Scale exposure to the 5% volatility target.
        # --------------------------------------------------

        exposure = (
            self.target_volatility /
            annualized_volatility
        )

        # Long-only, unleveraged implementation.
        exposure = min(max(exposure, 0.0), 1.0)

        # --------------------------------------------------
        # 6. Equal-weight the active basket and scale exposure.
        # --------------------------------------------------

        weight_per_asset = (
            exposure / number_of_assets
        )

        for ticker in active_etfs:
            allocation[ticker] = weight_per_asset

        return TargetAllocation(allocation)