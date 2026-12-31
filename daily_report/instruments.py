"""Instrument registry: real free-data symbols and report scope.

Scope is intentionally limited per the approved design: no SSE Composite, no
Shenzhen indices, no Shenwan 31 industries, no 3416.HK, and no ETF presented as
an index.  RSP is explicitly labelled as an equal-weight S&P 500 proxy, never
as "S&P 500 ex-Mag7".
"""

from __future__ import annotations

from daily_report.models import AssetClass, Instrument, PriceType

_INSTRUMENTS: list[Instrument] = []


def _add(
    id: str,
    name_zh: str,
    asset_class: AssetClass,
    group: str,
    market: str,
    symbol: str,
    price_type: PriceType,
    unit: str,
    calendar: str,
    **kwargs: object,
) -> None:
    _INSTRUMENTS.append(
        Instrument(
            id=id,
            name_zh=name_zh,
            asset_class=asset_class,
            group=group,
            market=market,
            symbol=symbol,
            price_type=price_type,
            unit=unit,
            calendar=calendar,
            currency=str(kwargs.pop("currency", "")),
            fallback_symbols=tuple(kwargs.pop("fallback_symbols", ())),  # type: ignore[arg-type]
            source_priority=tuple(kwargs.pop("source_priority", ("yahoo",))),  # type: ignore[arg-type]
            is_p0=bool(kwargs.pop("is_p0", False)),
            is_core=bool(kwargs.pop("is_core", False)),
            sector=str(kwargs.pop("sector", "")),
            notes=str(kwargs.pop("notes", "")),
            computed=bool(kwargs.pop("computed", False)),
            display_precision=int(kwargs.pop("display_precision", 1)),
        )
    )


# ---------------------------------------------------------------------------
# Equities — China (A-share local sources first)
# ---------------------------------------------------------------------------
_add("cn_csi300", "沪深300", AssetClass.EQUITY, "equity_cn", "CN", "000300.SS", PriceType.INDEX_CLOSE, "点", "CN", fallback_symbols=("sh000300",), source_priority=("sina", "csindex", "yahoo"), is_p0=True, is_core=True)
_add("cn_csi_all", "中证全指", AssetClass.EQUITY, "equity_cn", "CN", "000985.SS", PriceType.INDEX_CLOSE, "点", "CN", fallback_symbols=("sh000985",), source_priority=("sina", "csindex", "yahoo"), is_p0=True, is_core=True)
_add("cn_star50", "科创50", AssetClass.EQUITY, "equity_cn", "CN", "000688.SS", PriceType.INDEX_CLOSE, "点", "CN", fallback_symbols=("sh000688",), source_priority=("sina", "csindex", "yahoo"), is_p0=True, is_core=True)
_add("cn_star_chinext50", "科创创业50", AssetClass.EQUITY, "equity_cn", "CN", "931643.SS", PriceType.INDEX_CLOSE, "点", "CN", fallback_symbols=("sh931643",), source_priority=("sina", "csindex", "yahoo"), is_p0=True, is_core=True)

# Hong Kong
_add("hk_hsi", "恒生指数", AssetClass.EQUITY, "equity_hk", "HK", "^HSI", PriceType.INDEX_CLOSE, "点", "HK", is_p0=True, is_core=True)
_add("hk_hscei", "恒生中国企业指数", AssetClass.EQUITY, "equity_hk", "HK", "^HSCE", PriceType.INDEX_CLOSE, "点", "HK", is_p0=True, is_core=True)
_add("hk_hstech", "恒生科技指数", AssetClass.EQUITY, "equity_hk", "HK", "^HSTECH", PriceType.INDEX_CLOSE, "点", "HK", is_p0=True, is_core=True)

