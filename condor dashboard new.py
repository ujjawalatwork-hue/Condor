import streamlit as st
import requests
import csv
import io
import math
import pandas as pd

st.set_page_config(page_title="Bank Nifty Condor Scanner", layout="wide")
st.title("Bank Nifty Iron Condor Scanner")

# ===== SIDEBAR INPUTS =====
api_key = st.sidebar.text_input("API Key", value="2gnpqk521o8g3t44")
access_token = st.sidebar.text_input("Access Token (refresh daily)", type="password")
capital = st.sidebar.number_input("Capital (₹)", value=1000000, step=100000)
days_to_expiry = st.sidebar.number_input("Days to expiry", value=23, step=1)

run_button = st.sidebar.button("Fetch Live Data & Scan")

if run_button:
    if not access_token:
        st.error("Please enter today's access token.")
        st.stop()

    headers = {"Authorization": f"token {api_key}:{access_token}"}

    with st.spinner("Fetching instruments..."):
        response = requests.get("https://api.kite.trade/instruments/NFO", headers=headers)
        if response.status_code != 200:
            st.error("Failed to fetch instruments. Check your token.")
            st.stop()
        reader = csv.DictReader(io.StringIO(response.text))
        banknifty_options = [row for row in reader if "BANKNIFTY" in row["tradingsymbol"]]
        options_only = [row for row in banknifty_options if row["instrument_type"] in ("CE", "PE")]
        expiries = sorted(set(row["expiry"] for row in options_only))
        nearest_expiry = expiries[0]
        nearest_expiry_options = [row for row in options_only if row["expiry"] == nearest_expiry]

    st.info(f"Nearest expiry: {nearest_expiry}")

    with st.spinner("Fetching spot price..."):
        spot_response = requests.get("https://api.kite.trade/quote?i=NSE:NIFTY BANK", headers=headers)
        S = spot_response.json()["data"]["NSE:NIFTY BANK"]["last_price"]

    st.metric("Bank Nifty Spot", S)

    with st.spinner("Fetching option chain..."):
        strikes = sorted(set(int(row["strike"]) for row in nearest_expiry_options))
        closest_strikes = sorted(strikes, key=lambda x: abs(x - S))[:60]

        symbols = []
        symbol_to_row = {}
        for row in nearest_expiry_options:
            if int(row["strike"]) in closest_strikes:
                sym = f"NFO:{row['tradingsymbol']}"
                symbols.append(sym)
                symbol_to_row[sym] = row

        chain_data = {}
        for i in range(0, len(symbols), 40):
            batch = symbols[i:i+40]
            params = "&".join(f"i={s}" for s in batch)
            url = f"https://api.kite.trade/quote?{params}"
            resp = requests.get(url, headers=headers)
            chain_data.update(resp.json()["data"])

        premium_lookup = {}
        for sym, row in symbol_to_row.items():
            if sym in chain_data:
                premium_lookup[(int(row["strike"]), row["instrument_type"])] = chain_data[sym]["last_price"]

    # ===== BLACK-SCHOLES HELPERS =====
    def norm_cdf(x):
        return (1 + math.erf(x / math.sqrt(2))) / 2

    def bs_price(S, K, T, r, sigma, option_type):
        d1 = (math.log(S/K) + (r + sigma**2/2)*T) / (sigma*math.sqrt(T))
        d2 = d1 - sigma*math.sqrt(T)
        if option_type == "CE":
            return S*norm_cdf(d1) - K*math.exp(-r*T)*norm_cdf(d2)
        else:
            return K*math.exp(-r*T)*norm_cdf(-d2) - S*norm_cdf(-d1)

    def implied_vol(S, K, T, r, market_price, option_type):
        low, high = 0.001, 5.0
        mid = (low + high) / 2
        for _ in range(100):
            mid = (low + high) / 2
            price = bs_price(S, K, T, r, mid, option_type)
            if price > market_price:
                high = mid
            else:
                low = mid
        return mid

    # ===== SCAN CONDORS =====
    lot_size = 30
    r = 0.07
    T = days_to_expiry / 365
    candidates = []
    strikes_sorted = sorted(set(k[0] for k in premium_lookup.keys()))

    with st.spinner("Scanning condor combinations..."):
        for sell_call_k in [s for s in strikes_sorted if s > S]:
            for width in [100, 200, 300, 500, 800]:
                buy_call_k = sell_call_k + width
                sell_put_k = min(strikes_sorted, key=lambda x: abs(x - (2*S - sell_call_k)))
                buy_put_k = sell_put_k - width

                try:
                    sc = premium_lookup[(sell_call_k, "CE")]
                    bc = premium_lookup[(buy_call_k, "CE")]
                    sp = premium_lookup[(sell_put_k, "PE")]
                    bp = premium_lookup[(buy_put_k, "PE")]
                except KeyError:
                    continue

                if sc == 0 or sp == 0:
                    continue

                net_premium = (sc - bc) + (sp - bp)
                max_profit = net_premium * lot_size
                max_loss = (width - net_premium) * lot_size

                upper_be = sell_call_k + net_premium
                lower_be = sell_put_k - net_premium

                try:
                    iv_c = implied_vol(S, sell_call_k, T, r, sc, "CE")
                    iv_p = implied_vol(S, sell_put_k, T, r, sp, "PE")
                except Exception:
                    continue

                avg_iv = (iv_c + iv_p) / 2
                expected_move = S * avg_iv * math.sqrt(T)
                if expected_move == 0:
                    continue

                z_upper = (upper_be - S) / expected_move
                z_lower = (lower_be - S) / expected_move
                prob_in_range = norm_cdf(z_upper) - norm_cdf(z_lower)

                candidates.append({
                    "sell_call": sell_call_k, "buy_call": buy_call_k,
                    "sell_put": sell_put_k, "buy_put": buy_put_k,
                    "width": width,
                    "max_profit": round(max_profit), "max_loss": round(max_loss),
                    "prob_profit": prob_in_range
                })

    candidates.sort(key=lambda x: -x["prob_profit"])
    top_candidates = candidates[:15]

    # ===== CHECK MARGIN + EV FOR TOP CANDIDATES =====
    final_results = []
    progress = st.progress(0)
    for idx, c in enumerate(top_candidates):
        orders = [
            {"exchange": "NFO", "tradingsymbol": f"BANKNIFTY26JUL{c['sell_call']}CE",
             "transaction_type": "SELL", "variety": "regular", "product": "NRML",
             "order_type": "MARKET", "quantity": lot_size},
            {"exchange": "NFO", "tradingsymbol": f"BANKNIFTY26JUL{c['buy_call']}CE",
             "transaction_type": "BUY", "variety": "regular", "product": "NRML",
             "order_type": "MARKET", "quantity": lot_size},
            {"exchange": "NFO", "tradingsymbol": f"BANKNIFTY26JUL{c['sell_put']}PE",
             "transaction_type": "SELL", "variety": "regular", "product": "NRML",
             "order_type": "MARKET", "quantity": lot_size},
            {"exchange": "NFO", "tradingsymbol": f"BANKNIFTY26JUL{c['buy_put']}PE",
             "transaction_type": "BUY", "variety": "regular", "product": "NRML",
             "order_type": "MARKET", "quantity": lot_size},
        ]
        try:
            resp = requests.post(
                "https://api.kite.trade/margins/orders?consider_positions=true",
                headers=headers, json=orders
            )
            margin_data = resp.json()
            total_margin = sum(item["total"] for item in margin_data["data"])
        except Exception:
            progress.progress((idx+1)/len(top_candidates))
            continue

        if total_margin <= 0:
            progress.progress((idx+1)/len(top_candidates))
            continue

        max_lots = int(capital // total_margin)
        if max_lots < 1:
            progress.progress((idx+1)/len(top_candidates))
            continue

        ev_per_lot = c["prob_profit"] * c["max_profit"] - (1 - c["prob_profit"]) * c["max_loss"]
        total_ev = ev_per_lot * max_lots

        final_results.append({
            "Sell Call": c["sell_call"], "Sell Put": c["sell_put"], "Width": c["width"],
            "Prob Profit %": round(c["prob_profit"]*100, 1),
            "Max Profit/Lot": c["max_profit"], "Max Loss/Lot": c["max_loss"],
            "Margin/Lot": round(total_margin),
            "Max Lots": max_lots,
            "EV/Lot": round(ev_per_lot),
            "Total EV": round(total_ev)
        })
        progress.progress((idx+1)/len(top_candidates))

    if final_results:
        df = pd.DataFrame(final_results).sort_values("Total EV", ascending=False)
        st.subheader("Condor Scan Results (ranked by Total Expected Value)")

        def highlight_ev(val):
            color = "background-color: #d4edda" if val > 0 else "background-color: #f8d7da"
            return color

        try:
            styled_df = df.style.map(highlight_ev, subset=["Total EV"])
        except AttributeError:
            styled_df = df.style.applymap(highlight_ev, subset=["Total EV"])
        st.dataframe(styled_df, use_container_width=True)

        positive_ev_count = (df["Total EV"] > 0).sum()
        st.caption(f"{positive_ev_count} out of {len(df)} setups show positive expected value.")
    else:
        st.warning("No valid condor setups found with current data.")

else:
    st.info("Enter your access token in the sidebar and click 'Fetch Live Data & Scan' to begin.")
