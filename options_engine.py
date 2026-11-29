
import os
import gzip
import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import quote
import numpy as np
import pandas as pd
import requests
import streamlit as st


IST = ZoneInfo("Asia/Kolkata")
API = "https://api.upstox.com"
MASTER = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

INDEXES = {
    "NIFTY 50": "NSE_INDEX|Nifty 50",
    "BANK NIFTY": "NSE_INDEX|Nifty Bank",
    "FIN NIFTY": "NSE_INDEX|Nifty Fin Service"
}


def n(value, default=np.nan):
    try:
        result = float(value)
        return result if np.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def request_data(path, token, params=None):
    response = requests.get(
        API + path,
        params=params,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json"
        },
        timeout=25
    )

    if not response.ok:
        raise RuntimeError(
            f"Upstox HTTP {response.status_code}: "
            f"{response.text[:220]}"
        )

    payload = response.json()

    if payload.get("status") != "success":
        raise RuntimeError(
            str(payload.get("errors") or
                payload.get("message") or "API error")
        )

    return payload.get("data") or {}


@st.cache_data(ttl=86400)
def load_master():
    response = requests.get(MASTER, timeout=45)
    response.raise_for_status()
    return json.loads(gzip.decompress(response.content))


@st.cache_data(ttl=86400)
def instruments():
    rows = []

    for item in load_master():
        if item.get("segment") != "NSE_EQ":
            continue

        key = item.get("instrument_key")
        symbol = (
            item.get("trading_symbol") or
            item.get("tradingsymbol")
        )

        if key and symbol:
            rows.append({
                "symbol": str(symbol),
                "name": str(item.get("name") or symbol),
                "key": key
            })

    if not rows:
        raise RuntimeError("NSE equity instruments unavailable")

    return (
        pd.DataFrame(rows)
        .drop_duplicates("key")
        .sort_values("symbol")
        .reset_index(drop=True)
    )


@st.cache_data(ttl=86400)
def fo_universe():
    items = load_master()
    equities = {}

    for item in items:
        if item.get("segment") == "NSE_EQ":
            key = item.get("instrument_key")
            symbol = str(
                item.get("trading_symbol") or
                item.get("tradingsymbol") or ""
            ).upper()

            if key and symbol:
                equities[key] = {
                    "symbol": symbol,
                    "key": key
                }

    underlying_keys = set()
    underlying_names = set()

    for item in items:
        if item.get("segment") != "NSE_FO":
            continue

        option_type = str(
            item.get("instrument_type") or ""
        ).upper()

        if option_type not in ("CE", "PE"):
            continue

        underlying_key = item.get("underlying_key")

        if underlying_key:
            underlying_keys.add(underlying_key)

        underlying_name = str(
            item.get("name") or
            item.get("underlying_symbol") or ""
        ).upper()

        if underlying_name:
            underlying_names.add(underlying_name)

    rows = [
        value
        for key, value in equities.items()
        if key in underlying_keys
        or value["symbol"] in underlying_names
    ]

    if not rows:
        raise RuntimeError(
            "F&O stock mapping unavailable in instrument master"
        )

    return (
        pd.DataFrame(rows)
        .drop_duplicates("key")
        .sort_values("symbol")
        .reset_index(drop=True)
    )


