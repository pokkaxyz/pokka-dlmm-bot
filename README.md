# Meteora DLMM Bot

Auto liquidity provision bot for [Meteora DLMM](https://app.meteora.ag/dlmm) pools on Solana.

**One command to start earning fees:**
```bash
python3 dlmm_bot.py deploy
```

The bot checks your wallet, does a single swap if unbalanced, and deploys a ±1.4% Spot position around the current market price. After that, it monitors your position and preemptively redeploys before the price exits your range.

---

## Features

| Feature | Description |
|---------|-------------|
| **Smart Funding** | Fund with SOL, USDC, or both — bot figures out the single swap needed |
| **No Double Swap** | Never swaps twice. If you have both tokens, no swap at all |
| **Preemptive Rebalance** | Redeploys when price is within 5 bins of range edge |
| **Multi-Position** | Tracks multiple positions simultaneously |
| **Daily Fee Claim** | Auto-claims fees daily at 00:00 UTC |
| **Portfolio Reports** | Configurable interval (default: 1h), Telegram + webhook support |
| **Set & Forget** | One-time setup, then `python3 dlmm_bot.py monitor` |

---

## How It Works

### 1. Deploy

```bash
python3 dlmm_bot.py deploy
```

The bot runs a **pre-flight check**:

| Wallet State | Action |
|-------------|--------|
| SOL ✅ + USDC ✅ | Deploy directly — 0 swaps |
| SOL ✅ + USDC ❌ | Swap SOL → USDC (1 swap) |
| SOL ❌ + USDC ✅ | Swap USDC → SOL (1 swap) |
| Both insufficient | Tell you how much to deposit |

### 2. 🔮 No Double Swap

If after swapping you'd have enough for 2 positions, it still only swaps **once** and deploys one position. The leftover stays in your wallet for fees or future redeploys.

### 3. Position Management

Once deployed, a ±1.4% Spot position is created around the active bin. The bot tracks:

- **Active bin** (read from on-chain pool data, offset 48)
- **Distance to edge** of each position's range
- **Overall status** — in range, near edge, or out of range

### 4. Preemptive Rebalance

When the price approaches within **5 bins of the range edge**, the bot triggers a preemptive rebalance:

1. Withdraw ALL old positions (claiming any fees in the process)
2. Check wallet balance
3. Do **one** swap if unbalanced
4. Deploy new position around current price

This is smarter than waiting to go out of range — you never stop earning fees.

### 5. Daily Fee Claim

Every day at **00:00 UTC**, the bot checks accumulated fees and claims them by cycling positions.

### 6. Reporting

The bot sends portfolio reports automatically:

| Event | When | Example |
|-------|------|---------|
| **Scheduled** | Every N hours (default: 1) | 📊 DLMM Portfolio |
| **Deploy** | Right after first deploy | ✅ DLMM Portfolio — Deployed |
| **Rebalance** | Right after rebalance completes | 🔄 DLMM Portfolio — Rebalanced |
| **Fee Claim** | Right after daily claim | 💰 DLMM Portfolio — Fees Claimed |

**Delivery options** (configure in `.env`):

| Method | Env Var | Example |
|--------|---------|---------|
| Telegram | `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | Free, set up in minutes |
| Webhook | `REPORT_WEBHOOK_URL` | Send to Slack, Discord, WhatsApp API, or any HTTP endpoint |
| Both | Set both above | Report goes to both destinations |

Set `REPORT_INTERVAL_HOURS=0` to disable periodic reports (you'll still get deploy/rebalance/claim alerts).

### 7. Set & Forget

Once deployed, run `python3 dlmm_bot.py monitor` — it checks every hour, rebalances as needed, claims daily, and reports on your schedule. No manual intervention required.

---

## Quick Start

### Prerequisites

- Node.js 18+
- Python 3.10+
- A Solana wallet with some SOL (for rent + tx fees)

### Installation

```bash
# 1. Clone the repo
git clone https://github.com/pokkaxyz/pokka-dlmm-bot.git
cd pokka-dlmm-bot

# 2. Install Node.js dependencies
npm install @meteora-ag/dlmm @solana/web3.js bn.js

# 3. Set up Python environment
pip3 install solders solana requests

# 4. Create your wallet (or use existing one)
solana-keygen new -o wallet.json

# 5. Configure
cp .env.example .env
# Edit .env with your wallet path and RPC URL

# 6. Fund your wallet
# Send at least 0.2 SOL or ~$18 USDC to the wallet address shown in wallet.json

# 7. Deploy!
python3 dlmm_bot.py deploy
```

### Commands

```bash
python3 dlmm_bot.py deploy       # Check funding → swap if needed → deploy
python3 dlmm_bot.py status       # Show active positions and balances
python3 dlmm_bot.py claim-fees   # Manually claim fees
python3 dlmm_bot.py monitor      # Continuous monitoring (for systemd/cron)
```

---

## Strategy Details

### Position Parameters

| Parameter | Value | Why |
|-----------|-------|-----|
| **Strategy** | Spot (type 0) | Balanced liquidity, captures both buy/sell flow |
| **Width** | 70 bins (±35) | Fits within 10240-byte realloc limit |
| **Range** | ~1.4% (bin_step 4) | Tight enough for good fee capture, wide enough to avoid constant rebalances |
| **Deploy Amount** | 0.1 SOL + ~$8.65 USDC | Conservative entry size (~$17 per position) |

### Rebalance Logic

```
Active bin check → Read on-chain bin at pool offset 48 (i32 LE)
  ↓
edge_distance = min(active - min_bin, max_bin - active)
  ↓
  ≥ 6 bins from edge  →  ✅ In range, reset counter
  ≤ 5 bins from edge  →  ⚠️ Near edge, increment counter
  2nd consecutive     →  🔥 Preemptive rebalance
  Out of range        →  🚨 Immediate rebalance
```

### Pool Selection

The default pool is **SOL-USDC** — the highest-liquidity, lowest-risk DLMM pair. You can change it in `.env`:

```bash
POOL_ADDRESS=5rCf1DM8LjKTw4YqhnoLcngyZYeNnQqztScTogYHAS6
```

For higher APY (but more risk), try:
- **MET-USDC** — `5hbf9JP8k5zdrZp9pokPypFQoBse5mGCmW6nqodurGcd`
- **MET-SOL** — `AsSyvUnbfaZJPRrNh3kUuvZTeHKoMVWEoHz86f4Q5D9x`

---

## File Structure

```
pokka-dlmm-bot/
├── dlmm_bot.py          # Main bot (deploy, status, claim, monitor)
├── scripts/
│   ├── deploy_v6.js     # Node.js position deployer
│   └── withdraw.js      # Node.js position withdrawer
├── .env.example         # Configuration template
├── package.json         # Node.js dependencies
└── README.md            # This file
```

---

## Why This Bot Exists

Most DLMM tools either:
- Require you to manually calculate the right SOL/USDC split
- Don't handle rebalancing automatically
- Use fixed TP/SL instead of on-chain bin proximity

This bot solves all three: **fund with whatever you have, deploy with one command, and let preemptive rebalancing keep you earning.**

---

## License

MIT — Do what you want. No warranty, DYOR, not financial advice.

---

*Built by [pokkaxyz](https://github.com/pokkaxyz)*
