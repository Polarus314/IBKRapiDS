#!/usr/bin/env python3
"""Fetch IBKR option positions, print them, or serve matrix data for a web frontend."""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlsplit

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.contract import ContractDetails
from ibapi.wrapper import EWrapper


BASE_DIR = Path(__file__).resolve().parent
FRONTEND_FILE = BASE_DIR / "option_matrix.html"
MARKET_FRONTEND_FILE = BASE_DIR / "market_browser.html"
STRESS_FRONTEND_FILE = BASE_DIR / "stress_test.html"
OPTION_SECURITY_TYPES = {"OPT", "FOP"}
LAST_PRICE_TICK_TYPES = {4, 68}
CLOSE_PRICE_TICK_TYPES = {9, 75}
BID_PRICE_TICK_TYPES = {1, 66}
ASK_PRICE_TICK_TYPES = {2, 67}
MARKET_BENIGN_ERROR_CODES = {300, 366, 2104, 2106, 2107, 2108, 2158, 2176, 10092, 10167}
MARKET_RECOVERABLE_REQ_ERROR_CODES = {200, 321, 354, 366, 10168}
MARKET_CLIENT_ID_LOCK = threading.Lock()
MARKET_CLIENT_ID_SEQ = 0


@dataclass(frozen=True)
class InstrumentSpec:
    symbol: str
    sec_type: str
    exchange: str
    currency: str = "USD"
    label: str = ""
    asset_class: str = ""
    expiry: str = ""
    primary_exchange: str = ""


@dataclass(frozen=True)
class FetchConfig:
    host: str
    port: int
    client_id: int
    timeout: float
    include_accounts: tuple[str, ...]
    exclude_accounts: tuple[str, ...]


@dataclass(frozen=True)
class OptionPosition:
    account: str
    underlying: str
    right: str
    expiry_raw: str
    expiry_display: str
    expiry_sort: tuple[int, int, int]
    strike: float
    position: float
    average_cost: float
    multiplier: str
    local_symbol: str
    exchange: str
    currency: str
    trading_class: str
    con_id: int


@dataclass(frozen=True)
class UnderlyingPosition:
    account: str
    underlying: str
    sec_type: str
    contract_month_raw: str
    contract_month_display: str
    position: float
    average_cost: float
    multiplier: str
    local_symbol: str
    exchange: str
    currency: str
    con_id: int
    market_price: float | None = None
    market_value: float | None = None


@dataclass(frozen=True)
class FetchResult:
    fetched_at: str
    managed_accounts: tuple[str, ...]
    selected_accounts: tuple[str, ...]
    notices: tuple[str, ...]
    warnings: tuple[str, ...]
    positions: tuple[OptionPosition, ...]
    underlying_positions: tuple[UnderlyingPosition, ...]


DEFAULT_MARKET_WATCHLIST: tuple[InstrumentSpec, ...] = (
    InstrumentSpec("AAPL", "STK", "SMART", "USD", "Apple", "stock", "", "NASDAQ"),
    InstrumentSpec("MSFT", "STK", "SMART", "USD", "Microsoft", "stock", "", "NASDAQ"),
    InstrumentSpec("NVDA", "STK", "SMART", "USD", "NVIDIA", "stock", "", "NASDAQ"),
    InstrumentSpec("SPY", "STK", "SMART", "USD", "SPDR S&P 500", "etf", "", "ARCA"),
    InstrumentSpec("QQQ", "STK", "SMART", "USD", "Invesco QQQ", "etf", "", "NASDAQ"),
    InstrumentSpec("GLD", "STK", "SMART", "USD", "SPDR Gold Trust", "etf", "", "ARCA"),
    InstrumentSpec("TLT", "STK", "SMART", "USD", "iShares 20+ Year Treasury", "etf", "", "NASDAQ"),
    InstrumentSpec("ES", "CONTFUT", "CME", "USD", "E-mini S&P", "futures"),
    InstrumentSpec("NQ", "CONTFUT", "CME", "USD", "E-mini Nasdaq", "futures"),
    InstrumentSpec("CL", "CONTFUT", "NYMEX", "USD", "WTI Crude Oil", "futures"),
    InstrumentSpec("GC", "CONTFUT", "COMEX", "USD", "Gold Futures", "futures"),
    InstrumentSpec("HG", "CONTFUT", "COMEX", "USD", "Copper Futures", "futures"),
)

MARKET_TIMEFRAME_CONFIG: dict[str, dict[str, str]] = {
    "1d": {"label": "分时", "duration": "1 D", "bar_size": "1 min", "chart_type": "line"},
    "5d": {"label": "5日", "duration": "5 D", "bar_size": "15 mins", "chart_type": "line"},
    "day": {"label": "日K", "duration": "6 M", "bar_size": "1 day", "chart_type": "candlestick"},
    "week": {"label": "周K", "duration": "2 Y", "bar_size": "1 week", "chart_type": "candlestick"},
    "month": {"label": "月K", "duration": "5 Y", "bar_size": "1 month", "chart_type": "candlestick"},
    "year": {"label": "年K", "duration": "10 Y", "bar_size": "1 month", "chart_type": "candlestick"},
}
STRESS_TARGET_SYMBOLS = ("HG", "MHG")
STRESS_DEFAULT_MOVE_MIN_PCT = -30.0
STRESS_DEFAULT_MOVE_MAX_PCT = 30.0
STRESS_DEFAULT_STEP_PCT = 3.0
STRESS_DEFAULT_MARGIN_PROXY_RATE_PCT = 12.0
STRESS_ACCOUNT_SUMMARY_TAGS = (
    "NetLiquidation",
    "MaintMarginReq",
    "InitMarginReq",
    "AvailableFunds",
    "ExcessLiquidity",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Connect to IBKR TWS/Gateway, fetch option positions, and either print them "
            "or serve an option matrix web frontend."
        )
    )
    parser.add_argument("--host", default="127.0.0.1", help="IBKR host, default: 127.0.0.1")
    parser.add_argument("--port", type=int, default=7496, help="IBKR port, default: 7496")
    parser.add_argument("--client-id", type=int, default=101, help="Client ID, default: 101")
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Timeout in seconds for connection and position retrieval, default: 20",
    )
    parser.add_argument(
        "--include-account",
        action="append",
        default=[],
        help="Only include this account. Repeat the flag to include multiple accounts.",
    )
    parser.add_argument(
        "--exclude-account",
        action="append",
        default=[],
        help="Exclude this account. Repeat the flag to exclude multiple accounts.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Run a local HTTP server and serve the HTML option matrix frontend.",
    )
    parser.add_argument(
        "--http-host",
        default="127.0.0.1",
        help="HTTP server host for frontend/API, default: 127.0.0.1",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=8080,
        help="HTTP server port for frontend/API, default: 8080",
    )
    parser.add_argument(
        "--cache-ttl",
        type=float,
        default=15.0,
        help="Cache seconds for HTTP API snapshots, default: 15",
    )
    return parser.parse_args()


def build_fetch_config(args: argparse.Namespace) -> FetchConfig:
    return FetchConfig(
        host=args.host,
        port=args.port,
        client_id=args.client_id,
        timeout=args.timeout,
        include_accounts=tuple(args.include_account),
        exclude_accounts=tuple(args.exclude_account),
    )


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def next_market_client_id(base_client_id: int) -> int:
    global MARKET_CLIENT_ID_SEQ
    with MARKET_CLIENT_ID_LOCK:
        MARKET_CLIENT_ID_SEQ += 1
        return base_client_id + 2000 + MARKET_CLIENT_ID_SEQ


def dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def normalize_expiry(expiry_raw: str) -> tuple[str, tuple[int, int, int]]:
    digits = "".join(char for char in expiry_raw if char.isdigit())
    if len(digits) >= 8:
        dt = datetime.strptime(digits[:8], "%Y%m%d").date()
        return dt.isoformat(), (dt.year, dt.month, dt.day)
    if len(digits) >= 6:
        dt = datetime.strptime(digits[:6], "%Y%m").date()
        return dt.strftime("%Y-%m"), (dt.year, dt.month, 1)
    return expiry_raw or "UNKNOWN", (date.max.year, date.max.month, date.max.day)


def right_label(right: str) -> str:
    mapping = {"C": "Call", "P": "Put"}
    return mapping.get((right or "").upper(), right or "Unknown")


def sort_account_codes(accounts: Iterable[str]) -> list[str]:
    return sorted(set(account for account in accounts if account))


def normalize_signed_number(value: float, digits: int = 6) -> float:
    rounded = round(float(value), digits)
    return 0.0 if rounded == -0.0 else rounded


def contract_multiplier_value(multiplier: str) -> float:
    try:
        parsed = float(multiplier)
        if math.isfinite(parsed) and parsed != 0:
            return parsed
    except (TypeError, ValueError):
        pass
    return 100.0


def underlying_multiplier_value(multiplier: str, sec_type: str) -> float:
    try:
        parsed = float(multiplier)
        if math.isfinite(parsed) and parsed != 0:
            return parsed
    except (TypeError, ValueError):
        pass

    if sec_type == "STK":
        return 1.0
    return 1.0


def choose_market_price(snapshot: dict[str, float | None]) -> float | None:
    last_price = snapshot.get("last")
    if last_price is not None:
        return normalize_signed_number(last_price)

    close_price = snapshot.get("close")
    if close_price is not None:
        return normalize_signed_number(close_price)

    bid_price = snapshot.get("bid")
    ask_price = snapshot.get("ask")
    if bid_price is not None and ask_price is not None:
        return normalize_signed_number((bid_price + ask_price) / 2.0)
    if bid_price is not None:
        return normalize_signed_number(bid_price)
    if ask_price is not None:
        return normalize_signed_number(ask_price)
    return None


def clone_contract(contract: Contract) -> Contract:
    clone = Contract()
    clone.conId = contract.conId
    clone.symbol = contract.symbol
    clone.secType = contract.secType
    clone.exchange = contract.exchange
    clone.currency = contract.currency
    clone.localSymbol = contract.localSymbol
    clone.lastTradeDateOrContractMonth = contract.lastTradeDateOrContractMonth
    clone.multiplier = contract.multiplier
    clone.tradingClass = contract.tradingClass
    primary_exchange = getattr(contract, "primaryExchange", "")
    if primary_exchange:
        clone.primaryExchange = primary_exchange
    return clone


def instrument_key(spec: InstrumentSpec) -> str:
    return "|".join(
        [
            spec.symbol.upper(),
            spec.sec_type.upper(),
            spec.exchange.upper(),
            spec.currency.upper(),
            spec.expiry.upper(),
            spec.primary_exchange.upper(),
        ]
    )


def normalize_asset_class(asset_class: str, sec_type: str) -> str:
    if asset_class:
        return asset_class.lower()

    sec = sec_type.upper()
    if sec in {"FUT", "CONTFUT"}:
        return "futures"
    if sec == "STK":
        return "stock"
    return sec.lower()


def build_contract_from_spec(spec: InstrumentSpec) -> Contract:
    contract = Contract()
    contract.symbol = spec.symbol.upper()
    contract.secType = spec.sec_type.upper()
    contract.exchange = spec.exchange.upper()
    contract.currency = (spec.currency or "USD").upper()

    if spec.primary_exchange:
        contract.primaryExchange = spec.primary_exchange.upper()
    if spec.expiry:
        contract.lastTradeDateOrContractMonth = spec.expiry
    return contract


def enrich_spec_with_contract_details(spec: InstrumentSpec, contract: Contract) -> InstrumentSpec:
    resolved_expiry = (
        spec.expiry
        or (getattr(contract, "lastTradeDateOrContractMonth", "") or "").strip()
    )
    resolved_exchange = (getattr(contract, "exchange", "") or spec.exchange).strip().upper()
    resolved_currency = (getattr(contract, "currency", "") or spec.currency or "USD").strip().upper()
    resolved_primary_exchange = (
        (getattr(contract, "primaryExchange", "") or spec.primary_exchange).strip().upper()
    )

    return InstrumentSpec(
        symbol=spec.symbol.upper(),
        sec_type=spec.sec_type.upper(),
        exchange=resolved_exchange or spec.exchange.upper(),
        currency=resolved_currency or "USD",
        label=spec.label,
        asset_class=spec.asset_class,
        expiry=resolved_expiry,
        primary_exchange=resolved_primary_exchange,
    )


