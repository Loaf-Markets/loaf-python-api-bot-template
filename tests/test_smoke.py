"""Offline tests — no network. Run with: pytest

They exercise the client against an in-memory httpx mock transport, plus the
pure helpers (basis points, object wrapping, URL derivation, error mapping).
"""

from __future__ import annotations

import copy
import itertools
import json
import pickle
import typing
from decimal import Decimal
from types import SimpleNamespace
from typing import Optional, get_type_hints

import httpx
import pytest

import loaf
from loaf import LoafClient, models
from loaf._object import LoafObject, parse
from loaf.exceptions import error_from_response
from loaf.money import bps_to_fraction, fraction_to_bps
from loaf.ws.client import derive_ws_url

from conftest import BASE, MARKET_INDEX, MARKET_STATES, TRADING_KEY, market_detail, verify_login


def make_client(handler, *, trading_key: str | None = TRADING_KEY, **kwargs) -> LoafClient:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, base_url=BASE)
    return LoafClient(trading_key, base_url=BASE, http_client=http, **kwargs)


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


def test_bps_helpers():
    assert bps_to_fraction(30) == 0.003
    assert fraction_to_bps(0.003) == 30


def test_loaf_object_access():
    obj = parse({"a": 1, "nested": {"b": 2}, "list": [{"c": 3}]})
    assert isinstance(obj, LoafObject)
    assert obj.a == 1 and obj["a"] == 1
    assert obj.nested.b == 2
    assert obj.list[0].c == 3
    assert json.loads(json.dumps(obj)) == {"a": 1, "nested": {"b": 2}, "list": [{"c": 3}]}
    with pytest.raises(AttributeError):
        _ = obj.missing


def test_derive_ws_url():
    assert (
        derive_ws_url("https://api-testnet.loafmarkets.com/api")
        == "wss://api-testnet.loafmarkets.com/ws"
    )
    assert derive_ws_url("http://localhost:8005/api") == "ws://localhost:8005/ws"
    assert derive_ws_url("http://localhost:8005/api/") == "ws://localhost:8005/ws"


def test_error_mapping():
    assert isinstance(error_from_response(401, {"error": "no"}), loaf.LoafAuthError)
    # The emergency kill switch: 403 TRADING_HALTED.
    halted = error_from_response(
        403, {"error": "Trading is currently halted", "code": "TRADING_HALTED"}
    )
    assert type(halted) is loaf.TradingHaltedError and halted.code == "TRADING_HALTED"
    err = error_from_response(400, {"error": "Validation failed", "details": ["price: bad"]})
    assert isinstance(err, loaf.LoafValidationError) and err.details == ["price: bad"]
    assert isinstance(error_from_response(429, {"error": "slow"}), loaf.LoafRateLimitError)
    assert type(error_from_response(503, {"error": "down"})) is loaf.LoafServiceUnavailableError

    # The code decides, never the text: a halt's text without its code is its status's class, and a
    # code under another status than its own is too.
    assert type(
        error_from_response(403, {"error": "Trading is currently halted"})
    ) is loaf.LoafForbiddenError
    assert type(
        error_from_response(400, {"error": "x", "code": "TRADING_HALTED"})
    ) is loaf.LoafValidationError
    # A market not live yet, delisted or expired: its own code, no halt.
    delisted = error_from_response(
        403,
        {
            "error": "This market has been delisted and is no longer available for trading",
            "code": "MARKET_NOT_LIVE",
        },
    )
    assert type(delisted) is loaf.LoafForbiddenError and delisted.code == "MARKET_NOT_LIVE"
    # The price band is a 400.
    band = error_from_response(
        400, {"error": "Limit price is outside the market's price band", "code": "PRICE_BAND"}
    )
    assert type(band) is loaf.LoafValidationError and band.code == loaf.OrderErrorCode.PRICE_BAND
    used = "l2 order_index: already used by the account; re-sign with the next index"
    used_error = error_from_response(400, {"error": used, "code": "ORDER_INDEX_USED"})
    assert type(used_error) is loaf.LoafValidationError and used_error.code == "ORDER_INDEX_USED"
    # The engine's own pause: 503 TRADING_PAUSED, a halt and a 503 both, with its Retry-After.
    paused = error_from_response(
        503,
        {"error": "Trading is paused. Your order was not placed", "code": "TRADING_PAUSED"},
        retry_after=7.0,
    )
    assert type(paused) is loaf.TradingPausedError and paused.retry_after == 7.0
    assert isinstance(paused, loaf.TradingHaltedError)
    assert isinstance(paused, loaf.LoafServiceUnavailableError)
    # Under another status the code is no pause: that status's refusal.
    assert type(
        error_from_response(403, {"error": "x", "code": "TRADING_PAUSED"})
    ) is loaf.LoafForbiddenError
    # The engine's old halt texts are no code: an ordinary refusal of their status.
    for message in ("trading halted: …", "L1_RECHECK_PENDING: …", "E_L2_ORDERS_WITHOUT_JOURNAL: …"):
        assert type(error_from_response(400, {"error": message})) is loaf.LoafValidationError
    # A post-only order that would have traded at once: its own 400, by its code.
    would_take = "Post-only order rejected: it would have traded with a resting order at once"
    error = error_from_response(400, {"error": would_take, "code": "POST_ONLY_WOULD_TAKE"})
    assert type(error) is loaf.PostOnlyWouldTakeError and error.status_code == 400
    assert isinstance(error, loaf.LoafValidationError)
    for clone in (pickle.loads(pickle.dumps(error)), copy.copy(error)):
        assert type(clone) is loaf.PostOnlyWouldTakeError and str(clone) == str(error)
    assert type(error_from_response(400, {"error": would_take})) is loaf.LoafValidationError
    assert type(
        error_from_response(403, {"error": would_take, "code": "POST_ONLY_WOULD_TAKE"})
    ) is loaf.LoafForbiddenError
    # The send-by time and a replace's target: their own classes, by their codes.
    passed = error_from_response(400, {"error": "x", "code": "SEND_BY_PASSED"})
    assert type(passed) is loaf.SendByPassedError and isinstance(passed, loaf.LoafValidationError)
    gone = error_from_response(409, {"error": "x", "code": "REPLACE_TARGET_GONE"})
    assert type(gone) is loaf.ReplaceTargetGoneError and isinstance(gone, loaf.LoafConflictError)
    assert gone.replaced_order_cancelled is False
    # A replace refused after its batch cancelled the old order says so.
    refused = error_from_response(
        400,
        {"error": "x", "code": "INSUFFICIENT_BALANCE", "replacedOrderCancelled": True},
    )
    assert type(refused) is loaf.LoafValidationError and refused.replaced_order_cancelled is True
    # Only a JSON true says so: read as cancelled, a resting order would be quoted over.
    for value in ("true", 1, None):
        body = {"error": "x", "code": "INSUFFICIENT_BALANCE", "replacedOrderCancelled": value}
        assert error_from_response(400, body).replaced_order_cancelled is False
    # A code this SDK does not know is its status's class, with the code kept.
    unknown = error_from_response(400, {"error": "x", "code": "SOMETHING_NEW"})
    assert type(unknown) is loaf.LoafValidationError and unknown.code == "SOMETHING_NEW"
    # A route that does not exist answers with an HTML page; keep just its message.
    missing = error_from_response(
        404,
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        "<title>Error</title>\n</head>\n<body>\n<pre>Cannot GET /trade</pre>\n"
        "</body>\n</html>\n",
    )
    assert isinstance(missing, loaf.LoafNotFoundError)
    assert missing.message == "Cannot GET /trade"


