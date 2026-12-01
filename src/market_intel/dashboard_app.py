"""The Streamlit screen (sprint S7b). Started by ``python -m market_intel.dashboard ui``.

A separate module from :mod:`market_intel.dashboard` on purpose: Streamlit runs its script
with ``__name__ == "__main__"``, so keeping the page code behind that guard means importing
this module - in a test, say - draws nothing and starts nothing.

Every page asks :mod:`market_intel.dashboard`'s builders for what it shows and then only
draws it. No page computes a result of its own, and none of them can trade: there is no
control here that places an order, and the backend has no route that would accept one.
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any

from market_intel import dashboard as D
from market_intel.api import DEFAULT_API_PORT, HOST

TITLE = "market-intel"
BADGE = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌", "SKIP": "➖"}
RISKS = ("careful", "balanced", "adventurous")


def api() -> D.Api:
    return D.Api(os.environ.get(D.API_URL_VAR, f"http://{HOST}:{DEFAULT_API_PORT}"))


# --- small drawing helpers ------------------------------------------------------------------


def footer(view: dict[str, Any]) -> None:
    """The disclaimer, on every page without exception."""
    import streamlit as st

    for key in ("not_advice", "simulation_note", "note", "intraday_note"):
        if view.get(key):
            st.caption(view[key])
    st.divider()
    st.caption(view["disclaimer"])


def cards(items: list[tuple[str, str]]) -> None:
    import streamlit as st

    columns = st.columns(len(items))
    for column, (label, value) in zip(columns, items, strict=True):
        column.metric(label, value)


def table(rows: list[dict[str, Any]], *, height: int = 420) -> None:
    import pandas as pd
    import streamlit as st

    if not rows:
        st.info("Nothing stored yet.")
        return
    st.dataframe(pd.DataFrame(rows), width="stretch", height=height, hide_index=True)


def text_panel(lines: list[str]) -> None:
    import streamlit as st

    st.code("\n".join(lines) or "nothing to show", language="text")


def capital_input() -> float:
    """The ONE capital input, shared by every module through the session."""
    import streamlit as st

    if "capital" not in st.session_state:
        try:
            st.session_state.capital = float(api().get("/capital")["capital"])
        except D.DashboardError:
            st.session_state.capital = 1_000_000.0
    value = st.sidebar.number_input(
        "Capital (Rs)",
        min_value=1_000.0,
        step=10_000.0,
        value=float(st.session_state.capital),
        help="Used by the intraday, mutual-fund and paper-trading pages. Nothing is invested.",
    )
    if value != st.session_state.capital:
        st.session_state.capital = value
        try:  # the SCREEN remembers it; the read-only API never writes
            from market_intel.config import get_settings

            D.write_capital(get_settings(), value)
        except Exception:  # noqa: BLE001 - remembering is a convenience, never a failure
            pass
    return float(value)


def problem(message: str) -> None:
    import streamlit as st

    st.error(message)


# --- the six pages ------------------------------------------------------------------------------


def page_home() -> None:
    import streamlit as st

    st.title("Home")
    capital = capital_input()
    try:
        view = D.home_view(api().get("/"), api().get("/health"), api().get("/upstox"))
    except D.DashboardError as exc:
        problem(str(exc))
        return
    cards([*view["cards"][:0], ("Capital in use", f"Rs {capital:,.0f}"), *view["cards"][1:]])
    st.subheader("Status")
    st.write(f"{BADGE.get(view['health_status'], '')} Data health: **{view['health_status']}**"
             f" ({view['health_summary']})")  # fmt: skip
    st.write(f"Models marked active: **{view['active_models']}**. {view['active_note']}")
    st.subheader("Upstox login")
    upstox = view["upstox"]
    st.write(
        f"{'✅' if upstox.get('valid') else '⚠️'} {upstox.get('summary', upstox.get('state', ''))}"
    )
    st.caption(upstox.get("how_to_log_in", ""))
    footer(view)


def page_intraday() -> None:
    import streamlit as st

    st.title("Intraday")
    capital = capital_input()
    client = api()
    day = st.sidebar.date_input("Replay a day", value=None, format="YYYY-MM-DD")
    strategy = st.sidebar.text_input("Strategy", value="orb_15")
    try:
        report = client.get("/intraday/report", limit=60)
    except D.DashboardError as exc:
        problem(str(exc))
        return
    replay, replay_error = None, None
    try:
        replay = client.get(
            "/intraday/replay",
            capital=capital,
            strategy=strategy,
            date=day.isoformat() if isinstance(day, date) else None,
        )
    except D.DashboardError as exc:
        replay_error = str(exc)
    view = D.intraday_view(report, replay, replay_error)
    st.warning(view["note"])

    st.subheader("Strategies against doing nothing")
    st.caption('"no trading" returns exactly 0%, pays nothing and risks nothing.')
    table(view["rows"])
    if view["best_vs_nothing"] is not None:
        st.metric("Best stored return", f"{view['best_vs_nothing']:+.2f}%",
                  delta=f"{view['best_vs_nothing']:+.2f}% vs doing nothing")  # fmt: skip

    st.subheader("Replay a past day")
    if view["replay_error"]:
        st.info(view["replay_error"])
    elif view["replay_note"]:
        st.info(view["replay_note"])
    else:
        used = float(view["loss_limit_used"])
        st.write(f"Daily loss limit: Rs {view['loss_limit']:,.0f}; "
                 f"realised Rs {view['realised']:+,.0f}")  # fmt: skip
        st.progress(min(max(used, 0.0), 1.0), text=f"{used:.0%} of the daily loss limit used")
        for card in view["cards"]:
            with st.container(border=True):
                st.markdown(f"**{card['clock']} - {card['headline']}**")
                if card["no_trade_reason"]:
                    st.write(f"No trade: {card['no_trade_reason']}")
                    continue
                cards(
                    [
                        ("Entry", f"{card['entry']:.2f}"),
                        ("Target", f"{card['target']:.2f}"),
                        ("Stop", f"{card['stop']:.2f}"),
                        ("Quantity", f"{card['quantity']:,}"),
                    ]
                )
                cards(
                    [
                        ("Worst loss", f"Rs {card['max_loss']:,.0f}"),
                        ("P(target)", f"{card['probability']:.0%}"),
                        ("Expected after costs", f"Rs {card['expected_gain']:,.2f}"),
                        ("Charges", f"Rs {card['costs']:,.0f}"),
                    ]
                )
                if card["assumed_probability"]:
                    st.caption("P(target) is assumed at 50%: this rule has no model.")
                st.caption(
                    f"-> {card['exit_reason']} after {card['bars_held']} bar(s) at"
                    f" {card['exit_price']:.2f}; net Rs {card['net_profit']:,.0f}"
                )
        with st.expander("The replay as the terminal prints it"):
            text_panel((view["replay"] or {}).get("lines", []))
    footer(view)


def page_funds() -> None:
    import streamlit as st

    st.title("Mutual funds")
    capital = capital_input()
    client = api()
    tabs = st.tabs(["Lumpsum", "SIP", "Keep or exit"])
    with tabs[0]:
        risk = st.selectbox("Risk band", RISKS, index=1, key="lump_risk")
        top = st.slider("Funds to show", 3, 15, 5, key="lump_top")
        if st.button("Rank the funds", key="lump_go"):
            with st.spinner("Measuring every fund over the shared window..."):
                view = _funds(client, "lumpsum", amount=capital, risk=risk, top=top)
            _draw_funds(view)
    with tabs[1]:
        monthly = st.number_input("Monthly amount (Rs)", min_value=500.0, value=10_000.0,
                                  step=500.0, key="sip_amount")  # fmt: skip
        years = st.slider("Horizon (years)", 1, 25, 10, key="sip_years")
        risk = st.selectbox("Risk band", RISKS, index=1, key="sip_risk")
        if st.button("Plan the SIP", key="sip_go"):
            with st.spinner("Measuring..."):
                view = _funds(client, "sip", amount=monthly, years=years, risk=risk)
            _draw_funds(view)
    with tabs[2]:
        fund = st.number_input("AMFI scheme code", min_value=1, value=100_000, step=1,
                               key="keep_fund")  # fmt: skip
        invested = st.number_input("Invested (Rs)", min_value=1.0, value=100_000.0,
                                   step=1_000.0, key="keep_invested")  # fmt: skip
        current = st.number_input("Worth now (Rs)", min_value=1.0, value=80_000.0,
                                  step=1_000.0, key="keep_current")  # fmt: skip
        horizon = st.slider("Years it can still be held", 1, 25, 5, key="keep_years")
        if st.button("Keep or exit?", key="keep_go"):
            with st.spinner("Looking for falls like this one..."):
                view = _funds(client, "keep-or-exit", fund=int(fund), invested=invested,
                              current=current, horizon_years=float(horizon))  # fmt: skip
            _draw_funds(view)
    footer(D.funds_view("none", None))


def _funds(client: D.Api, command: str, **params: Any) -> dict[str, Any]:
    try:
        return D.funds_view(command, client.get(f"/funds/{command}", **params))
    except D.DashboardError as exc:
        return D.funds_view(command, None, error=str(exc))


def _draw_funds(view: dict[str, Any]) -> None:
    import streamlit as st

    if view["error"]:
        problem(view["error"])
        return
    st.caption(view["note"])
    text_panel(view["lines"])


def page_stocks() -> None:
    import streamlit as st

    st.title("Stocks")
    capital_input()
    client = api()
    universe = st.sidebar.text_input("Universe", value="nifty50")
    try:
        predictions = client.get("/stocks/predictions", universe=universe, top=50)
    except D.DashboardError as exc:
        problem(str(exc))
        return
    rows = predictions.get("predictions", [])
    symbols = [r["symbol"] for r in rows]
    chosen = st.sidebar.selectbox("Chart", symbols) if symbols else None
    prices = None
    if chosen:
        try:
            prices = client.get("/stocks/prices", symbol=chosen, days=250)
        except D.DashboardError as exc:
            problem(str(exc))
    view = D.stocks_view(predictions, prices)
    for marker in view["markers"]:
        st.warning(f"Model status: {marker}")
    st.caption(f"Features of {view['trade_date']}, {view['horizon_days']} trading days ahead.")
    table(view["rows"])
    if view["candles"]:
        st.subheader(f"{view['symbol']} - daily close")
        st.plotly_chart(price_figure(view), width="stretch")
        st.caption(view["simulation_note"])
    if rows:
        with st.expander("Why the top of the list (the model's reasons, not facts)"):
            top = rows[0]["symbol"]
            try:
                audit = client.get("/stocks/audit", symbol=top, fill=False)
                for reason in audit.get("reasons", []):
                    st.write(f"- {reason}")
            except D.DashboardError as exc:
                st.info(str(exc))
    footer(view)


def price_figure(view: dict[str, Any]) -> Any:
    """Close with the paper entries and exits marked. Plotly, so it can be zoomed."""
    import plotly.graph_objects as go

    candles = view["candles"]
    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=[c["trade_date"] for c in candles],
            y=[c["close"] for c in candles],
            mode="lines",
            name="close",
        )
    )
    for kind, date_key, price_key, symbol in (
        ("paper entry", "entry_date", "entry_price", "triangle-up"),
        ("paper exit", "exit_date", "exit_price", "triangle-down"),
    ):
        points = [m for m in view["paper_markers"] if m.get(date_key) and m.get(price_key)]
        if points:
            figure.add_trace(
                go.Scatter(
                    x=[m[date_key] for m in points],
                    y=[m[price_key] for m in points],
                    mode="markers",
                    name=kind,
                    marker={"size": 12, "symbol": symbol},
                )
            )
    figure.update_layout(
        margin={"l": 10, "r": 10, "t": 30, "b": 10},
        legend={"orientation": "h"},
        height=420,
        hovermode="x unified",
    )
    return figure


def page_audit() -> None:
    import streamlit as st

    st.title("Audit")
    capital_input()
    st.caption("Any stored prediction: why it was made, and how it turned out.")
    symbol = st.text_input("Symbol", value="")
    day = st.date_input("On or before", value=None, format="YYYY-MM-DD")
    view = D.audit_view(None)
    if symbol:
        try:
            view = D.audit_view(
                api().get(
                    "/stocks/audit",
                    symbol=symbol,
                    date=day.isoformat() if isinstance(day, date) else None,
                    fill=False,
                )
            )
        except D.DashboardError as exc:
            view = D.audit_view(None, error=str(exc))
    if view["error"]:
        problem(view["error"])
    elif view["found"]:
        audit = view["audit"]
        st.warning(f"Model status: {view['marker']}")
        cards(
            [
                ("P(up)", f"{audit['p_up']:.1%}"),
                ("Direction", audit["signal"]),
                ("Rank that day", str(audit["rank"])),
                ("Model", audit["model"]),
            ]
        )
        st.subheader("Why")
        for reason in view["reasons"]:
            st.write(f"- {reason}")
        st.subheader("News it used")
        if view["news"]:
            for item in view["news"]:
                st.write(f"- {item['published_at']} - {item['url']}")
        else:
            st.write("None in the week before the prediction.")
        st.subheader("Outcome")
        (st.info if view["pending"] else st.success)(view["outcome_text"])
        if view["paper_trades"]:
            st.subheader("Paper trades from this prediction")
            table(view["paper_trades"], height=160)
            st.caption(D.SIMULATION_NOTE)
        with st.expander("The audit as the terminal prints it"):
            text_panel(audit.get("lines", []))
    footer(view)


def page_health() -> None:
    import streamlit as st

    st.title("Data health")
    capital_input()
    client = api()
    try:
        view = D.health_view(
            client.get("/health"), client.get("/upstox"), client.get("/paper/runs", limit=20)
        )
    except D.DashboardError as exc:
        problem(str(exc))
        return
    st.subheader(f"{BADGE.get(view['overall'], '')} Overall: {view['overall']}")
    cards([(status, str(count)) for status, count in sorted(view["counts"].items())])
    table([{k: c[k] for k in ("name", "status", "message")} for c in view["checks"]], height=480)
    cards(
        [
            ("Backups", view["backup"]),
            ("Sources", view["sources"]),
            ("LLM spend", view["llm_spend"]),
        ]
    )
    st.caption(f"Last run: {view['freshness']}")
    st.subheader("Paper runs")
    table(view["paper_runs"], height=240)
    footer(view)


PAGES = (
    ("Home", page_home, "🏠"),
    ("Intraday", page_intraday, "⏱️"),
    ("Mutual funds", page_funds, "🧾"),
    ("Stocks", page_stocks, "📈"),
    ("Audit", page_audit, "🔍"),
    ("Data health", page_health, "🩺"),
)


def render() -> None:
    """Draw the app. Called only when Streamlit runs this file."""
    import streamlit as st

    st.set_page_config(page_title=TITLE, page_icon="📊", layout="wide")
    st.sidebar.title(TITLE)
    st.sidebar.caption("Local only (127.0.0.1). Signals and simulations; never an order.")
    pages = [
        st.Page(function, title=title, icon=icon, url_path=title.lower().replace(" ", "-"))
        for title, function, icon in PAGES
    ]
    st.navigation(pages).run()


if __name__ == "__main__":
    render()
