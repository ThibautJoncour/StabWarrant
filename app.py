"""StabWarrant — Double-No-Touch NVDA avec import certificats SG Short.
Version autonome préparée à partir du fonctionnement du dépôt en date du 16/11/2026.
"""
from shiny import App, ui, render, reactive
import re
import unicodedata
from datetime import datetime, timezone
from urllib.request import Request, urlopen
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

SG_SHORT_URL = (
    "https://sgbourse.fr/product-search/leverage%2520et%2520short/"
    "actions%2520am%C3%A9ricaines/nvidia/all-assets"
    "?ShowFilter=false&StrategyTypeAddition=Baissier"
)
SG_SHORT_EXPORT_URL = (
    "https://www.sgbourse.fr/EmcWebApi/api/ProductSearch/Export"
    "?PageNum=1&ProductClassificationId=5515"
    "&AssetTypeId=1&AssetTypeMenuId=33&AssetId=320"
)
SHORT_COLS = ["Mnémo", "ISIN", "Type", "Sous-jacent", "Levier", "Bid_EUR",
              "Ask_EUR", "Spot_USD", "Frais_gestion_pct", "Source", "Date_extraction_UTC"]


def _number(value):
    if value is None or pd.isna(value):
        return np.nan
    txt = str(value).replace("−", "-").replace("–", "-")
    txt = txt.replace("\u202f", "").replace("\xa0", "").replace(" ", "")
    m = re.search(r"[-+]?\d[\d.,]*", txt)
    if not m:
        return np.nan
    txt = m.group()
    if "," in txt:
        txt = txt.replace(".", "").replace(",", ".")
    try:
        return float(txt)
    except ValueError:
        return np.nan