def test_time_in_force_is_the_exchanges():
    # The exchange's times in force, in their order; GTD is no time in force.
    assert [member.value for member in loaf.TimeInForce] == ["GTC", "IOC", "FOK", "POST_ONLY"]


@pytest.mark.parametrize("message, code, cls, state", MARKET_STATES, ids=lambda x: str(x)[:24])
def test_market_state_errors(message, code, cls, state):
    error = error_from_response(403, {"error": message, "code": code})
    assert isinstance(error, loaf.MarketStateError)
    assert type(error) is cls and (error.state, error.status_code, error.code) == (state, 403, code)
    assert isinstance(error, loaf.LoafForbiddenError)
    # Code that backs off on halts catches the market's own halt too.
    assert isinstance(error, loaf.TradingHaltedError) is (state == "MARKET_HALTED")
    for clone in (pickle.loads(pickle.dumps(error)), copy.copy(error), copy.deepcopy(error)):
        assert type(clone) is cls and (clone.state, clone.status_code) == (state, 403)
        assert str(clone) == str(error)
    # By its code, whatever the text, and only as a 403.
    assert type(error_from_response(403, {"error": "other words", "code": code})) is cls
    assert not isinstance(error_from_response(403, {"error": message}), loaf.MarketStateError)
    assert not isinstance(
        error_from_response(400, {"error": message, "code": code}), loaf.MarketStateError
    )


