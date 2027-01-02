"""Validation and decoding for comparison-chart configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path

CHART_ENV = "DAILY_REPORT_COMPARISON_CHARTS"
LOCAL_CHARTS_FILE = ".comparison-charts.json"

# Section order is also the canonical display order.
SECTION_LABELS = {
    "2": "全球权益市场",
    "3": "波动率",
    "5": "利率",
    "6": "外汇",
    "7": "商品及BTC",
}

# Field insertion order is preserved by validation and decoding.
FIELD_LABELS = {
    "1D": "1D",  # 第 6 章外汇中的 1D 表示币种相对美元强弱
    "WTD": "WTD",
    "MTD": "MTD",
    "QTD": "QTD",
    "YTD": "YTD",
    "5D": "5D",
    "20D": "20D",
    "1Y": "1Y",
    "position": "一年位置",
    "drawdown": "距高回撤",
    "rebound": "距低上涨",
    "latest": "最新",
    "high": "一年高点",
    "low": "一年低点",
    "quote_1d": "报价1D",  # 仅第 6 章可用的“报价1D”字段
}

# Maximum character count of the raw JSON string (not encoded byte count).
MAX_CHARTS_JSON_LENGTH = 4096


def validate_charts(value: object) -> dict[str, list[str]]:
    """Keep field order. A chapter without fields has no comparison chart."""
    if not isinstance(value, dict):
        raise ValueError("Expected a section map")
    charts = {}
    for section, fields in value.items():
        if section not in SECTION_LABELS or not isinstance(fields, list):
            raise ValueError("Invalid chart section or field list")
        if not fields:
            continue
        if any(not isinstance(k, str) or k not in FIELD_LABELS for k in fields):
            raise ValueError("Unknown chart field")
        if len(set(fields)) != len(fields) or ("quote_1d" in fields and section != "6"):
            raise ValueError("Duplicate or inapplicable field")
        charts[section] = fields.copy()
    return charts


def decode_charts(raw: str) -> dict[str, list[str]]:
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate chart section")
        return obj

    if not isinstance(raw, str) or len(raw) > MAX_CHARTS_JSON_LENGTH:
        raise ValueError("Invalid chart JSON")
    try:
        return validate_charts(json.loads(raw, object_pairs_hook=unique))
    except RecursionError as exc:
        raise ValueError("Chart JSON nested too deeply") from exc


def load_charts(data_dir: Path | None = None) -> dict[str, list[str]]:
    """A job's explicit settings override the optional local console copy."""
    raw = os.environ.get(CHART_ENV)
    try:
        if raw is None and data_dir is not None:
            with (data_dir / LOCAL_CHARTS_FILE).open(encoding="utf-8") as file:
                raw = file.read(MAX_CHARTS_JSON_LENGTH + 1)
        return decode_charts(raw) if raw and raw.strip() else {}
    except (OSError, ValueError):
        # A damaged optional display preference must never stop delivery.
        return {}