# United States
_add("us_spx", "标普500", AssetClass.EQUITY, "equity_us", "US", "^SPX", PriceType.INDEX_CLOSE, "点", "US", fallback_symbols=("^GSPC",), is_p0=True, is_core=True)
_add("us_ndx", "纳斯达克100", AssetClass.EQUITY, "equity_us", "US", "^NDX", PriceType.INDEX_CLOSE, "点", "US", is_p0=True, is_core=True)
_add("us_ixic", "纳斯达克综合", AssetClass.EQUITY, "equity_us", "US", "^IXIC", PriceType.INDEX_CLOSE, "点", "US", is_p0=True, is_core=True)
_add("us_dji", "道琼斯工业平均", AssetClass.EQUITY, "equity_us", "US", "^DJI", PriceType.INDEX_CLOSE, "点", "US", is_p0=True, is_core=True)
_add("us_rut", "罗素2000", AssetClass.EQUITY, "equity_us", "US", "^RUT", PriceType.INDEX_CLOSE, "点", "US", is_p0=True, is_core=True)
_add("us_spx_ew", "标普500等权(代理)", AssetClass.EQUITY, "equity_us", "US", "RSP", PriceType.ETF_CLOSE, "美元", "US", notes="等权ETF代理，仅作广度参照；不用于指数直接相减")

# US sectors: China ADRs (as sector, not special contribution)
for _ticker, _name in [
    ("BABA", "阿里巴巴"), ("PDD", "拼多多"), ("JD", "京东"), ("BIDU", "百度"),
    ("NTES", "网易"), ("TCOM", "携程"),
]:
    _add(f"us_china_adr_{_ticker.lower()}", _name, AssetClass.EQUITY, "us_sector_china_adr", "US", _ticker, PriceType.STOCK_CLOSE, "美元", "US", sector="中概股")

# Asia-Pacific ex-China
_add("jp_n225", "日经225", AssetClass.EQUITY, "equity_jp", "JP", "^N225", PriceType.INDEX_CLOSE, "点", "JP", is_p0=True, is_core=True)
_add("jp_topx", "东证指数TOPIX", AssetClass.EQUITY, "equity_jp", "JP", "^TOPX", PriceType.INDEX_CLOSE, "点", "JP", fallback_symbols=("^TOPIX",))
_add("kr_kospi", "韩国KOSPI", AssetClass.EQUITY, "equity_kr", "KR", "^KS11", PriceType.INDEX_CLOSE, "点", "KR", is_p0=True, is_core=True)
_add("kr_kosdaq", "韩国KOSDAQ", AssetClass.EQUITY, "equity_kr", "KR", "^KQ11", PriceType.INDEX_CLOSE, "点", "KR")
_add("sg_sti", "新加坡海峡时报", AssetClass.EQUITY, "equity_sg", "SG", "^STI", PriceType.INDEX_CLOSE, "点", "SG", is_p0=True, is_core=True)
_add("my_klci", "马来西亚KLCI", AssetClass.EQUITY, "equity_my", "MY", "^KLSE", PriceType.INDEX_CLOSE, "点", "MY", is_p0=True, is_core=True)
_add("vn_vnindex", "越南VN指数", AssetClass.EQUITY, "equity_vn", "VN", "^VNINDEX", PriceType.INDEX_CLOSE, "点", "VN", fallback_symbols=("^VN",), is_p0=True, is_core=True)
_add("au_asx200", "澳大利亚ASX200", AssetClass.EQUITY, "equity_au", "AU", "^AXJO", PriceType.INDEX_CLOSE, "点", "AU", is_p0=True, is_core=True)
_add("nz_nzx50", "新西兰NZX50", AssetClass.EQUITY, "equity_nz", "NZ", "^NZ50", PriceType.INDEX_CLOSE, "点", "NZ", is_p0=True, is_core=True)

# Europe: pan-European and UK only
_add("eu_stoxx600", "泛欧STOXX600", AssetClass.EQUITY, "equity_eu", "EU", "^STOXX", PriceType.INDEX_CLOSE, "点", "SXXP", is_p0=True, is_core=True)
_add("uk_ftse100", "英国富时100", AssetClass.EQUITY, "equity_uk", "UK", "^FTSE", PriceType.INDEX_CLOSE, "点", "UK", is_p0=True, is_core=True)