def test_errors_survive_pickle_and_copy():
    # A process pool pickles a worker's exception: signed_body must reach the parent.
    body = {
        "l2AccountIndex": 5,
        "l2OrderIndex": 4097,
        "l2ExpiryMs": 1_800_000_000_000,
        "l2SigS": "ab" * 40,
        "l2SigE": "cd" * 40,
    }
    error = loaf.OrderOutcomeUnknownError(
        signed_body=body, attempts=2, last_error=error_from_response(502, {"error": "x"})
    )
    assert str(error) == (
        "Could not confirm whether order 4097 of account 5 was placed after 2 attempt(s) (last "
        "error: HTTP 502: x). It may be live, and may already have filled. Never place it afresh: "
        "while you still want it and it can still rest, re-send it unchanged with "
        "orders.resubmit(error.signed_body) (the same order if it landed; if not, it is placed "
        "now at the signed price). Once you no longer want it, settle it with "
        "orders.cancel_by_index(4097): CANCELLED, ENDED or VOIDED (never placed, and never "
        "will be). Or find it in history.orders() by its expiryMs 1800000000000 (every status; "
        "openOrders shows only resting orders), where a miss proves nothing while it can still "
        "rest (until its expiryMs minus 72 hours)."
    )
    for clone in (pickle.loads(pickle.dumps(error)), copy.copy(error), copy.deepcopy(error)):
        assert type(clone) is loaf.OrderOutcomeUnknownError
        assert (clone.signed_body, clone.attempts) == (body, 2)
        assert str(clone) == str(error)
        assert type(clone.last_error) is loaf.LoafServerError
        assert (clone.last_error.status_code, clone.last_error.message) == (502, "x")
    coded = error_from_response(403, {"error": "x", "code": "COMPETITION_NOT_ENABLED"})
    for clone in (pickle.loads(pickle.dumps(coded)), copy.copy(coded), copy.deepcopy(coded)):
        assert type(clone) is loaf.LoafForbiddenError
        assert (clone.status_code, clone.code) == (403, "COMPETITION_NOT_ENABLED")
        assert str(clone) == str(coded)
    limited = error_from_response(429, {"error": "slow"}, retry_after=3.0, request_id="r1")
    clone = pickle.loads(pickle.dumps(limited))
    assert type(clone) is loaf.LoafRateLimitError
    assert (clone.retry_after, clone.status_code, clone.request_id) == (3.0, 429, "r1")
    assert str(clone) == str(limited)


def test_perps_outcome_unknown_survives_pickle_and_copy():
    allocate = {
        "l2ChainId": 4242,
        "l2AccountIndex": 5,
        "fromSide": 255,
        "toSide": 0,
        "amount": "5000000",
        "l2Nonce": 3,
        "l2ExpiryMs": 1_800_000_000_000,
        "l2SigS": "ab" * 40,
        "l2SigE": "cd" * 40,
    }
    error = loaf.PerpsOutcomeUnknownError(
        signed_body=allocate, attempts=4, last_error=error_from_response(502, {"error": "x"})
    )
    assert str(error) == (
        "Could not confirm whether the allocate of account 5 at nonce 3 was applied after 4 "
        "attempt(s) (last error: HTTP 502: x). It may have been applied. Never sign it afresh: "
        "re-send it unchanged with perps.resubmit(error.signed_body), whose 202 settles it "
        "(duplicate: applied before; otherwise applied now). Once its l2ExpiryMs 1800000000000 "
        "has passed, a 422 to a resubmit means it was never applied."
    )
    assert "ab" * 40 not in str(error)  # the signatures stay out of the message
    for clone in (pickle.loads(pickle.dumps(error)), copy.copy(error), copy.deepcopy(error)):
        assert type(clone) is loaf.PerpsOutcomeUnknownError
        assert (clone.signed_body, clone.attempts) == (allocate, 4)
        assert str(clone) == str(error)
        assert type(clone.last_error) is loaf.LoafServerError
    # Neither a connection error nor an order's unknown outcome.
    assert not isinstance(error, (loaf.LoafConnectionError, loaf.OrderOutcomeUnknownError))
    exit_body = {
        k: v for k, v in allocate.items() if k not in ("fromSide", "toSide", "amount")
    } | {"pool": 2, "market": 9}
    unknown = loaf.PerpsOutcomeUnknownError(
        signed_body=exit_body, attempts=1, last_error=error_from_response(502, {"error": "x"})
    )
    assert str(unknown).startswith("Could not confirm whether the exit of account 5 at nonce 3")


def test_is_conditional_order():
    # `type` is the discriminator: `status` is not (CANCELLED belongs to both spaces).
    for t in ("STOP_LIMIT", "STOP_MARKET", "TAKE_LIMIT", "TAKE_MARKET"):
        assert loaf.is_conditional_order({"type": t}) is True
    assert loaf.is_conditional_order({"type": "LIMIT"}) is False
    assert loaf.is_conditional_order({"type": "MARKET"}) is False
    assert loaf.is_conditional_order({}) is False