def scan_quotes(token, universe):
    rows = []
    failures = []
    keys = universe["key"].tolist()

    for start in range(0, len(keys), 40):
        batch = keys[start:start + 40]

        try:
            data = request_data(
                "/v2/market-quote/quotes",
                token,
                {"instrument_key": ",".join(batch)}
            )

            for item in data.values():
                if not isinstance(item, dict):
                    continue

                key = (
                    item.get("instrument_token") or
                    item.get("instrument_key")
                )

                if not key:
                    continue

                ltp = n(item.get("last_price"))

                ohlc = item.get("ohlc") or {}

                if isinstance(ohlc, list):
                    ohlc = next(
                        (
                            value for value in ohlc
                            if value.get("interval")
                            in ("1d", "day", "D")
                        ),
                        {}
                    )

                day_open = n(ohlc.get("open"))
                high = n(ohlc.get("high"))
                low = n(ohlc.get("low"))
                volume = n(item.get("volume"), 0)

                net_change = n(item.get("net_change"))
                previous_close = n(
                    item.get("previous_close") or
                    item.get("prev_close")
                )

                # Previous close must not be assumed
                # from the current daily OHLC close.

                if np.isfinite(net_change) and np.isfinite(ltp):
                    previous_close = ltp - net_change
                    close_source = "net_change"

                elif np.isfinite(previous_close):
                    close_source = "previous_close"

                else:
                    previous_close = np.nan
                    close_source = "unavailable"

                if not np.isfinite(ltp) or ltp <= 0:
                    continue

                if (
                    np.isfinite(previous_close)
                    and previous_close > 0
                ):
                    change_pct = (
                        (ltp / previous_close - 1) * 100
                    )
                else:
                    change_pct = np.nan

                if np.isfinite(day_open) and day_open > 0:
                    from_open = (
                        (ltp / day_open - 1) * 100
                    )
                else:
                    from_open = np.nan

                if (
                    np.isfinite(high)
                    and np.isfinite(low)
                    and high > low
                ):
                    range_position = (
                        (ltp - low) / (high - low) * 100
                    )
                else:
                    range_position = np.nan

                rows.append({
                    "key": key,
                    "LTP": ltp,
                    "Prev Close": previous_close,
                    "Change %": change_pct,
                    "From Open %": from_open,
                    "Range Position %": range_position,
                    "Volume": volume,
                    "Close Source": close_source
                })

        except Exception as exc:
            failures.append(str(exc)[:160])

    if not rows:
        raise RuntimeError(
            "No usable quotes returned. " +
            "; ".join(failures[:2])
        )

    quotes = pd.DataFrame(rows).drop_duplicates("key")

    frame = universe.merge(
        quotes,
        on="key",
        how="inner"
    )

    if frame.empty:
        raise RuntimeError(
            "F&O stock keys and quote keys do not match"
        )

    valid = (
        frame["Change %"].notna()
        & frame["From Open %"].notna()
        & frame["Range Position %"].notna()
    )

    bullish = (
        valid
        & (frame["Change %"] > 0.35)
        & (frame["From Open %"] > 0)
        & (frame["Range Position %"] >= 60)
    )

    bearish = (
        valid
        & (frame["Change %"] < -0.35)
        & (frame["From Open %"] < 0)
        & (frame["Range Position %"] <= 40)
    )

    frame["Direction"] = np.select(
        [bullish, bearish, ~valid],
        ["CE WATCH", "PE WATCH", "DATA UNAVAILABLE"],
        default="NEUTRAL"
    )

    strength = (
        np.minimum(
            frame["Change %"].abs().fillna(0) / 2.5,
            1
        ) * 60
    )

    position = np.where(
        bullish,
        frame["Range Position %"].fillna(0),
        np.where(
            bearish,
            100 - frame["Range Position %"].fillna(100),
            0
        )
    )

    score = (
        strength + np.clip(position, 0, 100) * 0.4
    ).clip(0, 100).round().astype(int)

    frame["Score / 100"] = np.where(
        bullish | bearish,
        score,
        0
    )

    frame["Priority"] = np.select(
        [
            bullish | bearish,
            frame["Direction"] == "NEUTRAL"
        ],
        [0, 1],
        default=2
    )

    frame = frame.sort_values(
        ["Priority", "Score / 100", "symbol"],
        ascending=[True, False, True]
    ).reset_index(drop=True)

    frame.insert(
        0,
        "Rank",
        np.arange(1, len(frame) + 1)
    )

    frame.loc[
        frame["Priority"] != 0,
        "Rank"
    ] = 0

    return frame.drop(columns=["Priority"]), failures


def contracts(token, key):
    data = request_data(
        "/v2/option/contract",
        token,
        {"instrument_key": key}
    )

    if not isinstance(data, list):
        raise RuntimeError(
            "Unexpected option contract response"
        )

    today = datetime.now(IST).date()
    expiries = set()

    for item in data:
        expiry = item.get("expiry")

        if expiry:
            try:
                expiry_date = datetime.strptime(
                    expiry, "%Y-%m-%d"
                ).date()

                if expiry_date >= today:
                    expiries.add(expiry)

            except ValueError:
                continue

    return sorted(expiries)