# ---------------------------------------------------------------------------
# Government bond yields
# ---------------------------------------------------------------------------
for _id, _name, _series, _market, _p0 in [
    ("us_y_3m", "美国3个月国债收益率", "DGS3MO", "US", False),
    ("us_y_2y", "美国2年期国债收益率", "DGS2", "US", True),
    ("us_y_5y", "美国5年期国债收益率", "DGS5", "US", False),
    ("us_y_10y", "美国10年期国债收益率", "DGS10", "US", True),
    ("us_y_30y", "美国30年期国债收益率", "DGS30", "US", False),
]:
    _add(_id, _name, AssetClass.RATES, "rates_govt", _market, _series, PriceType.YIELD_PCT, "%", _market, source_priority=("fred",), is_p0=_p0, is_core=_p0, display_precision=1)

_add("us_term_premium_10y", "美国10年期期限溢价(ACM)", AssetClass.RATES, "rates_term_premium", "US", "ACMTP10", PriceType.YIELD_PCT, "%", "US", source_priority=("fred",), display_precision=1, notes="纽约联储ACM 10年期期限溢价")

for _id, _name, _series, _market, _p0, _notes in [
    ("jp_y_10y", "日本10年期国债收益率", "JP10Y", "JP", True, "日本财务省JGB日频（Pipeworx / 财务省CSV）"),
    ("jp_y_2y", "日本2年期国债收益率", "JP2Y", "JP", False, "日本财务省JGB日频（Pipeworx / 财务省CSV）"),
    ("jp_y_30y", "日本30年期国债收益率", "JP30Y", "JP", False, "日本财务省JGB日频（Pipeworx / 财务省CSV）"),
    ("de_y_10y", "德国10年期国债收益率", "DE10Y", "DE", True, "德国央行BBSSY日频"),
    ("de_y_2y", "德国2年期国债收益率", "DE2Y", "DE", False, "德国央行BBSSY日频"),
    ("de_y_30y", "德国30年期国债收益率", "DE30Y", "DE", False, "德国央行BBSSY日频"),
    ("fr_y_10y", "法国10年期国债收益率", "FR10Y", "FR", True, "法国恒定期限TEC；Banque de France日频"),
    ("fr_y_2y", "法国2年期国债收益率", "FR2Y", "FR", False, "法国恒定期限TEC；Banque de France日频"),
    ("uk_y_10y", "英国10年期国债收益率", "GB10Y", "UK", False, "补充指标（非P0/非核心，仍采集展示并保留延迟标识）；BoE IADB IUDMNPY 10年名义平价收益率；下个伦敦工作日中午前发布，滞后仅作参考，不回退其他来源"),
    ("uk_y_2y", "英国2年期国债收益率", "GB2Y", "UK", False, "BoE IADB未提供2年；不回退Yahoo/Fred"),
    ("cn_y_10y", "中国10年期国债收益率", "CN10Y", "CN", True, "东方财富国债收益率；与中债5/10/30Y核对"),
    ("cn_y_2y", "中国2年期国债收益率", "CN2Y", "CN", False, "东方财富国债收益率"),
    ("cn_y_5y", "中国5年期国债收益率", "CN5Y", "CN", False, "东方财富国债收益率；与中债5Y核对"),
    ("cn_y_30y", "中国30年期国债收益率", "CN30Y", "CN", False, "东方财富国债收益率；与中债30Y核对"),
]:
    _add(_id, _name, AssetClass.RATES, "rates_govt", _market, _series, PriceType.YIELD_PCT, "%", _market, source_priority=("global_rates",), is_p0=_p0, is_core=_p0, display_precision=1, notes=_notes)