def test_models_list_every_shape():
    # __all__ names every public TypedDict the module defines; an underscored one is only the
    # base that holds part of a shape's keys.
    shapes = {
        name for name, value in vars(models).items()
        if isinstance(value, type) and issubclass(value, dict)
        and value.__module__ == models.__name__ and not name.startswith("_")
    }
    assert set(models.__all__) == shapes
    assert models.OrderQueueEntry.__required_keys__ == {
        "orderId", "side", "price", "quantity", "quantityAhead", "ordersAhead"
    }
    # A queue entry names its signed order number when it has one and its tag when it was given
    # one; a position's ADL rank is absent while it is unranked.
    assert models.OrderQueueEntry.__optional_keys__ == {"l2OrderIndex", "orderTag"}
    assert models.PerpsPosition.__optional_keys__ == {"adlRank"}
    assert {"l2OrderIndex", "orderTag"} <= models.OrderHistoryItem.__optional_keys__
    # An order row's signed fee-rate cap, which a perps order's pool counts its fee at.
    assert get_type_hints(models.OrderHistoryItem)["feeRateCap"] is int
    assert get_type_hints(models.OrderBook)["engineMs"] is int
    # cancel_after always answers its deadline; cancel_by_index has no order when it voided.
    assert models.CancelAfterResult.__required_keys__ == {"deadlineMs"}
    by_index = get_type_hints(models.CancelByIndexResult)
    assert models.CancelByIndexResult.__required_keys__ == {"outcome", "orderId", "status"}
    assert (by_index["orderId"], by_index["status"]) == (Optional[int], Optional[str])
    assert {"orderId", "role"} <= models.TradeHistoryItem.__optional_keys__
    # A holding has no index: its ticker names its market, and no mark values an IPO allocation.
    holding = get_type_hints(models.Holding)
    assert holding["ticker"] is str and holding["isIpoAllocation"] is bool
    assert "marketIndex" not in holding
    # A fill always has its tradeId (its journal seq); one that is no trade has no txHash, and
    # only a close has a closed PnL.
    trade = get_type_hints(models.TradeHistoryItem)
    assert trade["tradeId"] is int
    assert (trade["orderId"], trade["txHash"]) == (Optional[int], Optional[str])
    assert trade["closedPnl"] == Optional[Decimal]
    # Every perps price, size and amount, a perp's order limits and a fill's are exact Decimals; a
    # funding index stays the engine's integer string.
    assert all(trade[k] is Decimal for k in ("quantity", "price", "fee"))
    position, pool = get_type_hints(models.PerpsPosition), get_type_hints(models.PerpsPool)
    assert all(position[k] is Decimal for k in ("base", "entryQuote", "entryPrice", "fundingOwed", "notional"))
    assert position["liquidationPrice"] == Optional[Decimal] and position["fundingIndex"] is str
    assert pool["collateral"] is Decimal and pool["value"] == pool["requirement"] == Optional[Decimal]
    live = get_type_hints(models.PerpsMarketLive)
    assert all(live[k] is Decimal for k in ("markPrice", "indexPrice", "openInterest"))
    assert live["fundingIndex"] is str and get_type_hints(models.PerpsHeldPrice)["price"] is Decimal
    assert all(get_type_hints(models.PerpMarketL2)[k] is Decimal for k in ("minBase", "minQuote", "quoteLimit"))
    assert all(get_type_hints(models.FundingPayment)[k] is Decimal for k in ("base", "payment"))
    # A summary's perps is None when unread, never an empty account; the perps leverage is the component's.
    summary = get_type_hints(models.PortfolioSummary)
    assert summary["perps"] == Optional[models.PerpsAccount]
    assert summary["withdrawable"] == Optional[Decimal]
    assert summary["withdrawFee"] == Optional[Decimal]
    # A withdrawal's 202 keeps the fee it paid as served: it is journaled, so no read of it raises.
    assert get_type_hints(models.WithdrawalAccepted)["withdrawFee"] == Optional[str]
    assert "perpsLeverage" not in summary
    # Every section of a component is there, None when its read failed, never empty.
    component = get_type_hints(models.PortfolioComponent)
    assert models.PortfolioComponent.__required_keys__ == set(component) == {
        "lifetimeVolume", "applicableFees", "offeringOrders", "openOrders", "tradeHistory", "orderHistory",
        "transfers", "fundingHistory", "holdingDetails", "holdingSparklines", "perpsLeverage",
    }
    assert all(type(None) in typing.get_args(hint) for hint in component.values())
    assert component["perpsLeverage"] == Optional[list[models.PerpsLeverage]]
    assert get_type_hints(models.PerpsLeverage) == {"ticker": str, "leverage": int}
    assert models.PerpsLeverage.__required_keys__ == {"ticker", "leverage"}
    # Your fee rates are by market type, a taker and a maker rate each, whole bps.
    assert component["applicableFees"] == Optional[models.ApplicableFees]
    assert get_type_hints(models.ApplicableFees) == {"spot": models.FeeRates, "perps": models.FeeRates}
    assert models.ApplicableFees.__required_keys__ == {"spot", "perps"}
    assert get_type_hints(models.FeeRates) == {"takerFeeBps": int, "makerFeeBps": int}
    assert models.FeeRates.__required_keys__ == {"takerFeeBps", "makerFeeBps"}
    # A book frame names its ticker, never the index.
    assert get_type_hints(models.OrderBook)["ticker"] is str
    assert "marketIndex" not in get_type_hints(models.OrderBook)


