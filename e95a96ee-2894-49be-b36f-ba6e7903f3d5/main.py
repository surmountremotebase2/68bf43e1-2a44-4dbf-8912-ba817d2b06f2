import math
from datetime import datetime
from surmount.base_class import Strategy, TargetAllocation
from surmount.technical_indicators import VWAP
from surmount.logging import log


class TradingStrategy(Strategy):
    """
    Weekly Thursday-rebalancing strategy that filters ETFs above their 210-day VWAP,
    applies inverse-volatility weighting scaled to a 5% annualized target volatility,
    and allocates uninvested capital (or 100% if no ETFs qualify) to BIL.
    """

    def __init__(self):
        # Raw ticker list from specification (contains duplicate 'RSP')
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
        # Deduplicate while preserving order
        self.tickers = list(dict.fromkeys(raw_tickers))
        self.target_vol = 0.05       # 5% annualized target volatility
        self.vwap_length = 210       # 210-day VWAP trend filter
        self.vol_lookback = 20       # 20-day realized volatility window
        self.last_allocation = None  # Cache previous allocation for non-Thursday runs

    @property
    def assets(self):
        """Returns the deduplicated list of ETF tickers."""
        return self.tickers

    @property
    def interval(self):
        """Daily data interval required for 210-day VWAP and daily volatility."""
        return "1day"

    @property
    def data(self):
        """No external fundamental or alternative data sources required."""
        return []

    def _is_thursday(self, ohlcv_data):
        """
        Determines whether the most recent bar falls on a Thursday (weekday == 3).
        """
        if not ohlcv_data:
            return False

        latest_bar = ohlcv_data[-1]
        # Extract date/timestamp from the first available ticker entry in the bar
        sample_entry = next(iter(latest_bar.values()))
        date_str = sample_entry.get("date") or sample_entry.get("timestamp")

        if not date_str:
            return False

        try:
            # Handle common ISO date/datetime string formats (e.g. '2026-11-26' or '2026-11-26 00:00:00')
            clean_date = str(date_str).split(" ")[0].split("T")[0]
            dt = datetime.strptime(clean_date, "%Y-%m-%d")
            return dt.weekday() == 3  # Monday=0 ... Thursday=3
        except Exception as e:
            log(f"Date parsing error ({date_str}): {e}")
            return False

    def _calculate_annualized_vol(self, ohlcv_data, ticker):
        """
        Computes annualized volatility using daily log returns over `self.vol_lookback` days.
        """
        closes = [
            bar[ticker]["close"]
            for bar in ohlcv_data[-(self.vol_lookback + 1):]
            if ticker in bar and bar[ticker].get("close") is not None
        ]

        if len(closes) < self.vol_lookback + 1:
            return None

        log_returns = []
        for i in range(1, len(closes)):
            if closes[i - 1] > 0 and closes[i] > 0:
                log_returns.append(math.log(closes[i] / closes[i - 1]))

        if len(log_returns) < 2:
            return None

        mean_ret = sum(log_returns) / len(log_returns)
        variance = sum((r - mean_ret) ** 2 for r in log_returns) / (len(log_returns) - 1)
        daily_vol = math.sqrt(variance)

        # Annualize assuming 252 trading days
        return daily_vol * math.sqrt(252)

    def run(self, data):
        """
        Executes the weekly Thursday rebalance targeting 5% volatility across ETFs
        trading above their 210-day VWAP.
        """
        ohlcv_data = data.get("ohlcv", [])

        # Fallback to 100% BIL if there is insufficient historical data
        if not ohlcv_data or len(ohlcv_data) < self.vwap_length:
            log("Insufficient OHLCV history for 210-day VWAP; allocating 100% to BIL.")
            default_alloc = {t: (1.0 if t == "BIL" else 0.0) for t in self.assets}
            self.last_allocation = default_alloc
            return TargetAllocation(default_alloc)

        # Hold existing allocation on days other than Thursday
        if self.last_allocation is not None and not self._is_thursday(ohlcv_data):
            return TargetAllocation(self.last_allocation)

        log("Executing Thursday rebalance...")

        # Initialize allocations to 0.0
        allocations = {ticker: 0.0 for ticker in self.assets}

        # Step 1: Identify risk ETFs (excluding BIL cash proxy) trading above their 210-day VWAP
        risk_tickers = [t for t in self.assets if t != "BIL"]
        active_etfs = {}

        for ticker in risk_tickers:
            latest_bar = ohlcv_data[-1].get(ticker)
            if not latest_bar or latest_bar.get("close") is None:
                continue

            current_close = latest_bar["close"]
            vwap_series = VWAP(ticker, ohlcv_data, length=self.vwap_length)

            if not vwap_series or vwap_series[-1] is None:
                continue

            current_vwap = vwap_series[-1]

            # Keep ETF in active basket only if close > 210-day VWAP
            if current_close > current_vwap:
                ann_vol = self._calculate_annualized_vol(ohlcv_data, ticker)
                if ann_vol is not None and ann_vol > 0:
                    active_etfs[ticker] = ann_vol
                    log(
                        f"{ticker} ACTIVE | Close: {current_close:.2f} > "
                        f"210d VWAP: {current_vwap:.2f} | Ann. Vol: {ann_vol:.2%}"
                    )
            else:
                log(
                    f"{ticker} REMOVED | Close: {current_close:.2f} <= "
                    f"210d VWAP: {current_vwap:.2f}"
                )

        # Step 2: If NO ETF is above its 210-day VWAP, allocate 100% to BIL
        if not active_etfs:
            log("No ETFs above 210-day VWAP. Allocating 100% to BIL.")
            allocations["BIL"] = 1.0
            self.last_allocation = allocations
            return TargetAllocation(allocations)

        # Step 3: Inverse-volatility weighting scaled to 5% target portfolio volatility
        # Under inverse-vol weighting (w_i proportional to 1 / sigma_i), each asset contributes
        # equal standalone risk: w_i * sigma_i = target_vol / N (conservative unlevered approximation).
        n_active = len(active_etfs)
        per_asset_risk_budget = self.target_vol / n_active

        total_risk_weight = 0.0
        for ticker, ann_vol in active_etfs.items():
            raw_weight = per_asset_risk_budget / ann_vol
            allocations[ticker] = raw_weight
            total_risk_weight += raw_weight

        # Cap total risky allocation at 1.0 (no leverage) and place remainder in BIL
        if total_risk_weight > 1.0:
            scale_factor = 1.0 / total_risk_weight
            for ticker in active_etfs:
                allocations[ticker] *= scale_factor
            allocations["BIL"] = 0.0
        else:
            allocations["BIL"] = max(0.0, 1.0 - total_risk_weight)

        # Normalize to eliminate floating-point drift so sum equals exactly 1.0
        total_sum = sum(allocations.values())
        if total_sum > 0:
            allocations = {k: v / total_sum for k, v in allocations.items()}

        self.last_allocation = allocations
        log(f"Thursday Rebalance Complete: {allocations}")
        return TargetAllocation(allocations)