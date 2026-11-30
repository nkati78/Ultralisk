from dataclasses import dataclass, field
from datetime import date


@dataclass
class PipelineState:
    """Everything the pre-market run prepares for one trading day. Each stage fills in its own fields.

    Market data runs through the previous trading day's close; nothing from `as_of` itself is used.
    """

    as_of: date

    universe: list[str] = field(default_factory=list)
    security_ids: dict[str, str] = field(default_factory=dict)
    prices: dict[str, list[float]] = field(default_factory=dict)
    volumes: dict[str, list[float]] = field(default_factory=dict)
    spreads: dict[str, list[float]] = field(default_factory=dict)  # bps
    cost_bps: dict[str, float] = field(default_factory=dict)  # expected cost per trade, bps of notional
    excluded: dict[str, str] = field(default_factory=dict)  # security id -> failed screen
    risk: dict[str, float] = field(default_factory=dict)
    returns: dict[str, list[float]] = field(default_factory=dict)
    signals: dict[str, dict[str, float]] = field(default_factory=dict)
    combined_signal: dict[str, float] = field(default_factory=dict)