# --------------------------------------------------------------------------- #
# Client behaviour
# --------------------------------------------------------------------------- #


def test_auth_header_and_config_error():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"userId": 7})

    # The Bearer is a login token the trading key signed for its account, on its chain; the key
    # itself is never sent. Pasted with surrounding whitespace, it is read stripped.
    for key in (TRADING_KEY, f" {TRADING_KEY}\n"):
        make_client(handler, trading_key=key).portfolio.component()
    for bearer in seen:
        assert bearer is not None and bearer.startswith("Bearer loaf_lt_4242_5_")
        assert verify_login(bearer[len("Bearer ") :])["l2AccountIndex"] == 5
        assert TRADING_KEY[-80:] not in bearer

    # An anonymous client refuses an authenticated call, naming the variable; a blank key counts
    # as none.
    for anon in (
        LoafClient(base_url=BASE, http_client=httpx.Client(base_url=BASE)),
        LoafClient(" \n", base_url=BASE, http_client=httpx.Client(base_url=BASE)),
    ):
        assert anon.public_key is None
        with pytest.raises(loaf.LoafConfigError, match=r"\$LOAF_TRADING_KEY"):
            anon.portfolio.component()
    assert len(seen) == 2


def test_public_endpoint_sends_no_auth():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"markets": []})

    make_client(handler).market.list()
    assert seen["auth"] is None


def test_active_orders_passthrough():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"activeOrders": [{"orderId": 1, "quantityLeft": 47.3, "createdAt": 0}]}
        )

    client = make_client(handler)
    result = client.history.active_orders()
    assert result.activeOrders[0].quantityLeft == 47.3


def test_params_drop_none():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={})

    client = make_client(handler)
    client.history.orders()  # no filters -> no query params
    assert seen["params"] == {}
    client.history.orders(page_size=5)
    assert seen["params"] == {"pageSize": "5"}


def test_rate_limit_retry_then_success():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429, json={"error": "slow"}, headers={"RateLimit-Reset": "0"}
            )
        return httpx.Response(200, json={"markets": []})

    client = make_client(handler, max_retries=2)
    res = client.market.list()  # GET is idempotent -> 429 is retried
    assert res["markets"] == []
    assert calls["n"] == 2  # retried once


def test_rate_limit_not_retried_for_non_idempotent_post():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, json={"error": "slow"}, headers={"RateLimit-Reset": "0"})

    # A 429 on a POST must surface, not silently retry (a retry could place the order twice).
    client = make_client(handler, max_retries=3)
    with pytest.raises(loaf.LoafRateLimitError):
        client.orders.cancel(1)
    assert calls["n"] == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"Retry-After": "0"}, {"RateLimit-Reset": "0"}, {"Retry-After": "-3"},
        {"Retry-After": "nan"}, {"Retry-After": "inf"}, {},
    ],
)
def test_a_rate_limit_hint_of_zero_or_less_still_backs_off(monkeypatch, headers):
    slept: list = []
    monkeypatch.setattr("loaf.client.time", SimpleNamespace(sleep=slept.append))
    monkeypatch.setattr("loaf.client.random", SimpleNamespace(uniform=lambda low, high: high))
    replies = [httpx.Response(429, json={"error": "slow"}, headers=headers)]
    client = make_client(lambda r: replies.pop(0) if replies else httpx.Response(200, json={}))
    client.market.list()
    assert slept == [0.5]  # the first exponential step, as with no hint at all


@pytest.mark.parametrize("value, waits", [("3", [3.0]), ("10", [10.0]), ("10.5", []), ("120", [])])
def test_a_rate_limit_hint_is_honoured_up_to_ten_seconds(monkeypatch, value, waits):
    slept: list = []
    monkeypatch.setattr("loaf.client.time", SimpleNamespace(sleep=slept.append))
    replies = [httpx.Response(429, json={"error": "slow"}, headers={"Retry-After": value})]
    client = make_client(lambda r: replies.pop(0) if replies else httpx.Response(200, json={}))
    if waits:
        client.market.list()
    else:  # longer: raised at once, for the caller to decide
        with pytest.raises(loaf.LoafRateLimitError) as info:
            client.market.list()
        assert info.value.retry_after == float(value)
    assert slept == waits


def test_candles_params_and_no_auth():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={"resolution": "1h", "candles": [], "oldestTs": None, "hasMore": False},
        )

    client = make_client(handler)
    res = client.market.candles("OPRA", "1h", count_back=24)
    assert seen["path"].endswith("/trade/OPRA/candles")
    assert seen["params"] == {"resolution": "1h", "countBack": "24"}  # `to` omitted
    assert seen["auth"] is None  # public endpoint
    assert res.hasMore is False

    client.market.candles("OPRA", loaf.CandleResolution.ONE_DAY, to=1_700_000_000)
    assert seen["params"] == {"resolution": "1d", "to": "1700000000"}


