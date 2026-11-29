from dataclasses import dataclass, field
from enum import Enum
from typing import List

from indicators.adx import DEFAULT_MAX_ADX, DEFAULT_MIN_ADX, DEFAULT_PERIOD as ADX_DEFAULT_PERIOD, DI_OFF
from indicators.macd import RULE_SIGNAL, SOURCE_TRADINGVIEW
from indicators.stochastic import StochasticConfig
from indicators.EMA import EMAConfig


class IndicatorCombineMode(Enum):
    """How multiple enabled indicator filters combine."""
    ALL = "ALL"   # every enabled filter must pass (AND)
    ANY = "ANY"   # at least one enabled filter must pass (OR)


@dataclass
class SuperTrendConfig:
    enabled: bool = False
    atr_period: int = 10
    multiplier: float = 3.0
    # Filter: classic BUY requires bullish ST + close above ST line;
    # inverted SELL requires bearish ST + close below ST line.
    apply_trade_filter: bool = True


@dataclass
class VWAPConfig:
    enabled: bool = False
    # Filter uses hammer variant + direction (see filter.py).
    apply_trade_filter: bool = True


@dataclass
class RollingVWAPConfig:
    enabled: bool = False
    period: int = 20
    apply_trade_filter: bool = True


@dataclass
class RSIConfig:
    enabled: bool = False
    period: int = 14
    buy_above: float = 50.0
    sell_below: float = 60.0
    apply_trade_filter: bool = True


@dataclass
class MACDConfig:
    enabled: bool = False
    fast_period: int = 12
    slow_period: int = 26
    signal_period: int = 9
    rule: str = RULE_SIGNAL  # indicators/macd.py RULE_CHOICES
    cross_within_bars: int = 3
    source: str = SOURCE_TRADINGVIEW  # indicators/macd.py SOURCE_CHOICES
    apply_trade_filter: bool = True


@dataclass
class ADXConfig:
    enabled: bool = False
    period: int = ADX_DEFAULT_PERIOD
    min_adx: float = DEFAULT_MIN_ADX  # 0 = off
    max_adx: float = DEFAULT_MAX_ADX  # 0 = off
    di_rule: str = DI_OFF  # indicators/adx.py DI_CHOICES
    apply_trade_filter: bool = True


@dataclass
class IndicatorStackConfig:
    combine_mode: IndicatorCombineMode = IndicatorCombineMode.ALL
    supertrend: SuperTrendConfig = field(default_factory=SuperTrendConfig)
    vwap: VWAPConfig = field(default_factory=VWAPConfig)
    rolling_vwap: RollingVWAPConfig = field(default_factory=RollingVWAPConfig)
    rsi: RSIConfig = field(default_factory=RSIConfig)
    macd: MACDConfig = field(default_factory=MACDConfig)
    adx: ADXConfig = field(default_factory=ADXConfig)
    stochastic: StochasticConfig = field(default_factory=StochasticConfig)
    ema: EMAConfig = field(default_factory=EMAConfig)

    def __setstate__(self, state):
        # Last-session pickles made before Stochastic lack this factory field.
        self.__dict__.update(state)
        if "stochastic" not in state:
            self.stochastic = StochasticConfig()
        if "ema" not in state:
            self.ema = EMAConfig()

    def enabled_indicator_ids(self) -> List[str]:
        ids = []
        if self.supertrend.enabled:
            ids.append("supertrend")
        if self.vwap.enabled:
            ids.append("vwap")
        if self.rolling_vwap.enabled:
            ids.append("rolling_vwap")
        if self.rsi.enabled:
            ids.append("rsi")
        if self.macd.enabled:
            ids.append("macd")
        if self.adx.enabled:
            ids.append("adx")
        if self.stochastic.enabled:
            ids.append("stochastic")
        if self.ema.enabled:
            ids.append("ema")
        return ids