# UK SONIA OIS zero-coupon spot curve (BoE OIS spot data; non-P0 reference).
_add("uk_sonia_ois_1y", "英国SONIA OIS 1年零息即期", AssetClass.RATES, "rates_uk_ois", "UK", "UK_SONIA_OIS_1Y", PriceType.OIS, "%", "UK", source_priority=("global_rates",), is_p0=False, display_precision=1, notes="BoE OIS spot zero-coupon curve 1Y; lagged reference, non-P0")
_add("uk_sonia_ois_2y", "英国SONIA OIS 2年零息即期", AssetClass.RATES, "rates_uk_ois", "UK", "UK_SONIA_OIS_2Y", PriceType.OIS, "%", "UK", source_priority=("global_rates",), is_p0=False, display_precision=1, notes="BoE OIS spot zero-coupon curve 2Y; lagged reference, non-P0")
_add("uk_sonia_ois_5y", "英国SONIA OIS 5年零息即期", AssetClass.RATES, "rates_uk_ois", "UK", "UK_SONIA_OIS_5Y", PriceType.OIS, "%", "UK", source_priority=("global_rates",), is_p0=False, display_precision=1, notes="BoE OIS spot zero-coupon curve 5Y; lagged reference, non-P0")
_add("uk_sonia_ois_10y", "英国SONIA OIS 10年零息即期", AssetClass.RATES, "rates_uk_ois", "UK", "UK_SONIA_OIS_10Y", PriceType.OIS, "%", "UK", source_priority=("global_rates",), is_p0=False, display_precision=1, notes="BoE OIS spot zero-coupon curve 10Y; lagged reference, non-P0")

# ---------------------------------------------------------------------------
# Money markets / policy / OIS / IRS / NCD / meeting pricing
# ---------------------------------------------------------------------------
_add("cn_fr007", "中国FR007", AssetClass.RATES, "rates_cn_money", "CN", "FR007", PriceType.MONEY_MARKET, "%", "CN", source_priority=("chinamoney",), is_p0=True, display_precision=1)
_add("cn_shibor3m", "中国Shibor3M", AssetClass.RATES, "rates_cn_money", "CN", "SHIBOR3M", PriceType.MONEY_MARKET, "%", "CN", source_priority=("chinamoney",), is_p0=True, display_precision=1)
for _id, _name, _series in [
    ("cn_fr007_irs_1y", "FR007 IRS 1年", "FR007IRS1Y"),
    ("cn_fr007_irs_2y", "FR007 IRS 2年", "FR007IRS2Y"),
    ("cn_fr007_irs_5y", "FR007 IRS 5年", "FR007IRS5Y"),
    ("cn_fr007_irs_10y", "FR007 IRS 10年", "FR007IRS10Y"),
    ("cn_shibor3m_irs_1y", "Shibor3M IRS 1年", "SHIBOR3MIRS1Y"),
    ("cn_shibor3m_irs_2y", "Shibor3M IRS 2年", "SHIBOR3MIRS2Y"),
    ("cn_shibor3m_irs_5y", "Shibor3M IRS 5年", "SHIBOR3MIRS5Y"),
    ("cn_shibor3m_irs_10y", "Shibor3M IRS 10年", "SHIBOR3MIRS10Y"),
]:
    _add(_id, _name, AssetClass.RATES, "rates_cn_irs", "CN", _series, PriceType.IRS, "%", "CN", source_priority=("chinamoney",), display_precision=1)
_add("cn_policy_lpr1y", "中国1年期LPR", AssetClass.RATES, "rates_cn_policy", "CN", "LPR1Y", PriceType.POLICY_RATE, "%", "CN", source_priority=("chinamoney",), display_precision=1)
_add("cn_policy_repo7d", "中国7天逆回购政策利率", AssetClass.RATES, "rates_cn_policy", "CN", "REPO7D", PriceType.POLICY_RATE, "%", "CN", source_priority=("chinamoney",), display_precision=1)
_add("cn_ncd_1y_aaa", "中国1年期AAA同业存单", AssetClass.RATES, "rates_cn_ncd", "CN", "NCD1YAAA", PriceType.MONEY_MARKET, "%", "CN", source_priority=("chinamoney",), display_precision=1)