def test_a_liquidation_take_on_the_tape():
    # A perps tape row may be a liquidation take: isLiquidation true and, being no trade, no
    # txHash. It parses like a trade, and the model says so.
    trade = {
        "tradeId": 41, "txHash": "0x" + "ab" * 32, "aggressorSide": "BUY",
        "price": 101.5, "quantity": 2, "timestamp": 1_700_000_000_000,
    }
    take = {
        "tradeId": 42, "aggressorSide": "SELL", "price": 99.25, "quantity": 1,
        "timestamp": 1_700_000_000_500, "isLiquidation": True,
    }
    client = make_client(lambda request: httpx.Response(200, json={"trades": [trade, take]}))
    first, second = client.market.trades("MUS-PERP").trades
    assert first == trade and first.get("isLiquidation") is None
    assert second == take and second.isLiquidation is True and "txHash" not in second
    hints = typing.get_type_hints(models.TradeTick)
    assert hints["isLiquidation"] is bool and hints["txHash"] is str
    assert {"isLiquidation", "txHash"} <= models.TradeTick.__optional_keys__
    assert "marketIndex" not in hints


def test_trades_params_and_no_auth():
    sent = []
    tape = [{"tradeId": 41, "price": 160.5}, {"tradeId": 44, "price": 161}]  # oldest first

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(
            (request.url.path, dict(request.url.params), request.headers.get("authorization"))
        )
        return httpx.Response(200, json={"trades": tape})

    client = make_client(handler)
    assert [t.tradeId for t in client.market.trades("OPRA").trades] == [41, 44]
    client.market.trades("OPRA", after_trade_id=44, limit=1000)  # the next page
    assert sent == [
        ("/api/trade/OPRA/trades", {"afterTradeId": "0", "limit": "100"}, None),  # the defaults
        ("/api/trade/OPRA/trades", {"afterTradeId": "44", "limit": "1000"}, None),
    ]


# Refused before anything is sent: "" or "OPRA#" would fetch another route, and a control
# character would raise an httpx error, not a LoafError.
_MALFORMED_TICKERS = ("opra", "", "OPRA#", "../trade", "OPRA\n", "OPERAHOUSES", None)


@pytest.mark.parametrize(
    "call, route",
    [
        (lambda c, t: c.market.get(t), "/api/trade/{}"),
        (lambda c, t: c.market.candles(t, "1h"), "/api/trade/{}/candles"),
        (lambda c, t: list(c.market.iter_candles(t, "1h")), "/api/trade/{}/candles"),
        (lambda c, t: c.market.trades(t), "/api/trade/{}/trades"),
    ],
)
def test_market_routes_take_only_a_market_ticker(call, route):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, request.headers.get("authorization")))
        path = request.url.path
        if path.endswith("/candles"):
            return httpx.Response(200, json={"candles": [], "oldestTs": None, "hasMore": False})
        if path.endswith("/trades"):
            return httpx.Response(200, json={"trades": []})
        ticker = path.rsplit("/", 1)[1]
        index = 3 if ticker.endswith("-PERP") else MARKET_INDEX
        return httpx.Response(200, json=market_detail(ticker, market_index=index))

    client = make_client(handler)
    for ticker in ("OPRA", "OPERAHOUSE", "H100-PERP"):
        call(client, ticker)
    # Sent as given, and public.
    assert sent == [(route.format(t), None) for t in ("OPRA", "OPERAHOUSE", "H100-PERP")]
    # Refused as orders refuse it, before anything is sent.
    for ticker in (*_MALFORMED_TICKERS, "-PERP", "OPRA-perp", "OPRA-SPOT"):
        with pytest.raises(loaf.LoafValidationError, match="a market's ticker") as info:
            call(client, ticker)
        assert info.value.status_code == 0
    assert len(sent) == 3


def test_candles_busy_503_retried_then_raises():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            503,
            json={"error": "Candle history is busy. Please try again shortly."},
            headers={"Retry-After": "1"},
        )

    client = make_client(handler, max_retries=2)
    with pytest.raises(loaf.LoafServiceUnavailableError) as info:
        client.market.candles("OPRA", "1h")
    assert info.value.message == "Candle history is busy. Please try again shortly."
    assert calls["n"] == 3  # the first try + 2 retries


def test_iter_candles_pages_backwards():
    pages = {
        # First call: no `to` -> newest page; then page back from oldestTs=100.
        None: {"resolution": "1m", "candles": [{"time": 100}, {"time": 160}], "oldestTs": 100, "hasMore": True},
        "100": {"resolution": "1m", "candles": [{"time": 40}], "oldestTs": 40, "hasMore": False},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=pages[request.url.params.get("to")])

    client = make_client(handler)
    times = [c.time for c in client.market.iter_candles("OPRA", "1m")]
    assert times == [160, 100, 40]  # newest -> oldest across pages


