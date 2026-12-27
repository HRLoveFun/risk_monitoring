"""Offline fixture loader.

Fixture files are test/demo data only.  The formal live flow never uses
synthetic fixtures unless the user explicitly passes ``--fixture-dir``.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from daily_report.futures import FuturesContract, parse_contract_month
from daily_report.models import DataStatus, Observation, PriceType, QuoteSnapshot


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    s = str(value)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def parse_fixture_bars(spec: dict[str, Any]) -> list[tuple[date, float]]:
    bars = spec.get("bars")
    out: dict[date, float] = {}
    if isinstance(bars, dict):
        for k, v in bars.items():
            d = _parse_date(k)
            if d is not None and v is not None:
                out[d] = float(v)
    elif isinstance(bars, list):
        for row in bars:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                d = _parse_date(row[0])
                v = row[1]
            elif isinstance(row, dict):
                d = _parse_date(row.get("date") or row.get("trade_date"))
                v = row.get("close", row.get("value"))
            else:
                continue
            if d is not None and v is not None:
                out[d] = float(v)
    return sorted(out.items())


def load_fixture_bundle(fixture_dir: Path, report_date: date, now_utc: datetime) -> dict[str, Any]:
    fixture_dir = Path(fixture_dir)
    if not fixture_dir.is_dir():
        raise FileNotFoundError(f"fixture 目录不存在: {fixture_dir}")
    obs_raw = load_json(fixture_dir / "observations.json", {})
    quotes_raw = load_json(fixture_dir / "quotes.json", {})
    futures_raw = load_json(fixture_dir / "futures.json", {})
    cftc_raw = load_json(fixture_dir / "cftc.json", [])
    news_raw = load_json(fixture_dir / "news.json", [])
    macro_raw = load_json(fixture_dir / "macro.json", [])
    weights_raw = load_json(fixture_dir / "weights.json", {})
    constituents_raw = load_json(fixture_dir / "constituents.json", {})
    manifest = load_json(fixture_dir / "manifest.json", {})

    observations: dict[str, Observation] = {}
    histories: dict[str, list[tuple[date, float]]] = {}
    source_status: dict[str, dict[str, Any]] = {}
    for inst_id, spec in obs_raw.items():
        bars = [(d, v) for d, v in parse_fixture_bars(spec) if d <= report_date]
        histories[inst_id] = bars
        status_raw = str(spec.get("status", "ok"))
        try:
            status = DataStatus(status_raw)
        except ValueError:
            status = DataStatus.OK
        if bars:
            last_d, last_v = bars[-1]
            obs = Observation(
                instrument_id=inst_id,
                trade_date=last_d,
                local_trade_date=last_d,
                value=last_v,
                source=str(spec.get("source", "fixture")),
                price_type=PriceType(str(spec.get("price_type", "index_close"))),
                unit=str(spec.get("unit", "")),
                status=status,
                fetched_at_utc=_parse_dt(spec.get("fetched_at_utc")) or now_utc,
                observation_time_utc=_parse_dt(spec.get("observation_time_utc")),
                release_time_utc=_parse_dt(spec.get("release_time_utc")),
                timezone=str(spec.get("timezone", "UTC")),
                meta=dict(spec.get("meta") or {}),
            )
        else:
            obs = Observation(
                instrument_id=inst_id,
                trade_date=None,
                local_trade_date=None,
                value=None,
                source=str(spec.get("source", "fixture")),
                price_type=PriceType(str(spec.get("price_type", "index_close"))),
                unit=str(spec.get("unit", "")),
                status=status,
                fetched_at_utc=now_utc,
                meta=dict(spec.get("meta") or {}),
            )
        observations[inst_id] = obs
        source_status[inst_id] = {
            "status": str(status),
            "source": obs.source,
            "error": str(spec.get("error", "")),
        }

    quotes: dict[str, QuoteSnapshot] = {}
    for inst_id, spec in quotes_raw.items():
        quotes[inst_id] = QuoteSnapshot(
            instrument_id=inst_id,
            captured_at_utc=_parse_dt(spec.get("captured_at_utc")) or now_utc,
            price=None if spec.get("price") is None else float(spec["price"]),
            change_24h_pct=None if spec.get("change_24h_pct") is None else float(spec["change_24h_pct"]),
            previous_price=None if spec.get("previous_price") is None else float(spec["previous_price"]),
            source=str(spec.get("source", "fixture")),
            status=DataStatus(str(spec.get("status", "ok"))),
            price_type=PriceType(str(spec.get("price_type", "spot"))),
            meta=dict(spec.get("meta") or {}),
        )

    futures_contracts: dict[str, dict[date, list[FuturesContract]]] = {}
    for family, payload in futures_raw.items():
        by_date: dict[date, list[FuturesContract]] = {}
        rows: list[dict[str, Any]] = []
        if isinstance(payload, dict) and "contracts" in payload:
            rows = list(payload["contracts"])
        elif isinstance(payload, list):
            rows = list(payload)
        elif isinstance(payload, dict):
            for d_str, items in payload.items():
                for item in items:
                    if isinstance(item, dict):
                        row = dict(item)
                        row.setdefault("trade_date", d_str)
                        rows.append(row)
        for row in rows:
            if not isinstance(row, dict):
                continue
            trade_d = _parse_date(row.get("trade_date") or row.get("date"))
            if trade_d is None:
                continue
            month = row.get("contract_month")
            unknown = False
            if not month:
                month, unknown = parse_contract_month(str(row.get("symbol") or ""))
            else:
                unknown = bool(row.get("unknown_month", False))
            obs_d = _parse_date(row.get("observation_date")) or trade_d
            c = FuturesContract(
                family=family,
                root=str(row.get("root", family.upper())),
                exchange=str(row.get("exchange", "")),
                contract_month=month,
                trade_date=trade_d,
                settlement=None if row.get("settlement") is None else float(row["settlement"]),
                close=None if row.get("close") is None else float(row["close"]),
                volume=None if row.get("volume") is None else float(row["volume"]),
                open_interest=None if row.get("open_interest") is None else float(row["open_interest"]),
                source=str(row.get("source", "fixture")),
                price_type=str(row.get("price_type", "")),
                observation_date=obs_d,
                unknown_month=unknown,
                meta=dict(row.get("meta") or {}),
            )
            by_date.setdefault(trade_d, []).append(c)
        futures_contracts[family] = by_date

    return {
        "manifest": manifest,
        "observations": observations,
        "histories": histories,
        "quotes": quotes,
        "source_status": source_status,
        "futures_contracts": futures_contracts,
        "cftc": cftc_raw,
        "news": news_raw,
        "macro": macro_raw,
        "weights": weights_raw,
        "constituents": constituents_raw,
    }