def import_shorts(path, filename, symbol="NVDA"):
    """Lit un export SG Excel/CSV. Exclut les produits non-Short et non-NVIDIA."""
    if filename.lower().endswith(".csv"):
        df = pd.read_csv(path, sep=None, engine="python", dtype=str, encoding="utf-8-sig")
    elif filename.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(path, dtype=str)
    else:
        raise ValueError("Formats autorisés : CSV, XLS ou XLSX.")

    def norm(v):
        v = unicodedata.normalize("NFKD", str(v))
        return " ".join("".join(c for c in v if not unicodedata.combining(c)).lower().split())

    aliases = {
        "mnemo": "Mnémo", "mnemo.": "Mnémo", "code": "Mnémo", "code produit": "Mnémo",
        "isin": "ISIN", "code isin": "ISIN", "type": "Type", "type de produit": "Type",
        "produit": "Type", "strategie": "Type", "sens": "Type",
        "sous-jacent": "Sous-jacent", "sous jacent": "Sous-jacent",
        "nom de l'actif": "Sous-jacent", "actif": "Sous-jacent",
        "levier": "Levier", "levier quotidien": "Levier", "levier actuel": "Levier",
        "effet de levier": "Levier", "leverage": "Levier", "levier indicatif": "Levier",
        "achat": "Bid_EUR", "bid": "Bid_EUR", "bid_eur": "Bid_EUR",
        "vente": "Ask_EUR", "ask": "Ask_EUR", "ask_eur": "Ask_EUR",
        "prix sous-jacent": "Spot_USD", "cours sous-jacent": "Spot_USD",
        "spot_usd": "Spot_USD", "frais de gestion (%)": "Frais_gestion_pct",
        "frais de gestion": "Frais_gestion_pct",
    }
    df = df.rename(columns={c: aliases.get(norm(c), str(c).strip()) for c in df.columns})
    df = df.loc[:, ~df.columns.duplicated()].copy()
    required = {"Mnémo", "Levier", "Ask_EUR"}
    if not required.issubset(df.columns):
        raise ValueError("Colonnes Short manquantes : " + ", ".join(sorted(required - set(df.columns))))

    if symbol != "NVDA" and "Sous-jacent" not in df.columns:
        raise ValueError("Export AVGO : colonne Sous-jacent obligatoire.")
    rows = []
    for _, row in df.iterrows():
        underlying = str(row.get("Sous-jacent", "")).strip().upper()
        if not matches_asset(underlying, symbol) and (symbol != "NVDA" or underlying not in ("", "NAN", "NONE", "-")):
            continue
        kind = str(row.get("Type", "")).lower()
        leverage = _number(row.get("Levier"))
        if np.isfinite(leverage) and leverage > 0 and (
            "short" in kind or "baissier" in kind
        ):
            leverage = -leverage
        if not np.isfinite(leverage) or leverage >= 0:
            continue
        ask = _number(row.get("Ask_EUR"))
        memo = str(row.get("Mnémo", "")).strip()
        if not np.isfinite(ask) or ask <= 0 or memo.lower() in ("", "nan", "none"):
            continue
        rows.append({
            "Mnémo": memo, "ISIN": row.get("ISIN"), "Type": "Short",
            "Sous-jacent": symbol, "Levier": leverage,
            "Bid_EUR": _number(row.get("Bid_EUR")), "Ask_EUR": ask,
            "Spot_USD": _number(row.get("Spot_USD")),
            "Frais_gestion_pct": _number(row.get("Frais_gestion_pct")),
        })
    if not rows:
        raise ValueError("Aucun Short valide : vérifier Mnémo, Levier négatif et Vente.")
    out = pd.DataFrame(rows)
    out["Source"] = f"Import utilisateur : {filename}"
    out["Date_extraction_UTC"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return out[SHORT_COLS].drop_duplicates(subset=["Mnémo", "ISIN"]).reset_index(drop=True)


def build_delta_hedges(stabilities, shorts, stability_qty=1):
    """Estimation de hedge LONG Stability delta positif avec Short SG.

    Delta Short (EUR/USD) ~= levier quotidien * Ask(EUR) / Spot(USD).
    Il s'agit d'une approximation instantanée, non d'un hedge permanent.
    """
    cols = ["Stability", "Spot_USD", "Delta_stability_EUR_USD", "Short",
            "Levier_short", "Bid_short_EUR", "Ask_short_EUR", "Delta_short_est_EUR_USD",
            "Spread_short_pct", "Quantite_ideale", "Quantite_entiere", "Cout_hedge_EUR",
            "Delta_residuel_EUR_USD", "Couverture_pct", "Statut"]
    if stabilities.empty or shorts.empty:
        return pd.DataFrame(columns=cols)
    w = shorts.copy()
    for c in ("Levier", "Bid_EUR", "Ask_EUR", "Spot_USD"):
        w[c] = pd.to_numeric(w[c], errors="coerce")
    w = w[(w["Levier"] < 0) & (w["Ask_EUR"] > 0)].copy()
    rows = []
    for _, stab in stabilities.iterrows():
        try:
            delta = float(stab["Delta"]) * int(stability_qty)
            spot = float(stab["Spot"])
            if not np.isfinite(delta) or not np.isfinite(spot) or spot <= 0:
                continue
            base = {"Stability": stab["Mnemo"], "Spot_USD": round(spot, 4),
                    "Delta_stability_EUR_USD": round(delta, 7)}
            if delta <= 1e-8:
                rows.append({**base, "Statut": "Delta nul ou négatif : Short inadapté"})
                continue
            candidates = w.copy()
            candidates["Spot_ref"] = candidates["Spot_USD"].fillna(spot)
            candidates = candidates[(candidates["Spot_ref"] > 0) &
                                    ((candidates["Spot_ref"] - spot).abs() / spot <= 0.03)].copy()
            if candidates.empty:
                rows.append({**base, "Statut": "Aucun Short avec spot compatible (3 %)"})
                continue
            candidates["Delta_short"] = (candidates["Levier"] * candidates["Ask_EUR"] /
                                         candidates["Spot_ref"])
            candidates = candidates[np.isfinite(candidates["Delta_short"]) &
                                    (candidates["Delta_short"] < -1e-9)].copy()
            if candidates.empty:
                rows.append({**base, "Statut": "Delta Short non calculable"})
                continue
            candidates["Spread_pct"] = np.where(
                (candidates["Bid_EUR"] > 0) & (candidates["Bid_EUR"] <= candidates["Ask_EUR"]),
                100 * (candidates["Ask_EUR"] - candidates["Bid_EUR"]) / candidates["Ask_EUR"],
                np.inf,
            )
            candidates["AbsLevier"] = candidates["Levier"].abs()
            best = candidates.sort_values(["Spread_pct", "AbsLevier", "Ask_EUR"]).iloc[0]
            delta_short = float(best["Delta_short"])
            ideal = -delta / delta_short
            qty = max(0, int(np.floor(ideal + 0.5)))
            residual = delta + qty * delta_short
            rows.append({
                **base, "Short": best["Mnémo"], "Levier_short": float(best["Levier"]),
                "Bid_short_EUR": round(float(best["Bid_EUR"]), 4)
                if np.isfinite(best["Bid_EUR"]) else np.nan,
                "Ask_short_EUR": round(float(best["Ask_EUR"]), 4),
                "Delta_short_est_EUR_USD": round(delta_short, 8),
                "Spread_short_pct": round(float(best["Spread_pct"]), 3)
                if np.isfinite(best["Spread_pct"]) else np.nan,
                "Quantite_ideale": round(ideal, 3), "Quantite_entiere": qty,
                "Cout_hedge_EUR": round(qty * float(best["Ask_EUR"]), 2),
                "Delta_residuel_EUR_USD": round(residual, 7),
                "Couverture_pct": round(100 * (1 - abs(residual) / abs(delta)), 2),
                "Statut": "Estimation instantanée : actualiser les cours et le levier",
            })
        except (KeyError, ValueError, TypeError, OverflowError, ZeroDivisionError):
            continue
    return pd.DataFrame(rows, columns=cols)


# ==============================================================
# Double-No-Touch Monte Carlo (modèle GBM, barrières discrètes)
# ==============================================================
def dnt_mc(S0, lower, upper, sigma, r, T, notional=10, npaths=30000, seed=42):
    S0, lower, upper, sigma, T = map(float, (S0, lower, upper, sigma, T))
    if not lower < upper:
        raise ValueError("La barrière basse doit être inférieure à la barrière haute")
    if not lower < S0 < upper:
        return 0.0, 0.0
    if T <= 0:
        return float(notional), 1.0
    if sigma < 0 or npaths <= 0:
        raise ValueError("Volatilité ou nombre de simulations invalide")
    steps = max(10, int(T * 365))
    dt = T / steps
    rng = np.random.default_rng(seed)
    spot = np.full(int(npaths), S0)
    alive = np.ones(int(npaths), dtype=bool)
    drift, diffusion = (r - 0.5 * sigma**2) * dt, sigma * np.sqrt(dt)
    # Générer les chocs par pas évite de conserver un énorme tableau en RAM.
    for _ in range(steps):
        spot *= np.exp(drift + diffusion * rng.standard_normal(int(npaths)))
        alive &= (spot > lower) & (spot < upper)
        if not alive.any():
            break
    surv = float(alive.mean())
    return float(notional * np.exp(-r * T) * surv), surv


def compute_greeks(S0, lower, upper, sigma, r, T, notional=10, npaths=30000):
    npaths = int(npaths)
    price, surv = dnt_mc(S0, lower, upper, sigma, r, T, notional, npaths)
    hs = max(1, 0.01 * float(S0))
    up = dnt_mc(S0 + hs, lower, upper, sigma, r, T, notional, npaths)[0]
    down = dnt_mc(S0 - hs, lower, upper, sigma, r, T, notional, npaths)[0]
    delta = (up - down) / (2 * hs)
    gamma = (up - 2 * price + down) / hs**2
    hv = 0.01
    upv = dnt_mc(S0, lower, upper, sigma + hv, r, T, notional, npaths)[0]
    downv = dnt_mc(S0, lower, upper, max(0.0, sigma - hv), r, T, notional, npaths)[0]
    vega = (upv - downv) / (sigma + hv - max(0.0, sigma - hv)) * 0.01  # 1 point de volatilité
    nextday = dnt_mc(S0, lower, upper, sigma, r, max(T - 1/365, 1e-6), notional, npaths)[0]
    theta = nextday - price
    return price, surv, delta, gamma, vega, theta


def _number_sg(value):
    val = _number(value)
    if not np.isfinite(val):
        raise ValueError(f"Valeur manquante ou invalide : {value}")
    return val


STAB_EXPORT_URL = (
    "https://www.sgbourse.fr/EmcWebApi/api/ProductSearch/Export"
    "?PageNum=1&ProductClassificationId=8&AssetId=320"
)


def _export_excel(url, referer=None):
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
                  "application/vnd.ms-excel,application/octet-stream,*/*",
    }
    if referer:
        headers["Referer"] = referer
    with urlopen(Request(url, headers=headers), timeout=40) as response:
        first = response.read(8192)
        if not (first.startswith(b"PK\x03\x04") or first.startswith(b"\xd0\xcf\x11\xe0")):
            raise ValueError("SG n'a pas renvoyé un fichier Excel valide")
        yield first
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            yield chunk



