"""Portfolio: what you hold, in one read, and your recent activity, in another.

:meth:`PortfolioResource.summary` is your balances, holdings and perps. The
recent activity lists of :meth:`PortfolioResource.component` are capped:
``openOrders`` at 200 (booked orders + ``PENDING`` / ``ARMED`` conditionals),
``tradeHistory``, ``orderHistory`` and ``fundingHistory`` at 20,
``offeringOrders`` at 50, and ``transfers`` at 50. Use
:mod:`loaf.resources.history` for deeper, paginated history.
:meth:`PortfolioResource.set_perps_leverage` sets your leverage on a perp, the
one the exchange holds your initial margin at.
"""

from __future__ import annotations

import numbers
from typing import Any

from .. import _served
from ..constants import MAX_PERPS_LEVERAGE
from ..exceptions import _client_validation_error
from .base import Resource, _check_market_ticker


class PortfolioResource(Resource):
    def summary(self) -> Any:
        """``GET /portfolio/summary`` — what you hold.

        Returns ``{balances, holdings, perps, accountMode, withdrawable,
        withdrawFee}`` (:class:`~loaf.models.PortfolioSummary`).

        ``balances`` is your whole L2 book, one row per asset with a balance or
        a hold: ``{assetId, symbol, decimals, isQuote, total, hold,
        available}``. The amounts are decimal strings in the token's base
        units: ``loaf.from_base_units(row.available, row.decimals)`` is the
        number of tokens. The ``isQuote`` rows are your cash, and a missing row
        means 0. A spot market's token row is its
        ``market.get(ticker).market.l2.baseAssetId``, its cash row the
        ``quoteAssetId``; ``available`` is what a new order can use.

        ``holdings`` are the tokens you hold, facts only: ``ticker`` (the
        asset's, its spot market's too),
        ``averageEntryPrice`` (``None`` when the cost is unknown),
        ``marketPrice`` (the mark when read: its spot market's for an L2
        holding; an IPO allocation's unit price until it trades) and
        ``isIpoAllocation``, plus ``assetId`` (an L2 holding: its amounts are
        its ``balances`` row) or ``quantity`` (an IPO allocation). Its name,
        supply and image are :meth:`component`'s ``holdingDetails``. Values and
        P&L are yours to compute: to value a
        holding live, match ``mark_price`` frames to it by ``ticker``
        (:meth:`loaf.ws.client.LoafWebSocketClient.on_mark_price`).

        ``perps`` is :meth:`loaf.resources.perps.PerpsResource.positions`'
        answer, ``None`` when the exchange could not read it just now, which
        never means you hold none. ``accountMode`` is your account's mode,
        ``"MANUAL"`` or ``"UNIFIED"`` (pool 0 draws on your spot USDC), and
        ``withdrawable`` the USDC a withdrawal can take now, dollars, an exact
        :class:`~decimal.Decimal` rounded down (README, **Withdrawals**); each
        ``None`` while the exchange cannot read it. ``withdrawFee`` is the
        withdraw fee in force, dollars, an exact Decimal, which a withdrawal
        pays on top of its amount: the most one can name is ``withdrawable``
        less it. ``None`` with no USDC row (nothing to withdraw) or unread.

        Raises :class:`~loaf.exceptions.LoafServiceUnavailableError` (503
        ``The L2 balance is temporarily unavailable; try again in a moment``)
        while the exchange's balances cannot be read — transient, so retry;
        :class:`~loaf.exceptions.LoafServerError` naming a perps value, the
        withdrawable or the withdraw fee served as no exact decimal string,
        never read in another unit.
        """
        answer = self._client.get("/portfolio/summary")
        return _served.read(answer, _served.summary, "GET /portfolio/summary")

    def set_perps_leverage(self, ticker: str, leverage: int) -> Any:
        """``PUT /portfolio/perps-leverage`` — set your leverage on a perp,
        named by its ticker (``"MUS-PERP"``).

        ``leverage`` is a whole number from 1 to the market's ``maxLeverage``,
        which the exchange checks. It is held per market: a perp relisted on
        its ticker starts with none set (held at its ``maxLeverage``). It
        answers the leverage set, ``{ticker, leverage}``
        (:class:`~loaf.models.PerpsLeverage`); :meth:`component` lists them as
        ``perpsLeverage``, and your ``portfolio`` channel brings each one set
        (:meth:`~loaf.ws.client.LoafWebSocketClient.on_perps_leverage`).

        The exchange's matching engine holds your account's initial margin on
        the market at the larger of 1 / leverage and the market's own (2 x
        ``risk``, plus any initial-margin tiers by position size): at an
        order's admission, in a pool's free margin, in the withdrawable, and on
        an allocate out of a pool. Maintenance margin and liquidation do not
        move with it. A market with none set is held at its own, its
        ``maxLeverage``. The web app sends its order form's leverage (3x, at
        most the market's most, on a market with none set and no position, else
        what is held, unless you pick another) before an opening order, so
        trading a market in the web app sets it: a bot's orders are margined at
        whatever was set last, by the bot or the web app. A position's margin
        (its notional / leverage) and ROE (its unrealized PnL / (entry notional
        / leverage)) are its figures at the leverage held.

        Raises:
            LoafConfigError: no trading key.
            LoafValidationError: refused locally (``status_code`` 0, nothing
                sent): a leverage out of range, a malformed ticker or a spot
                market's; or by the exchange (400), nothing set:
                ``perps: ticker is malformed`` (no perp has this ticker) or
                ``perps: leverage is malformed`` (above the market's most).
            LoafConflictError: 409 ``perps: your open orders do not fit their
                margin at this leverage; cancel them, then set it again``: the
                leverage is unchanged. Cancel them, then set it again.
            LoafServiceUnavailableError: 503 ``perps: the engine did not
                confirm the leverage; set it again in a moment``: the old or
                the new leverage may be in force. Set it again; the SDK does not
                resend it.
            LoafAPIError: the exchange refused it otherwise. Nothing was set.
        """
        whole = isinstance(leverage, numbers.Integral) and not isinstance(leverage, bool)
        if not whole or not 1 <= int(leverage) <= MAX_PERPS_LEVERAGE:
            raise _client_validation_error(
                f"leverage must be a whole number from 1 to {MAX_PERPS_LEVERAGE:,}, and the exchange "
                f"takes at most the market's most, 65,536 // (2 x risk) (got {leverage!r})"
            )
        _check_market_ticker(ticker)
        if not ticker.endswith("-PERP"):
            raise _client_validation_error(
                f"{ticker} is a spot market: a leverage is set on a perp, whose ticker ends in -PERP"
            )
        return self._client.request(
            "PUT",
            "/portfolio/perps-leverage",
            json={"ticker": ticker, "leverage": int(leverage)},
        )

    def component(self) -> Any:
        """``GET /portfolio/component`` — your recent activity, fees, lifetime
        volume, holdings' details and the leverage set on each perp, nothing
        :meth:`summary` carries.

        Returns ``{lifetimeVolume, applicableFees, offeringOrders, openOrders,
        tradeHistory, orderHistory, transfers, fundingHistory, holdingDetails,
        holdingSparklines, perpsLeverage}``
        (:class:`~loaf.models.PortfolioComponent`).

        Every key is always there, and a section the exchange could not read
        just now is ``None``, which never means empty: read again, and keep
        what you hold of it meanwhile. ``openOrders``, ``tradeHistory``,
        ``orderHistory`` and ``offeringOrders`` are one read, and so are
        ``holdingDetails`` and ``holdingSparklines``; the others fail alone.

        ``applicableFees`` is your fee rates by market type, ``{spot, perps}``,
        each ``{takerFeeBps, makerFeeBps}`` in whole bps
        (:class:`~loaf.models.ApplicableFees` says which an order goes with).
        It streams on the private WS channel as ``fees_update``;
        ``lifetimeVolume`` (dollars) also streams on the private WS channel as
        ``lifetime_volume_update``.

        ``openOrders`` interleaves live booked orders with your ``PENDING`` /
        ``ARMED`` conditionals, newest first, before the list is capped, each
        row with its ``pool`` and ``reduceOnly`` on a perp. ``tradeHistory`` is
        every fill of yours
        (:meth:`loaf.resources.history.HistoryResource.trades`, without
        ``proof``). ``transfers`` are your deposits and withdrawals, newest
        first, keyed by ``journalSeq``, each ``amount`` in base units.
        ``fundingHistory`` is your funding payments
        (:meth:`loaf.resources.history.HistoryResource.funding`).
        ``holdingDetails`` is each holding's ``{name, totalTokens, imageUrl}``
        by its ticker (``totalTokens``: a property's supply; ``None`` for any
        other kind). ``holdingSparklines`` is each holding's recent closes by
        its ticker: up to 48, oldest first (draw its entry price, then them,
        then its mark).

        ``perpsLeverage`` is the leverage set on each perp (here, with
        :meth:`set_perps_leverage`, or in the web app), ``{ticker, leverage}``,
        at most the market's ``maxLeverage``. A perp not listed is held at its
        ``maxLeverage``; ``[]`` before your account exists.

        Raises:
            LoafServerError: no section could be read (500 ``Failed to fetch
                portfolio component``); or a fill's or funding payment's value
                was served as no exact decimal string (named; never read in
                another unit).
            LoafServiceUnavailableError: no section could be read, the
                exchange's engine among the causes (503) — transient, so retry.
        """
        answer = self._client.get("/portfolio/component")
        return _served.read(answer, _served.component, "GET /portfolio/component")