def option_chain(token, key, expiry):
    data = request_data(
        "/v2/option/chain",
        token,
        {
            "instrument_key": key,
            "expiry_date": expiry
        }
    )

    rows = []

    for item in data:
        for side, field in [
            ("CE", "call_options"),
            ("PE", "put_options")
        ]:
            option = item.get(field) or {}
            market = option.get("market_data") or {}
            greeks = option.get("option_greeks") or {}

            bid = n(market.get("bid_price"))
            ask = n(market.get("ask_price"))

            spread = np.nan

            if (
                np.isfinite(bid)
                and np.isfinite(ask)
                and ask >= bid > 0
            ):
                spread = (
                    100 * (ask - bid) / ((ask + bid) / 2)
                )

            oi = n(market.get("oi"), 0)
            previous_oi = n(market.get("prev_oi"), 0)

            rows.append({
                "strike": n(item.get("strike_price")),
                "side": side,
                "spot": n(item.get("underlying_spot_price")),
                "ltp": n(market.get("ltp")),
                "oi": oi,
                "prev_oi": previous_oi,
                "oi_change": oi - previous_oi,
                "volume": n(market.get("volume"), 0),
                "bid": bid,
                "ask": ask,
                "spread_pct": spread,
                "iv": n(greeks.get("iv")),
                "delta": n(greeks.get("delta")),
                "gamma": n(greeks.get("gamma")),
                "theta": n(greeks.get("theta")),
                "vega": n(greeks.get("vega")),
                "instrument": option.get("instrument_key") or ""
            })

    return pd.DataFrame(rows)


def candidate_list(
    df, side, old, old_time, now,
    min_vol, max_spread, max_iv, rr
):
    spot = (
        n(df.spot.dropna().iloc[0])
        if df.spot.notna().any()
        else np.nan
    )

    strikes = sorted(df.strike.dropna().unique())

    gaps = [
        b - a
        for a, b in zip(strikes, strikes[1:])
        if b > a
    ]

    step = min(gaps) if gaps else 50

    subset = df[
        (df.side == side)
        & ((df.strike - spot).abs() <= 3 * step)
        & (df.ltp > 0)
    ]

    opposite = df[
        df.side == ("PE" if side == "CE" else "CE")
    ]

    if side == "CE":
        wall = opposite[
            (opposite.strike <= spot)
            & (opposite.strike >= spot - 2 * step)
        ]
    else:
        wall = opposite[
            (opposite.strike >= spot)
            & (opposite.strike <= spot + 2 * step)
        ]

    fresh = (
        old_time is not None
        and 15 <= (now - old_time).total_seconds() <= 180
    )

    results = []

    for _, row in subset.iterrows():
        previous = old.get(row.instrument) if fresh else None

        premium_up = (
            previous is not None
            and row.ltp > previous
        )

        checks = {
            "Opposite OI buildup":
                wall.oi_change.sum() > 0,

            "Selected contract OI increased":
                row.oi_change > 0,

            "Volume sufficient":
                row.volume >= min_vol and row.volume > 0,

            "Spread acceptable":
                np.isfinite(row.spread_pct)
                and 0 <= row.spread_pct <= max_spread,

            "Delta acceptable":
                np.isfinite(row.delta)
                and 0.35 <= abs(row.delta) <= 0.75,

            "IV acceptable":
                np.isfinite(row.iv)
                and 0 < row.iv <= max_iv,

            "Premium rising":
                premium_up
        }

        entry = (
            row.ask
            if np.isfinite(row.ask) and row.ask > 0
            else row.ltp
        )

        risk = max(entry * 0.12, 1.0)

        results.append({
            "strike": row.strike,
            "side": side,
            "score": sum(checks.values()),
            "ltp": row.ltp,
            "delta": row.delta,
            "iv": row.iv,
            "spread": row.spread_pct,
            "oi": row.oi,
            "volume": row.volume,
            "premium_up": premium_up,
            "fresh": fresh,
            "entry": entry,
            "sl": max(0.05, entry - risk),
            "target": entry + risk * rr,
            "checks": checks,
            "distance": abs(row.strike - spot)
        })

    return sorted(
        results,
        key=lambda x: (-x["score"], x["distance"])
    )[:3]