def portfolio_short_delta(shorts, positions):
    """Delta approximatif des certificats Short SG, exprimé en EUR/USD.

    Levier signé × prix de vente en euros / spot du sous-jacent en dollars.
    Il s'agit d'une exposition locale qui doit être réactualisée.
    """
    cols = ["TICKER SHORT", "QTE SHORT", "LEVIER", "PRIX EUR",
            "SPOT USD", "DELTA UNITAIRE", "DELTA SHORT PTF"]
    grouped, messages, rows = {}, [], []

    for ticker, quantity in positions:
        ticker = str(ticker or "").strip().upper()
        if not ticker:
            continue
        try:
            quantity = int(quantity)
        except (ValueError, TypeError):
            messages.append(f"{ticker} : quantité Short invalide.")
            continue
        if quantity:
            grouped[ticker] = grouped.get(ticker, 0) + quantity

    if not grouped:
        return pd.DataFrame(columns=cols), messages
    if shorts.empty:
        return pd.DataFrame(columns=cols), ["Importer le fichier SG Short NVIDIA."]

    base = shorts.copy()
    base["_ticker"] = base["Mnémo"].astype(str).str.strip().str.upper()
    base = base.drop_duplicates("_ticker").set_index("_ticker")
    for ticker, quantity in grouped.items():
        if ticker not in base.index:
            messages.append(f"{ticker} : absent des Shorts SG importés.")
            continue
        row = base.loc[ticker]
        leverage = _number(row.get("Levier"))
        price = _number(row.get("Ask_EUR"))
        spot = _number(row.get("Spot_USD"))
        if not all(np.isfinite(v) for v in (leverage, price, spot)) or leverage >= 0 or price <= 0 or spot <= 0:
            messages.append(f"{ticker} : levier, prix de vente ou spot non valide.")
            continue
        delta = leverage * price / spot
        rows.append({
            "TICKER SHORT": ticker, "QTE SHORT": quantity,
            "LEVIER": leverage, "PRIX EUR": price, "SPOT USD": spot,
            "DELTA UNITAIRE": delta, "DELTA SHORT PTF": delta * quantity,
        })
    return pd.DataFrame(rows, columns=cols), messages


def portfolio_greeks(batch, positions):
    """Aggregate per-unit greeks from Batch SG against portfolio positions.

    Theta is the app's 1-day finite-difference theta, Vega per 1 point of vol,
    and Delta per USD move. No live SG quote or hedge is implied.
    """
    cols = ["TICKER", "NB STAB", "DELTA", "DELTA ptf", "VEGA", "Vega ptf",
            "THETA", "Theta ptf"]
    if batch.empty or "Erreur" in batch.columns:
        return pd.DataFrame(columns=cols), ["Importer d'abord l'export Stability SG (Batch SG)."]
    required = {"Mnemo", "Delta", "Vega", "Theta"}
    if not required.issubset(batch.columns):
        return pd.DataFrame(columns=cols), ["Colonnes de grecs absentes du Batch SG."]
    base = batch.copy()
    base["_ticker"] = base["Mnemo"].astype(str).str.strip().str.upper()
    base = base.drop_duplicates("_ticker", keep="first").set_index("_ticker")
    result, messages = [], []
    grouped = {}
    for ticker, quantity in positions:
        ticker = str(ticker).strip().upper()
        if not ticker:
            continue
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            messages.append(f"Quantité non valide pour {ticker}.")
            continue
        if quantity == 0:
            continue
        grouped[ticker] = grouped.get(ticker, 0) + quantity
    for ticker, quantity in grouped.items():
        if ticker not in base.index:
            messages.append(f"{ticker} : absent du Batch SG importé (mnémo introuvable ou produit expiré).")
            continue
        row = base.loc[ticker]
        values = pd.to_numeric(row[["Delta", "Vega", "Theta"]], errors="coerce")
        if values.isna().any():
            messages.append(f"{ticker} : grecs indisponibles.")
            continue
        delta, vega, theta = [float(x) for x in values]
        result.append({
            "TICKER": ticker, "NB STAB": quantity,
            "DELTA": delta, "DELTA ptf": quantity * delta,
            "VEGA": vega, "Vega ptf": quantity * vega,
            "THETA": theta, "Theta ptf": quantity * theta,
        })
    return pd.DataFrame(result, columns=cols), messages



def yahoo_atm_term_structure(symbol="NVDA"):
    """Spot-ATM call/put IV, interpolated in total variance across expiries."""
    import yfinance as yf
    ticker = yf.Ticker(symbol)
    history = ticker.history(period="5d", auto_adjust=False)
    spot = float(history["Close"].dropna().iloc[-1])
    if not np.isfinite(spot) or spot <= 0:
        raise ValueError("Spot Yahoo indisponible")
    today = pd.Timestamp.now(tz="America/New_York").date()
    expiries = sorted((pd.Timestamp(e).date() - today).days for e in ticker.options)
    expiries = [d for d in expiries if d > 0]
    targets = [30, 90, 180]
    needed = set()
    for target in targets:
        below = [d for d in expiries if d <= target]
        above = [d for d in expiries if d >= target]
        if below and above:
            needed.update([max(below), min(above)])
    values = {}
    for days in sorted(needed):
        expiry = (pd.Timestamp(today) + pd.Timedelta(days=days)).strftime("%Y-%m-%d")
        try:
            chain = ticker.option_chain(expiry)
            legs = []
            for frame in (chain.calls, chain.puts):
                data = frame[["strike", "impliedVolatility"]].apply(pd.to_numeric, errors="coerce").dropna()
                data = data[(data["impliedVolatility"] > 0.01) & (data["strike"] > 0)]
                data = data.groupby("strike")["impliedVolatility"].median().sort_index()
                if data.empty or spot < data.index[0] or spot > data.index[-1]:
                    raise ValueError("ATM non encadré")
                legs.append(float(np.interp(spot, data.index, data.values)))
            values[days] = (legs[0] + legs[1]) / 2
        except Exception:
            continue
    result = {}
    for target in targets:
        below = [d for d in values if d <= target]
        above = [d for d in values if d >= target]
        if not below or not above:
            result[target] = None
            continue
        lo, hi = max(below), min(above)
        if lo == hi:
            result[target] = values[lo]
        else:
            w = (target - lo) / (hi - lo)
            result[target] = float(np.sqrt(((1-w)*lo*values[lo]**2 + w*hi*values[hi]**2)/target))
    return spot, result, datetime.now(timezone.utc)