_add("us_sofr", "美国SOFR", AssetClass.RATES, "rates_us_money", "US", "SOFR", PriceType.MONEY_MARKET, "%", "US", source_priority=("fred",), display_precision=1)
_add("us_effr", "美国EFFR", AssetClass.RATES, "rates_us_money", "US", "EFFR", PriceType.MONEY_MARKET, "%", "US", source_priority=("fred",), display_precision=1)
_add("us_fed_target_upper", "美联储目标利率上限", AssetClass.RATES, "rates_us_policy", "US", "DFEDTARU", PriceType.POLICY_RATE, "%", "US", source_priority=("fred",), display_precision=1)
_add("us_fed_target_lower", "美联储目标利率下限", AssetClass.RATES, "rates_us_policy", "US", "DFEDTARL", PriceType.POLICY_RATE, "%", "US", source_priority=("fred",), display_precision=1)
_add("us_ois_2y", "美国SOFR OIS 2年", AssetClass.RATES, "rates_ois", "US", "SOFR_OIS_2Y", PriceType.OIS, "%", "US", source_priority=("global_rates",), display_precision=1, notes="仅曲线水平；会议概率须由独立期货/远期曲线计算，不得由OIS点差推降息概率")
_add("us_meeting_prob", "美联储会议定价(概率)", AssetClass.RATES, "rates_meeting", "US", "FOMC_MEETING", PriceType.OIS, "%", "US", computed=True, notes="仅在有独立期货/远期输入时计算，否则标记不可用")
_add("ecb_policy_depo", "欧央行存款便利利率", AssetClass.RATES, "rates_eu_policy", "EU", "ECB_DFR", PriceType.POLICY_RATE, "%", "EU", source_priority=("global_rates",), display_precision=1)
_add("boj_policy", "日本央行政策利率", AssetClass.RATES, "rates_jp_policy", "JP", "BOJ_POLICY", PriceType.POLICY_RATE, "%", "JP", source_priority=("global_rates",), display_precision=1)
_add("boe_policy", "英国央行银行利率", AssetClass.RATES, "rates_uk_policy", "UK", "BOE_BANK_RATE", PriceType.POLICY_RATE, "%", "UK", source_priority=("global_rates",), display_precision=1)

# ---------------------------------------------------------------------------
# FX (quotes; currency strength is computed separately)
# ---------------------------------------------------------------------------
_fx = [
    ("dxy", "美元指数DXY", "^NYICDX", "USD", True),
    ("eurusd", "欧元/美元", "EURUSD=X", "EUR", True),
    ("usdjpy", "美元/日元", "USDJPY=X", "JPY", True),
    ("gbpusd", "英镑/美元", "GBPUSD=X", "GBP", True),
    ("usdchf", "美元/瑞郎", "USDCHF=X", "CHF", True),
    ("audusd", "澳元/美元", "AUDUSD=X", "AUD", True),
    ("nzdusd", "新西兰元/美元", "NZDUSD=X", "NZD", True),
    ("usdcad", "美元/加元", "USDCAD=X", "CAD", True),
    ("usdnok", "美元/挪威克朗", "USDNOK=X", "NOK", True),
    ("usdsek", "美元/瑞典克朗", "USDSEK=X", "SEK", True),
    ("usdcny", "美元/人民币(在岸)", "USDCNY=X", "CNY", True),
    ("usdcnh", "美元/离岸人民币", "USDCNH=X", "CNH", True),
    ("usdkrw", "美元/韩元", "USDKRW=X", "KRW", False),
    ("usdsgd", "美元/新加坡元", "USDSGD=X", "SGD", False),
]
for _id, _name, _symbol, _ccy, _p0 in _fx:
    _add(_id, _name, AssetClass.FX, "fx_major", "GLOBAL", _symbol, PriceType.FX, "报价", "FX", currency=_ccy, is_p0=_p0, is_core=_p0, display_precision=1)

