"""Official Predict.fun READ-ONLY REST + WebSocket adapter.

Safety notes:
- Contains ZERO private-key handling, signing, order submission, or withdrawal code.
- Enforces predictive rate-limit throttling before every REST call.
- Negotiates WebSocket `permessage-deflate` compression when supported.
- Treats every WS order-book payload as a COMPLETE SNAPSHOT (never merges deltas).
- Extracts `settlementsPending` so the normalizer excludes pending-settlement depth.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
import re
import time
from typing import Any, AsyncIterator, List, Sequence, Set

import requests

from ..config import Settings
from ..discovery import PredictiveRateLimiter
from ..types import (
    ConditionType,
    Direction,
    MarketMetadata,
    MarketStatus,
    ObservationMode,
    ResolutionSource,
    TieBreakRule,
    VoidPolicy,
    quantize_ceil,
    quantize_floor,
    quantize_price,
    to_decimal,
)
from .base import RawBookSnapshot, VenueAdapter

_BNB_UNDERLYING_RE = re.compile(r"(?:^|[^A-Z0-9])(BNB|BINANCE\s+COIN)(?:$|[^A-Z0-9])", re.IGNORECASE)


_LIVE_SIZE_STEP = Decimal("0.000001")
_PRICE_SNAP_TOL = Decimal("1e-9")


def _clean_live_price(raw: Any) -> Any:
    """Snap JS float64 representation noise (e.g. 0.5300000000000001) to exact 6-decimal Decimal."""
    try:
        p = to_decimal(raw)
        snapped = quantize_price(p, _LIVE_SIZE_STEP)
        if abs(p - snapped) < _PRICE_SNAP_TOL:
            return snapped
        return p
    except Exception:
        return raw


def _clean_live_qty(raw: Any, *, ceil_mode: bool = False) -> Any:
    """Quantize JS float64 share quantities (e.g. 122.83636999999999) to 6-decimal step."""
    try:
        q = to_decimal(raw)
        if q <= 0:
            return q
        return quantize_ceil(q, _LIVE_SIZE_STEP) if ceil_mode else quantize_floor(q, _LIVE_SIZE_STEP)
    except Exception:
        return raw


def _clean_live_levels(raw_levels: Any, *, ceil_qty: bool = False) -> list:
    if not isinstance(raw_levels, (list, tuple)):
        return raw_levels if isinstance(raw_levels, list) else []
    cleaned: list = []
    for item in raw_levels:
        if isinstance(item, dict):
            cp = dict(item)
            if "price" in cp:
                cp["price"] = _clean_live_price(cp["price"])
            if "size" in cp:
                cp["size"] = _clean_live_qty(cp["size"], ceil_mode=ceil_qty)
            elif "quantity" in cp:
                cp["quantity"] = _clean_live_qty(cp["quantity"], ceil_mode=ceil_qty)
            cleaned.append(cp)
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            row = [_clean_live_price(item[0]), _clean_live_qty(item[1], ceil_mode=ceil_qty)]
            if len(item) > 2:
                row.append(_clean_live_qty(item[2], ceil_mode=True))
            cleaned.append(row)
        else:
            cleaned.append(item)
    return cleaned


def _clean_settlements_pending(raw_pending: Any) -> list | dict:
    if isinstance(raw_pending, dict):
        return {k: _clean_live_levels(v, ceil_qty=True) for k, v in raw_pending.items()}
    if isinstance(raw_pending, (list, tuple)):
        return _clean_live_levels(raw_pending, ceil_qty=True)
    return []


def sanitize_api_key(raw: str | None) -> str:
    """Strip whitespace, quotes, and accidental env/header prefixes from a pasted API key."""
    s = (raw or "").strip()
    if not s:
        return ""
    for prefix in ("PREDICT_FUN_API_KEY=", "x-api-key:", "Bearer "):
        if s.lower().startswith(prefix.lower()):
            s = s[len(prefix) :].strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    return s


def _map_status(raw: str) -> MarketStatus:
    s = raw.strip().upper()
    if s in ("REGISTERED", "OPEN", "ACTIVE", "TRADING", "TRADABLE"):
        return MarketStatus.TRADABLE
    if s in ("PAUSED", "HALTED"):
        return MarketStatus.HALTED
    if s in ("RESOLVING", "PENDING_RESOLUTION"):
        return MarketStatus.RESOLVING
    if s in ("RESOLVED", "SETTLED"):
        return MarketStatus.RESOLVED
    if s in ("EXPIRED", "CLOSED"):
        return MarketStatus.EXPIRED
    return MarketStatus.DELISTED


def _resolve_market_status(payload: dict[str, Any]) -> MarketStatus:
    """Resolve effective market status across Predict.fun v1 `tradingStatus` and `status` fields."""
    raw_trading = str(payload.get("tradingStatus") or "").strip()
    raw_status = str(payload.get("status") or "").strip()
    if raw_trading and raw_status:
        ts_mapped = _map_status(raw_trading)
        st_mapped = _map_status(raw_status)
        if ts_mapped != MarketStatus.TRADABLE:
            return ts_mapped
        if st_mapped != MarketStatus.TRADABLE:
            return st_mapped
        return MarketStatus.TRADABLE
    if raw_trading:
        return _map_status(raw_trading)
    if raw_status:
        return _map_status(raw_status)
    return MarketStatus.DELISTED


def _extract_outcome_tokens(market_id: str, payload: dict[str, Any]) -> tuple[str, str]:
    """Extract YES (indexSet 1) and NO (indexSet 2) token IDs cleanly regardless of list order."""
    yes_tok = str(payload.get("yesTokenId") or "").strip()
    no_tok = str(payload.get("noTokenId") or "").strip()
    if yes_tok and no_tok:
        return yes_tok, no_tok

    outcomes = payload.get("outcomes") or []
    dict_outcomes = [o for o in outcomes if isinstance(o, dict)]

    def _tok_of(item: dict[str, Any], suffix: str) -> str:
        raw_id = item.get("onChainId") or item.get("tokenId") or item.get("id") or ""
        s = str(raw_id).strip()
        return s if s else f"{market_id}-{suffix}"

    for o in dict_outcomes:
        idx = o.get("indexSet")
        name_up = str(o.get("name") or "").strip().upper()
        if not yes_tok and (idx == 1 or str(idx) == "1" or name_up in ("YES", "UP", "TRUE")):
            yes_tok = _tok_of(o, "yes")
        elif not no_tok and (idx == 2 or str(idx) == "2" or name_up in ("NO", "DOWN", "FALSE")):
            no_tok = _tok_of(o, "no")

    if not yes_tok and len(dict_outcomes) >= 1:
        yes_tok = _tok_of(dict_outcomes[0], "yes")
    if not no_tok and len(dict_outcomes) >= 2:
        no_tok = _tok_of(dict_outcomes[1], "no")
    return yes_tok, no_tok


def _parse_timestamp_s(raw: Any) -> float:
    """Parse Unix seconds, Unix milliseconds (>1e12), or ISO-8601 UTC timestamp into epoch seconds."""
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return (val / 1000.0) if val > 1e12 else val
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        val = float(s)
        return (val / 1000.0) if val > 1e12 else val
    except ValueError:
        pass
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_predict_fun_market(payload: dict[str, Any]) -> MarketMetadata:
    """Parse a Predict.fun REST market JSON object into MarketMetadata.

    Expects structured fields; unknown tie-break/void rules default conservatively to UNKNOWN
    so unverified markets are rejected rather than falsely treated as arbitrage.
    """
    market_id = str(payload["id"]).strip()
    cat_meta = payload.get("categoryMeta")
    cat_asset = cat_meta.get("asset") if isinstance(cat_meta, dict) else None
    underlying = str(
        payload.get("underlying")
        or payload.get("asset")
        or payload.get("baseAsset")
        or cat_asset
        or ""
    ).strip().upper()
    if not underlying:
        for candidate_field in (
            payload.get("categorySlug"),
            payload.get("question"),
            payload.get("title"),
            payload.get("description"),
        ):
            if candidate_field and _BNB_UNDERLYING_RE.search(str(candidate_field)):
                underlying = "BNB"
                break

    yes_tok, no_tok = _extract_outcome_tokens(market_id, payload)

    if payload.get("priceTick") is not None or payload.get("tickSize") is not None:
        tick = to_decimal(payload.get("priceTick", payload.get("tickSize", "0.01")))
    elif payload.get("decimalPrecision") is not None:
        prec = max(1, min(6, int(payload["decimalPrecision"])))
        tick = Decimal(10) ** (-prec)
    else:
        tick = Decimal("0.01")

    if payload.get("sizeStep") is not None or payload.get("lotSize") is not None:
        step = to_decimal(payload.get("sizeStep", payload.get("lotSize", "0.01")))
    else:
        step = Decimal("0.000001")

    fee_bps = int(payload.get("feeRateBps", 200))
    status = _resolve_market_status(payload)

    exp_raw = 0.0
    for exp_key in (
        "expirationTs",
        "expiresAtUnix",
        "expiresAt",
        "endDate",
        "endDateIso",
        "closeTime",
        "resolutionDate",
    ):
        if payload.get(exp_key) not in (None, ""):
            exp_raw = _parse_timestamp_s(payload.get(exp_key))
            if exp_raw > 0.0:
                break
    if exp_raw == 0.0 and status == MarketStatus.TRADABLE:
        # Predict.fun v1 /v1/markets omits explicit expiry timestamps on open markets until resolution.
        exp_raw = time.time() + 7.0 * 86400.0

    res = payload.get("resolutionSource")
    if isinstance(res, dict):
        res_src = ResolutionSource(
            oracle=str(res.get("oracle", "UNKNOWN")),
            feed_id=str(res.get("feedId", res.get("feed_id", "UNKNOWN"))),
            aggregation=str(res.get("aggregation", "SPOT")),
            fallback=str(res.get("fallback", "NONE")),
        )
    elif res:
        res_src = ResolutionSource(oracle=str(res), feed_id="UNKNOWN", aggregation="UNKNOWN")
    else:
        res_src = ResolutionSource(oracle="UNKNOWN", feed_id="UNKNOWN", aggregation="UNKNOWN")

    rules_meta = payload.get("canonicalRules")
    if not isinstance(rules_meta, dict):
        rules_meta = {}
    cond_raw = str(rules_meta.get("conditionType", "GREATER_OR_EQUAL")).upper()
    cond_type = ConditionType(cond_raw) if cond_raw in ConditionType.__members__ else ConditionType.CATEGORY
    dir_raw = str(rules_meta.get("direction", "ABOVE")).upper()
    direction = Direction(dir_raw) if dir_raw in Direction.__members__ else Direction.ABOVE
    obs_raw = str(rules_meta.get("observationMode", "SPOT_AT_EXPIRY")).upper()
    obs_mode = ObservationMode(obs_raw) if obs_raw in ObservationMode.__members__ else ObservationMode.SPOT_AT_EXPIRY
    tb_raw = str(rules_meta.get("tieBreakRule", "UNKNOWN")).upper()
    tie_break = TieBreakRule(tb_raw) if tb_raw in TieBreakRule.__members__ else TieBreakRule.UNKNOWN
    vp_raw = str(rules_meta.get("voidPolicy", "UNKNOWN")).upper()
    void_pol = VoidPolicy(vp_raw) if vp_raw in VoidPolicy.__members__ else VoidPolicy.UNKNOWN

    t_lo = to_decimal(rules_meta["thresholdLow"]) if rules_meta.get("thresholdLow") is not None else None
    t_hi = to_decimal(rules_meta["thresholdHigh"]) if rules_meta.get("thresholdHigh") is not None else None

    settlement_rules = ""
    for rule_candidate in (
        payload.get("settlementRules"),
        payload.get("description"),
        payload.get("question"),
        payload.get("title"),
    ):
        if rule_candidate and str(rule_candidate).strip():
            settlement_rules = str(rule_candidate).strip()
            break

    stats_obj = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
    liq_raw = (
        payload.get("liquidityUsd")
        if payload.get("liquidityUsd") is not None
        else payload.get(
            "totalLiquidityUsd",
            stats_obj.get("totalLiquidityUsd", payload.get("volume24hUsd", "0")),
        )
    )

    return MarketMetadata(
        market_id=market_id,
        underlying=underlying,
        venue="predict.fun",
        yes_token_id=yes_tok,
        no_token_id=no_tok,
        price_tick=tick,
        size_step=step,
        fee_rate_bps=fee_bps,
        status=status,
        expiration_ts=exp_raw,
        series_id=str(payload.get("seriesId", payload.get("categorySlug", "")) or "").strip(),
        event_id=str(payload.get("eventId", payload.get("groupId", market_id)) or market_id).strip(),
        resolution_source=res_src,
        settlement_rules=settlement_rules,
        tie_break_rule=tie_break,
        void_policy=void_pol,
        condition_type=cond_type,
        direction=direction,
        observation_mode=obs_mode,
        observation_window_start=_parse_timestamp_s(rules_meta.get("windowStart", 0.0)),
        observation_window_end=_parse_timestamp_s(rules_meta.get("windowEnd", exp_raw)),
        threshold_low=t_lo,
        threshold_high=t_hi,
        group_id=str(payload.get("groupId", "") or "").strip(),
        title=str(payload.get("title") or payload.get("question") or ""),  # Observability only — NEVER used in matching
        min_order_size=to_decimal(payload.get("minOrderSize", "1")),
        estimated_liquidity_usd=to_decimal(liq_raw if liq_raw is not None else "0"),
        activity_score=float(payload.get("activityScore", 1.0)),
    )


class PredictFunReadOnlyAdapter(VenueAdapter):
    """Official Predict.fun REST + WS read-only client.

    Verify `rest_base_url`, `ws_url`, `markets_path`, and `orderbook_path_template`
    in your TOML config against the latest Predict.fun developer documentation before
    switching `mode = "live_read_only"`.
    """

    def __init__(
        self,
        settings: Settings,
        rate_limiter: PredictiveRateLimiter | None = None,
        max_pages: int = 4,
        api_key: str | None = None,
    ) -> None:
        self._s = settings
        self._limiter = rate_limiter or PredictiveRateLimiter(
            settings.max_requests_per_minute, settings.throttle_threshold
        )
        self._max_pages = max(1, max_pages)
        self._api_key = sanitize_api_key(
            api_key if api_key is not None else os.environ.get(settings.api_key_env, "")
        )
        self._session = requests.Session()
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; Northline/2.0)",
        }
        if self._api_key:
            headers["x-api-key"] = self._api_key
        self._session.headers.update(headers)
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._session.close()

    def __enter__(self) -> "PredictFunReadOnlyAdapter":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    async def __aenter__(self) -> "PredictFunReadOnlyAdapter":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def rate_limiter(self) -> PredictiveRateLimiter:
        return self._limiter

    async def _throttle_wait(self) -> None:
        while True:
            ok, backoff = self._limiter.try_acquire(1.0)
            if ok:
                if backoff > 0:
                    await asyncio.sleep(backoff)
                return
            await asyncio.sleep(max(0.05, backoff))

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = self._session.get(url, params=params, timeout=self._s.request_timeout_s)
        if resp.status_code == 429:
            retry_s = 0.5
            try:
                retry_s = min(2.0, max(0.2, float(resp.headers.get("Retry-After", "0.5"))))
            except ValueError:
                retry_s = 0.5
            time.sleep(retry_s)
            resp = self._session.get(url, params=params, timeout=self._s.request_timeout_s)
        try:
            resp.raise_for_status()
        except requests.HTTPError as exc:
            detail = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    err = body.get("error")
                    if isinstance(err, dict):
                        detail = str(err.get("message") or err.get("detail") or err)
                    elif err:
                        detail = str(err)
                    elif body.get("message"):
                        detail = str(body["message"])
            except Exception:
                detail = (resp.text or "").strip()[:200]
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "").strip()
                if retry_after:
                    detail = f"{detail + ' ' if detail else ''}(Retry-After: {retry_after}s)".strip()
            if detail:
                raise requests.HTTPError(f"{exc} — {detail}", response=resp) from exc
            raise
        return resp.json()

    async def fetch_markets(self) -> List[MarketMetadata]:
        """Paginate Predict.fun v1 market listing (`status=OPEN`, `first=50`), with `/v1/categories` fallback for BNB."""
        url = self._s.rest_base_url.rstrip("/") + self._s.markets_path
        results: List[MarketMetadata] = []
        seen_market_ids: Set[str] = set()
        cursor: str | None = None
        seen_cursors: Set[str] = set()
        use_v1_filters = True
        pages = 0
        while pages < self._max_pages:
            pages += 1
            await self._throttle_wait()
            if use_v1_filters:
                params: dict[str, Any] | None = {"status": "OPEN", "first": 50}
                if cursor:
                    params["after"] = cursor
            else:
                params = {"cursor": cursor} if cursor else None
            try:
                data = await asyncio.to_thread(self._get_json, url, params)
            except requests.HTTPError as exc:
                status_code = exc.response.status_code if exc.response is not None else 0
                if use_v1_filters and status_code in (400, 422):
                    use_v1_filters = False
                    fallback_params = {"cursor": cursor} if cursor else None
                    data = await asyncio.to_thread(self._get_json, url, fallback_params)
                else:
                    raise
            items = data.get("data", data.get("markets", []))
            if not isinstance(items, list):
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    parsed = parse_predict_fun_market(item)
                    if parsed.market_id and parsed.market_id not in seen_market_ids:
                        seen_market_ids.add(parsed.market_id)
                        results.append(parsed)
                except (KeyError, ValueError, TypeError):
                    continue
            next_cursor = data.get("cursor") or data.get("nextCursor")
            if not next_cursor or not items or next_cursor in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)

        # Predict.fun /v1/markets paginates oldest-first while active BNB markets appear at top of /v1/categories.
        if not any(m.underlying == "BNB" for m in results) and self._s.markets_path.endswith("/markets"):
            cat_url = url[: -len("/markets")] + "/categories"
            cat_cursor: str | None = None
            seen_cat_cursors: Set[str] = set()
            cat_pages = 0
            max_cat_pages = min(4, self._max_pages)
            while cat_pages < max_cat_pages:
                cat_pages += 1
                await self._throttle_wait()
                cat_params: dict[str, Any] = {"status": "OPEN", "first": 50}
                if cat_cursor:
                    cat_params["after"] = cat_cursor
                try:
                    cat_data = await asyncio.to_thread(self._get_json, cat_url, cat_params)
                except requests.HTTPError as exc:
                    status_code = exc.response.status_code if exc.response is not None else 0
                    if status_code in (404, 405):
                        break
                    raise
                cats = cat_data.get("data", [])
                if not isinstance(cats, list):
                    break
                for cat in cats:
                    if not isinstance(cat, dict):
                        continue
                    cat_markets = cat.get("markets") or []
                    if not isinstance(cat_markets, list):
                        continue
                    for item in cat_markets:
                        if not isinstance(item, dict):
                            continue
                        try:
                            parsed = parse_predict_fun_market(item)
                            if parsed.market_id and parsed.market_id not in seen_market_ids:
                                seen_market_ids.add(parsed.market_id)
                                results.append(parsed)
                        except (KeyError, ValueError, TypeError):
                            continue
                next_cat_cursor = cat_data.get("cursor") or cat_data.get("nextCursor")
                if not next_cat_cursor or not cats or next_cat_cursor in seen_cat_cursors:
                    break
                seen_cat_cursors.add(str(next_cat_cursor))
                cat_cursor = str(next_cat_cursor)

        return results

    async def fetch_orderbook_snapshot(self, market_id: str) -> RawBookSnapshot | None:
        await self._throttle_wait()
        path = self._s.orderbook_path_template.format(market_id=market_id)
        url = self._s.rest_base_url.rstrip("/") + path
        try:
            data = await asyncio.to_thread(self._get_json, url, None)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise
        ob = data.get("data", data)
        now_ms = time.time() * 1000.0
        raw_ts = float(ob.get("updateTimestampMs") or now_ms)
        return RawBookSnapshot(
            market_id=market_id,
            ts_ms=max(raw_ts, now_ms),
            sequence=int(ob.get("sequence", ob.get("version", 0)) or 0),
            yes_bids=_clean_live_levels(ob.get("bids", [])),
            yes_asks=_clean_live_levels(ob.get("asks", [])),
            settlements_pending=_clean_settlements_pending(ob.get("settlementsPending", [])),
        )

    async def stream_snapshots(self, market_ids: Sequence[str]) -> AsyncIterator[RawBookSnapshot]:
        """Subscribe to Predict.fun WebSocket full-snapshot order books."""
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("Install `websockets>=12.0` to use live_read_only WS streaming") from exc

        extra_headers = {"x-api-key": self._api_key} if self._api_key else None
        compression = "deflate" if self._s.ws_permessage_deflate else None
        async with websockets.connect(
            self._s.ws_url,
            additional_headers=extra_headers,
            compression=compression,
            ping_interval=15,
            open_timeout=self._s.request_timeout_s,
            close_timeout=self._s.request_timeout_s,
        ) as ws:
            for mid in market_ids:
                sub_msg = {
                    "type": "subscribe",
                    "channel": f"predictOrderbook/{mid}",
                }
                await ws.send(json.dumps(sub_msg))
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                topic = str(msg.get("topic", msg.get("channel", "")))
                if "orderbook" not in topic.lower() and "predictorderbook" not in topic.lower():
                    continue
                payload = msg.get("data", msg)
                if not isinstance(payload, dict):
                    continue
                mid = str(payload.get("marketId") or topic.split("/")[-1])
                yield RawBookSnapshot(
                    market_id=mid,
                    ts_ms=float(payload.get("updateTimestampMs", time.time() * 1000.0)),
                    sequence=int(payload.get("sequence", payload.get("version", 0)) or 0),
                    yes_bids=_clean_live_levels(payload.get("bids", [])),
                    yes_asks=_clean_live_levels(payload.get("asks", [])),
                    settlements_pending=_clean_settlements_pending(payload.get("settlementsPending", [])),
                )