def historical_atm_iv(symbol="NVDA"):
    """Public daily IV30 history, separate from Yahoo live spot-ATM estimates."""
    from html.parser import HTMLParser
    class TableParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self.row, self.cell = [], None, None
        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.row = []
            elif tag in ("td", "th") and self.row is not None:
                self.cell = []
        def handle_data(self, data):
            if self.cell is not None:
                self.cell.append(data)
        def handle_endtag(self, tag):
            if tag in ("td", "th") and self.cell is not None:
                self.row.append("".join(self.cell).strip())
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None
    url = f"https://www.frenzycap.com/quote/{symbol.lower()}/historical-iv-rank"
    parser = TableParser()
    with urlopen(Request(url, headers={"User-Agent": "StabWarrant/1.0"}), timeout=12) as response:
        parser.feed(response.read().decode("utf-8", errors="replace"))
    rows = []
    active = False
    for row in parser.rows:
        if len(row) >= 4 and row[0] == "Date":
            active = "30-Day ATM IV" in row[2]
        if active and len(row) == 4 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", row[0]):
            try:
                iv = float(row[2].replace("%", "").strip())
                if np.isfinite(iv) and iv > 0:
                    rows.append((pd.Timestamp(row[0]), iv))
            except ValueError:
                continue
    if not rows:
        raise ValueError("Historique IV30 indisponible chez Frenzy Capital")
    return pd.DataFrame(rows, columns=["Date", "IV30"]).drop_duplicates("Date").sort_values("Date")


ASSETS = {"NVDA": ("NVIDIA", "NVDA"), "AVGO": ("BROADCOM", "AVGO")}

def matches_asset(value, symbol):
    return any(re.search(r"(?<![A-Z0-9])" + re.escape(alias) + r"(?![A-Z0-9])", str(value).upper()) for alias in ASSETS[symbol])

app_ui = ui.page_fluid(
    ui.h2("Stability / Double No Touch Pricer"),
    ui.input_select("asset", "Sous-jacent", {"NVDA": "NVIDIA (NVDA)", "AVGO": "Broadcom (AVGO)"}),
    ui.card(
        ui.card_header("Sous-jacent sélectionné — Volatilité implicite ATM (Yahoo Finance)"),
        ui.output_ui("yahoo_iv_cards"),
        ui.input_action_button("refresh_yahoo_iv", "Actualiser les IV"),
        ui.input_select("iv_history_days", "Historique IV ATM 1M", {"7": "7 jours", "30": "30 jours"}, selected="7"),
        ui.output_plot("iv_history_plot"),
        ui.output_text("iv_history_status"),
        ui.h4("Z-score IV ATM 30j (252 séances)"),
        ui.input_file("iv_z_csv", "Historique quotidien complet (CSV facultatif)", accept=[".csv"]),
        ui.p("CSV : colonnes Date et IV30 (ou date et atm_iv_30d). Minimum 253 séances. Sans CSV, utilise les données publiques disponibles."),
        ui.output_text("iv_z_status"),
        ui.output_plot("iv_z_plot"),
        ui.p("Historique : Frenzy Capital, selon le sous-jacent sélectionné. Méthodologie distincte des IV Yahoo."),
        ui.p("IV annualisées, maturités constantes 30 / 90 / 180 jours. Données Yahoo potentiellement différées. Valeurs initiales du pricer illustratives, non live. Portefeuille et hedge limités au sous-jacent sélectionné."),
    ),

    ui.layout_sidebar(
        ui.sidebar(
            ui.input_numeric("spot", "Spot USD", 162.716),
            ui.input_numeric("lower", "Barrière basse", 140),
            ui.input_numeric("upper", "Barrière haute", 200),
            ui.input_numeric("sigma", "Volatilité (ex. 0.50)", 0.50),
            ui.input_numeric("rate", "Taux", 0.04),
            ui.input_numeric("days", "Jours jusqu'à maturité", 90),
            ui.input_numeric("notional", "Nominal du Stability €", 10),
            ui.input_numeric("npaths", "Nombre de trajectoires", 30000, min=1000),
            ui.download_button("download_sg", "Télécharger export Stability SG (NVDA uniquement)"),
            ui.p(ui.a("Catalogue SG : sélectionner Broadcom et exporter Excel", href="https://sgbourse.fr/product-search/stability/all-assettypes/or", target="_blank")),
            ui.input_file("sg_file", "Importer Stability SG Excel", accept=[".xlsx", ".xls"]),
            ui.download_button("download_shorts_sg", "Télécharger Short SG Excel (NVDA uniquement)"),
            ui.input_file("shorts_file", "Importer Short SG Excel/CSV", accept=[".xlsx", ".xls", ".csv"]),
            ui.download_button("export_shorts", "Exporter Short CSV"),
            ui.input_numeric("stability_qty", "Nombre de Stability détenus", 75, min=1, step=1),
            ui.download_button("download_hedges", "Exporter couvertures Delta CSV"),
            ui.input_action_button("run", "Calculer"),
            width=330,
        ),
        ui.navset_tab(
            ui.nav_panel("Pricer", ui.output_text_verbatim("results"), ui.output_plot("vol_chart")),
            ui.nav_panel("Batch SG",
                ui.p("Gamma : €/USD² ; Vega signé : € par point d'IV."),
                ui.output_data_frame("greeks_batch")),
            ui.nav_panel("Scénarios Spot / IV",
                ui.p("Repricing Monte Carlo de tous les Stability importés, à maturité restante constante. Référence : spot SG et IV de la barre latérale."),
                ui.row(
                    ui.column(6, ui.input_numeric("scenario_spot", "Spot scénario (USD)", 168, min=0.01, step=1)),
                    ui.column(6, ui.input_slider("scenario_iv", "IV annuelle scénario (%)", min=1, max=200, value=50, step=1)),
                ),
                ui.input_action_button("scenario_run", "Repricer les Stability"),
                ui.output_text("scenario_status"),
                ui.output_data_frame("scenario_table"),
                ui.output_plot("scenario_plot"),
                ui.p("P&L théorique par titre, hors spread, frais et hedge. KO historique irréversible ; le spot seul ne permet pas de vérifier un KO passé. Gamma Monte Carlo potentiellement bruité."),
            ),
            ui.nav_panel(
                "Portefeuille",
                ui.h4("Portefeuille du sous-jacent sélectionné"),
                ui.p("Saisissez chaque mnémonique et sa quantité. Les grecs unitaires sont "
                     "récupérés depuis l'export Stability SG importé dans la barre latérale."),
                ui.p("Quantités positives = positions longues ; négatives = positions courtes."),
                *[
                    ui.row(
                        ui.column(6, ui.input_text(
                            f"ptf_ticker_{i}", f"Ticker {i + 1}",
                            placeholder="Ex. 80N4S" if i == 0 else "Mnémonique SG",
                        )),
                        ui.column(6, ui.input_numeric(
                            f"ptf_qty_{i}", f"Quantité {i + 1}", 0, step=1,
                        )),
                    ) for i in range(10)
                ],
                ui.hr(),
                ui.h4("Couverture delta — certificats Short du sous-jacent"),
                ui.p("Importez l'Excel SG Short dans la barre latérale puis saisissez les tickers et les quantités. "
                     "Delta Short = levier signé × prix Vente (€) / spot ($). "
                     "Acheter un certificat Short (quantité positive) génère un delta négatif."),
                *[
                    ui.row(
                        ui.column(6, ui.input_text(
                            f"ptf_short_ticker_{i}", f"Ticker Short {i + 1}",
                            placeholder="Ex. 2D19S" if i == 0 else "Mnémonique Short SG",
                        )),
                        ui.column(6, ui.input_numeric(
                            f"ptf_short_qty_{i}", f"Quantité Short {i + 1}", 0, step=1,
                        )),
                    ) for i in range(5)
                ],
                ui.hr(),
                ui.output_text("portfolio_status"),
                ui.output_data_frame("portfolio_table"),
                ui.h4("Détail des positions Short"),
                ui.output_data_frame("portfolio_shorts_table"),
                ui.h4("Grecs totaux du portefeuille"),
                ui.output_text_verbatim("portfolio_totals"),
                ui.download_button("download_portfolio", "Exporter le portefeuille (CSV Excel)"),
                ui.p("Delta : €/USD ; Vega : € par point de vol ; "
                     "Theta : € par jour. Tous sont calculés à partir du même modèle Batch SG."),
            ),
            ui.nav_panel("Pur Short Vol", ui.output_data_frame("short_vol_batch")),
            ui.nav_panel(
                "Delta Hedge",
                ui.p("Import des certificats Short SG du sous-jacent ; delta instantané approximatif = "
                     "levier quotidien × Ask / spot du sous-jacent."),
                ui.p("Source : ", ui.a("SG Bourse — certificats Short du sous-jacent", href=SG_SHORT_URL, target="_blank")),
                ui.output_text("shorts_status"),
                ui.output_data_frame("shorts_table"),
                ui.output_text("hedge_status"),
                ui.output_data_frame("delta_hedge_table"),
            ),
            ui.nav_panel("Theta Carry", ui.output_data_frame("theta_carry_batch")),
        ),
    ),
)