# ---------------------------------------------------------------------------
# Commodities & BTC
# ---------------------------------------------------------------------------
_commodities = [
    ("gold_spot", "黄金现货", "XAUUSD=X", PriceType.SPOT, "美元/盎司", "", True, True),
    ("silver_spot", "白银现货", "XAGUSD=X", PriceType.SPOT, "美元/盎司", "", True, True),
    ("wti", "WTI原油(NYMEX CL)", "CL=F", PriceType.FUTURES_CLOSE, "美元/桶", "", True, True),
    ("brent", "布伦特原油(NYMEX BZ)", "BZ=F", PriceType.FUTURES_CLOSE, "美元/桶", "", True, True),
    ("copper", "铜(COMEX HG)", "HG=F", PriceType.FUTURES_CLOSE, "美元/磅", "", True, True),
    ("natgas", "天然气(HH)", "NG=F", PriceType.FUTURES_CLOSE, "美元/百万英热", "", True, True),
    ("corn", "玉米", "ZC=F", PriceType.FUTURES_CLOSE, "美分/蒲式耳", "", True, True),
    ("wheat", "小麦", "ZW=F", PriceType.FUTURES_CLOSE, "美分/蒲式耳", "", True, True),
    ("soybeans", "大豆", "ZS=F", PriceType.FUTURES_CLOSE, "美分/蒲式耳", "", True, True),
    ("btc", "比特币BTC", "BTC-USD", PriceType.CRYPTO, "美元", "", True, True),
]
for _id, _name, _symbol, _ptype, _unit, _fb, _p0, _core in _commodities:
    if _id in ("wti", "brent"):
        _notes = "期货行情仅按上一交易日"
    elif _id in ("gold_spot", "silver_spot"):
        _notes = "现货报价，不得退回GC=F/SI=F期货代理"
    else:
        _notes = ""
    _add(_id, _name, AssetClass.CRYPTO if _id == "btc" else AssetClass.COMMODITY, "crypto" if _id == "btc" else "commodity", "GLOBAL", _symbol, _ptype, _unit, "FX" if _ptype == PriceType.SPOT else "GLOBAL", fallback_symbols=(_fb,) if _fb else (), is_p0=_p0, is_core=_core, currency="USD", notes=_notes, display_precision=1)