def render():
    st.header("F&O Options | Stock & Index")
    st.caption("Research only. No orders. Quotes are snapshots, not certified real-time signals.")
    token=st.text_input("Upstox access token",type="password",key="fo_token")
    if not token: st.info("Enter your current Upstox access token to retrieve data."); return
    mode=st.radio("Options mode",["Stock options","Index options"],horizontal=True)
    try:
        u=fo_universe() if mode=="Stock options" else pd.DataFrame([{"symbol":s,"key":k} for s,k in INDEXES.items()])
        if st.button("Scan underlying momentum"):
            frame, failures=scan_quotes(token,u)
            st.session_state["fo_scan"]=(mode,frame,failures,datetime.now(IST))
        scan=st.session_state.get("fo_scan")
        if scan and scan[0]==mode:
            st.caption("Snapshot: "+str(scan[3])+" | Coverage "+str(len(scan[1]))+"/"+str(len(u)))
            for side in ("CE","PE"):
                st.subheader(side+" watchlist (underlying momentum only)")
                st.dataframe(scan[1][scan[1].Direction==side+" WATCH"].head(5),hide_index=True)
            if scan[2]: st.warning("Some quote batches failed; coverage incomplete.")
        symbol=st.selectbox("Underlying",u.symbol.tolist())
        key=u.loc[u.symbol==symbol,"key"].iloc[0]
        expiries=contracts(token,key)
        if not expiries: st.warning("No current contracts returned.");return
        expiry=st.selectbox("Expiry",expiries)
        minvol=st.number_input("Minimum volume",min_value=1,value=100)
        spread=st.number_input("Maximum spread %",min_value=0.1,value=2.0)
        iv=st.number_input("Maximum IV %",min_value=1.0,value=60.0)
        rr=st.number_input("Reward / risk",min_value=1.0,value=1.5)
        sk=(key,expiry)
        if st.button("Fetch / refresh option chain"):
            df=option_chain(token,key,expiry)
            if df.empty: raise RuntimeError("Empty option chain")
            prior=st.session_state.get("fo_chain")
            st.session_state["fo_chain"]=(sk,df,datetime.now(IST),prior[1] if prior and prior[0]==sk else None,prior[2] if prior and prior[0]==sk else None)
        snap=st.session_state.get("fo_chain")
        if not snap or snap[0]!=sk:return
        _,df,stamp,prev,prevtime=snap
        st.caption("Retrieved IST: "+str(stamp)+" (exchange quote timestamps not supplied by chain)")
        ce=df[df.side=="CE"]; pe=df[df.side=="PE"]
        a,b,c=st.columns(3)
        a.metric("Spot",round(df.spot.dropna().iloc[0],2) if df.spot.notna().any() else "N/A")
        b.metric("OI PCR",round(pe.oi.sum()/ce.oi.sum(),3) if ce.oi.sum()>0 else "N/A")
        strikes=sorted(df.strike.dropna().unique())
        pain={k:float(((k-ce.strike).clip(lower=0)*ce.oi).sum()+((pe.strike-k).clip(lower=0)*pe.oi).sum()) for k in strikes}
        c.metric("Indicative max pain",min(pain,key=pain.get) if pain and ce.oi.sum()>0 and pe.oi.sum()>0 else "N/A")
        st.caption("PCR and max pain use returned strikes only; not directional predictions.")
        old={} if prev is None else dict(zip(prev.instrument,prev.ltp))
        master={x.get("instrument_key"):x for x in load_master() if x.get("segment")=="NSE_FO"}
        for side in ("CE","PE"):
            st.subheader(side+" contract research")
            rows=candidate_list(df,side,old,prevtime,stamp,minvol,spread,iv,rr)
            for row in rows:
                match=df[(df.side==side)&(df.strike==row["strike"])]
                meta=master.get(match.iloc[0].instrument,{}) if not match.empty else {}
                lot=n(meta.get("lot_size"))
                row["lot_size"]=lot
                row["cost_per_lot"]=round(row["entry"]*lot,2) if np.isfinite(lot) else None
                row["planned_loss_per_lot"]=round((row["entry"]-row["sl"])*lot,2) if np.isfinite(lot) else None
                row["status"]="WATCH ONLY" if row["score"]==7 else "WAIT"
                row["checks"]="; ".join(k for k,v in row["checks"].items() if not v)
            st.dataframe(pd.DataFrame(rows),hide_index=True)
        st.info("Entry/SL/target are illustrative premium-based levels, not validated signals. Refresh after 15–180 seconds for premium comparison. No historical options backtest is enabled.")
        st.dataframe(df,hide_index=True)
        st.download_button("Download option chain",df.to_csv(index=False),"option_chain.csv","text/csv")
    except Exception as exc:
        st.error(str(exc).replace(token,"[REDACTED]"))