def server(input, output, session):

    @reactive.effect
    @reactive.event(input.asset)
    def reset_asset_inputs():
        symbol = input.asset()
        ui.update_numeric("spot", value=345.39 if symbol == "AVGO" else 162.716)
        ui.update_numeric("lower", value=250 if symbol == "AVGO" else 140)
        ui.update_numeric("upper", value=550 if symbol == "AVGO" else 200)
        ui.update_numeric("sigma", value=0.541 if symbol == "AVGO" else 0.50)
        ui.update_numeric("scenario_spot", value=345.39 if symbol == "AVGO" else 168)
        ui.update_slider("scenario_iv", value=54 if symbol == "AVGO" else 50)


    @reactive.calc
    @reactive.event(input.refresh_yahoo_iv, input.asset, ignore_none=False)
    def yahoo_iv_data():
        try:
            return yahoo_atm_term_structure(input.asset()), None
        except Exception as exc:
            return None, str(exc)

    @reactive.calc
    @reactive.event(input.refresh_yahoo_iv, input.asset, ignore_none=False)
    def iv_history_data():
        try:
            return historical_atm_iv(input.asset()), None
        except Exception as exc:
            return pd.DataFrame(columns=["Date", "IV30"]), str(exc)

    @output
    @render.plot
    def iv_history_plot():
        data, error = iv_history_data()
        fig, ax = plt.subplots(figsize=(9, 3.5))
        if error:
            ax.text(0.5, 0.5, "Historique indisponible", ha="center", transform=ax.transAxes)
        else:
            cutoff = pd.Timestamp.now(tz="America/New_York").tz_localize(None).normalize() - pd.Timedelta(days=int(input.iv_history_days()) - 1)
            view = data[data["Date"] >= cutoff]
            ax.plot(view["Date"], view["IV30"], marker="o")
            if view.empty:
                ax.text(0.5, 0.5, "Aucune observation sur la période", ha="center", transform=ax.transAxes)
            ax.grid(alpha=0.25)
            fig.autofmt_xdate()
        ax.set_ylabel("IV annualisée (%)")
        ax.set_title(f"{input.asset()} — ATM 30 jours | Frenzy Capital")
        fig.tight_layout()
        return fig

    @output
    @render.text
    def iv_history_status():
        data, error = iv_history_data()
        if error:
            return "Source historique indisponible : " + error
        return f"Dernière observation : {data.iloc[-1]['Date']:%Y-%m-%d} | {data.iloc[-1]['IV30']:.1f} %"

    @reactive.calc
    def iv_z_data():
        files = input.iv_z_csv()
        try:
            if files:
                data = pd.read_csv(files[0]["datapath"])
                data.columns = data.columns.str.strip().str.lower()
                if input.asset() != "NVDA" and "symbol" not in data.columns:
                    raise ValueError("CSV AVGO : colonne symbol obligatoire pour éviter de mélanger les historiques.")
                if "symbol" in data.columns:
                    data = data[data["symbol"].astype(str).str.strip().str.upper().eq(input.asset())]
                data.columns = data.columns.str.strip().str.lower()
                data = data.rename(columns={"date": "Date", "iv30": "IV30", "atm_iv_30d": "IV30"})
                data = data[["Date", "IV30"]].copy()
                data["Date"] = pd.to_datetime(data["Date"], errors="raise").dt.normalize()
                data["IV30"] = pd.to_numeric(data["IV30"].astype(str).str.replace("%", "", regex=False), errors="raise")
                source = "CSV utilisateur (source homogène requise)"
            else:
                data, error = iv_history_data()
                if error:
                    raise ValueError(error)
                data = data.copy()
                source = "Frenzy Capital"
            data = data.loc[np.isfinite(data["IV30"]) & (data["IV30"] > 0)].dropna(subset=["Date"]).drop_duplicates("Date").sort_values("Date")
            past = data["IV30"].shift(1).rolling(252, min_periods=252)
            data["Z"] = (data["IV30"] - past.mean()) / past.std(ddof=1).replace(0, np.nan)
            return data, source, None
        except Exception as exc:
            return pd.DataFrame(columns=["Date", "IV30", "Z"]), "", str(exc)

    @output
    @render.text
    def iv_z_status():
        data, source, error = iv_z_data()
        if error:
            return "Z-score indisponible : " + error
        valid = data.dropna(subset=["Z"])
        if valid.empty:
            return f"{source} : {len(data)} observations ; minimum 253 séances nécessaires. Importer un historique quotidien complet."
        last = valid.iloc[-1]
        return f"{source} | {len(data)} observations | {last['Date']:%Y-%m-%d} | Z-score : {last['Z']:+.2f}"

    @output
    @render.plot
    def iv_z_plot():
        data, source, error = iv_z_data()
        fig, ax = plt.subplots(figsize=(9, 3.5))
        valid = data.dropna(subset=["Z"])
        if error or valid.empty:
            ax.text(0.5, 0.5, "Historique insuffisant ou indisponible", ha="center", transform=ax.transAxes)
        else:
            ax.plot(valid["Date"], valid["Z"], color="tab:blue", marker="." if len(valid) < 10 else None)
            for level in (-2.5, -2, -1, 0, 1, 2, 2.5):
                ax.axhline(level, color="tab:red" if abs(level) == 2 else "gray", linestyle="--" if level else "-", alpha=0.65)
            fig.autofmt_xdate()
        ax.set_ylabel("Z-score")
        ax.set_title(f"{input.asset()} — IV ATM 30j / 252 séances précédentes")
        ax.grid(alpha=0.2)
        fig.tight_layout()
        return fig

    @output
    @render.ui
    def yahoo_iv_cards():
        data, error = yahoo_iv_data()
        if error:
            return ui.p("IV Yahoo indisponibles : " + error)
        spot, values, fetched = data
        return ui.TagList(
            ui.row(*[
                ui.column(4, ui.card(
                    ui.card_header(f"IV ATM {months}M"),
                    ui.h3(f"{values[days]:.2%}" if values[days] is not None else "N/D"),
                )) for months, days in [(1, 30), (3, 90), (6, 180)]
            ]),
            ui.p(f"Spot de référence : {spot:.2f} USD | Récupération : {fetched:%Y-%m-%d %H:%M} UTC"),
        )


    @output
    @render.download_button(filename="sg_stability_export.xlsx")
    def download_sg():
        if input.asset() != "NVDA":
            raise ValueError("Pour AVGO, exporter depuis le catalogue SG puis importer le fichier Excel.")
        yield from _export_excel(STAB_EXPORT_URL)

    @output
    @render.download_button(filename="sg_nvidia_shorts.xlsx")
    def download_shorts_sg():
        if input.asset() != "NVDA":
            raise ValueError("Pour AVGO, importer un export Short SG Broadcom.")
        yield from _export_excel(SG_SHORT_EXPORT_URL, SG_SHORT_URL)

    @reactive.calc
    def shorts_data():
        files = input.shorts_file()
        if not files:
            return pd.DataFrame(columns=SHORT_COLS), "Non chargé", None
        item = files[0]
        try:
            return import_shorts(item["datapath"], item["name"], input.asset()), "Import utilisateur", None
        except Exception as exc:
            return pd.DataFrame(columns=SHORT_COLS), "Import impossible", str(exc)

    @output
    @render.text
    def shorts_status():
        data, source, error = shorts_data()
        if error:
            return f"{source}: {error}"
        if data.empty:
            return "Importer un export SG Short NVIDIA pour calculer le hedge."
        return f"{len(data)} certificats Short chargés ({source})"

    @output
    @render.data_frame
    def shorts_table():
        return render.DataGrid(shorts_data()[0], filters=True)

    @output
    @render.download_button(filename=lambda: f"sg_{input.asset().lower()}_shorts_{datetime.now():%Y%m%d_%H%M}.csv")
    def export_shorts():
        df, _, err = shorts_data()
        if err or df.empty:
            raise ValueError(err or "Aucun Short chargé")
        yield df.to_csv(index=False, sep=";", decimal=",").encode("utf-8-sig")

    @reactive.calc
    @reactive.event(input.run, input.asset)
    def manual_calc():
        return compute_greeks(
            input.spot(), input.lower(), input.upper(), input.sigma(),
            input.rate(), input.days() / 365, input.notional(), min(int(input.npaths()), 30000)
        )

    @output
    @render.text
    def results():
        try:
            price, surv, delta, gamma, vega, theta = manual_calc()
            return (f"Prix DNT : {price:.4f} €\n"
                    f"Survie : {100*surv:.2f}%\n"
                    f"Delta : {delta:.6f} €/USD\n"
                    f"Gamma : {gamma:.6f}\n"
                    f"Vega (+1 pt vol) : {vega:.6f} €/pt\n"
                    f"Theta (1 jour) : {theta:.6f} €/jour")
        except Exception as exc:
            return f"Erreur de pricing : {exc}"

    @output
    @render.plot
    def vol_chart():
        x = np.linspace(max(0.05, input.sigma() - 0.15), input.sigma() + 0.15, 11)
        vals = [dnt_mc(input.spot(), input.lower(), input.upper(), v, input.rate(),
                       input.days()/365, input.notional(), min(5000, int(input.npaths())))[0] for v in x]
        fig, ax = plt.subplots(figsize=(7, 4))
        ax.plot(x * 100, vals, marker="o")
        ax.set_xlabel("Volatilité annuelle (%)")
        ax.set_ylabel("Prix DNT (€)")
        ax.set_title("Sensibilité théorique à la volatilité")
        fig.tight_layout()
        return fig

    @reactive.calc
    def batch_data():
        files = input.sg_file()
        if not files:
            return pd.DataFrame()
        try:
            df = pd.read_excel(files[0]["datapath"])
        except Exception as exc:
            return pd.DataFrame({"Erreur": [f"Import Excel impossible : {exc}"]})
        symbol = input.asset()
        asset_col = next((col for col in df.columns if str(col).strip().lower() in ("sous-jacent", "sous jacent", "actif", "nom de l'actif", "underlying")), None)
        if asset_col is None and symbol != "NVDA":
            return pd.DataFrame({"Erreur": ["Export AVGO : colonne Sous-jacent obligatoire."]})
        if asset_col is not None:
            df = df[df[asset_col].map(lambda value: matches_asset(value, symbol))]
        if df.empty:
            return pd.DataFrame({"Erreur": [f"Aucun Stability {symbol} dans cet export."]})
        rows = []
        for _, row in df.iterrows():
            try:
                S0 = _number_sg(row["Prix sous-jacent"])
                lower = _number_sg(row["Barrière"])
                upper = _number_sg(row["Borne haute"])
                expiry = pd.to_datetime(row["Maturité"], dayfirst=True)
                T = (expiry.normalize() - pd.Timestamp.today().normalize()).days / 365
                if T <= 0:
                    continue
                price, surv, delta, gamma, vega, theta = compute_greeks(
                    S0, lower, upper, input.sigma(), input.rate(), T,
                    input.notional(), min(int(input.npaths()), 30000)
                )
                bid = _number_sg(row["Achat"])
                ask = _number_sg(row["Vente"])
                distance = 100 * min((S0-lower)/S0, (upper-S0)/S0)
                rows.append({
                    "Sous-jacent": symbol,
                    "Mnemo": str(row.get("Mnémo", row.get("Mnémo.", ""))),
                    "Maturity": expiry.strftime("%Y-%m-%d"),
                    "Spot": S0, "Lower": lower, "Upper": upper,
                    "Bid": bid, "Ask": ask, "Price": price,
                    "Edge": round(price - ask, 4), "Surv": round(surv, 4),
                    "DistBar%": round(distance, 3),
                    "AbsDelta": abs(delta), "Delta": delta, "Gamma": gamma,
                    "Vega": vega, "Theta": theta,
                    "Dist/|Delta|": distance/max(abs(delta), 1e-8),
                    "-Vega/Prime": -vega/ask if ask > 0 else np.nan,
                    "Theta/Prime": theta/ask if ask > 0 else np.nan,
                })
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
        out = pd.DataFrame(rows)
        if not out.empty:
            out["ShortVolScore"] = (
                out["DistBar%"].rank(pct=True, ascending=True)
                + out["AbsDelta"].rank(pct=True, ascending=False)
                + out["-Vega/Prime"].rank(pct=True, ascending=True)
            ) / 3
        return out

    @output
    @render.data_frame
    def greeks_batch():
        return render.DataGrid(batch_data(), filters=True)

    @reactive.calc
    @reactive.event(input.scenario_run, input.asset)
    def scenario_data():
        base = batch_data()
        if base.empty or "Erreur" in base.columns:
            return pd.DataFrame()
        spot = float(input.scenario_spot())
        sigma = float(input.scenario_iv()) / 100
        if not np.isfinite(spot) or spot <= 0 or sigma <= 0:
            return pd.DataFrame()
        rate, nominal = input.rate(), input.notional()
        npaths = min(int(input.npaths()), 30000)
        rows = []
        for _, row in base.iterrows():
            lower, upper = float(row["Lower"]), float(row["Upper"])
            T = (pd.Timestamp(row["Maturity"]).normalize() - pd.Timestamp.today().normalize()).days / 365
            if T <= 0:
                continue
            ko = not lower < spot < upper
            already_ko = not lower < float(row["Spot"]) < upper
            if ko or already_ko:
                price, surv, delta, gamma, vega, theta = (0.0,) * 6
            else:
                price, surv, delta, gamma, vega, theta = compute_greeks(
                    spot, lower, upper, sigma, rate, T, nominal, npaths)
            ref = float(row["Price"])
            change = price - ref
            ds = spot - float(row["Spot"])
            dv = 100 * (sigma - float(input.sigma()))
            approx = float(row["Delta"]) * ds + 0.5 * float(row["Gamma"]) * ds**2 + float(row["Vega"]) * dv
            rows.append({
                "Mnemo": row["Mnemo"], "Maturity": row["Maturity"],
                "Lower": lower, "Upper": upper,
                "Spot ref": row["Spot"], "Spot scenario": spot,
                "IV ref %": 100 * float(input.sigma()), "IV scenario %": 100 * sigma,
                "Prix ref": ref, "Prix scenario": price,
                "PnL EUR": change, "PnL %": 100 * change / ref if ref > 0 else np.nan,
                "PnL approx DGV": approx if not (ko or already_ko) else np.nan,
                "Survie scenario %": 100 * surv,
                "Delta ref": row["Delta"], "Delta scenario": delta,
                "Gamma ref": row["Gamma"], "Gamma scenario": gamma,
                "Vega ref": row["Vega"], "Vega scenario": vega,
                "Theta scenario": theta,
                "Statut": "KO (spot ref)" if already_ko else ("KO scenario" if ko else "Dans corridor"),
            })
        return pd.DataFrame(rows)

    @output
    @render.text
    def scenario_status():
        if input.sg_file() is None:
            return "Importer un fichier Stability SG, puis cliquer sur Repricer."
        if input.scenario_run() == 0:
            return "Choisir le spot et l'IV, puis cliquer sur Repricer."
        return "Relancer après toute modification des paramètres ou du fichier."

    @output
    @render.data_frame
    def scenario_table():
        return render.DataGrid(scenario_data().round(6), filters=True)

    @output
    @render.plot
    def scenario_plot():
        data = scenario_data()
        fig, ax = plt.subplots(figsize=(9, 4))
        if not data.empty:
            labels = np.arange(len(data))
            ax.bar(labels - 0.2, data["Prix ref"], width=0.4, label="Référence")
            ax.bar(labels + 0.2, data["Prix scenario"], width=0.4, label="Scénario")
            ax.set_xticks(labels)
            ax.set_xticklabels(data["Mnemo"], rotation=45, ha="right")
            ax.legend()
        ax.set_ylabel("Prix théorique (€)")
        ax.set_title("Impact combiné Spot / IV")
        fig.tight_layout()
        return fig

    @reactive.calc
    def portfolio_data():
        positions = [
            (getattr(input, f"ptf_ticker_{i}")(), getattr(input, f"ptf_qty_{i}")())
            for i in range(10)
        ]
        return portfolio_greeks(batch_data(), positions)

    @reactive.calc
    def portfolio_shorts_data():
        positions = [
            (getattr(input, f"ptf_short_ticker_{i}")(), getattr(input, f"ptf_short_qty_{i}")())
            for i in range(5)
        ]
        return portfolio_short_delta(shorts_data()[0], positions)

    @output
    @render.data_frame
    def portfolio_shorts_table():
        data, _ = portfolio_shorts_data()
        if data.empty:
            return render.DataGrid(data)
        view = data.copy()
        view[["DELTA UNITAIRE", "DELTA SHORT PTF"]] = view[
            ["DELTA UNITAIRE", "DELTA SHORT PTF"]].round(6)
        return render.DataGrid(view, filters=False)

    @output
    @render.text
    def portfolio_status():
        data, warnings = portfolio_data()
        message = f"{len(data)} ticker(s) calculé(s)."
        short_data, short_warnings = portfolio_shorts_data()
        message += f" {len(short_data)} Short(s) calculé(s)."
        if warnings or short_warnings:
            message += " Attention : " + " | ".join(warnings + short_warnings)
        return message

    @output
    @render.data_frame
    def portfolio_table():
        data, _ = portfolio_data()
        if data.empty:
            return render.DataGrid(data)
        numeric = ["DELTA", "DELTA ptf", "VEGA", "Vega ptf", "THETA", "Theta ptf"]
        view = data.copy()
        view[numeric] = view[numeric].round(6)
        totals = {"TICKER": "TOTAL", "NB STAB": int(data["NB STAB"].sum()),
                  "DELTA": np.nan, "VEGA": np.nan, "THETA": np.nan,
                  "DELTA ptf": data["DELTA ptf"].sum(),
                  "Vega ptf": data["Vega ptf"].sum(),
                  "Theta ptf": data["Theta ptf"].sum()}
        return render.DataGrid(pd.concat([view, pd.DataFrame([totals])], ignore_index=True), filters=False)

    @output
    @render.text
    def portfolio_totals():
        data, _ = portfolio_data()
        shorts, _ = portfolio_shorts_data()
        if data.empty and shorts.empty:
            return "Aucune position calculée. Importez les exports SG et renseignez les tickers."

        delta_stab = float(data["DELTA ptf"].sum()) if not data.empty else 0.0
        delta_short = float(shorts["DELTA SHORT PTF"].sum()) if not shorts.empty else 0.0
        net = delta_stab + delta_short
        coverage = f"{-100 * delta_short / delta_stab:.2f} %" if abs(delta_stab) > 1e-12 else "N/A"
        vega = float(data["Vega ptf"].sum()) if not data.empty else 0.0
        theta = float(data["Theta ptf"].sum()) if not data.empty else 0.0
        return (f"DELTA STABILITY : {delta_stab:+.6f} €/USD\\n"
                f"DELTA SHORT     : {delta_short:+.6f} €/USD\\n"
                f"DELTA NET PTF   : {net:+.6f} €/USD\\n"
                f"COUVERTURE DELTA: {coverage}\\n"
                f"VEGA STABILITY  : {vega:+.6f} €/point de vol\\n"
                f"THETA STABILITY : {theta:+.6f} €/jour\\n"
                "Remarque : delta Short estimé. Vega et theta des Shorts non inclus.")

    @output
    @render.download_button(filename="stability_portefeuille_greeks.csv")
    def download_portfolio():
        stab_data, stab_warnings = portfolio_data()
        shorts, short_warnings = portfolio_shorts_data()
        if stab_data.empty and shorts.empty:
            raise ValueError("Aucune position valide : importer les exports SG et saisir les tickers.")
        if stab_warnings and not stab_data.empty:
            raise ValueError("Stability non calculés : " + " | ".join(stab_warnings))
        if short_warnings:
            raise ValueError("Shorts non calculés : " + " | ".join(short_warnings))

        stab_export = stab_data.copy()
        stab_export["TYPE"] = "STABILITY"
        stab_export["DELTA NET POSITION"] = stab_export["DELTA ptf"]
        short_export = pd.DataFrame({
            "TYPE": ["SHORT"] * len(shorts),
            "TICKER": shorts["TICKER SHORT"],
            "NB STAB": shorts["QTE SHORT"],
            "DELTA": shorts["DELTA UNITAIRE"],
            "DELTA ptf": shorts["DELTA SHORT PTF"],
            "DELTA NET POSITION": shorts["DELTA SHORT PTF"],
            "LEVIER": shorts["LEVIER"],
            "PRIX EUR": shorts["PRIX EUR"],
            "SPOT USD": shorts["SPOT USD"],
        })
        result = pd.concat([stab_export, short_export], ignore_index=True)
        total = {
            "TYPE": "TOTAL", "TICKER": "TOTAL",
            "DELTA ptf": float(result["DELTA NET POSITION"].sum()),
            "DELTA NET POSITION": float(result["DELTA NET POSITION"].sum()),
            "Vega ptf": float(stab_data["Vega ptf"].sum()) if not stab_data.empty else 0,
            "Theta ptf": float(stab_data["Theta ptf"].sum()) if not stab_data.empty else 0,
        }
        result = pd.concat([result, pd.DataFrame([total])], ignore_index=True)
        yield result.to_csv(index=False, sep=";", decimal=",", encoding="utf-8-sig").encode("utf-8-sig")

    @output
    @render.data_frame
    def short_vol_batch():
        d = batch_data()
        if d.empty or "Erreur" in d:
            return render.DataGrid(d)
        return render.DataGrid(d.sort_values("ShortVolScore", ascending=False), filters=True)

    @output
    @render.data_frame
    def theta_carry_batch():
        d = batch_data()
        if d.empty or "Erreur" in d:
            return render.DataGrid(d)
        return render.DataGrid(d.sort_values("Theta/Prime", ascending=False), filters=True)

    @reactive.calc
    def delta_hedges():
        d = batch_data()
        shorts, _, err = shorts_data()
        if err or d.empty or "Erreur" in d:
            return pd.DataFrame()
        return build_delta_hedges(d, shorts, input.stability_qty())

    @output
    @render.text
    def hedge_status():
        if input.sg_file() is None:
            return "Importer d'abord les Stability SG."
        shorts, _, err = shorts_data()
        if err:
            return f"Erreur Short : {err}"
        if shorts.empty:
            return "Importer ensuite le fichier Short SG du sous-jacent."
        result = delta_hedges()
        return f"{result['Short'].notna().sum() if not result.empty else 0} hedges Short proposés."

    @output
    @render.data_frame
    def delta_hedge_table():
        return render.DataGrid(delta_hedges(), filters=True)

    @output
    @render.download_button(filename=lambda: f"{input.asset().lower()}_stability_short_hedges.csv")
    def download_hedges():
        df = delta_hedges()
        if df.empty:
            raise ValueError("Importer les exports SG Stability et Short avant l'export")
        yield df.to_csv(index=False, sep=";", decimal=",").encode("utf-8-sig")


app = App(app_ui, server)
