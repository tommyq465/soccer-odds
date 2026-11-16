"""Fitted pricing parameters (config/pricing.yaml, written by backtest/pricing_backtest.py)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from oddsmaker.config import REPO_ROOT

PARAMS_YAML = REPO_ROOT / "config" / "pricing.yaml"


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


def load_pricing_params(path: Path = PARAMS_YAML) -> PricingParams:
    return PricingParams(**yaml.safe_load(path.read_text(encoding="utf-8")))
