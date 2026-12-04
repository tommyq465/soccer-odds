"""Fitted pricing parameters (config/pricing.yaml, written by backtest/pricing_backtest.py).

Pricing rules versions (user decision 2026-12-04): v1 = MIN_EV 3%, frozen 2026-11-16; v2 =
MIN_EV 1%, frozen 2026-12-04. Everything else is identical. ``rules_version`` is stored on every
new pick; picks made before the column existed are NULL and count as v1."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from oddsmaker.config import REPO_ROOT

PARAMS_YAML = REPO_ROOT / "config" / "pricing.yaml"
LEGACY_RULES_VERSION = "v1"  # picks.rules_version is NULL on picks made before v2


class RulesVersion(BaseModel):
    version: str
    min_ev: float = Field(ge=0.0)
    frozen_at: date
    ended_at: date | None = None

    @property
    def start(self) -> datetime:
        """Midnight UTC on the freeze date: picks count from here."""
        return datetime(self.frozen_at.year, self.frozen_at.month, self.frozen_at.day, tzinfo=UTC)

    @property
    def end(self) -> datetime | None:
        if self.ended_at is None:
            return None
        return datetime(self.ended_at.year, self.ended_at.month, self.ended_at.day, tzinfo=UTC)


class PricingParams(BaseModel):
    model_version: str
    p_model: str  # "elo" or "elo_dc_avg"
    w: float = Field(ge=0.0, le=1.0)
    min_ev: float = Field(ge=0.0)
    max_gap: float = Field(gt=0.0)
    devig: str
    train_seasons: list[str]
    price_book: str
    created_at: str | None = None
    min_ev_by_price_book: dict[str, float] = {}
    rules_version: str = LEGACY_RULES_VERSION
    rules_frozen_at: date | None = None
    rules_history: list[RulesVersion] = []

    def rules(self, version: str) -> RulesVersion | None:
        return next((r for r in self.rules_history if r.version == version), None)

    @property
    def current_rules(self) -> RulesVersion:
        r = self.rules(self.rules_version)
        if r is None:  # no history recorded: the current settings are the only version
            frozen = self.rules_frozen_at or date(2026, 11, 16)
            return RulesVersion(version=self.rules_version, min_ev=self.min_ev, frozen_at=frozen)
        return r


def load_pricing_params(path: Path = PARAMS_YAML) -> PricingParams:
    params = PricingParams(**yaml.safe_load(path.read_text(encoding="utf-8")))
    cur = params.rules(params.rules_version)
    if cur is not None and abs(cur.min_ev - params.min_ev) > 1e-12:
        raise ValueError(f"config/pricing.yaml: min_ev {params.min_ev} does not match rules "
                         f"{params.rules_version} ({cur.min_ev})")
    return params