@pytest.mark.parametrize(
    "key, iterate",
    [
        ("orders", lambda c: c.history.iter_orders(page_size=2)),
        ("trades", lambda c: c.history.iter_trades(page_size=2)),
        ("funding", lambda c: c.history.iter_funding(page_size=2)),
    ],
    ids=["orders", "trades", "funding"],
)
def test_iter_history_follows_the_cursor(key, iterate):
    pages = {
        # First call: no cursor; then each page's nextCursor, until a page has none.
        None: {key: [{"id": 3}, {"id": 2}], "nextCursor": "MTAwOjI"},
        "MTAwOjI": {key: [{"id": 1}], "nextCursor": None},
    }
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, dict(request.url.params)))
        assert len(sent) <= len(pages), "paged past the last page"
        return httpx.Response(200, json=pages[request.url.params.get("cursor")])

    assert [row.id for row in iterate(make_client(handler))] == [3, 2, 1]
    assert sent == [
        (f"/api/history/{key}", {"pageSize": "2"}),
        (f"/api/history/{key}", {"pageSize": "2", "cursor": "MTAwOjI"}),
    ]


def test_cancelled_orders_sends_its_cursor():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"cancelledOrders": [], "nextCursor": None})

    client = make_client(handler)
    client.history.cancelled_orders()
    client.history.cancelled_orders(cursor="MTAwOjI")
    assert sent == [
        ("/api/history/orders/cancelled", {}),
        ("/api/history/orders/cancelled", {"cursor": "MTAwOjI"}),
    ]


def test_iter_cancelled_orders_walks_an_empty_page_to_a_null_cursor():
    pages = {
        None: {"cancelledOrders": [{"orderId": 9, "cancelledAt": 3}], "nextCursor": "a"},
        "a": {"cancelledOrders": [], "nextCursor": "b"},
        "b": {"cancelledOrders": [{"orderId": 4, "cancelledAt": 1}], "nextCursor": None},
    }
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params.get("cursor"))
        assert len(sent) <= len(pages), "paged past the last page"
        return httpx.Response(200, json=pages[sent[-1]])

    rows = make_client(handler).history.iter_cancelled_orders()
    assert [row.orderId for row in rows] == [9, 4]
    assert sent == [None, "a", "b"]


def test_portfolio_and_funding_routes():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, dict(request.url.params)))
        verify_login(request.headers["authorization"][len("Bearer ") :])  # a login token
        return httpx.Response(200, json={})

    client = make_client(handler)
    client.portfolio.summary()
    client.portfolio.component()
    client.history.funding(page_size=5, cursor="abc")
    assert sent == [
        ("/api/portfolio/summary", {}),
        ("/api/portfolio/component", {}),
        ("/api/history/funding", {"pageSize": "5", "cursor": "abc"}),
    ]


def test_an_unread_component_section_stays_none_beside_an_empty_one():
    sections = {"openOrders": None, "holdingDetails": None, "lifetimeVolume": None, "perpsLeverage": [], "transfers": []}
    component = make_client(lambda request: httpx.Response(200, json=sections)).portfolio.component()
    assert component == sections
    assert component.openOrders is None and component.lifetimeVolume is None and component.perpsLeverage == []


@pytest.mark.parametrize(
    "status, error", [(500, loaf.LoafServerError), (503, loaf.LoafServiceUnavailableError)]
)
def test_a_component_with_no_section_read_raises(status, error):
    client = make_client(lambda request: httpx.Response(status, json={"error": "unread"}), max_retries=0)
    with pytest.raises(error, match="unread") as info:
        client.portfolio.component()
    assert type(info.value) is error and info.value.status_code == status


def test_a_repeated_cursor_stops_paging():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params.get("cursor"))
        return httpx.Response(200, json={"orders": [{"id": 1}], "nextCursor": "same"})

    pages = make_client(handler).history.iter_orders(page_size=1)
    assert [next(pages).id, next(pages).id] == [1, 1]
    with pytest.raises(loaf.LoafError, match="already given"):
        next(pages)
    assert sent == [None, "same"]


def test_a_candle_page_that_does_not_move_back_stops_paging():
    pages = {
        None: {"resolution": "1m", "candles": [{"time": 100}], "oldestTs": 100, "hasMore": True},
        "100": {"resolution": "1m", "candles": [{"time": 100}], "oldestTs": 100, "hasMore": True},
    }
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params.get("to"))
        return httpx.Response(200, json=pages[request.url.params.get("to")])

    candles = make_client(handler).market.iter_candles("OPRA", "1m")
    assert [c.time for c in itertools.islice(candles, 2)] == [100, 100]
    with pytest.raises(loaf.LoafError, match="stopped paging"):
        next(candles)
    assert sent == [None, "100"]


