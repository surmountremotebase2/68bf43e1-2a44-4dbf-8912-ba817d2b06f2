from surmount.base_class import Strategy, TargetAllocation
from surmount.logging import log
import numpy as np
import pandas as pd
import pandas_ta as ta


class ConservativeVolTiltStrategy(Strategy):
    def __init__(self):
        # Tactical tilt signal & execution tickers
        self.tilt_tickers = ["QQQ", "GLD", "BIL", "SPY"]

        # Static Conservative UCITS Base Portfolio (weights sum to 1.00)
        # Replace symbols with your broker's exact ticker symbols if needed
        self.base_weights = {
            "AGGH": 0.25,  # iShares Core Global Aggregate Bond UCITS (EUR hedged)
            "IBGS": 0.15,  # iShares € Govt Bond 1-3yr UCITS
            "XEON": 0.10,  # Xtrackers II EUR Overnight Rate Swap UCITS
            "IEAC": 0.10,  # iShares € Corp Bond Large Cap UCITS
            "IBCI": 0.10,  # iShares € Inflation Linked Govt Bond UCITS
            "MVOL": 0.12,  # iShares Edge MSCI World Min Vol UCITS
            "IWQU": 0.08,  # iShares Edge MSCI World Quality Factor UCITS
            "ELOW": 0.05,  # SPDR Euro Stoxx Low Volatility UCITS (ELOW)
            "4GLD": 0.05,  # Physical gold ETC (e.g., Xetra-Gold / Invesco Physical Gold)
        }

        # Volatility sizing parameters for Conservative profile
        self.vol_lookback = 64
        self.target_tilt_vol = 0.04  # 4.0% annualized risk budget -> 40% cap reached at <=10% vol
        self.max_tilt_weight = 0.40  # Hard ceiling of 40% on rotation tilt ETF
        self.min_vol_floor = 0.005   # 0.5% floor to avoid division by near-zero on T-Bills

        self.tickers = list(dict.fromkeys(list(self.base_weights.keys()) + self.tilt_tickers))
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

    def _compute_realized_vol(self, close_series: pd.Series) -> float:
        """Compute 64-day annualized realized volatility."""
        returns = close_series.pct_change().dropna().tail(self.vol_lookback)
        if len(returns) < self.vol_lookback:
            return np.nan
        return float(returns.std(ddof=1) * np.sqrt(252))

    def _blend_with_base(self, selected_ticker: str, tilt_weight: float) -> dict:
        """Scale static base portfolio by (1 - tilt_weight) and add tilt allocation."""
        base_scale = 1.0 - tilt_weight
        allocations = {ticker: 0.0 for ticker in self.tickers}

        for ticker, weight in self.base_weights.items():
            allocations[ticker] += weight * base_scale

        allocations[selected_ticker] += tilt_weight
        return allocations

    def run(self, data):
        ohlcv = data.get("ohlcv", [])

        ratio_fast_ema = 5
        ratio_slow_sma = 50
        long_sma = 300

        # Warm-up guard: fallback to BIL for the rotation sleeve
        if len(ohlcv) < long_sma:
            bil_vol = 0.01
            if len(ohlcv) >= self.vol_lookback + 1:
                bil_close = pd.Series([x["BIL"]["close"] for x in ohlcv], dtype=float)
                computed_vol = self._compute_realized_vol(bil_close)
                if not np.isnan(computed_vol):
                    bil_vol = computed_vol
            tilt_w = min(self.max_tilt_weight, self.target_tilt_vol / max(bil_vol, self.min_vol_floor))
            return TargetAllocation(self._blend_with_base("BIL", tilt_w))

        # Extract daily close series for rotation universe
        qqq_close = pd.Series([x["QQQ"]["close"] for x in ohlcv], dtype=float)
        gld_close = pd.Series([x["GLD"]["close"] for x in ohlcv], dtype=float)
        bil_close = pd.Series([x["BIL"]["close"] for x in ohlcv], dtype=float)

        if (
            (gld_close <= 0).any()
            or qqq_close.isna().any()
            or gld_close.isna().any()
            or bil_close.isna().any()
        ):
            log("Invalid price detected in tilt universe; defaulting tilt to BIL.")
            return TargetAllocation(self._blend_with_base("BIL", self.max_tilt_weight))

        # 1. QQQ/GLD relative price ratio & indicators
        qqq_gld_ratio = qqq_close / gld_close
        qqq_sma_series = ta.sma(qqq_close, length=long_sma)
        gld_sma_series = ta.sma(gld_close, length=long_sma)
        ratio_sma50_series = ta.sma(qqq_gld_ratio, length=ratio_slow_sma)
        ratio_ema5_series = ta.ema(qqq_gld_ratio, length=ratio_fast_ema)

        if (
            qqq_sma_series is None
            or gld_sma_series is None
            or ratio_sma50_series is None
            or ratio_ema5_series is None
        ):
            return TargetAllocation(self._blend_with_base("BIL", self.max_tilt_weight))

        qqq_sma = qqq_sma_series.iloc[-1]
        gld_sma = gld_sma_series.iloc[-1]
        current_ratio_ema5 = ratio_ema5_series.iloc[-1]
        current_ratio_sma50 = ratio_sma50_series.iloc[-1]
        qqq_close_today = qqq_close.iloc[-1]
        gld_close_today = gld_close.iloc[-1]

        if pd.isna([qqq_sma, gld_sma, current_ratio_ema5, current_ratio_sma50]).any():
            return TargetAllocation(self._blend_with_base("BIL", self.max_tilt_weight))

        # 2. Dual-condition tactical rotation selection
        if current_ratio_ema5 > current_ratio_sma50 and qqq_close_today > qqq_sma:
            selected_etf = "QQQ"
            selected_series = qqq_close
        elif current_ratio_ema5 < current_ratio_sma50 and gld_close_today > gld_sma:
            selected_etf = "GLD"
            selected_series = gld_close
        else:
            selected_etf = "BIL"
            selected_series = bil_close

        # 3. 64-day realized volatility & inverse-vol weight calculation (capped at 40%)
        realized_vol = self._compute_realized_vol(selected_series)
        if np.isnan(realized_vol):
            tilt_weight = self.max_tilt_weight
        else:
            effective_vol = max(realized_vol, self.min_vol_floor)
            tilt_weight = min(self.max_tilt_weight, self.target_tilt_vol / effective_vol)

        final_allocation = self._blend_with_base(selected_etf, tilt_weight)

        log(
            f"[Conservative + Tilt] Selected: {selected_etf} | "
            f"64d Vol: {realized_vol:.2%} | Tilt Weight: {tilt_weight:.2%} | "
            f"Base Weight: {1.0 - tilt_weight:.2%}"
        )

        return TargetAllocation(final_allocation)