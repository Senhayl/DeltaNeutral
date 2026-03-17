# Delta Neutral Funding Scanner

Scanner de funding rates pour stratégies delta neutral sur perps décentralisés.

Compare en temps réel les taux de funding entre **Avantis** (Base), **GRVT** et **Extended** (Starknet) pour identifier les meilleures opportunités d'arbitrage delta neutral.

---

## Comment ça marche

Sur les marchés de perpétuels, un **funding rate** est versé périodiquement entre longs et shorts pour ancrer le prix du perp au spot :
- Majorité short → les shorts paient les longs
- Majorité long → les longs paient les shorts

La stratégie **delta neutral** consiste à ouvrir des positions opposées sur deux plateformes pour capturer ce différentiel sans exposition directionnelle au prix.

```
Exemple : DOGE/USD
  SHORT Extended  →  tu recois +11%/an
  LONG  GRVT      →  tu recois +12%/an
  Net              →  +23%/an sans risque prix
``

---

## Stack

| Composant | Techno |
|---|---|
| Backend | Python 3.9+ / FastAPI / httpx |
| Frontend | HTML/CSS/JS vanilla (aucune dépendance) |
| Avantis | avantis-trader-sdk (Base chain) |
| GRVT | REST API publique |
| Extended | REST API publique (Starknet) |
| Alertes | Bot Telegram |

---

## Installation

### 1. Clone et installe

```bash
git clone https://github.com/ton-username/delta-neutral-scanner.git
cd delta-neutral-scanner
pip3 install -r requirements.txt --break-system-packages
```

### 2. Configure

```bash
cp .env.example .env
```

Remplis dans `.env` :
```
TELEGRAM_TOKEN=ton_token_botfather
TELEGRAM_CHAT_ID=ton_chat_id
```

Pour le bot Telegram : `@BotFather` → `/newbot` pour le token · `@userinfobot` pour le chat_id.

### 3. Lance le serveur

```bash
# Developpement
python3 -m uvicorn server:app --reload --port 8000

# Production (arriere-plan)
nohup python3 -m uvicorn server:app --port 8000 > server.log 2>&1 &
```

### 4. Ouvre le dashboard

Double-clique sur `dashboard.html` — fonctionne en `file://`, aucun serveur web requis.

---

## Fonctionnalites

- Toggle 3 plateformes : Avantis x GRVT x Extended
- Tri automatique par APR net decroissant
- Direction claire : quelle plateforme shorter / longer
- Tiers visuels : feu > 10%/an, bon > 3%, faible > 0%, negatif
- Enregistrement de trades delta neutral (SHORT + LONG en une fiche)
- Calcul automatique des prix de liquidation
- Alertes Telegram : funding bas (10% / 5%) + liquidation imminente (20% / 10%)

---

## Convention des taux de funding

```
taux positif  →  les shorts recoivent, les longs paient
taux negatif  →  les shorts paient, les longs recoivent
```

Annualisation :
- Extended : rate (fraction/h) x 8760 x 100 = %/an
- GRVT     : rate (%/Nh) x (8760 / N) = %/an
- Avantis  : frais fixes (toujours payes, jamais recus)

---

## API

| Endpoint | Description |
|---|---|
| GET /health | Statut serveur |
| GET /api/funding?platform_a=extended&platform_b=grvt | Funding rates et opportunites |
| GET /api/positions | Positions enregistrees |
| POST /api/positions | Enregistrer un trade |
| DELETE /api/positions/{id} | Supprimer un trade |
| GET /api/positions/check | Forcer une verification alertes |

---

## Risques

- **Funding variable** : le taux peut s'effondrer en quelques heures
- **Liquidation** : avec du levier, une forte volatilite peut liquider un side. Utilise 2-3x max.
- **Basis risk** : leger ecart de prix possible entre les deux plateformes
- **Smart contract** : Extended et GRVT sont des protocoles recents

---

## License

MIT
