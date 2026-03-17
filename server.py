"""
Delta Neutral Funding Scanner
Avantis (Base) × GRVT × Extended (Starknet)

Install : pip3 install avantis-trader-sdk fastapi uvicorn httpx python-dotenv
Run     : python3 -m uvicorn server:app --port 8000
"""
import asyncio, logging, json, os
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("delta")

# ── CONFIG ────────────────────────────────────────────────────────────────────

BASE_RPC         = os.getenv("BASE_RPC",      "https://base-rpc.publicnode.com")
GRVT_BASE        = os.getenv("GRVT_BASE",     "https://market-data.grvt.io")
EXTENDED_BASE    = os.getenv("EXTENDED_BASE", "https://api.starknet.extended.exchange/api/v1")
TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN",   "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL", "300"))  # secondes
ALERT_LOW_PCT    = float(os.getenv("ALERT_LOW_PCT",  "10"))   # seuil jaune
ALERT_CRIT_PCT   = float(os.getenv("ALERT_CRIT_PCT", "5"))    # seuil rouge
POSITIONS_FILE   = Path(os.getenv("POSITIONS_FILE", "positions.json"))

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# ── PAIRES ────────────────────────────────────────────────────────────────────

PAIRS = [
    {"symbol": "BTC/USD",  "grvt": "BTC_USDT_Perp",  "extended": "BTC-USD"},
    {"symbol": "ETH/USD",  "grvt": "ETH_USDT_Perp",  "extended": "ETH-USD"},
    {"symbol": "SOL/USD",  "grvt": "SOL_USDT_Perp",  "extended": "SOL-USD"},
    {"symbol": "BNB/USD",  "grvt": "BNB_USDT_Perp",  "extended": None},
    {"symbol": "ARB/USD",  "grvt": "ARB_USDT_Perp",  "extended": "ARB-USD"},
    {"symbol": "LINK/USD", "grvt": "LINK_USDT_Perp", "extended": "LINK-USD"},
    {"symbol": "DOGE/USD", "grvt": "DOGE_USDT_Perp", "extended": "DOGE-USD"},
    {"symbol": "AVAX/USD", "grvt": "AVAX_USDT_Perp", "extended": "AVAX-USD"},
    {"symbol": "OP/USD",   "grvt": "OP_USDT_Perp",   "extended": "OP-USD"},
    {"symbol": "XRP/USD",  "grvt": "XRP_USDT_Perp",  "extended": "XRP-USD"},
]

# ── APP ───────────────────────────────────────────────────────────────────────