def test_rate_limit_headers_recorded():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"markets": []},
            headers={"RateLimit-Limit": "100", "RateLimit-Remaining": "97", "RateLimit-Reset": "873"},
        )

    client = make_client(handler)
    client.market.list()
    assert client.last_rate_limit == {"limit": 100.0, "remaining": 97.0, "reset": 873.0}


def test_conditional_cancel_routing():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True})

    client = make_client(handler)

    client.orders.cancel_conditional(1)
    assert seen["path"].endswith("/orders/conditional/cancel")
    assert seen["body"] == {"orderId": 1}

    client.orders.cancel_row({"id": 7, "type": "LIMIT", "status": "OPEN"})
    assert seen["path"].endswith("/orders/cancel")
    assert seen["body"] == {"orderId": 7}

    # An active_orders() row: no `type` to narrow on, and its id lives under `orderId`.
    client.orders.cancel_row({"orderId": 11, "quantityLeft": 2})
    assert seen["path"].endswith("/orders/cancel")
    assert seen["body"] == {"orderId": 11}

    client.orders.cancel_row({"id": 8, "type": "STOP_MARKET", "status": "ARMED"})
    assert seen["path"].endswith("/orders/conditional/cancel")
    assert seen["body"] == {"orderId": 8}

    # Once PLACED the row is an ordinary order in the book, under a different id.
    client.orders.cancel_row(
        {"id": 9, "type": "STOP_MARKET", "status": "PLACED", "placedOrderId": 42}
    )
    assert seen["path"].endswith("/orders/cancel")
    assert seen["body"] == {"orderId": 42}

    # A terminal row is forwarded — the server, not the snapshot, decides.
    client.orders.cancel_row({"id": 10, "type": "STOP_MARKET", "status": "FAILED"})
    assert seen["path"].endswith("/orders/conditional/cancel")
    assert seen["body"] == {"orderId": 10}

    with pytest.raises(loaf.LoafValidationError):
        client.orders.cancel_row({"type": "LIMIT"})  # no id anywhere in the row


def test_cancel_all_route_and_auth():
    answer = {"requestedCount": 2, "cancelledOrderIds": [8, 7], "failedOrders": []}
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=answer)

    assert make_client(handler).orders.cancel_all() == answer
    (request,) = sent  # exactly one request
    assert (request.method, request.url.path) == ("POST", "/api/orders/cancel-all")
    verify_login(request.headers["authorization"][len("Bearer ") :])  # a login token
    assert request.content == b""  # no body


@pytest.mark.parametrize("order_id", [3.9, True, "7", 0, -1, None])
@pytest.mark.parametrize(
    "cancel",
    [
        lambda orders, order_id: orders.cancel(order_id),
        lambda orders, order_id: orders.cancel_conditional(order_id),
        lambda orders, order_id: orders.cancel_row({"id": order_id, "type": "LIMIT"}),
    ],
    ids=["cancel", "cancel_conditional", "cancel_row"],
)
def test_cancel_refuses_what_is_not_an_order_id(cancel, order_id):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"success": True})

    orders = make_client(handler).orders
    # Never rounded or read from text: 3.9 or True would name another order.
    with pytest.raises(loaf.LoafValidationError) as info:
        cancel(orders, order_id)
    assert info.value.status_code == 0
    assert sent == []


def test_a_signed_body_passed_as_an_order_id_stays_out_of_the_refusal():
    orders = make_client(lambda request: httpx.Response(200)).orders
    signed_body = {"l2OrderIndex": 4097, "l2SigS": "ab" * 40, "l2SigE": "cd" * 40}
    for cancel in (orders.cancel, orders.cancel_conditional):
        with pytest.raises(loaf.LoafValidationError) as info:
            cancel(signed_body)  # type: ignore[arg-type]
        # Anyone holding its signatures can place the order: the refusal only names its type.
        assert str(info.value).endswith("(got dict)")


@pytest.mark.parametrize(
    "call", [lambda c: c.market.list(), lambda c: c.orders.cancel(1)], ids=["GET", "POST"]
)
def test_a_2xx_that_is_not_json_is_a_server_error(call):
    body = '{"markets": ['
    client = make_client(
        lambda request: httpx.Response(
            200,
            content=body.encode(),
            headers={"content-type": "application/json", "x-request-id": "r1"},
        )
    )
    with pytest.raises(loaf.LoafServerError) as info:
        call(client)
    assert (info.value.status_code, info.value.request_id, info.value.body) == (200, "r1", body)


def test_an_undecodable_body_is_a_connection_error():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200, stream=httpx.ByteStream(b"this is not gzip"), headers={"content-encoding": "gzip"}
        )

    with pytest.raises(loaf.LoafConnectionError) as info:
        make_client(handler, max_retries=1).market.list()
    assert isinstance(info.value.__cause__, httpx.DecodingError)
    assert len(sent) == 2  # a read is sent again


def test_version():
    assert loaf.constants.USER_AGENT == f"loaf-python-sdk/{loaf.__version__}"