# ---------------------------------------------------------------------------
# Volatility
# ---------------------------------------------------------------------------
_add("vix", "VIX波动率指数", AssetClass.VOLATILITY, "volatility", "US", "^VIX", PriceType.VOL_INDEX, "点", "US", is_p0=True, is_core=True)
_add("vix9d", "VIX9D", AssetClass.VOLATILITY, "volatility", "US", "^VIX9D", PriceType.VOL_INDEX, "点", "US")
_add("vix3m", "VIX3M", AssetClass.VOLATILITY, "volatility", "US", "^VIX3M", PriceType.VOL_INDEX, "点", "US")
_add("vix6m", "VIX6M波动率", AssetClass.VOLATILITY, "volatility", "US", "^VIX6M", PriceType.VOL_INDEX, "点", "US")
_add("vvix", "VVIX波动率指数", AssetClass.VOLATILITY, "volatility", "US", "^VVIX", PriceType.VOL_INDEX, "点", "US")
_add("skew", "SKEW偏度指数", AssetClass.VOLATILITY, "volatility", "US", "^SKEW", PriceType.VOL_INDEX, "点", "US")
_add("vxn", "纳斯达克100波动率VXN", AssetClass.VOLATILITY, "volatility", "US", "^VXN", PriceType.VOL_INDEX, "点", "US")
_add("vxo", "标普100波动率VXO", AssetClass.VOLATILITY, "volatility", "US", "^VXO", PriceType.VOL_INDEX, "点", "US", computed=True, notes="2021 年已停发")
_add("vxd", "VXD道指波动率指数", AssetClass.VOLATILITY, "volatility", "US", "^VXD", PriceType.VOL_INDEX, "点", "US")
_add("vxv", "标普500三个月波动率VXV", AssetClass.VOLATILITY, "volatility", "US", "^VXV", PriceType.VOL_INDEX, "点", "US", computed=True, notes="旧代码，现为 ^VIX3M")
_add("shortvol", "SHORTVOL反向VIX期货指数", AssetClass.VOLATILITY, "volatility", "US", "^SHORTVOL", PriceType.VOL_INDEX, "点", "US", notes="Cboe SHORTVOL：反向VIX期货指数")
_add("vin", "VIN近月SPX期权波动率", AssetClass.VOLATILITY, "volatility", "US", "^VIN", PriceType.VOL_INDEX, "点", "US", notes="Cboe VIN：近月SPX期权波动率")
_add("v2tx", "VSTOXX欧洲波动率指数", AssetClass.VOLATILITY, "volatility", "EU", "^V2TX", PriceType.VOL_INDEX, "点", "EUREX", notes="STOXX VSTOXX（ISIN DE000A0C3QF1）；缺口回退STOXX官网V2TX")
_add("gvz", "黄金波动率GVZ", AssetClass.VOLATILITY, "volatility", "US", "^GVZ", PriceType.VOL_INDEX, "点", "US")
_add("ovx", "原油波动率OVX", AssetClass.VOLATILITY, "volatility", "US", "^OVX", PriceType.VOL_INDEX, "点", "US")
_add("move", "MOVE债券波动率指数", AssetClass.VOLATILITY, "volatility", "US", "^MOVE", PriceType.VOL_INDEX, "点", "US", is_p0=True, is_core=True)

# ---------------------------------------------------------------------------
# Futures contract families (actual contracts / continuous)
# ---------------------------------------------------------------------------
FUTURES_FAMILIES: dict[str, dict[str, str]] = {
    "wti": {"name_zh": "WTI原油", "exchange": "NYMEX", "root": "CL", "spot_instrument": "", "unit": "美元/桶", "currency": "USD"},
    "brent": {"name_zh": "布伦特原油", "exchange": "NYMEX", "root": "BZ", "spot_instrument": "", "unit": "美元/桶", "currency": "USD"},
    "gold": {"name_zh": "黄金", "exchange": "COMEX", "root": "GC", "spot_instrument": "gold_spot", "unit": "美元/盎司", "currency": "USD"},
    "silver": {"name_zh": "白银", "exchange": "COMEX", "root": "SI", "spot_instrument": "silver_spot", "unit": "美元/盎司", "currency": "USD"},
    "copper": {"name_zh": "铜", "exchange": "COMEX", "root": "HG", "spot_instrument": "", "unit": "美元/磅", "currency": "USD"},
    "natgas": {"name_zh": "天然气", "exchange": "NYMEX", "root": "NG", "spot_instrument": "", "unit": "美元/百万英热", "currency": "USD"},
    "corn": {"name_zh": "玉米", "exchange": "CBOT", "root": "ZC", "spot_instrument": "", "unit": "美分/蒲式耳", "currency": "USD"},
    "wheat": {"name_zh": "小麦", "exchange": "CBOT", "root": "ZW", "spot_instrument": "", "unit": "美分/蒲式耳", "currency": "USD"},
    "soybeans": {"name_zh": "大豆", "exchange": "CBOT", "root": "ZS", "spot_instrument": "", "unit": "美分/蒲式耳", "currency": "USD"},
}