app = FastAPI(title="Delta Neutral Scanner", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

_avantis_client = None

@app.on_event("startup")
async def startup():
    global _avantis_client
    try:
        from avantis_trader_sdk import TraderClient
        _avantis_client = TraderClient(BASE_RPC)
        await _avantis_client.pairs_cache.get_pairs_info()
        log.info("Avantis SDK connecté ✓")
    except Exception as e:
        log.warning(f"Avantis SDK indisponible: {e}")
    asyncio.create_task(monitor_loop())
    log.info("Monitor Telegram démarré ✓")

# ── POSITIONS ─────────────────────────────────────────────────────────────────

def load_positions() -> list:
    if POSITIONS_FILE.exists():
        try:
            return json.loads(POSITIONS_FILE.read_text())
        except Exception:
            return []
    return []

def save_positions(positions: list):
    POSITIONS_FILE.write_text(json.dumps(positions, indent=2))

# ── TELEGRAM ──────────────────────────────────────────────────────────────────

async def tg_send(msg: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.info(f"[TG disabled] {msg[:80]}")
        return
    try:
        async with httpx.AsyncClient() as http:
            await http.post(f"{TG_API}/sendMessage", json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": msg,
                "parse_mode": "HTML",
            }, timeout=8)
        log.info(f"Telegram: {msg[:60]}")
    except Exception as e:
        log.warning(f"Telegram erreur: {e}")

# ── LIQUIDATION ───────────────────────────────────────────────────────────────

def calc_liq_price(entry: float, leverage: int, side: str) -> float:
    """
    Prix de liquidation approximatif (maintenance margin ~10%).
    SHORT : liq = entry × (1 + 0.9/leverage)
    LONG  : liq = entry × (1 - 0.9/leverage)
    """
    margin = 0.9 / leverage
    return round(entry * (1 + margin if side == "short" else 1 - margin), 6)

def dist_to_liq(current: float, liq: float, side: str) -> float:
    """Distance en % jusqu'au prix de liquidation."""
    if side == "short":
        return round((liq - current) / current * 100, 1)
    return round((current - liq) / current * 100, 1)

# ── ANNUALISATION ─────────────────────────────────────────────────────────────
# Convention APIs (Extended + GRVT) :
#   taux positif → SHORT reçoit, LONG paie
#   taux négatif → SHORT paie,   LONG reçoit
#
# Extended : rate en fraction/h  → annuel = rate × 8760 × 100
# GRVT     : rate en %/Nh        → annuel = rate × (8760 / N)

def annualize(rate: float, platform: str, interval_h: float = 8.0) -> float:
    if platform == "extended":
        return rate * 8760 * 100
    return rate * (8760 / interval_h)

def gain_for_direction(ann_pct: float, direction: str) -> float:
    """Gain annualisé pour une direction donnée (positif = tu reçois)."""
    return ann_pct if direction == "short" else -ann_pct

# ── FETCH AVANTIS ─────────────────────────────────────────────────────────────

async def fetch_avantis_all() -> dict:
    if _avantis_client is None:
        return {}
    try:
        fee  = await _avantis_client.fee_parameters.get_margin_fee()
        skew = await _avantis_client.asset_parameters.get_asset_skew()
        oi   = await _avantis_client.asset_parameters.get_oi()
        result = {}
        for sym in fee.hourly_margin_fee_long_bps:
            long_bps  = float(fee.hourly_margin_fee_long_bps[sym])
            short_bps = float(fee.hourly_margin_fee_short_bps[sym])
            raw_skew  = float(skew.skew.get(sym, 0.5))
            result[sym] = {
                "platform":        "avantis",
                "pair":            sym,
                "long_annual_pct":  round(long_bps  / 100 * 24 * 365, 3),
                "short_annual_pct": round(short_bps / 100 * 24 * 365, 3),
                "skew_pct":         round((raw_skew - 0.5) * 100, 1),
                "long_oi":          round(float(oi.long.get(sym,  0)), 2),
                "short_oi":         round(float(oi.short.get(sym, 0)), 2),
                "source":           "live",
            }
        return result
    except Exception as e:
        log.warning(f"Avantis: {e}")
        return {}

def av_mock(symbol: str) -> dict:
    import random; rng = random.Random(symbol)
    f = 0.15 + rng.random() * 0.1
    return {
        "platform": "avantis", "pair": symbol,
        "long_annual_pct":  round(f * 100, 3),
        "short_annual_pct": round(f * 100, 3),
        "skew_pct": round((rng.random() - 0.5) * 20, 1),
        "long_oi": 0, "short_oi": 0, "source": "mock",
    }

# ── FETCH GRVT ────────────────────────────────────────────────────────────────

async def fetch_grvt(instrument: str, client: httpx.AsyncClient) -> dict:
    try:
        r = await client.post(f"{GRVT_BASE}/full/v1/funding",
                              json={"instrument": instrument, "limit": 1}, timeout=8)
        r.raise_for_status()
        entry      = (r.json().get("result") or [])[0]
        rate       = float(entry["funding_rate"])
        interval_h = float(entry.get("funding_interval_hours", 8))
        ann        = annualize(rate, "grvt", interval_h)
        funding_ns = entry.get("funding_time", 0)
        next_ts    = None
        if funding_ns:
            next_ms = int(funding_ns) // 1_000_000 + int(interval_h * 3600 * 1000)
            next_ts = datetime.fromtimestamp(next_ms / 1000, tz=timezone.utc).isoformat()
        return {
            "platform": "grvt", "instrument": instrument,
            "funding_rate": round(rate, 6), "interval_hours": interval_h,
            "annualized_rate_pct": round(ann, 4),
            "mark_price": float(entry.get("mark_price", 0)),
            "next_funding_time": next_ts, "source": "live",
        }
    except Exception as e:
        log.warning(f"GRVT {instrument}: {e}")
        import random; rng = random.Random(instrument)
        rate = (rng.random() - 0.45) * 0.002
        return {
            "platform": "grvt", "instrument": instrument,
            "funding_rate": round(rate, 6), "interval_hours": 8.0,
            "annualized_rate_pct": round(annualize(rate, "grvt"), 4),
            "mark_price": 0.0, "next_funding_time": None, "source": "mock",
        }

# ── FETCH EXTENDED ────────────────────────────────────────────────────────────

async def fetch_extended_all(client: httpx.AsyncClient) -> dict:
    try:
        r = await client.get(f"{EXTENDED_BASE}/info/markets", timeout=10)
        r.raise_for_status()
        result = {}
        for m in r.json().get("data") or []:
            name = m.get("name")
            if not name:
                continue
            stats = m.get("marketStats") or {}
            rate  = float(stats.get("fundingRate", 0))
            ann   = annualize(rate, "extended")
            result[name] = {
                "platform": "extended", "instrument": name,
                "funding_rate": round(rate, 8), "interval_hours": 1.0,
                "annualized_rate_pct": round(ann, 4),
                "mark_price": float(stats.get("markPrice", 0)),
                "source": "live",
            }
        log.info(f"Extended: {len(result)} paires")
        return result
    except Exception as e:
        log.warning(f"Extended: {e}")
        return {}

def ext_mock(symbol: str) -> dict:
    import random; rng = random.Random("ext_" + symbol)
    rate = (rng.random() - 0.45) * 0.00003
    return {
        "platform": "extended", "instrument": symbol,
        "funding_rate": round(rate, 8), "interval_hours": 1.0,
        "annualized_rate_pct": round(annualize(rate, "extended"), 4),
        "mark_price": 0.0, "source": "mock",
    }

# ── OPPORTUNITÉ ───────────────────────────────────────────────────────────────

def compute_opp(side_a: dict, side_b: dict) -> dict:
    """
    Calcule la meilleure opportunité delta neutral entre deux plateformes.
    Retourne le net annualisé et la direction optimale — symétrique quel que soit l'ordre A/B.
    """
    def get_ann(side: dict) -> float:
        return float(side.get("annualized_rate_pct", 0))

    def net_for(dir_a: str, dir_b: str) -> float:
        if side_a.get("platform") == "avantis":
            cost_a = -float(side_a.get(f"{dir_a}_annual_pct", 0))
        else:
            cost_a = gain_for_direction(get_ann(side_a), dir_a)

        if side_b.get("platform") == "avantis":
            cost_b = -float(side_b.get(f"{dir_b}_annual_pct", 0))
        else:
            cost_b = gain_for_direction(get_ann(side_b), dir_b)

        return cost_a + cost_b

    s1 = net_for("short", "long")   # SHORT A + LONG B
    s2 = net_for("long",  "short")  # LONG A  + SHORT B
    best = max(s1, s2)
    is_s1 = s1 >= s2

    return {
        "strat1_net_pct":  round(s1, 3),
        "strat2_net_pct":  round(s2, 3),
        "best_net_pct":    round(best, 3),
        "best_strategy":   "short_a_long_b" if is_s1 else "long_a_short_b",
        "short_platform":  side_a.get("platform") if is_s1 else side_b.get("platform"),
        "long_platform":   side_b.get("platform") if is_s1 else side_a.get("platform"),
        "tier": "fire" if best > 10 else "good" if best > 3 else "weak" if best > 0 else "negative",
    }

# ── MONITOR ───────────────────────────────────────────────────────────────────

async def monitor_loop():
    await asyncio.sleep(10)
    while True:
        try:
            await check_alerts()
        except Exception as e:
            log.warning(f"Monitor: {e}")
        await asyncio.sleep(MONITOR_INTERVAL)

async def check_alerts():
    positions = load_positions()
    if not positions:
        return

    # Fetch données marché
    ext_markets: dict = {}
    grvt_cache:  dict = {}

    async with httpx.AsyncClient() as http:
        try:
            r = await http.get(f"{EXTENDED_BASE}/info/markets", timeout=10)
            for m in r.json().get("data", []):
                stats = m.get("marketStats", {})
                ext_markets[m["name"]] = {
                    "mark_price":   float(stats.get("markPrice", 0)),
                    "funding_rate": float(stats.get("fundingRate", 0)),
                }
        except Exception as e:
            log.warning(f"Monitor Extended: {e}")

        needed_grvt = {
            trade.get("symbol","").replace("/USD","_USDT_Perp")
            for trade in positions
            for sk in ["short","long"]
            if trade.get(sk,{}).get("platform") == "grvt"
        }
        for gsym in needed_grvt:
            try:
                r2 = await http.post(f"{GRVT_BASE}/full/v1/funding",
                    json={"instrument": gsym, "limit": 1}, timeout=8)
                e2 = r2.json()["result"][0]
                grvt_cache[gsym] = {
                    "mark_price":   float(e2.get("mark_price", 0)),
                    "funding_rate": float(e2.get("funding_rate", 0)),
                    "interval_h":   float(e2.get("funding_interval_hours", 8)),
                }
            except Exception as ex:
                log.warning(f"Monitor GRVT {gsym}: {ex}")

    alerts = []
    updated = False

    for trade in positions:
        sym  = trade.get("symbol", "?")
        s    = trade.get("short", {})
        l    = trade.get("long",  {})
        if not s or not l:
            continue

        esym = sym.replace("/USD", "-USD")
        gsym = sym.replace("/USD", "_USDT_Perp")

        def current_rate(side: dict) -> float:
            plat = side.get("platform","")
            if plat == "extended":
                return ext_markets.get(esym, {}).get("funding_rate", 0)
            if plat == "grvt":
                return grvt_cache.get(gsym, {}).get("funding_rate", 0)
            return 0

        def current_price(side: dict) -> float:
            plat = side.get("platform","")
            if plat == "extended":
                return ext_markets.get(esym, {}).get("mark_price", 0)
            if plat == "grvt":
                return grvt_cache.get(gsym, {}).get("mark_price", 0)
            return 0

        def current_ann(side: dict, direction: str) -> float:
            rate = current_rate(side)
            plat = side.get("platform","")
            ih   = grvt_cache.get(gsym, {}).get("interval_h", 8) if plat == "grvt" else 1
            ann  = annualize(rate, plat, ih)
            return gain_for_direction(ann, direction)

        short_ann = current_ann(s, "short")
        long_ann  = current_ann(l, "long")
        net_pct   = round(short_ann + long_ann, 2)
        s_plat    = s.get("platform","").upper()
        l_plat    = l.get("platform","").upper()

        # ── Alerte funding < seuil ──
        if net_pct < ALERT_LOW_PCT and not trade.get("alert_sent_10pct"):
            is_crit = net_pct < ALERT_CRIT_PCT
            emoji   = "🔴" if is_crit else "🟡"
            seuil   = str(ALERT_CRIT_PCT) if is_crit else str(ALERT_LOW_PCT)
            action  = "Ferme la position." if is_crit else "Surveille de pres."
            alerts.append(
                emoji + " FUNDING " + ("CRITIQUE" if is_crit else "BAS") + " — " + sym + "\n\n"
                + "Net actuel : " + str(net_pct) + "%/an\n"
                + "SHORT " + s_plat + " : " + str(round(short_ann, 2)) + "%/an\n"
                + "LONG  " + l_plat + " : " + str(round(long_ann,  2)) + "%/an\n\n"
                + "Sous " + seuil + "% — " + action
            )
            trade["alert_sent_10pct"] = True
            trade["alert_sent_5pct"]  = is_crit
            updated = True

        elif net_pct >= ALERT_LOW_PCT:
            if trade.get("alert_sent_10pct"):
                trade["alert_sent_10pct"] = False
                trade["alert_sent_5pct"]  = False
                updated = True

        elif net_pct < ALERT_CRIT_PCT and not trade.get("alert_sent_5pct"):
            alerts.append(
                "🔴 FUNDING CRITIQUE — " + sym + "\n\n"
                + "Net actuel : " + str(net_pct) + "%/an\n"
                + "SHORT " + s_plat + " : " + str(round(short_ann, 2)) + "%/an\n"
                + "LONG  " + l_plat + " : " + str(round(long_ann,  2)) + "%/an\n\n"
                + "Sous " + str(ALERT_CRIT_PCT) + "% — Ferme la position."
            )
            trade["alert_sent_5pct"] = True
            updated = True

        # ── Alerte liquidation ──
        for sk, direction in [("short","short"), ("long","long")]:
            side = trade.get(sk, {})
            if not side:
                continue
            price = current_price(side)
            if price == 0:
                continue
            entry    = side.get("entry_price", 0)
            leverage = side.get("leverage", 1)
            liq      = side.get("liq_price") or calc_liq_price(entry, leverage, direction)
            dist     = dist_to_liq(price, liq, direction)
            akey     = "alert_sent_liq_" + sk

            if dist < 20 and not trade.get(akey):
                emoji = "🚨" if dist < 10 else "⚠️"
                alerts.append(
                    emoji + " LIQUIDATION — " + sym + " " + direction.upper() + "\n\n"
                    + "Plateforme : " + side.get("platform","").upper() + "\n"
                    + "Entree $" + str(entry) + " | Actuel $" + str(price) + "\n"
                    + "Liquidation $" + str(liq) + " | Distance " + str(dist) + "%\n\n"
                    + ("🔴 CRITIQUE — Ajoute de la marge !" if dist < 10 else "⚠️ Ajoute de la marge.")
                )
                trade[akey] = True
                updated = True
            elif dist >= 25:
                if trade.get(akey):
                    trade[akey] = False
                    updated = True

    for msg in alerts:
        await tg_send(msg)
    if updated:
        save_positions(positions)

# ── ENDPOINTS ─────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}

@app.get("/api/platforms")
async def get_platforms():
    return {"platforms": [
        {"id": "avantis",  "name": "Avantis",  "color": "#4af",    "chain": "Base"},
        {"id": "grvt",     "name": "GRVT",     "color": "#a78bfa", "chain": "GRVT L2"},
        {"id": "extended", "name": "Extended", "color": "#f97316", "chain": "Starknet"},
    ]}

@app.get("/api/funding")
async def get_funding(platform_a: str = "avantis", platform_b: str = "grvt"):
    async with httpx.AsyncClient() as http:
        coros = {}
        if "avantis"  in (platform_a, platform_b): coros["avantis"]  = fetch_avantis_all()
        if "grvt"     in (platform_a, platform_b): coros["grvt"]     = asyncio.gather(*[fetch_grvt(p["grvt"], http) for p in PAIRS])
        if "extended" in (platform_a, platform_b): coros["extended"] = fetch_extended_all(http)
        fetched = await asyncio.gather(*coros.values(), return_exceptions=True)
        results = {k: ({} if isinstance(v, Exception) else v) for k, v in zip(coros, fetched)}

    grvt_list    = results.get("grvt", []) or []
    grvt_map     = {PAIRS[i]["symbol"]: grvt_list[i] for i in range(len(grvt_list))}
    extended_map = results.get("extended", {})
    avantis_map  = results.get("avantis",  {})

    def get_side(platform: str, pair: dict) -> dict:
        if platform == "avantis":
            return avantis_map.get(pair["symbol"]) or av_mock(pair["symbol"])
        if platform == "grvt":
            return grvt_map.get(pair["symbol"]) or ext_mock(pair["symbol"])
        if platform == "extended":
            sym = pair.get("extended")
            return (extended_map.get(sym) if sym else None) or ext_mock(pair["symbol"])
        return ext_mock(pair["symbol"])

    out = []
    for pair in PAIRS:
        if "extended" in (platform_a, platform_b) and pair["extended"] is None:
            continue
        sa = get_side(platform_a, pair)
        sb = get_side(platform_b, pair)
        out.append({
            "symbol": pair["symbol"],
            "side_a": sa, "side_b": sb,
            "platform_a": platform_a, "platform_b": platform_b,
            "opportunity": compute_opp(sa, sb),
        })

    out.sort(key=lambda x: x["opportunity"]["best_net_pct"], reverse=True)
    return {
        "timestamp":  datetime.utcnow().isoformat() + "Z",
        "platform_a": platform_a,
        "platform_b": platform_b,
        "pairs":      out,
        "sources": {
            f"{platform_a}_live": sum(1 for p in out if p["side_a"]["source"] == "live"),
            f"{platform_b}_live": sum(1 for p in out if p["side_b"]["source"] == "live"),
            "total": len(out),
        },
    }

@app.get("/api/positions")
async def get_positions():
    return {"positions": load_positions()}

@app.post("/api/positions")
async def add_position(trade: dict):
    positions = load_positions()
    trade.setdefault("created_at", datetime.utcnow().isoformat())
    trade.setdefault("alert_sent_10pct",    False)
    trade.setdefault("alert_sent_5pct",     False)
    trade.setdefault("alert_sent_liq_short",False)
    trade.setdefault("alert_sent_liq_long", False)

    for sk, direction in [("short","short"), ("long","long")]:
        side = trade.get(sk, {})
        if side and not side.get("liq_price"):
            side["liq_price"] = calc_liq_price(
                side["entry_price"], side["leverage"], direction
            )

    positions.append(trade)
    save_positions(positions)

    s = trade.get("short", {})
    l = trade.get("long",  {})

    def fmt_ann(side: dict) -> str:
        fr   = float(side.get("initial_funding_rate", 0))
        plat = side.get("platform","")
        ih   = 8.0 if plat == "grvt" else 1.0
        ann  = annualize(fr, plat, ih)
        return f"{ann:.2f}%/an"

    await tg_send(
        f"✅ Trade enregistre — {trade.get('symbol','?')}\n\n"
        f"SHORT {s.get('platform','?').upper()} | "
        f"${s.get('entry_price')} x{s.get('leverage')} | "
        f"Liq ${s.get('liq_price')} | {fmt_ann(s)}\n\n"
        f"LONG {l.get('platform','?').upper()} | "
        f"${l.get('entry_price')} x{l.get('leverage')} | "
        f"Liq ${l.get('liq_price')} | {fmt_ann(l)}"
    )
    return {"status": "ok", "trade": trade}

@app.delete("/api/positions/{pos_id}")
async def delete_position(pos_id: str):
    positions = [p for p in load_positions() if p.get("id") != pos_id]
    save_positions(positions)
    return {"status": "ok"}

@app.get("/api/positions/check")
async def force_check():
    await check_alerts()
    return {"status": "checked", "timestamp": datetime.utcnow().isoformat()}