def parse_instrument_spec_query(query: dict[str, list[str]]) -> InstrumentSpec | None:
    symbol = query.get("symbol", [""])[0].strip().upper()
    if not symbol:
        return None

    sec_type = query.get("secType", ["STK"])[0].strip().upper() or "STK"
    exchange = query.get("exchange", ["SMART"])[0].strip().upper() or "SMART"
    currency = query.get("currency", ["USD"])[0].strip().upper() or "USD"
    expiry = query.get("expiry", [""])[0].strip()
    label = query.get("label", [""])[0].strip()
    asset_class = query.get("assetClass", [""])[0].strip().lower()
    primary_exchange = query.get("primaryExchange", [""])[0].strip().upper()

    return InstrumentSpec(
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        label=label,
        asset_class=asset_class,
        expiry=expiry,
        primary_exchange=primary_exchange,
    )


def to_iso_from_ib_datetime(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if text.isdigit() and len(text) == 8:
        dt = datetime.strptime(text, "%Y%m%d")
        return dt.strftime("%Y-%m-%d")
    if text.isdigit() and len(text) >= 10:
        dt = datetime.fromtimestamp(int(text[:10]))
        return dt.isoformat(timespec="seconds")

    cleaned = text.replace("  ", " ")
    if " " in cleaned:
        maybe_time = cleaned.split(" ")[-1]
        if ":" in maybe_time:
            cleaned = " ".join(cleaned.split(" ")[:2])
            try:
                dt = datetime.strptime(cleaned, "%Y%m%d %H:%M:%S")
                return dt.isoformat(timespec="seconds")
            except ValueError:
                pass

    try:
        dt = datetime.strptime(cleaned, "%Y%m%d")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return text


def safe_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def parse_percentage_query_value(
    query: dict[str, list[str]],
    key: str,
    default: float,
    min_value: float,
    max_value: float,
) -> float:
    raw_value = query.get(key, [str(default)])[0].strip()
    parsed = safe_float(raw_value)
    if parsed is None:
        return default
    return max(min(parsed, max_value), min_value)


def parse_stress_symbol_scope(query: dict[str, list[str]]) -> tuple[str, ...]:
    raw_scope = query.get("symbolScope", ["ALL"])[0].strip().upper()
    if raw_scope in {"ALL", "BOTH", "*"}:
        return STRESS_TARGET_SYMBOLS
    if raw_scope in STRESS_TARGET_SYMBOLS:
        return (raw_scope,)
    return STRESS_TARGET_SYMBOLS


def build_stress_move_grid(
    move_min_pct: float,
    move_max_pct: float,
    step_pct: float,
) -> list[float]:
    min_bps = int(round(move_min_pct * 100))
    max_bps = int(round(move_max_pct * 100))
    if min_bps > max_bps:
        min_bps, max_bps = max_bps, min_bps

    step_bps = max(1, int(round(step_pct * 100)))
    points: list[float] = []
    current = min_bps
    while current <= max_bps:
        points.append(normalize_signed_number(current / 100.0, 4))
        current += step_bps

    if points[-1] != normalize_signed_number(max_bps / 100.0, 4):
        points.append(normalize_signed_number(max_bps / 100.0, 4))
    if 0.0 not in points and min_bps < 0 < max_bps:
        points.append(0.0)
        points = sorted(points)
    return points


def normalize_hg_symbol(symbol: str) -> str:
    symbol_upper = (symbol or "").strip().upper()
    if symbol_upper in STRESS_TARGET_SYMBOLS:
        return symbol_upper
    return ""


def parse_multiplier(multiplier_text: str, sec_type: str) -> float:
    parsed = safe_float(multiplier_text)
    if parsed is not None and parsed > 0:
        return parsed
    if sec_type in OPTION_SECURITY_TYPES:
        return 100.0
    return 1.0


def option_intrinsic_value(right: str, strike: float, underlying_price: float) -> float:
    if right == "C":
        return max(underlying_price - strike, 0.0)
    if right == "P":
        return max(strike - underlying_price, 0.0)
    return 0.0


def sorted_expiry_labels(items: Iterable[OptionPosition]) -> list[str]:
    by_label: dict[str, tuple[int, int, int]] = {}
    for item in items:
        current = by_label.get(item.expiry_display)
        if current is None or item.expiry_sort < current:
            by_label[item.expiry_display] = item.expiry_sort
    return [label for label, _ in sorted(by_label.items(), key=lambda pair: pair[1])]


class IBOptionPositionApp(EWrapper, EClient):
    def __init__(self, timeout: float) -> None:
        EClient.__init__(self, self)
        self.timeout = timeout
        self.api_thread: threading.Thread | None = None

        self.connected_event = threading.Event()
        self.managed_accounts_event = threading.Event()
        self.positions_done_event = threading.Event()
        self.market_data_done_event = threading.Event()
        self.contract_details_done_event = threading.Event()
        self.account_summary_done_event = threading.Event()

        self.managed_accounts: list[str] = []
        self.error_messages: list[str] = []
        self.option_positions: list[OptionPosition] = []
        self.underlying_positions_raw: list[UnderlyingPosition] = []
        self.all_contracts: dict[int, Contract] = {}
        self.underlying_contracts: dict[int, Contract] = {}
        self.pending_contract_detail_req_ids: set[int] = set()
        self.contract_detail_req_to_conid: dict[int, int] = {}
        self.contract_details_by_conid: dict[int, Contract] = {}
        self.pending_market_data_req_ids: set[int] = set()
        self.market_data_req_to_conid: dict[int, int] = {}
        self.market_data_snapshots: dict[int, dict[str, float | None]] = {}
        self.market_prices_by_conid: dict[int, float | None] = {}
        self.next_contract_details_req_id = 800000
        self.next_market_data_req_id = 900000
        self.next_account_summary_req_id = 700000
        self.active_account_summary_req_id: int | None = None
        self.account_summary_by_account: dict[str, dict[str, float]] = {}

    def nextValidId(self, orderId: int) -> None:  # noqa: N802
        self.connected_event.set()

    def managedAccounts(self, accountsList: str) -> None:  # noqa: N802
        self.managed_accounts = [account.strip() for account in accountsList.split(",") if account.strip()]
        self.managed_accounts_event.set()

    def position(self, account: str, contract: Contract, position: float, avgCost: float) -> None:
        con_id = int(contract.conId or 0)
        if con_id:
            self.all_contracts[con_id] = clone_contract(contract)

        if contract.secType not in OPTION_SECURITY_TYPES:
            contract_month_display = ""
            if contract.lastTradeDateOrContractMonth:
                contract_month_display, _ = normalize_expiry(contract.lastTradeDateOrContractMonth)

            underlying_position = UnderlyingPosition(
                account=account,
                underlying=contract.symbol or "UNKNOWN",
                sec_type=contract.secType or "",
                contract_month_raw=contract.lastTradeDateOrContractMonth or "",
                contract_month_display=contract_month_display,
                position=normalize_signed_number(position),
                average_cost=normalize_signed_number(avgCost),
                multiplier=contract.multiplier or "",
                local_symbol=contract.localSymbol or "",
                exchange=contract.exchange or "",
                currency=contract.currency or "",
                con_id=con_id,
            )
            self.underlying_positions_raw.append(underlying_position)
            if underlying_position.con_id:
                self.underlying_contracts[underlying_position.con_id] = clone_contract(contract)
            return

        expiry_display, expiry_sort = normalize_expiry(contract.lastTradeDateOrContractMonth or "")
        self.option_positions.append(
            OptionPosition(
                account=account,
                underlying=contract.symbol or "UNKNOWN",
                right=(contract.right or "").upper(),
                expiry_raw=contract.lastTradeDateOrContractMonth or "",
                expiry_display=expiry_display,
                expiry_sort=expiry_sort,
                strike=normalize_signed_number(contract.strike or 0.0),
                position=normalize_signed_number(position),
                average_cost=normalize_signed_number(avgCost),
                multiplier=contract.multiplier or "",
                local_symbol=contract.localSymbol or "",
                exchange=contract.exchange or "",
                currency=contract.currency or "",
                trading_class=contract.tradingClass or "",
                con_id=con_id,
            )
        )

    def positionEnd(self) -> None:  # noqa: N802
        self.positions_done_event.set()

    def tickPrice(self, reqId: int, tickType: int, price: float, attrib: Any) -> None:  # noqa: N802
        if reqId not in self.market_data_snapshots:
            return

        if price <= 0:
            return

        snapshot = self.market_data_snapshots[reqId]
        if tickType in LAST_PRICE_TICK_TYPES:
            snapshot["last"] = price
        elif tickType in CLOSE_PRICE_TICK_TYPES:
            snapshot["close"] = price
        elif tickType in BID_PRICE_TICK_TYPES:
            snapshot["bid"] = price
        elif tickType in ASK_PRICE_TICK_TYPES:
            snapshot["ask"] = price

    def tickSnapshotEnd(self, reqId: int) -> None:  # noqa: N802
        self.finalize_market_data_request(reqId)

    def contractDetails(self, reqId: int, contractDetails: ContractDetails) -> None:  # noqa: N802
        con_id = self.contract_detail_req_to_conid.get(reqId)
        if con_id is None or con_id in self.contract_details_by_conid:
            return
        self.contract_details_by_conid[con_id] = clone_contract(contractDetails.contract)

    def contractDetailsEnd(self, reqId: int) -> None:  # noqa: N802
        self.finalize_contract_details_request(reqId)

    def accountSummary(
        self,
        reqId: int,
        account: str,
        tag: str,
        value: str,
        currency: str,
    ) -> None:  # noqa: N802
        if reqId != self.active_account_summary_req_id:
            return
        parsed = safe_float(value)
        if parsed is None:
            return
        row = self.account_summary_by_account.setdefault(account, {})
        row[tag] = normalize_signed_number(parsed, 4)

    def accountSummaryEnd(self, reqId: int) -> None:  # noqa: N802
        if reqId == self.active_account_summary_req_id:
            self.account_summary_done_event.set()

    def error(self, reqId: int, errorCode: int, errorString: str, advancedOrderRejectJson: str = "") -> None:
        benign_codes = {2104, 2106, 2107, 2108, 2158, 10167}
        if errorCode in benign_codes:
            return

        message = f"IBKR error reqId={reqId} code={errorCode}: {errorString}"
        self.error_messages.append(message)

        if errorCode in {502, 504, 1100, 1300}:
            self.connected_event.set()
            self.managed_accounts_event.set()
            self.positions_done_event.set()
            self.contract_details_done_event.set()
            self.market_data_done_event.set()
            self.account_summary_done_event.set()

        if reqId in self.contract_detail_req_to_conid and errorCode in {200, 321, 366}:
            self.finalize_contract_details_request(reqId)

        if reqId in self.market_data_req_to_conid and errorCode in {200, 354, 10168}:
            self.finalize_market_data_request(reqId)

        if reqId == self.active_account_summary_req_id and errorCode in {200, 321, 366}:
            self.account_summary_done_event.set()

    def start(self, host: str, port: int, client_id: int) -> None:
        self.connect(host, port, client_id)
        self.api_thread = threading.Thread(target=self.run, name="ibkr-api-loop", daemon=True)
        self.api_thread.start()

    def stop(self) -> None:
        if self.isConnected():
            try:
                self.cancelPositions()
            except Exception:
                pass
            self.disconnect()
        if self.api_thread is not None:
            self.api_thread.join(timeout=2.0)

    def finalize_market_data_request(self, req_id: int) -> None:
        con_id = self.market_data_req_to_conid.pop(req_id, None)
        snapshot = self.market_data_snapshots.pop(req_id, None)
        self.pending_market_data_req_ids.discard(req_id)

        if con_id is not None and snapshot is not None and con_id not in self.market_prices_by_conid:
            self.market_prices_by_conid[con_id] = choose_market_price(snapshot)

        if not self.pending_market_data_req_ids:
            self.market_data_done_event.set()

    def finalize_contract_details_request(self, req_id: int) -> None:
        self.contract_detail_req_to_conid.pop(req_id, None)
        self.pending_contract_detail_req_ids.discard(req_id)

        if not self.pending_contract_detail_req_ids:
            self.contract_details_done_event.set()

    def request_contract_details(self, contracts: Iterable[Contract]) -> dict[int, Contract]:
        unique_contracts: dict[int, Contract] = {}
        for contract in contracts:
            con_id = int(contract.conId or 0)
            if not con_id or con_id in unique_contracts:
                continue
            unique_contracts[con_id] = clone_contract(contract)

        self.pending_contract_detail_req_ids = set()
        self.contract_detail_req_to_conid = {}
        self.contract_details_by_conid = {}
        self.contract_details_done_event.clear()

        if not unique_contracts:
            self.contract_details_done_event.set()
            return {}

        for con_id, contract in unique_contracts.items():
            req_id = self.next_contract_details_req_id
            self.next_contract_details_req_id += 1
            self.pending_contract_detail_req_ids.add(req_id)
            self.contract_detail_req_to_conid[req_id] = con_id
            self.reqContractDetails(req_id, contract)

        if not self.contract_details_done_event.wait(timeout=self.timeout):
            for req_id in list(self.pending_contract_detail_req_ids):
                self.finalize_contract_details_request(req_id)

        return {
            con_id: self.contract_details_by_conid.get(con_id, contract)
            for con_id, contract in unique_contracts.items()
        }

    def request_market_price_snapshots(self, contracts: Iterable[Contract]) -> dict[int, float | None]:
        unique_contracts: dict[int, Contract] = {}
        for contract in contracts:
            con_id = int(contract.conId or 0)
            if not con_id or con_id in unique_contracts:
                continue
            unique_contracts[con_id] = clone_contract(contract)

        unique_contracts = self.request_contract_details(unique_contracts.values())

        self.market_prices_by_conid = {}
        self.pending_market_data_req_ids = set()
        self.market_data_req_to_conid = {}
        self.market_data_snapshots = {}
        self.market_data_done_event.clear()

        if not unique_contracts:
            self.market_data_done_event.set()
            return {}

        for con_id, contract in unique_contracts.items():
            req_id = self.next_market_data_req_id
            self.next_market_data_req_id += 1
            self.pending_market_data_req_ids.add(req_id)
            self.market_data_req_to_conid[req_id] = con_id
            self.market_data_snapshots[req_id] = {"last": None, "close": None, "bid": None, "ask": None}
            self.reqMktData(req_id, contract, "", True, False, [])

        if not self.market_data_done_event.wait(timeout=self.timeout):
            for req_id in list(self.pending_market_data_req_ids):
                self.finalize_market_data_request(req_id)

        return {
            con_id: self.market_prices_by_conid.get(con_id)
            for con_id in unique_contracts.keys()
        }

    def request_account_summary(
        self,
        tags: Iterable[str] = STRESS_ACCOUNT_SUMMARY_TAGS,
        timeout: float | None = None,
    ) -> dict[str, dict[str, float]]:
        timeout_value = timeout if timeout is not None else self.timeout
        req_id = self.next_account_summary_req_id
        self.next_account_summary_req_id += 1

        self.active_account_summary_req_id = req_id
        self.account_summary_by_account = {}
        self.account_summary_done_event.clear()
        self.reqAccountSummary(req_id, "All", ",".join(tags))

        self.account_summary_done_event.wait(timeout=max(timeout_value, 0.5))
        try:
            self.cancelAccountSummary(req_id)
        except Exception:
            pass

        self.active_account_summary_req_id = None
        return dict(self.account_summary_by_account)


class IBMarketBrowserApp(EWrapper, EClient):
    def __init__(self, timeout: float) -> None:
        EClient.__init__(self, self)
        self.timeout = timeout
        self.api_thread: threading.Thread | None = None

        self.connected_event = threading.Event()
        self.error_messages: list[str] = []

        self.next_snapshot_req_id = 1300000
        self.next_history_req_id = 1400000
        self.next_depth_req_id = 1500000
        self.next_contract_detail_req_id = 1600000

        self.snapshot_done_event = threading.Event()
        self.pending_snapshot_req_ids: set[int] = set()
        self.snapshot_req_to_key: dict[int, str] = {}
        self.snapshot_data_by_req_id: dict[int, dict[str, float | str | None]] = {}
        self.snapshot_data_by_key: dict[str, dict[str, float | str | None]] = {}

        self.history_events: dict[int, threading.Event] = {}
        self.history_bars: dict[int, list[dict[str, Any]]] = {}

        self.contract_detail_events: dict[int, threading.Event] = {}
        self.contract_detail_results: dict[int, list[Contract]] = {}

        self.depth_req_id: int | None = None
        self.depth_event = threading.Event()
        self.depth_levels: dict[str, dict[int, dict[str, float]]] = {"bids": {}, "asks": {}}

    def nextValidId(self, orderId: int) -> None:  # noqa: N802
        self.connected_event.set()

    def error(self, reqId: int, errorCode: int, errorString: str, advancedOrderRejectJson: str = "") -> None:
        if errorCode in MARKET_BENIGN_ERROR_CODES:
            return

        is_snapshot_recoverable = (
            reqId in self.pending_snapshot_req_ids and errorCode in MARKET_RECOVERABLE_REQ_ERROR_CODES
        )
        is_history_recoverable = reqId in self.history_events and errorCode in MARKET_RECOVERABLE_REQ_ERROR_CODES
        is_contract_recoverable = (
            reqId in self.contract_detail_events and errorCode in MARKET_RECOVERABLE_REQ_ERROR_CODES
        )
        is_depth_recoverable = self.depth_req_id == reqId and errorCode in MARKET_RECOVERABLE_REQ_ERROR_CODES

        suppress_message = (
            (reqId in self.history_events and errorCode == 366)
            or (self.depth_req_id == reqId and errorCode in {354, 10168})
        )
        if not suppress_message:
            self.error_messages.append(f"IBKR error reqId={reqId} code={errorCode}: {errorString}")


        if errorCode in {502, 504, 1100, 1300}:
            self.connected_event.set()
            self.snapshot_done_event.set()
            self.depth_event.set()
            for event in self.history_events.values():
                event.set()
            for event in self.contract_detail_events.values():
                event.set()
            return

        if is_snapshot_recoverable:
            self.finalize_snapshot_request(reqId)
        if is_history_recoverable:
            self.history_events[reqId].set()
        if is_contract_recoverable:
            self.contract_detail_events[reqId].set()
        if is_depth_recoverable:
            self.depth_event.set()

    def tickPrice(self, reqId: int, tickType: int, price: float, attrib: Any) -> None:  # noqa: N802
        if reqId not in self.snapshot_data_by_req_id:
            return
        if price <= 0:
            return

        target = self.snapshot_data_by_req_id[reqId]
        if tickType in LAST_PRICE_TICK_TYPES:
            target["last"] = normalize_signed_number(price)
        elif tickType in BID_PRICE_TICK_TYPES:
            target["bid"] = normalize_signed_number(price)
        elif tickType in ASK_PRICE_TICK_TYPES:
            target["ask"] = normalize_signed_number(price)
        elif tickType in {14, 76}:
            target["open"] = normalize_signed_number(price)
        elif tickType in {6, 72}:
            target["high"] = normalize_signed_number(price)
        elif tickType in {7, 73}:
            target["low"] = normalize_signed_number(price)
        elif tickType in CLOSE_PRICE_TICK_TYPES:
            target["close"] = normalize_signed_number(price)

    def tickSize(self, reqId: int, tickType: int, size: float) -> None:  # noqa: N802
        if reqId not in self.snapshot_data_by_req_id:
            return
        if size < 0:
            return

        target = self.snapshot_data_by_req_id[reqId]
        if tickType in {0, 69}:
            target["bid_size"] = normalize_signed_number(size)
        elif tickType in {3, 70}:
            target["ask_size"] = normalize_signed_number(size)
        elif tickType in {5, 71}:
            target["last_size"] = normalize_signed_number(size)
        elif tickType in {8, 74}:
            target["volume"] = normalize_signed_number(size)

    def tickString(self, reqId: int, tickType: int, value: str) -> None:  # noqa: N802
        if reqId not in self.snapshot_data_by_req_id or tickType not in {48, 77}:
            return

        parts = (value or "").split(";")
        target = self.snapshot_data_by_req_id[reqId]
        if len(parts) >= 1:
            maybe_last = safe_float(parts[0])
            if maybe_last and maybe_last > 0:
                target["last"] = normalize_signed_number(maybe_last)
        if len(parts) >= 2:
            maybe_size = safe_float(parts[1])
            if maybe_size is not None and maybe_size >= 0:
                target["last_size"] = normalize_signed_number(maybe_size)
        if len(parts) >= 4:
            maybe_volume = safe_float(parts[3])
            if maybe_volume is not None and maybe_volume >= 0:
                target["volume"] = normalize_signed_number(maybe_volume)

    def tickSnapshotEnd(self, reqId: int) -> None:  # noqa: N802
        self.finalize_snapshot_request(reqId)

    def historicalData(self, reqId: int, bar: Any) -> None:  # noqa: N802
        if reqId not in self.history_bars:
            return

        self.history_bars[reqId].append(
            {
                "time": to_iso_from_ib_datetime(str(bar.date)),
                "open": normalize_signed_number(bar.open),
                "high": normalize_signed_number(bar.high),
                "low": normalize_signed_number(bar.low),
                "close": normalize_signed_number(bar.close),
                "volume": normalize_signed_number(bar.volume or 0.0),
            }
        )

    def historicalDataEnd(self, reqId: int, start: str, end: str) -> None:  # noqa: N802
        if reqId in self.history_events:
            self.history_events[reqId].set()

    def contractDetails(self, reqId: int, contractDetails: ContractDetails) -> None:  # noqa: N802
        if reqId not in self.contract_detail_results:
            return
        self.contract_detail_results[reqId].append(clone_contract(contractDetails.contract))

    def contractDetailsEnd(self, reqId: int) -> None:  # noqa: N802
        if reqId in self.contract_detail_events:
            self.contract_detail_events[reqId].set()

    def updateMktDepth(
        self,
        reqId: int,
        position: int,
        operation: int,
        side: int,
        price: float,
        size: float,
    ) -> None:  # noqa: N802
        self.update_depth_levels(reqId, position, operation, side, price, size)

    def updateMktDepthL2(
        self,
        reqId: int,
        position: int,
        marketMaker: str,
        operation: int,
        side: int,
        price: float,
        size: float,
        isSmartDepth: bool = False,
    ) -> None:  # noqa: N802
        self.update_depth_levels(reqId, position, operation, side, price, size)

    def update_depth_levels(
        self,
        req_id: int,
        position: int,
        operation: int,
        side: int,
        price: float,
        size: float,
    ) -> None:
        if self.depth_req_id != req_id:
            return

        target = self.depth_levels["bids"] if side == 1 else self.depth_levels["asks"]
        if operation == 2:
            target.pop(position, None)
        else:
            if price <= 0 or size < 0:
                return
            target[position] = {
                "price": normalize_signed_number(price),
                "size": normalize_signed_number(size),
            }
        self.depth_event.set()

    def start(self, host: str, port: int, client_id: int) -> None:
        self.connect(host, port, client_id)
        self.api_thread = threading.Thread(target=self.run, name="ibkr-market-browser-loop", daemon=True)
        self.api_thread.start()

    def stop(self) -> None:
        if self.isConnected():
            self.disconnect()
        if self.api_thread is not None:
            self.api_thread.join(timeout=2.0)

    def finalize_snapshot_request(self, req_id: int) -> None:
        if req_id not in self.pending_snapshot_req_ids:
            return

        self.pending_snapshot_req_ids.discard(req_id)
        key = self.snapshot_req_to_key.pop(req_id, "")
        snapshot = self.snapshot_data_by_req_id.get(req_id)
        if snapshot is not None:
            snapshot["timestamp"] = now_iso()
            if key:
                self.snapshot_data_by_key[key] = snapshot

        if not self.pending_snapshot_req_ids:
            self.snapshot_done_event.set()

    def request_quote_snapshots(
        self,
        contract_items: list[tuple[str, Contract]],
        timeout: float | None = None,
    ) -> dict[str, dict[str, float | str | None]]:
        timeout_value = timeout if timeout is not None else self.timeout
        self.pending_snapshot_req_ids = set()
        self.snapshot_req_to_key = {}
        self.snapshot_data_by_req_id = {}
        self.snapshot_data_by_key = {}
        self.snapshot_done_event.clear()

        for key, contract in contract_items:
            req_id = self.next_snapshot_req_id
            self.next_snapshot_req_id += 1
            self.pending_snapshot_req_ids.add(req_id)
            self.snapshot_req_to_key[req_id] = key
            self.snapshot_data_by_req_id[req_id] = {
                "last": None,
                "bid": None,
                "ask": None,
                "open": None,
                "high": None,
                "low": None,
                "close": None,
                "volume": None,
                "bid_size": None,
                "ask_size": None,
                "last_size": None,
                "timestamp": None,
            }
            self.reqMktData(req_id, contract, "", True, False, [])

        deadline = time.monotonic() + max(timeout_value, 0.5)
        while self.pending_snapshot_req_ids and time.monotonic() < deadline:
            self.snapshot_done_event.wait(timeout=0.2)

        for req_id in list(self.pending_snapshot_req_ids):
            self.finalize_snapshot_request(req_id)

        return self.snapshot_data_by_key

    def request_first_contract_detail(self, contract: Contract, timeout: float | None = None) -> Contract:
        timeout_value = timeout if timeout is not None else self.timeout
        req_id = self.next_contract_detail_req_id
        self.next_contract_detail_req_id += 1

        event = threading.Event()
        self.contract_detail_events[req_id] = event
        self.contract_detail_results[req_id] = []
        self.reqContractDetails(req_id, contract)

        event.wait(timeout=max(timeout_value, 0.5))
        results = self.contract_detail_results.pop(req_id, [])
        self.contract_detail_events.pop(req_id, None)
        return results[0] if results else clone_contract(contract)

    def request_historical_bars(
        self,
        contract: Contract,
        timeframe_key: str,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        config = MARKET_TIMEFRAME_CONFIG.get(timeframe_key, MARKET_TIMEFRAME_CONFIG["1d"])
        timeout_value = timeout if timeout is not None else self.timeout

        req_id = self.next_history_req_id
        self.next_history_req_id += 1
        event = threading.Event()
        self.history_events[req_id] = event
        self.history_bars[req_id] = []

        self.reqHistoricalData(
            req_id,
            contract,
            "",
            config["duration"],
            config["bar_size"],
            "TRADES",
            0,
            1,
            False,
            [],
        )

        event.wait(timeout=max(timeout_value, 0.5))
        bars = self.history_bars.pop(req_id, [])
        self.history_events.pop(req_id, None)
        try:
            self.cancelHistoricalData(req_id)
        except Exception:
            pass
        return bars

    def request_order_book(
        self,
        contract: Contract,
        rows: int = 10,
        timeout: float = 2.5,
    ) -> dict[str, list[dict[str, float]]]:
        req_id = self.next_depth_req_id
        self.next_depth_req_id += 1
        self.depth_req_id = req_id
        self.depth_event.clear()
        self.depth_levels = {"bids": {}, "asks": {}}

        self.reqMktDepth(req_id, contract, rows, False, [])
        deadline = time.monotonic() + max(timeout, 0.5)
        first_update_at: float | None = None

        while time.monotonic() < deadline:
            self.depth_event.wait(timeout=0.2)
            if self.depth_levels["bids"] or self.depth_levels["asks"]:
                if first_update_at is None:
                    first_update_at = time.monotonic()
                if time.monotonic() - first_update_at >= 0.8:
                    break

        try:
            self.cancelMktDepth(req_id, False)
        except TypeError:
            self.cancelMktDepth(req_id)
        except Exception:
            pass

        self.depth_req_id = None
        bids = [self.depth_levels["bids"][pos] for pos in sorted(self.depth_levels["bids"].keys())]
        asks = [self.depth_levels["asks"][pos] for pos in sorted(self.depth_levels["asks"].keys())]
        return {"bids": bids[:rows], "asks": asks[:rows]}


def merge_watchlist_specs(selected: InstrumentSpec | None) -> list[InstrumentSpec]:
    merged: list[InstrumentSpec] = []
    seen: set[str] = set()

    if selected is not None:
        key = instrument_key(selected)
        seen.add(key)
        merged.append(selected)

    for item in DEFAULT_MARKET_WATCHLIST:
        key = instrument_key(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def resolve_market_contract(
    app: IBMarketBrowserApp,
    spec: InstrumentSpec,
    timeout: float,
) -> tuple[Contract, InstrumentSpec]:
    base_contract = build_contract_from_spec(spec)
    attempts = [base_contract]
    sec_type = spec.sec_type.upper()

    if sec_type == "CONTFUT":
        attempts.append(build_contract_from_spec(replace(spec, sec_type="FUT")))
    elif sec_type == "FUT" and not spec.expiry:
        attempts.append(build_contract_from_spec(replace(spec, sec_type="CONTFUT")))

    last_candidate = base_contract
    for candidate in attempts:
        resolved = app.request_first_contract_detail(candidate, timeout=timeout)
        if getattr(resolved, "conId", 0):
            return resolved, enrich_spec_with_contract_details(spec, resolved)
        last_candidate = resolved

    return last_candidate, enrich_spec_with_contract_details(spec, last_candidate)


def fallback_last_price(snapshot: dict[str, float | str | None]) -> float | None:
    last_value = safe_float(snapshot.get("last"))
    if last_value is not None:
        return normalize_signed_number(last_value)

    bid_value = safe_float(snapshot.get("bid"))
    ask_value = safe_float(snapshot.get("ask"))
    if bid_value is not None and ask_value is not None:
        return normalize_signed_number((bid_value + ask_value) / 2.0)
    if bid_value is not None:
        return normalize_signed_number(bid_value)
    if ask_value is not None:
        return normalize_signed_number(ask_value)

    close_value = safe_float(snapshot.get("close"))
    if close_value is not None:
        return normalize_signed_number(close_value)
    return None


def enrich_quote_snapshot(snapshot: dict[str, float | str | None]) -> dict[str, Any]:
    output = dict(snapshot)
    output["last"] = fallback_last_price(snapshot)
    prev_close = safe_float(snapshot.get("close"))
    if prev_close is not None:
        output["prev_close"] = normalize_signed_number(prev_close)
    else:
        output["prev_close"] = None

    if output["last"] is not None and output["prev_close"] not in {None, 0}:
        change_value = output["last"] - output["prev_close"]
        output["change"] = normalize_signed_number(change_value)
        output["change_pct"] = normalize_signed_number(change_value / output["prev_close"] * 100, 4)
    else:
        output["change"] = None
        output["change_pct"] = None
    return output


def build_chart_payload(
    bars: list[dict[str, Any]],
    timeframe_key: str,
) -> dict[str, Any]:
    config = MARKET_TIMEFRAME_CONFIG.get(timeframe_key, MARKET_TIMEFRAME_CONFIG["1d"])
    chart_type = config["chart_type"]
    if chart_type == "line":
        points = [
            {"time": bar["time"], "value": bar["close"], "volume": bar["volume"]}
            for bar in bars
        ]
        return {
            "chart_type": "line",
            "bars": bars,
            "points": points,
        }

    candles = [
        {
            "time": bar["time"],
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "volume": bar["volume"],
        }
        for bar in bars
    ]
    return {
        "chart_type": "candlestick",
        "bars": bars,
        "candles": candles,
    }


def build_basic_data_payload(
    quote: dict[str, Any],
    bars: list[dict[str, Any]],
) -> dict[str, Any]:
    recent = bars[-1] if bars else {}
    return {
        "open": quote.get("open") or recent.get("open"),
        "high": quote.get("high") or recent.get("high"),
        "low": quote.get("low") or recent.get("low"),
        "prev_close": quote.get("prev_close"),
        "volume": quote.get("volume") or recent.get("volume"),
        "amplitude_pct": (
            normalize_signed_number(
                (
                    (safe_float(quote.get("high")) - safe_float(quote.get("low")))
                    / safe_float(quote.get("prev_close"))
                    * 100
                ),
                4,
            )
            if safe_float(quote.get("high")) is not None
            and safe_float(quote.get("low")) is not None
            and safe_float(quote.get("prev_close")) not in {None, 0}
            else None
        ),
    }


def build_order_book_payload(
    order_book: dict[str, list[dict[str, float]]],
    quote: dict[str, Any],
) -> dict[str, Any]:
    bids = list(order_book.get("bids", []))
    asks = list(order_book.get("asks", []))

    if not bids and safe_float(quote.get("bid")) is not None:
        bids.append(
            {
                "price": normalize_signed_number(float(quote["bid"])),
                "size": normalize_signed_number(float(safe_float(quote.get("bid_size")) or 0.0)),
            }
        )
    if not asks and safe_float(quote.get("ask")) is not None:
        asks.append(
            {
                "price": normalize_signed_number(float(quote["ask"])),
                "size": normalize_signed_number(float(safe_float(quote.get("ask_size")) or 0.0)),
            }
        )

    bid_total = sum(level.get("size", 0.0) for level in bids)
    ask_total = sum(level.get("size", 0.0) for level in asks)
    total = bid_total + ask_total
    bid_ratio = normalize_signed_number(bid_total / total * 100, 2) if total > 0 else None
    ask_ratio = normalize_signed_number(ask_total / total * 100, 2) if total > 0 else None

    return {
        "bids": bids,
        "asks": asks,
        "bid_ratio": bid_ratio,
        "ask_ratio": ask_ratio,
    }


def build_recent_trades_payload(bars: list[dict[str, Any]], limit: int = 14) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    for bar in bars[-limit:]:
        trades.append(
            {
                "time": bar.get("time"),
                "price": bar.get("close"),
                "size": bar.get("volume"),
            }
        )
    return list(reversed(trades))


def build_market_browser_payload(
    config: FetchConfig,
    requested_spec: InstrumentSpec | None,
    timeframe_key: str,
) -> dict[str, Any]:
    selected_spec = requested_spec or DEFAULT_MARKET_WATCHLIST[0]
    timeframe = timeframe_key if timeframe_key in MARKET_TIMEFRAME_CONFIG else "1d"
    watchlist_specs = merge_watchlist_specs(selected_spec)

    app = IBMarketBrowserApp(timeout=config.timeout)
    try:
        app.start(config.host, config.port, next_market_client_id(config.client_id))
        if not app.connected_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for IBKR connection (market browser).")
        if app.error_messages and not app.isConnected():
            raise RuntimeError("\n".join(dedupe_preserve_order(app.error_messages)))

        resolve_timeout = min(config.timeout, 4.0)
        resolved_contracts_by_key: dict[str, Contract] = {}
        resolved_specs_by_key: dict[str, InstrumentSpec] = {}
        watchlist_contract_items: list[tuple[str, Contract]] = []
        for spec in watchlist_specs:
            key = instrument_key(spec)
            if spec.sec_type.upper() in {"FUT", "CONTFUT"} or bool(spec.expiry):
                resolved_contract, resolved_spec = resolve_market_contract(
                    app,
                    spec,
                    timeout=resolve_timeout,
                )
            else:
                resolved_contract = build_contract_from_spec(spec)
                resolved_spec = spec
            resolved_contracts_by_key[key] = resolved_contract
            resolved_specs_by_key[key] = resolved_spec
            watchlist_contract_items.append((key, resolved_contract))

        watchlist_quotes_raw = app.request_quote_snapshots(
            watchlist_contract_items,
            timeout=min(config.timeout, 8.0),
        )

        selected_key = instrument_key(selected_spec)
        selected_contract = resolved_contracts_by_key.get(selected_key)
        selected_resolved_spec = resolved_specs_by_key.get(selected_key, selected_spec)
        if selected_contract is None:
            selected_contract, selected_resolved_spec = resolve_market_contract(
                app,
                selected_spec,
                timeout=min(config.timeout, 6.0),
            )

        selected_quote_raw = watchlist_quotes_raw.get(selected_key, {})
        if fallback_last_price(selected_quote_raw or {}) is None:
            selected_quote_raw = app.request_quote_snapshots(
                [(selected_key, selected_contract)],
                timeout=min(config.timeout, 5.0),
            ).get(selected_key, selected_quote_raw)
        selected_quote = enrich_quote_snapshot(selected_quote_raw or {})

        bars = app.request_historical_bars(
            selected_contract,
            timeframe,
            timeout=min(config.timeout, 10.0),
        )
        chart = build_chart_payload(bars, timeframe)
        basic_data = build_basic_data_payload(selected_quote, bars)

        order_book_raw = app.request_order_book(
            selected_contract,
            rows=10,
            timeout=min(config.timeout, 3.0),
        )
        order_book = build_order_book_payload(order_book_raw, selected_quote)
        recent_trades = build_recent_trades_payload(bars)

        watchlist_payload: list[dict[str, Any]] = []
        for spec in watchlist_specs:
            key = instrument_key(spec)
            item_spec = resolved_specs_by_key.get(key, spec)
            quote = enrich_quote_snapshot(watchlist_quotes_raw.get(key, {}))
            watchlist_payload.append(
                {
                    "symbol": item_spec.symbol,
                    "label": item_spec.label or item_spec.symbol,
                    "sec_type": item_spec.sec_type,
                    "exchange": item_spec.exchange,
                    "currency": item_spec.currency,
                    "asset_class": normalize_asset_class(item_spec.asset_class, item_spec.sec_type),
                    "expiry": item_spec.expiry,
                    "primary_exchange": item_spec.primary_exchange,
                    "last": quote.get("last"),
                    "change": quote.get("change"),
                    "change_pct": quote.get("change_pct"),
                    "volume": quote.get("volume"),
                    "is_selected": key == selected_key,
                }
            )

        return {
            "fetched_at": now_iso(),
            "timeframe": timeframe,
            "timeframe_options": [
                {"id": key, "label": item["label"], "chart_type": item["chart_type"]}
                for key, item in MARKET_TIMEFRAME_CONFIG.items()
            ],
            "selected": {
                "symbol": selected_resolved_spec.symbol,
                "label": selected_resolved_spec.label or selected_resolved_spec.symbol,
                "sec_type": selected_resolved_spec.sec_type,
                "exchange": selected_resolved_spec.exchange,
                "currency": selected_resolved_spec.currency,
                "asset_class": normalize_asset_class(
                    selected_resolved_spec.asset_class,
                    selected_resolved_spec.sec_type,
                ),
                "expiry": selected_resolved_spec.expiry,
                "primary_exchange": selected_resolved_spec.primary_exchange,
            },
            "watchlist": watchlist_payload,
            "quote": selected_quote,
            "basic_data": basic_data,
            "order_book": order_book,
            "recent_trades": recent_trades,
            "chart": chart,
            "warnings": dedupe_preserve_order(app.error_messages),
        }
    finally:
        app.stop()


class MarketBrowserCache:
    def __init__(self, fetch_config: FetchConfig, ttl_seconds: float) -> None:
        self.fetch_config = fetch_config
        self.ttl_seconds = max(ttl_seconds, 0.0)
        self.lock = threading.Lock()
        self.cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}

    def get_payload(
        self,
        requested_spec: InstrumentSpec | None,
        timeframe: str,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        selected_spec = requested_spec or DEFAULT_MARKET_WATCHLIST[0]
        timeframe_key = timeframe if timeframe in MARKET_TIMEFRAME_CONFIG else "1d"
        cache_key = (instrument_key(selected_spec), timeframe_key)

        now = time.monotonic()
        with self.lock:
            if not force_refresh and cache_key in self.cache:
                expires_at, payload = self.cache[cache_key]
                if now < expires_at:
                    return payload

        payload = build_market_browser_payload(
            config=self.fetch_config,
            requested_spec=selected_spec,
            timeframe_key=timeframe_key,
        )
        with self.lock:
            self.cache[cache_key] = (time.monotonic() + self.ttl_seconds, payload)
        return payload


def fetch_stress_reference_prices(
    config: FetchConfig,
    symbols: Iterable[str],
) -> tuple[dict[str, float], list[str]]:
    target_symbols = [symbol for symbol in symbols if symbol in STRESS_TARGET_SYMBOLS]
    if not target_symbols:
        return {}, []

    reference_prices: dict[str, float] = {}
    warnings: list[str] = []
    app = IBMarketBrowserApp(timeout=min(config.timeout, 8.0))
    try:
        app.start(config.host, config.port, next_market_client_id(config.client_id + 5000))
        if not app.connected_event.wait(timeout=config.timeout):
            warnings.append("Timed out while fetching HG/MHG reference prices.")
            return {}, warnings

        for symbol in target_symbols:
            spec = InstrumentSpec(
                symbol=symbol,
                sec_type="CONTFUT",
                exchange="COMEX",
                currency="USD",
                label=symbol,
                asset_class="futures",
            )
            resolved_contract, _ = resolve_market_contract(
                app,
                spec,
                timeout=min(config.timeout, 4.0),
            )
            key = f"stress-{symbol}"
            snapshot = app.request_quote_snapshots(
                [(key, resolved_contract)],
                timeout=min(config.timeout, 4.0),
            ).get(key, {})
            quote = enrich_quote_snapshot(snapshot or {})
            maybe_last = safe_float(quote.get("last"))
            if maybe_last is not None and maybe_last > 0:
                reference_prices[symbol] = normalize_signed_number(maybe_last, 6)

        warnings.extend(app.error_messages)
        return reference_prices, warnings
    finally:
        app.stop()


def build_hg_mhg_stress_payload(
    config: FetchConfig,
    symbol_scope: tuple[str, ...],
    move_min_pct: float,
    move_max_pct: float,
    step_pct: float,
    margin_proxy_rate_pct: float,
) -> dict[str, Any]:
    symbol_scope_clean = tuple(symbol for symbol in symbol_scope if symbol in STRESS_TARGET_SYMBOLS)
    scope = symbol_scope_clean or STRESS_TARGET_SYMBOLS
    scope_set = set(scope)
    move_grid = build_stress_move_grid(move_min_pct, move_max_pct, step_pct)
    margin_proxy_ratio = max(margin_proxy_rate_pct, 0.0) / 100.0

    app = IBOptionPositionApp(timeout=config.timeout)
    notices: list[str] = []
    warnings: list[str] = []
    account_summary_by_account: dict[str, dict[str, float]] = {}
    related_position_records: list[dict[str, Any]] = []
    selected_accounts: list[str] = []
    base_prices: dict[str, float | None] = {symbol: None for symbol in scope}
    try:
        app.start(config.host, config.port, next_market_client_id(config.client_id + 3000))
        if not app.connected_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for IBKR connection (stress test).")

        if app.error_messages and not app.isConnected():
            raise RuntimeError("\n".join(dedupe_preserve_order(app.error_messages)))

        app.reqManagedAccts()
        if not app.managed_accounts_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for managed account list.")

        selected_accounts, account_notices = pick_subaccounts(
            managed_accounts=app.managed_accounts,
            include_accounts=list(config.include_accounts),
            exclude_accounts=list(config.exclude_accounts),
        )
        notices.extend(account_notices)

        app.reqPositions()
        if not app.positions_done_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for positions.")

        if not selected_accounts and not config.include_accounts:
            selected_accounts = sort_account_codes(
                [item.account for item in app.option_positions]
                + [item.account for item in app.underlying_positions_raw]
            )

        account_summary_by_account = app.request_account_summary(
            tags=STRESS_ACCOUNT_SUMMARY_TAGS,
            timeout=min(config.timeout, 8.0),
        )

        filtered_option_positions = [
            position
            for position in app.option_positions
            if (not selected_accounts or position.account in selected_accounts)
            and normalize_hg_symbol(position.underlying) in scope_set
            and position.right in {"C", "P"}
            and position.position != 0
        ]
        filtered_underlying_positions = [
            position
            for position in app.underlying_positions_raw
            if (not selected_accounts or position.account in selected_accounts)
            and normalize_hg_symbol(position.underlying) in scope_set
            and position.sec_type.upper() in {"FUT", "CONTFUT"}
            and position.position != 0
        ]

        pricing_contracts: dict[int, Contract] = {}
        for item in filtered_option_positions:
            if item.con_id and item.con_id in app.all_contracts:
                pricing_contracts[item.con_id] = app.all_contracts[item.con_id]
        for item in filtered_underlying_positions:
            if item.con_id and item.con_id in app.all_contracts:
                pricing_contracts[item.con_id] = app.all_contracts[item.con_id]

        resolved_contracts_by_conid: dict[int, Contract] = {}
        market_prices_by_conid: dict[int, float | None] = {}
        if pricing_contracts:
            resolved_contracts_by_conid = app.request_contract_details(pricing_contracts.values())
            market_prices_by_conid = app.request_market_price_snapshots(resolved_contracts_by_conid.values())

        for symbol in scope:
            weighted_price_sum = 0.0
            weighted_size_sum = 0.0
            for item in filtered_underlying_positions:
                if normalize_hg_symbol(item.underlying) != symbol:
                    continue
                contract = resolved_contracts_by_conid.get(item.con_id) or app.all_contracts.get(item.con_id)
                multiplier_text = item.multiplier or (contract.multiplier if contract is not None else "")
                multiplier = parse_multiplier(multiplier_text, item.sec_type)
                last_price = market_prices_by_conid.get(item.con_id)
                if last_price is None or multiplier <= 0:
                    continue
                weight = abs(item.position) * multiplier
                if weight <= 0:
                    continue
                weighted_price_sum += last_price * weight
                weighted_size_sum += weight
            if weighted_size_sum > 0:
                base_prices[symbol] = normalize_signed_number(weighted_price_sum / weighted_size_sum, 6)

        missing_symbols = [symbol for symbol, price in base_prices.items() if price is None]
        if missing_symbols:
            fallback_prices, fallback_warnings = fetch_stress_reference_prices(config, missing_symbols)
            warnings.extend(fallback_warnings)
            for symbol in missing_symbols:
                if symbol in fallback_prices:
                    base_prices[symbol] = fallback_prices[symbol]

        for item in filtered_underlying_positions:
            symbol = normalize_hg_symbol(item.underlying)
            contract = resolved_contracts_by_conid.get(item.con_id) or app.all_contracts.get(item.con_id)
            multiplier_text = item.multiplier or (contract.multiplier if contract is not None else "")
            multiplier = parse_multiplier(multiplier_text, item.sec_type)
            mark_price = market_prices_by_conid.get(item.con_id)
            if mark_price is None:
                mark_price = base_prices.get(symbol)
            related_position_records.append(
                {
                    "account": item.account,
                    "symbol": symbol,
                    "sec_type": item.sec_type.upper(),
                    "right": "",
                    "strike": None,
                    "expiry": item.contract_month_display,
                    "quantity": item.position,
                    "multiplier": multiplier,
                    "mark_price": mark_price,
                    "average_cost": item.average_cost,
                    "local_symbol": item.local_symbol,
                    "con_id": item.con_id,
                }
            )

        for item in filtered_option_positions:
            symbol = normalize_hg_symbol(item.underlying)
            contract = resolved_contracts_by_conid.get(item.con_id) or app.all_contracts.get(item.con_id)
            multiplier_text = item.multiplier or (contract.multiplier if contract is not None else "")
            multiplier = parse_multiplier(multiplier_text, "FOP")
            strike = item.strike or normalize_signed_number(getattr(contract, "strike", 0.0))
            mark_price = market_prices_by_conid.get(item.con_id)
            if mark_price is None and base_prices.get(symbol) is not None:
                mark_price = option_intrinsic_value(item.right, strike, float(base_prices[symbol]))
            related_position_records.append(
                {
                    "account": item.account,
                    "symbol": symbol,
                    "sec_type": "FOP",
                    "right": item.right,
                    "strike": strike,
                    "expiry": item.expiry_display,
                    "quantity": item.position,
                    "multiplier": multiplier,
                    "mark_price": mark_price,
                    "average_cost": item.average_cost,
                    "local_symbol": item.local_symbol,
                    "con_id": item.con_id,
                }
            )

        if not related_position_records:
            notices.append("No HG/MHG futures or futures-options positions were found for selected subaccounts.")

        warnings.extend(app.error_messages)
    finally:
        app.stop()

    warnings = dedupe_preserve_order(warnings)
    account_records: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in related_position_records:
        account_records[item["account"]].append(item)

    account_payloads: list[dict[str, Any]] = []
    for account in sort_account_codes(account_records.keys()):
        records = account_records[account]
        summary = account_summary_by_account.get(account, {})
        base_net_liq = safe_float(summary.get("NetLiquidation"))
        base_maint_margin = safe_float(summary.get("MaintMarginReq"))

        scenarios: list[dict[str, Any]] = []
        base_sleeve_maint_ref: float | None = None
        for move_pct in move_grid:
            move_ratio = move_pct / 100.0
            scenario_prices = {
                symbol: (
                    normalize_signed_number(float(base_price) * (1.0 + move_ratio), 6)
                    if base_price is not None
                    else None
                )
                for symbol, base_price in base_prices.items()
            }

            pnl_total = 0.0
            base_sleeve_risk = 0.0
            scenario_sleeve_risk = 0.0
            for record in records:
                symbol = record["symbol"]
                base_underlying_price = base_prices.get(symbol)
                scenario_underlying_price = scenario_prices.get(symbol)
                if base_underlying_price is None or scenario_underlying_price is None:
                    continue

                quantity = float(record["quantity"])
                multiplier = float(record["multiplier"])
                sec_type = record["sec_type"]
                mark_price = safe_float(record.get("mark_price"))

                if sec_type in {"FUT", "CONTFUT"}:
                    base_contract_price = mark_price if mark_price is not None else float(base_underlying_price)
                    scenario_contract_price = base_contract_price * (1.0 + move_ratio)
                    pnl_total += quantity * multiplier * (scenario_contract_price - base_contract_price)
                    base_sleeve_risk += abs(quantity * multiplier * base_contract_price)
                    scenario_sleeve_risk += abs(quantity * multiplier * scenario_contract_price)
                    continue

                strike = safe_float(record.get("strike")) or 0.0
                right = (record.get("right") or "").upper()
                intrinsic_now = option_intrinsic_value(right, strike, float(base_underlying_price))
                option_price_now = mark_price if mark_price is not None else intrinsic_now
                extrinsic_value = max(option_price_now - intrinsic_now, 0.0)
                intrinsic_scenario = option_intrinsic_value(right, strike, float(scenario_underlying_price))
                option_price_scenario = max(intrinsic_scenario + extrinsic_value, 0.0)

                pnl_total += quantity * multiplier * (option_price_scenario - option_price_now)
                base_sleeve_risk += abs(quantity * multiplier * option_price_now)
                scenario_sleeve_risk += abs(quantity * multiplier * option_price_scenario)

            base_sleeve_maint = base_sleeve_risk * margin_proxy_ratio
            scenario_sleeve_maint = scenario_sleeve_risk * margin_proxy_ratio
            base_maint_for_delta = (
                float(base_maint_margin) if base_maint_margin is not None else base_sleeve_maint
            )
            if base_maint_margin is None:
                scenario_maint_margin = scenario_sleeve_maint
            else:
                scenario_maint_margin = max(
                    0.0,
                    float(base_maint_margin) + (scenario_sleeve_maint - base_sleeve_maint),
                )

            scenario_net_liq = (
                normalize_signed_number(float(base_net_liq) + pnl_total, 2)
                if base_net_liq is not None
                else None
            )
            scenario_maint_rate = None
            if scenario_net_liq is not None and scenario_net_liq > 0:
                scenario_maint_rate = normalize_signed_number(
                    scenario_maint_margin / scenario_net_liq * 100.0,
                    4,
                )

            scenarios.append(
                {
                    "move_pct": normalize_signed_number(move_pct, 4),
                    "prices": scenario_prices,
                    "pnl": normalize_signed_number(pnl_total, 2),
                    "maint_margin_req": normalize_signed_number(scenario_maint_margin, 2),
                    "maint_margin_delta": normalize_signed_number(
                        scenario_maint_margin - base_maint_for_delta,
                        2,
                    ),
                    "net_liq": scenario_net_liq,
                    "maint_margin_rate_pct": scenario_maint_rate,
                }
            )

            if move_pct == 0.0:
                base_sleeve_maint_ref = base_sleeve_maint

        base_maint_used = (
            float(base_maint_margin)
            if base_maint_margin is not None
            else float(base_sleeve_maint_ref or 0.0)
        )
        base_maint_rate = None
        if base_net_liq is not None and float(base_net_liq) > 0:
            base_maint_rate = normalize_signed_number(base_maint_used / float(base_net_liq) * 100.0, 4)

        account_payloads.append(
            {
                "account": account,
                "position_count": len(records),
                "futures_count": len([item for item in records if item["sec_type"] in {"FUT", "CONTFUT"}]),
                "options_count": len([item for item in records if item["sec_type"] == "FOP"]),
                "base_net_liq": (
                    normalize_signed_number(float(base_net_liq), 2) if base_net_liq is not None else None
                ),
                "base_maint_margin_req": normalize_signed_number(base_maint_used, 2),
                "base_maint_margin_rate_pct": base_maint_rate,
                "scenarios": scenarios,
            }
        )

    total_base_net_liq = sum(
        (item["base_net_liq"] or 0.0)
        for item in account_payloads
        if item["base_net_liq"] is not None
    )
    has_missing_net_liq = any(item["base_net_liq"] is None for item in account_payloads)
    if has_missing_net_liq and account_payloads:
        notices.append("Some subaccounts are missing NetLiquidation from account summary; total ratio is partial.")

    total_base_maint = sum(item["base_maint_margin_req"] for item in account_payloads)
    total_base_rate = None
    if total_base_net_liq > 0 and account_payloads:
        total_base_rate = normalize_signed_number(total_base_maint / total_base_net_liq * 100.0, 4)

    total_scenarios: list[dict[str, Any]] = []
    for index, move_pct in enumerate(move_grid):
        pnl_total = normalize_signed_number(
            sum(item["scenarios"][index]["pnl"] for item in account_payloads if item["scenarios"]),
            2,
        )
        maint_total = normalize_signed_number(
            sum(item["scenarios"][index]["maint_margin_req"] for item in account_payloads if item["scenarios"]),
            2,
        )
        maint_delta_total = normalize_signed_number(maint_total - total_base_maint, 2)
        total_net_liq = normalize_signed_number(total_base_net_liq + pnl_total, 2)
        total_rate = None
        if total_net_liq > 0 and account_payloads:
            total_rate = normalize_signed_number(maint_total / total_net_liq * 100.0, 4)

        scenario_prices = {
            symbol: (
                normalize_signed_number(float(base_price) * (1.0 + move_pct / 100.0), 6)
                if base_price is not None
                else None
            )
            for symbol, base_price in base_prices.items()
        }
        total_scenarios.append(
            {
                "move_pct": normalize_signed_number(move_pct, 4),
                "prices": scenario_prices,
                "pnl": pnl_total,
                "maint_margin_req": maint_total,
                "maint_margin_delta": maint_delta_total,
                "net_liq": total_net_liq if account_payloads else None,
                "maint_margin_rate_pct": total_rate,
            }
        )

    return {
        "fetched_at": now_iso(),
        "symbols": list(scope),
        "move_grid_pct": move_grid,
        "margin_proxy_rate_pct": normalize_signed_number(margin_proxy_rate_pct, 4),
        "assumptions": {
            "margin_model": (
                "Estimate only: maint margin is adjusted by sleeve notional change * margin proxy rate."
            ),
            "option_model": (
                "Option scenario uses intrinsic move + fixed extrinsic value from current mark."
            ),
        },
        "managed_accounts": sort_account_codes(account_summary_by_account.keys()),
        "selected_accounts": sort_account_codes(selected_accounts),
        "notices": dedupe_preserve_order(notices),
        "warnings": warnings,
        "base_prices": {
            symbol: (
                normalize_signed_number(float(price), 6) if price is not None else None
            )
            for symbol, price in base_prices.items()
        },
        "accounts": account_payloads,
        "total": {
            "position_count": sum(item["position_count"] for item in account_payloads),
            "futures_count": sum(item["futures_count"] for item in account_payloads),
            "options_count": sum(item["options_count"] for item in account_payloads),
            "base_net_liq": normalize_signed_number(total_base_net_liq, 2) if account_payloads else None,
            "base_maint_margin_req": normalize_signed_number(total_base_maint, 2) if account_payloads else None,
            "base_maint_margin_rate_pct": total_base_rate,
            "scenarios": total_scenarios,
        },
        "positions": sorted(
            [
                {
                    "account": item["account"],
                    "symbol": item["symbol"],
                    "sec_type": item["sec_type"],
                    "right": item["right"],
                    "strike": item["strike"],
                    "expiry": item["expiry"],
                    "quantity": normalize_signed_number(float(item["quantity"]), 6),
                    "multiplier": normalize_signed_number(float(item["multiplier"]), 6),
                    "mark_price": (
                        normalize_signed_number(float(item["mark_price"]), 6)
                        if item["mark_price"] is not None
                        else None
                    ),
                    "average_cost": normalize_signed_number(float(item["average_cost"]), 6),
                    "local_symbol": item["local_symbol"],
                    "con_id": item["con_id"],
                }
                for item in related_position_records
            ],
            key=lambda item: (
                item["account"],
                item["symbol"],
                item["sec_type"],
                item["expiry"] or "",
                item["strike"] or 0.0,
                item["local_symbol"],
                item["con_id"],
            ),
        ),
    }


class StressTestCache:
    def __init__(self, fetch_config: FetchConfig, ttl_seconds: float) -> None:
        self.fetch_config = fetch_config
        self.ttl_seconds = max(ttl_seconds, 0.0)
        self.lock = threading.Lock()
        self.cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}

    def get_payload(
        self,
        symbol_scope: tuple[str, ...],
        move_min_pct: float,
        move_max_pct: float,
        step_pct: float,
        margin_proxy_rate_pct: float,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        normalized_key = (
            tuple(sorted(symbol_scope)),
            round(move_min_pct, 4),
            round(move_max_pct, 4),
            round(step_pct, 4),
            round(margin_proxy_rate_pct, 4),
        )

        with self.lock:
            now = time.monotonic()
            if not force_refresh and normalized_key in self.cache:
                expires_at, payload = self.cache[normalized_key]
                if now < expires_at:
                    return payload

        payload = build_hg_mhg_stress_payload(
            config=self.fetch_config,
            symbol_scope=symbol_scope,
            move_min_pct=move_min_pct,
            move_max_pct=move_max_pct,
            step_pct=step_pct,
            margin_proxy_rate_pct=margin_proxy_rate_pct,
        )
        with self.lock:
            self.cache[normalized_key] = (time.monotonic() + self.ttl_seconds, payload)
        return payload


def pick_subaccounts(
    managed_accounts: list[str],
    include_accounts: list[str],
    exclude_accounts: list[str],
) -> tuple[list[str], list[str]]:
    include_set = {account.strip() for account in include_accounts if account.strip()}
    exclude_set = {account.strip() for account in exclude_accounts if account.strip()}
    notices: list[str] = []

    if not managed_accounts:
        if include_set:
            notices.append(
                "managedAccounts returned no accounts; falling back to explicitly included accounts."
            )
            return sort_account_codes(include_set), notices

        notices.append(
            "managedAccounts returned no accounts; the script will fall back to accounts seen in positions."
        )
        return [], notices

    if include_set:
        selected = [account for account in managed_accounts if account in include_set]
        notices.append(f"Using explicitly included accounts: {', '.join(selected) or 'none'}")
        return selected, notices

    if exclude_set:
        selected = [account for account in managed_accounts if account not in exclude_set]
        notices.append(f"Excluded accounts: {', '.join(sort_account_codes(exclude_set))}")
        return selected, notices

    has_likely_master = [account for account in managed_accounts if account.upper().startswith("F")]
    has_likely_subaccounts = [
        account for account in managed_accounts if account.upper().startswith(("U", "DU"))
    ]
    if len(has_likely_master) == 1 and has_likely_subaccounts:
        master = has_likely_master[0]
        selected = [account for account in managed_accounts if account != master]
        notices.append(
            f"Auto-excluded likely advisor/master account {master}; "
            "use --include-account/--exclude-account to override."
        )
        return selected, notices

    return list(managed_accounts), notices


def fetch_option_positions(config: FetchConfig) -> FetchResult:
    app = IBOptionPositionApp(timeout=config.timeout)

    try:
        app.start(config.host, config.port, next_market_client_id(config.client_id))

        if not app.connected_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for IBKR connection.")

        if app.error_messages and not app.isConnected():
            raise RuntimeError("\n".join(dedupe_preserve_order(app.error_messages)))

        app.reqManagedAccts()
        if not app.managed_accounts_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for managed account list.")

        if app.error_messages and not app.managed_accounts:
            raise RuntimeError("\n".join(dedupe_preserve_order(app.error_messages)))

        selected_accounts, notices = pick_subaccounts(
            managed_accounts=app.managed_accounts,
            include_accounts=list(config.include_accounts),
            exclude_accounts=list(config.exclude_accounts),
        )

        app.reqPositions()
        if not app.positions_done_event.wait(timeout=config.timeout):
            raise RuntimeError("Timed out while waiting for positions.")

        if not selected_accounts and not config.include_accounts:
            selected_accounts = sort_account_codes(position.account for position in app.option_positions)

        filtered_positions = [
            position
            for position in app.option_positions
            if not selected_accounts or position.account in selected_accounts
        ]
        option_underlyings = {position.underlying for position in filtered_positions}
        filtered_underlying_positions = [
            position
            for position in app.underlying_positions_raw
            if (not selected_accounts or position.account in selected_accounts)
            and position.underlying in option_underlyings
        ]
        market_prices_by_conid = app.request_market_price_snapshots(
            app.underlying_contracts[position.con_id]
            for position in filtered_underlying_positions
            if position.con_id in app.underlying_contracts and position.position != 0
        )
        filtered_underlying_positions = [
            replace(
                position,
                market_price=market_prices_by_conid.get(position.con_id),
                market_value=(
                    normalize_signed_number(
                        position.position
                        * underlying_multiplier_value(position.multiplier, position.sec_type)
                        * market_prices_by_conid[position.con_id],
                        2,
                    )
                    if market_prices_by_conid.get(position.con_id) is not None
                    else None
                ),
            )
            for position in filtered_underlying_positions
        ]
        filtered_positions.sort(
            key=lambda item: (
                item.account,
                item.underlying,
                item.right,
                item.expiry_sort,
                item.strike,
                item.local_symbol,
                item.con_id,
            )
        )

        return FetchResult(
            fetched_at=now_iso(),
            managed_accounts=tuple(sort_account_codes(app.managed_accounts)),
            selected_accounts=tuple(sort_account_codes(selected_accounts)),
            notices=tuple(notices),
            warnings=tuple(dedupe_preserve_order(app.error_messages)),
            positions=tuple(filtered_positions),
            underlying_positions=tuple(
                sorted(
                    filtered_underlying_positions,
                    key=lambda item: (
                        item.underlying,
                        item.account,
                        item.sec_type,
                        item.contract_month_display,
                        item.local_symbol,
                        item.con_id,
                    ),
                )
            ),
        )
    finally:
        app.stop()


def print_positions(positions: list[OptionPosition], notices: list[str]) -> None:
    if notices:
        for notice in notices:
            print(f"[info] {notice}")
        print()

    if not positions:
        print("No option positions were found in the selected accounts.")
        return

    grouped: dict[str, dict[str, dict[str, dict[str, list[OptionPosition]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    )

    for item in positions:
        grouped[item.account][item.underlying][right_label(item.right)][item.expiry_display].append(item)

    for account in sort_account_codes(grouped.keys()):
        print(f"Account: {account}")

        for underlying in sorted(grouped[account].keys()):
            print(f"  Underlying: {underlying}")

            for right in ("Call", "Put"):
                if right not in grouped[account][underlying]:
                    continue

                print(f"    {right}:")
                expiry_items = sorted(
                    grouped[account][underlying][right].items(),
                    key=lambda pair: min(position.expiry_sort for position in pair[1]),
                )

                for expiry_display, contracts in expiry_items:
                    print(f"      Expiry: {expiry_display}")

                    for contract in sorted(
                        contracts,
                        key=lambda item: (
                            item.expiry_sort,
                            item.strike,
                            item.local_symbol,
                            item.con_id,
                        ),
                    ):
                        print(
                            "        "
                            f"qty={contract.position:g} "
                            f"strike={contract.strike:g} "
                            f"avgCost={contract.average_cost:.4f} "
                            f"localSymbol={contract.local_symbol or '-'} "
                            f"tradingClass={contract.trading_class or '-'} "
                            f"multiplier={contract.multiplier or '-'} "
                            f"currency={contract.currency or '-'} "
                            f"exchange={contract.exchange or '-'} "
                            f"conId={contract.con_id}"
                        )
        print()


def build_underlying_summaries(
    positions: Iterable[OptionPosition],
    underlying_positions: Iterable[UnderlyingPosition],
) -> list[dict[str, Any]]:
    grouped: dict[str, list[OptionPosition]] = defaultdict(list)
    for position in positions:
        grouped[position.underlying].append(position)

    grouped_underlying_positions: dict[str, list[UnderlyingPosition]] = defaultdict(list)
    for underlying_position in underlying_positions:
        grouped_underlying_positions[underlying_position.underlying].append(underlying_position)

    summaries: list[dict[str, Any]] = []
    for underlying in sorted(grouped.keys()):
        items = grouped[underlying]
        call_items = [item for item in items if item.right == "C"]
        put_items = [item for item in items if item.right == "P"]
        holding_items = grouped_underlying_positions.get(underlying, [])
        market_value_items = [item.market_value for item in holding_items if item.market_value is not None]
        price_items = [
            item.market_price for item in holding_items if item.market_price is not None and item.position != 0
        ]
        single_contract_last_price = None
        non_zero_holding_count = len([item for item in holding_items if item.position != 0])
        if non_zero_holding_count == 1 and price_items:
            single_contract_last_price = normalize_signed_number(price_items[0])

        summaries.append(
            {
                "underlying": underlying,
                "accounts": sort_account_codes(item.account for item in items),
                "contract_count": len(items),
                "call_contract_count": len(call_items),
                "put_contract_count": len(put_items),
                "call_quantity_total": normalize_signed_number(sum(item.position for item in call_items)),
                "put_quantity_total": normalize_signed_number(sum(item.position for item in put_items)),
                "underlying_position_quantity_total": normalize_signed_number(
                    sum(item.position for item in holding_items)
                ),
                "underlying_market_value_total": (
                    normalize_signed_number(sum(market_value_items), 2)
                    if market_value_items
                    else (0.0 if not holding_items else None)
                ),
                "underlying_position_contract_count": len(holding_items),
                "underlying_price_count": len(price_items),
                "underlying_last_price": single_contract_last_price,
                "underlying_positions": [
                    {
                        "account": item.account,
                        "sec_type": item.sec_type,
                        "contract_month": item.contract_month_display,
                        "local_symbol": item.local_symbol,
                        "quantity": item.position,
                        "average_cost": item.average_cost,
                        "last_price": item.market_price,
                        "market_value": item.market_value,
                        "multiplier": item.multiplier,
                        "currency": item.currency,
                        "exchange": item.exchange,
                        "con_id": item.con_id,
                    }
                    for item in holding_items
                ],
            }
        )
    return summaries


def build_matrix_payload(positions: Iterable[OptionPosition], underlying: str) -> dict[str, Any] | None:
    items = [item for item in positions if item.underlying == underlying]
    if not items:
        return None

    call_expiries = sorted_expiry_labels(item for item in items if item.right == "C")
    put_expiries = sorted_expiry_labels(item for item in items if item.right == "P")
    strikes = sorted({normalize_signed_number(item.strike) for item in items})

    quantity_map: dict[tuple[str, str, float], float] = defaultdict(float)
    row_notional_map: dict[tuple[str, float], float] = defaultdict(float)

    for item in items:
        strike = normalize_signed_number(item.strike)
        quantity_map[(item.right, item.expiry_display, strike)] += item.position
        row_notional_map[(item.right, strike)] += item.position * contract_multiplier_value(item.multiplier) * strike

    rows: list[dict[str, Any]] = []
    max_abs_quantity = 0.0
    for strike in strikes:
        call_quantities = [
            normalize_signed_number(quantity_map[("C", expiry, strike)]) for expiry in call_expiries
        ]
        put_quantities = [
            normalize_signed_number(quantity_map[("P", expiry, strike)]) for expiry in put_expiries
        ]
        if call_quantities or put_quantities:
            max_abs_quantity = max(
                max_abs_quantity,
                *[abs(quantity) for quantity in (call_quantities + put_quantities)],
            )
        rows.append(
            {
                "strike": strike,
                "call_notional": normalize_signed_number(row_notional_map[("C", strike)], 2),
                "call_quantities": call_quantities,
                "put_quantities": put_quantities,
                "put_notional": normalize_signed_number(row_notional_map[("P", strike)], 2),
            }
        )

    call_totals = [
        normalize_signed_number(sum(quantity_map[("C", expiry, strike)] for strike in strikes))
        for expiry in call_expiries
    ]
    put_totals = [
        normalize_signed_number(sum(quantity_map[("P", expiry, strike)] for strike in strikes))
        for expiry in put_expiries
    ]
    total_call_notional = normalize_signed_number(
        sum(row_notional_map[("C", strike)] for strike in strikes),
        2,
    )
    total_put_notional = normalize_signed_number(
        sum(row_notional_map[("P", strike)] for strike in strikes),
        2,
    )

    return {
        "underlying": underlying,
        "accounts": sort_account_codes(item.account for item in items),
        "row_count": len(rows),
        "strike_count": len(strikes),
        "call_expiries": call_expiries,
        "put_expiries": put_expiries,
        "rows": rows,
        "max_abs_quantity": normalize_signed_number(max_abs_quantity),
        "totals": {
            "call_notional": total_call_notional,
            "call_quantities": call_totals,
            "put_quantities": put_totals,
            "put_notional": total_put_notional,
        },
    }


def build_api_payload(result: FetchResult, requested_underlying: str) -> dict[str, Any]:
    underlyings = build_underlying_summaries(result.positions, result.underlying_positions)
    available_symbols = [item["underlying"] for item in underlyings]

    selected_underlying = ""
    if requested_underlying and requested_underlying in available_symbols:
        selected_underlying = requested_underlying
    elif available_symbols:
        selected_underlying = available_symbols[0]

    matrix = build_matrix_payload(result.positions, selected_underlying) if selected_underlying else None

    return {
        "fetched_at": result.fetched_at,
        "managed_accounts": list(result.managed_accounts),
        "selected_accounts": list(result.selected_accounts),
        "notices": list(result.notices),
        "warnings": list(result.warnings),
        "underlyings": underlyings,
        "selected_underlying": selected_underlying,
        "matrix": matrix,
    }


class SnapshotCache:
    def __init__(self, fetch_config: FetchConfig, ttl_seconds: float) -> None:
        self.fetch_config = fetch_config
        self.ttl_seconds = max(ttl_seconds, 0.0)
        self.lock = threading.Lock()
        self.cached_result: FetchResult | None = None
        self.expires_at = 0.0

    def get_snapshot(self, force_refresh: bool = False) -> FetchResult:
        with self.lock:
            now = time.monotonic()
            if not force_refresh and self.cached_result is not None and now < self.expires_at:
                return self.cached_result

            result = fetch_option_positions(self.fetch_config)
            self.cached_result = result
            self.expires_at = now + self.ttl_seconds
            return result


class OptionMatrixHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        fetch_config: FetchConfig,
        cache_ttl: float,
        option_frontend_file: Path,
        market_frontend_file: Path,
        stress_frontend_file: Path,
    ) -> None:
        super().__init__(server_address, OptionMatrixRequestHandler)
        self.snapshot_cache = SnapshotCache(fetch_config=fetch_config, ttl_seconds=cache_ttl)
        self.market_cache = MarketBrowserCache(fetch_config=fetch_config, ttl_seconds=max(cache_ttl, 5.0))
        self.stress_cache = StressTestCache(fetch_config=fetch_config, ttl_seconds=max(cache_ttl, 5.0))
        self.option_frontend_file = option_frontend_file
        self.market_frontend_file = market_frontend_file
        self.stress_frontend_file = stress_frontend_file


class OptionMatrixRequestHandler(BaseHTTPRequestHandler):
    server: OptionMatrixHTTPServer
    server_version = "IBKROptionMatrix/1.0"

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)

        if parsed.path in {"/", "/index.html", "/option_matrix.html"}:
            self.serve_frontend_file(self.server.option_frontend_file)
            return

        if parsed.path in {"/market_browser.html", "/market-browser"}:
            self.serve_frontend_file(self.server.market_frontend_file)
            return

        if parsed.path in {"/stress_test.html", "/stress-test"}:
            self.serve_frontend_file(self.server.stress_frontend_file)
            return

        if parsed.path == "/api/healthz":
            self.send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "time": now_iso(),
                    "frontends": {
                        "option_matrix": self.server.option_frontend_file.name,
                        "market_browser": self.server.market_frontend_file.name,
                        "stress_test": self.server.stress_frontend_file.name,
                    },
                },
            )
            return

        if parsed.path == "/api/option-matrix":
            self.serve_option_matrix_api(parsed.query)
            return

        if parsed.path == "/api/market-browser":
            self.serve_market_browser_api(parsed.query)
            return

        if parsed.path == "/api/stress-test":
            self.serve_stress_test_api(parsed.query)
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown path: {parsed.path}"})

    def serve_frontend_file(self, file_path: Path) -> None:
        if not file_path.exists():
            self.send_json(
                HTTPStatus.NOT_FOUND,
                {"error": f"Frontend file not found: {file_path}"},
            )
            return

        body = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def serve_option_matrix_api(self, query_string: str) -> None:
        query = parse_qs(query_string)
        requested_underlying = query.get("underlying", [""])[0].strip()
        force_refresh = query.get("refresh", ["0"])[0].strip().lower() in {"1", "true", "yes"}

        try:
            snapshot = self.server.snapshot_cache.get_snapshot(force_refresh=force_refresh)
            payload = build_api_payload(snapshot, requested_underlying)
            self.send_json(HTTPStatus.OK, payload)
        except Exception as exc:
            self.send_json(
                HTTPStatus.BAD_GATEWAY,
                {
                    "error": str(exc),
                    "fetched_at": now_iso(),
                    "managed_accounts": [],
                    "selected_accounts": [],
                    "notices": [],
                    "warnings": [],
                    "underlyings": [],
                    "selected_underlying": "",
                    "matrix": None,
                },
            )

    def serve_market_browser_api(self, query_string: str) -> None:
        query = parse_qs(query_string)
        timeframe = query.get("timeframe", ["1d"])[0].strip().lower() or "1d"
        force_refresh = query.get("refresh", ["0"])[0].strip().lower() in {"1", "true", "yes"}
        requested_spec = parse_instrument_spec_query(query)

        try:
            payload = self.server.market_cache.get_payload(
                requested_spec=requested_spec,
                timeframe=timeframe,
                force_refresh=force_refresh,
            )
            self.send_json(HTTPStatus.OK, payload)
        except Exception as exc:
            selected = requested_spec or DEFAULT_MARKET_WATCHLIST[0]
            self.send_json(
                HTTPStatus.BAD_GATEWAY,
                {
                    "error": str(exc),
                    "fetched_at": now_iso(),
                    "timeframe": timeframe if timeframe in MARKET_TIMEFRAME_CONFIG else "1d",
                    "timeframe_options": [
                        {"id": key, "label": item["label"], "chart_type": item["chart_type"]}
                        for key, item in MARKET_TIMEFRAME_CONFIG.items()
                    ],
                    "selected": {
                        "symbol": selected.symbol,
                        "label": selected.label or selected.symbol,
                        "sec_type": selected.sec_type,
                        "exchange": selected.exchange,
                        "currency": selected.currency,
                        "asset_class": normalize_asset_class(selected.asset_class, selected.sec_type),
                        "expiry": selected.expiry,
                        "primary_exchange": selected.primary_exchange,
                    },
                    "watchlist": [],
                    "quote": {},
                    "basic_data": {},
                    "order_book": {"bids": [], "asks": [], "bid_ratio": None, "ask_ratio": None},
                    "recent_trades": [],
                    "chart": {"chart_type": "line", "bars": [], "points": []},
                    "warnings": [],
                },
            )

    def serve_stress_test_api(self, query_string: str) -> None:
        query = parse_qs(query_string)
        force_refresh = query.get("refresh", ["0"])[0].strip().lower() in {"1", "true", "yes"}

        symbol_scope = parse_stress_symbol_scope(query)
        move_min_pct = parse_percentage_query_value(
            query,
            key="moveMin",
            default=STRESS_DEFAULT_MOVE_MIN_PCT,
            min_value=-80.0,
            max_value=0.0,
        )
        move_max_pct = parse_percentage_query_value(
            query,
            key="moveMax",
            default=STRESS_DEFAULT_MOVE_MAX_PCT,
            min_value=0.0,
            max_value=80.0,
        )
        step_pct = parse_percentage_query_value(
            query,
            key="step",
            default=STRESS_DEFAULT_STEP_PCT,
            min_value=0.5,
            max_value=20.0,
        )
        margin_proxy_rate_pct = parse_percentage_query_value(
            query,
            key="marginRate",
            default=STRESS_DEFAULT_MARGIN_PROXY_RATE_PCT,
            min_value=1.0,
            max_value=60.0,
        )

        try:
            payload = self.server.stress_cache.get_payload(
                symbol_scope=symbol_scope,
                move_min_pct=move_min_pct,
                move_max_pct=move_max_pct,
                step_pct=step_pct,
                margin_proxy_rate_pct=margin_proxy_rate_pct,
                force_refresh=force_refresh,
            )
            self.send_json(HTTPStatus.OK, payload)
        except Exception as exc:
            self.send_json(
                HTTPStatus.BAD_GATEWAY,
                {
                    "error": str(exc),
                    "fetched_at": now_iso(),
                    "symbols": list(symbol_scope),
                    "move_grid_pct": build_stress_move_grid(move_min_pct, move_max_pct, step_pct),
                    "margin_proxy_rate_pct": margin_proxy_rate_pct,
                    "assumptions": {
                        "margin_model": "Estimate only.",
                        "option_model": "Intrinsic + fixed extrinsic approximation.",
                    },
                    "managed_accounts": [],
                    "selected_accounts": [],
                    "notices": [],
                    "warnings": [],
                    "base_prices": {symbol: None for symbol in symbol_scope},
                    "accounts": [],
                    "total": {
                        "position_count": 0,
                        "futures_count": 0,
                        "options_count": 0,
                        "base_net_liq": None,
                        "base_maint_margin_req": None,
                        "base_maint_margin_rate_pct": None,
                        "scenarios": [],
                    },
                    "positions": [],
                },
            )

    def send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(
            f"{self.address_string()} - - [{self.log_date_time_string()}] {format % args}\n"
        )


def run_console_mode(config: FetchConfig) -> int:
    result = fetch_option_positions(config)
    print_positions(list(result.positions), list(result.notices))

    if result.underlying_positions:
        print("Underlying Holdings:")
        grouped_holdings: dict[str, list[UnderlyingPosition]] = defaultdict(list)
        for item in result.underlying_positions:
            grouped_holdings[item.underlying].append(item)

        for underlying in sorted(grouped_holdings.keys()):
            items = grouped_holdings[underlying]
            total_quantity = normalize_signed_number(sum(item.position for item in items))
            total_market_value = normalize_signed_number(
                sum(item.market_value for item in items if item.market_value is not None),
                2,
            )
            print(
                f"  {underlying}: qty={total_quantity:g} marketValue={total_market_value:.2f}"
            )
            for item in items:
                market_price = "-" if item.market_price is None else f"{item.market_price:g}"
                market_value = "-" if item.market_value is None else f"{item.market_value:.2f}"
                contract_label = item.local_symbol or item.underlying
                month_label = f" {item.contract_month_display}" if item.contract_month_display else ""
                print(
                    "    "
                    f"{item.account} {item.sec_type} {contract_label}{month_label} "
                    f"qty={item.position:g} last={market_price} marketValue={market_value}"
                )
        print()

    if result.warnings:
        print("\nWarnings from IBKR:", file=sys.stderr)
        for message in result.warnings:
            print(f"  - {message}", file=sys.stderr)

    return 0


def run_server_mode(args: argparse.Namespace, config: FetchConfig) -> int:
    try:
        server = OptionMatrixHTTPServer(
            server_address=(args.http_host, args.http_port),
            fetch_config=config,
            cache_ttl=args.cache_ttl,
            option_frontend_file=FRONTEND_FILE,
            market_frontend_file=MARKET_FRONTEND_FILE,
            stress_frontend_file=STRESS_FRONTEND_FILE,
        )
    except OSError as exc:
        print(f"Failed to start HTTP server: {exc}", file=sys.stderr)
        return 1

    frontend_url = f"http://{args.http_host}:{args.http_port}/"
    print(f"Serving option matrix frontend at {frontend_url}")
    print(f"Serving market browser frontend at {frontend_url}market_browser.html")
    print(f"Serving stress test frontend at {frontend_url}stress_test.html")
    print(f"Option matrix API: http://{args.http_host}:{args.http_port}/api/option-matrix")
    print(f"Market browser API: http://{args.http_host}:{args.http_port}/api/market-browser")
    print(f"Stress test API: http://{args.http_host}:{args.http_port}/api/stress-test")
    print("Press Ctrl+C to stop.")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()

    return 0


def main() -> int:
    args = parse_args()
    config = build_fetch_config(args)

    try:
        if args.serve:
            return run_server_mode(args, config)
        return run_console_mode(config)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