# ---------------------------------------------------------------------------
# CFTC markets (Disaggregated commodity futures-only + TFF futures-only)
# ---------------------------------------------------------------------------
CFTC_MARKETS: list[dict[str, str]] = [
    {"id": "cftc_wti", "name_zh": "WTI原油", "report_type": "disaggregated", "match": "CRUDE OIL, LIGHT SWEET - NEW YORK MERCANTILE EXCHANGE"},
    {"id": "cftc_gold", "name_zh": "黄金", "report_type": "disaggregated", "match": "GOLD - COMMODITY EXCHANGE INC."},
    {"id": "cftc_silver", "name_zh": "白银", "report_type": "disaggregated", "match": "SILVER - COMMODITY EXCHANGE INC."},
    {"id": "cftc_copper", "name_zh": "铜", "report_type": "disaggregated", "match": "COPPER- #1 - COMMODITY EXCHANGE INC."},
    {"id": "cftc_natgas", "name_zh": "天然气", "report_type": "disaggregated", "match": "NATURAL GAS - NEW YORK MERCANTILE EXCHANGE"},
    {"id": "cftc_corn", "name_zh": "玉米", "report_type": "disaggregated", "match": "CORN - CHICAGO BOARD OF TRADE"},
    {"id": "cftc_wheat", "name_zh": "小麦", "report_type": "disaggregated", "match": "WHEAT-SRW - CHICAGO BOARD OF TRADE"},
    {"id": "cftc_soybeans", "name_zh": "大豆", "report_type": "disaggregated", "match": "SOYBEANS - CHICAGO BOARD OF TRADE"},
    {"id": "cftc_spx", "name_zh": "标普500(TFF)", "report_type": "tff", "match": "E-MINI S&P 500"},
    {"id": "cftc_ndx", "name_zh": "纳斯达克100(TFF)", "report_type": "tff", "match": "NASDAQ MINI"},
    {"id": "cftc_ust10y", "name_zh": "美国10年期国债(TFF)", "report_type": "tff", "match": "UST 10Y NOTE"},
    {"id": "cftc_usd", "name_zh": "美元指数(TFF)", "report_type": "tff", "match": "U.S. DOLLAR INDEX"},
    {"id": "cftc_vix", "name_zh": "VIX(TFF)", "report_type": "tff", "match": "VIX FUTURES"},
    {"id": "cftc_eur", "name_zh": "欧元(TFF)", "report_type": "tff", "match": "EURO FX", "code": "099741"},
    {"id": "cftc_jpy", "name_zh": "日元(TFF)", "report_type": "tff", "match": "JAPANESE YEN", "code": "097741"},
]

# Daily-close universe (FX / spot / BTC) — collected via history, not snapshots.
DAILY_CLOSE_IDS: tuple[str, ...] = (
    "dxy", "eurusd", "usdjpy", "gbpusd", "usdchf", "audusd", "nzdusd", "usdcad",
    "usdnok", "usdsek", "usdcny", "usdcnh", "usdkrw", "usdsgd",
    "gold_spot", "silver_spot", "btc",
)

# Kept empty for compatibility with callers that still reference the old name.
SNAPSHOT_INSTRUMENTS: tuple[str, ...] = ()

INSTRUMENTS: dict[str, Instrument] = {i.id: i for i in _INSTRUMENTS}
INSTRUMENT_LIST: tuple[Instrument, ...] = tuple(_INSTRUMENTS)


def get_instrument(instrument_id: str) -> Instrument:
    return INSTRUMENTS[instrument_id]


def p0_instruments() -> list[Instrument]:
    return [i for i in INSTRUMENT_LIST if i.is_p0 and not i.computed]


def core_instruments() -> list[Instrument]:
    return [i for i in INSTRUMENT_LIST if i.is_core and not i.computed]


def instruments_by_group() -> dict[str, list[Instrument]]:
    out: dict[str, list[Instrument]] = {}
    for inst in INSTRUMENT_LIST:
        out.setdefault(inst.group, []).append(inst)
    return out
