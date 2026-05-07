#!/usr/bin/env python3
"""
Meteora DLMM Bot — Auto liquidity provision on Meteora DLMM pools.

Set once, forget, let it run. Features:
  - Smart funding: fund with SOL or USDC, bot does one swap if needed
  - Deploy ±1.4% Spot position around current price
  - Preemptive rebalance (redeploys before price exits range)
  - Periodic portfolio reports (configurable interval, configurable delivery)
  - Immediate rebalance report
  - Daily fee claim at 00:00 UTC

Usage:
  python3 dlmm_bot.py deploy          # First-time setup: fund → deploy
  python3 dlmm_bot.py status          # Show current positions
  python3 dlmm_bot.py claim-fees      # Claim fees now
  python3 dlmm_bot.py report          # Send one portfolio report
  python3 dlmm_bot.py monitor         # Continuous loop (for systemd/cron)

Environment variables (see .env.example):
  WALLET_KEYPAIR_PATH  - Path to Solana keypair JSON (required)
  RPC_URL              - Solana RPC (optional)
  POOL_ADDRESS         - DLMM pool address (optional, default: SOL-USDC)

  # Reporting — all optional
  REPORT_INTERVAL_HOURS - How often to send report (default: 1)
  REPORT_WEBHOOK_URL    - POST report JSON to this URL (optional)
  TELEGRAM_BOT_TOKEN    - For Telegram reports (optional)
  TELEGRAM_CHAT_ID      - Telegram destination (optional)
"""

import json, os, sys, time, base64, subprocess, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ── Config ───────────────────────────────────────────────────────────────
WALLET_PATH = os.environ.get("WALLET_KEYPAIR_PATH")
RPC_URL = os.environ.get("RPC_URL", "https://api.mainnet-beta.solana.com")
POOL_ADDRESS = os.environ.get("POOL_ADDRESS", "5rCf1DM8LjKTw4YqhnoLcngyZYeNnQqztScTogYHAS6")
REPORT_INTERVAL = int(os.environ.get("REPORT_INTERVAL_HOURS", "1"))
REPORT_WEBHOOK_URL = os.environ.get("REPORT_WEBHOOK_URL")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

SCRIPTS_DIR = Path(__file__).parent / "scripts"
DEPLOY_SCRIPT = SCRIPTS_DIR / "deploy_v6.js"
WITHDRAW_SCRIPT = SCRIPTS_DIR / "withdraw.js"
STATE_DIR = Path(os.environ.get("STATE_DIR", os.path.expanduser("~/.pokka-dlmm")))
STATE_FILE = STATE_DIR / "state.json"
REBALANCE_FILE = STATE_DIR / "rebalance_state.json"
POSITION_OUTPUT = STATE_DIR / "position.json"

DEFAULT_DEPLOY_SOL = 0.1
DEFAULT_DEPLOY_USDC = 8.65
MIN_SOL_FOR_FEES = 0.025
EDGE_BINS = 5

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_MINT = "So11111111111111111111111111111111111111112"

# ── Helpers ──────────────────────────────────────────────────────────────

def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

def rpc(method, params):
    req = urllib.request.Request(
        RPC_URL,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())

def get_sol_price() -> Optional[float]:
    try:
        req = urllib.request.Request(
            "https://api.jup.ag/price/v2?ids=SOL",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return float(json.loads(r.read())["data"]["SOL"]["price"])
    except:
        return None

def get_wallet_address() -> str:
    with open(WALLET_PATH) as f:
        data = json.load(f)
    secret = bytes(data.get("secret_key", data))
    from solders.keypair import Keypair
    return str(Keypair.from_bytes(secret).pubkey())

def get_balances():
    wallet = get_wallet_address()
    bal = rpc("getBalance", [wallet])
    sol = bal["result"]["value"] / 1e9
    usdc = 0
    try:
        tokens = rpc("getTokenAccountsByOwner", [
            wallet, {"mint": USDC_MINT}, {"encoding": "jsonParsed"}
        ])
        for acc in tokens.get("result", {}).get("value", []):
            usdc += float(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmountString"])
    except:
        pass
    return sol, usdc

def get_active_bin() -> Optional[int]:
    try:
        data = rpc("getAccountInfo", [POOL_ADDRESS, {"encoding": "base64"}])
        raw = base64.b64decode(data["result"]["value"]["data"][0])
        return int.from_bytes(raw[48:52], byteorder='little', signed=True)
    except:
        return None

# ── State ────────────────────────────────────────────────────────────────

def load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"positions": [], "total_fees_earned": 0, "total_compounds": 0,
            "entry_price": None, "deployed": False, "in_range": True,
            "last_report_hour": -1}

def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def load_rebalance():
    if REBALANCE_FILE.exists():
        with open(REBALANCE_FILE) as f:
            return json.load(f)
    return {"near_edge_count": 0, "last_check": None, "last_status": "in_range"}

def save_rebalance(rb):
    REBALANCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(REBALANCE_FILE, "w") as f:
        json.dump(rb, f, indent=2)

# ── Reporting ────────────────────────────────────────────────────────────

def build_report(event: str = "scheduled") -> str:
    """Build a portfolio report. event is 'scheduled', 'deploy', 'rebalance', 'claim'."""
    state = load_state()
    positions = state.get("positions", [])
    active = [p for p in positions if p.get("active", True)]
    sol_price = get_sol_price()
    sol_bal, usdc_bal = get_balances()
    active_bin = get_active_bin()

    total_sol = sum(p.get("sol_deployed", 0) for p in active)
    total_usdc = sum(p.get("usdc_deployed", 0) for p in active)
    total_value = total_sol * (sol_price or 0) + total_usdc + sol_bal * (sol_price or 0) + usdc_bal

    lines = []
    # Header
    now = datetime.now(timezone.utc).strftime("%a, %b %d · %H:%M UTC")
    if event == "rebalance":
        lines.append(f"🔄 *DLMM Portfolio — Rebalanced*\n{now}")
    elif event == "deploy":
        lines.append(f"✅ *DLMM Portfolio — Deployed*\n{now}")
    elif event == "claim":
        lines.append(f"💰 *DLMM Portfolio — Fees Claimed*\n{now}")
    else:
        lines.append(f"📊 *DLMM Portfolio*\n{now}")

    # Positions
    if active:
        lines.append(f"───\n💧 *Positions* ({len(active)} active)")
        for i, pos in enumerate(active):
            pk = pos.get("pubkey", "?")[:8]
            s = pos.get("sol_deployed", 0)
            u = pos.get("usdc_deployed", 0)
            min_b = pos.get("min_bin_id")
            max_b = pos.get("max_bin_id")

            if active_bin and min_b and max_b:
                edge = min(active_bin - min_b, max_b - active_bin)
                if min_b <= active_bin <= max_b:
                    lbl = "✅" if edge >= EDGE_BINS else f"⚠️ near edge ({edge}b)"
                else:
                    lbl = "❌ out of range"
            else:
                lbl = "—"
            lines.append(f"  • `{pk}` {s} SOL + ${u:.2f} {lbl}")
        lines.append(f"  Total: *{total_sol:.3f} SOL + ${total_usdc:.2f}*")

    fees = state.get("total_fees_earned", 0)
    if fees > 0 and sol_price:
        lines.append(f"  Fees earned: *{fees:.6f} SOL* (${fees * sol_price:.2f})")

    # Wallet
    sol_str = f"${sol_bal * (sol_price or 0):.2f}" if sol_price else ""
    lines.append(f"───\n💰 *Wallet*")
    lines.append(f"  SOL: {sol_bal:.4f} {sol_str}")
    lines.append(f"  USDC: ${usdc_bal:.2f}")
    if total_value > 0:
        lines.append(f"  Total: *${total_value:.2f}*")

    lines.append(f"\n— auto report —")
    return "\n".join(lines)

def send_report(report: str):
    """Send report to all configured destinations."""
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            import requests
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": report, "parse_mode": "Markdown"},
                timeout=10
            )
        except Exception as e:
            log(f"Telegram send error: {e}")

    if REPORT_WEBHOOK_URL:
        try:
            req = urllib.request.Request(
                REPORT_WEBHOOK_URL,
                data=json.dumps({"text": report, "timestamp": datetime.now(timezone.utc).isoformat()}).encode(),
                headers={"Content-Type": "application/json"}
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            log(f"Webhook error: {e}")

def check_and_send_scheduled_report(state):
    """Send report every REPORT_INTERVAL hours. Returns updated state."""
    last_hour = state.get("last_report_hour", -1)
    current_hour = datetime.now(timezone.utc).hour

    # Check if we crossed the interval boundary
    if last_hour == -1 or (current_hour % REPORT_INTERVAL == 0 and current_hour != last_hour):
        report = build_report("scheduled")
        send_report(report)
        state["last_report_hour"] = current_hour
        save_state(state)
    return state

# ── Jupiter Swap ─────────────────────────────────────────────────────────

def jupiter_swap(input_mint, output_mint, amount_raw) -> bool:
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction
    from solana.rpc.api import Client
    from solana.rpc.types import TxOpts
    import requests

    with open(WALLET_PATH) as f:
        key_data = json.load(f)
    secret = bytes(key_data.get("secret_key", key_data))
    wallet_kp = Keypair.from_bytes(secret)

    r = requests.get(
        "https://api.jup.ag/swap/v1/quote",
        params={"inputMint": input_mint, "outputMint": output_mint,
                "amount": amount_raw, "slippageBps": 100, "dynamicSlippage": True},
        timeout=15
    )
    quote = r.json()

    r = requests.post(
        "https://api.jup.ag/swap/v1/swap",
        json={"quoteResponse": quote, "userPublicKey": str(wallet_kp.pubkey()),
              "wrapAndUnwrapSol": True, "dynamicComputeUnitLimit": True,
              "prioritizationFeeLamports": 1000},
        timeout=30
    )
    tx_bytes = base64.b64decode(r.json()["swapTransaction"])
    tx = VersionedTransaction.from_bytes(tx_bytes)
    signed_tx = VersionedTransaction(tx.message, [wallet_kp])

    client = Client(RPC_URL)
    opts = TxOpts(skip_preflight=True, max_retries=5, preflight_commitment="confirmed")
    client.send_raw_transaction(bytes(signed_tx), opts)
    log("Swap sent. Waiting 5s...")
    time.sleep(5)
    return True

# ── Pre-flight Funding Check ─────────────────────────────────────────────

def check_funding(target_sol=0.1, target_usdc=8.65):
    """Returns (can_deploy, message, did_swap)."""
    sol, usdc = get_balances()
    sol_price = get_sol_price() or 86.85
    log(f"Balances: {sol:.4f} SOL + ${usdc:.2f} USDC")

    total_value = sol * sol_price + usdc
    needed = target_sol * sol_price + target_usdc

    if total_value < needed * 0.5:
        return False, (f"Insufficient funds (${total_value:.2f} of ~${needed:.2f} needed).\n"
                       f"Deposit at least {target_sol:.2f} SOL or ~${needed:.2f} USDC."), False

    # Both enough
    if sol >= target_sol + MIN_SOL_FOR_FEES and usdc >= target_usdc:
        return True, f"Sufficient: {sol:.4f} SOL + ${usdc:.2f} USDC", False

    # Has SOL, needs USDC
    needed_sol_for_swap = (target_usdc / sol_price) + MIN_SOL_FOR_FEES
    if sol >= target_sol + needed_sol_for_swap:
        swap_amt = int(target_usdc / sol_price * 1e9)
        log(f"Swapping {swap_amt/1e9:.4f} SOL → USDC...")
        ok = jupiter_swap(SOL_MINT, USDC_MINT, swap_amt)
        if ok:
            return True, f"Swapped {swap_amt/1e9:.4f} SOL → USDC ✓", True
        return False, "Swap failed", False

    # Has USDC, needs SOL
    needed_usdc = (target_sol + MIN_SOL_FOR_FEES) * sol_price
    if usdc >= target_usdc + needed_usdc:
        swap_amt = int(needed_usdc * 1e6)
        log(f"Swapping ${swap_amt/1e6:.2f} USDC → SOL...")
        ok = jupiter_swap(USDC_MINT, SOL_MINT, swap_amt)
        if ok:
            return True, f"Swapped ${swap_amt/1e6:.2f} USDC → SOL ✓", True
        return False, "Swap failed", False

    return False, (f"Insufficient. Have {sol:.4f} SOL + ${usdc:.2f} USDC.\n"
                   f"Need ~{target_sol:.2f} SOL + ${target_usdc:.2f} USDC"), False

# ── Deploy / Withdraw ────────────────────────────────────────────────────

def deploy(sol_amount=0.1, usdc_amount=8.65) -> Optional[dict]:
    sol_lamports = int(sol_amount * 1e9)
    usdc_raw = int(usdc_amount * 1e6)
    log(f"Deploying {sol_amount} SOL + ${usdc_amount} USDC...")

    result = subprocess.run(
        ["node", str(DEPLOY_SCRIPT), WALLET_PATH, str(sol_lamports), str(usdc_raw)],
        capture_output=True, text=True, timeout=120
    )
    for line in result.stderr.strip().split("\n"):
        if line.strip():
            log(f"  {line.strip()}")
    if result.returncode != 0:
        return None

    for line in reversed(result.stdout.strip().split("\n")):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except:
                continue
    return None

def withdraw_position(pubkey: str) -> bool:
    log(f"Withdrawing {pubkey[:8]}...")
    result = subprocess.run(
        ["node", str(WITHDRAW_SCRIPT), WALLET_PATH, pubkey],
        capture_output=True, text=True, timeout=180
    )
    for line in result.stderr.strip().split("\n"):
        if line.strip():
            log(f"  {line.strip()}")
    return result.returncode == 0

# ── Fee Claim ────────────────────────────────────────────────────────────

def claim_fees(send_report_after=True):
    """Withdraw all positions and redeploy to claim accumulated fees."""
    state = load_state()
    positions = state.get("positions", [])
    active = [p for p in positions if p.get("active", True)]

    if not active:
        log("No positions to claim")
        return

    log(f"Claiming fees from {len(active)} position(s)...")

    # Withdraw all
    for pos in active:
        pk = pos.get("pubkey")
        if pk:
            withdraw_position(pk)

    # Clear state positions
    state["positions"] = []
    state["total_fees_earned"] = 0
    save_state(state)

    # Redeploy around current price
    sol_bal, usdc_bal = get_balances()
    deploy_sol = min(DEFAULT_DEPLOY_SOL, sol_bal - MIN_SOL_FOR_FEES)
    deploy_usdc = min(DEFAULT_DEPLOY_USDC, usdc_bal)

    if deploy_sol > 0 and deploy_usdc > 0:
        result = deploy(deploy_sol, deploy_usdc)
        if result:
            sol_price = get_sol_price()
            state["positions"] = [{
                "pubkey": result["positionPubKey"],
                "min_bin_id": result["minBinId"],
                "max_bin_id": result["maxBinId"],
                "sol_deployed": deploy_sol,
                "usdc_deployed": deploy_usdc,
                "active": True,
            }]
            state["entry_price"] = result.get("solPrice") or state.get("entry_price")
            state["deployed"] = True
            state["in_range"] = True
            save_state(state)
            log(f"Redeployed: {result['positionPubKey'][:8]}...")

    if send_report_after:
        report = build_report("claim")
        send_report(report)

# ── Rebalance ────────────────────────────────────────────────────────────

def execute_rebalance(state):
    """Withdraw all, swap to balanced, redeploy. Sends report after."""
    positions = state.get("positions", [])
    active = [p for p in positions if p.get("active", True)]

    log(f"Rebalancing {len(active)} position(s)...")

    # Withdraw
    for pos in active:
        pk = pos.get("pubkey")
        if pk:
            withdraw_position(pk)

    # Get fresh balances
    sol_bal, usdc_bal = get_balances()
    sol_price = get_sol_price() or 86.85

    # Single swap if needed (check funding defaults)
    deploy_sol = DEFAULT_DEPLOY_SOL
    deploy_usdc = DEFAULT_DEPLOY_USDC

    if sol_bal < deploy_sol + MIN_SOL_FOR_FEES and usdc_bal > deploy_usdc:
        # Swap USDC→SOL
        needed = (deploy_sol + MIN_SOL_FOR_FEES - sol_bal) * sol_price
        swap_amt = min(int(needed * 1e6), int(usdc_bal * 1e6))
        if swap_amt > 0:
            log(f"Swapping ${swap_amt/1e6:.2f} USDC → SOL...")
            jupiter_swap(USDC_MINT, SOL_MINT, swap_amt)
            sol_bal, usdc_bal = get_balances()

    elif usdc_bal < deploy_usdc and sol_bal > deploy_sol + MIN_SOL_FOR_FEES:
        # Swap SOL→USDC
        needed = (deploy_usdc - usdc_bal) / sol_price
        swap_amt = min(int(needed * 1e9), int((sol_bal - deploy_sol - MIN_SOL_FOR_FEES) * 1e9))
        if swap_amt > 0:
            log(f"Swapping {swap_amt/1e9:.4f} SOL → USDC...")
            jupiter_swap(SOL_MINT, USDC_MINT, swap_amt)
            sol_bal, usdc_bal = get_balances()

    # Deploy
    actual_sol = min(deploy_sol, sol_bal - MIN_SOL_FOR_FEES)
    actual_usdc = min(deploy_usdc, usdc_bal)
    if actual_sol <= 0 or actual_usdc <= 0:
        log("⚠️ Not enough funds after rebalance swap")
        return

    result = deploy(actual_sol, actual_usdc)
    if not result:
        log("❌ Rebalance deploy failed")
        return

    # Update state
    sol_price = get_sol_price()
    state["positions"] = [{
        "pubkey": result["positionPubKey"],
        "min_bin_id": result["minBinId"],
        "max_bin_id": result["maxBinId"],
        "sol_deployed": actual_sol,
        "usdc_deployed": actual_usdc,
        "active": True,
    }]
    state["entry_price"] = result.get("solPrice") or state.get("entry_price")
    state["in_range"] = True
    state["deployed"] = True
    state["total_fees_earned"] = 0
    save_state(state)

    # Reset rebalance counter
    save_rebalance({"near_edge_count": 0, "last_check": datetime.now(timezone.utc).isoformat(),
                    "last_status": "in_range"})

    # Send report
    report = build_report("rebalance")
    send_report(report)
    log(f"✅ Rebalance complete: {result['positionPubKey'][:8]}...")

# ── Monitor ──────────────────────────────────────────────────────────────

def monitor_loop():
    """Main loop: check positions, rebalance if needed, send reports."""
    log(f"Monitor started (report every {REPORT_INTERVAL}h)")
    state = load_state()

    while True:
        now = datetime.now(timezone.utc)

        # 1. Scheduled report
        state = check_and_send_scheduled_report(state)

        # 2. Daily fee claim at 00:00 UTC
        if now.hour == 0 and now.minute < 5:
            log("⏰ Daily fee claim window")
            claim_fees()

        # 3. Position check & rebalance
        positions = state.get("positions", [])
        active = [p for p in positions if p.get("active", True)]

        if active:
            active_bin = get_active_bin()
            rebal = load_rebalance()
            any_oof = False
            any_near = False

            for pos in active:
                min_b = pos.get("min_bin_id")
                max_b = pos.get("max_bin_id")
                if not min_b or not max_b or active_bin is None:
                    continue
                if active_bin < min_b or active_bin > max_b:
                    any_oof = True
                    break
                edge = min(active_bin - min_b, max_b - active_bin)
                if edge <= EDGE_BINS:
                    any_near = True

            if any_oof:
                log("❌ Out of range — immediate rebalance")
                execute_rebalance(state)
            elif any_near:
                count = rebal.get("near_edge_count", 0) + 1
                if count >= 2:
                    log(f"🔥 Preemptive rebalance (near edge x{count})")
                    execute_rebalance(state)
                else:
                    rebal["near_edge_count"] = count
                    rebal["last_check"] = now.isoformat()
                    rebal["last_status"] = "near_edge"
                    save_rebalance(rebal)
                    log(f"⚠️ Near edge ({count}/2)")
            else:
                # In range — reset
                if rebal.get("near_edge_count", 0) > 0:
                    rebal["near_edge_count"] = 0
                    rebal["last_status"] = "in_range"
                    save_rebalance(rebal)

        # Update in_range flag in state
        state["in_range"] = not any_oof
        save_state(state)

        time.sleep(3600)  # Check every hour

# ── Commands ─────────────────────────────────────────────────────────────

def cmd_deploy():
    state = load_state()
    ok, msg, _ = check_funding()
    log(msg)

    if not ok:
        send_report(f"❌ *Deploy*\n{msg}")
        return

    sol_bal, usdc_bal = get_balances()
    deploy_sol = min(DEFAULT_DEPLOY_SOL, sol_bal - MIN_SOL_FOR_FEES)
    deploy_usdc = min(DEFAULT_DEPLOY_USDC, usdc_bal)
    if deploy_sol <= 0 or deploy_usdc <= 0:
        log("Not enough funds")
        return

    result = deploy(deploy_sol, deploy_usdc)
    if not result:
        send_report("❌ *Deploy*\nScript error.")
        return

    sol_price = get_sol_price()
    state["positions"] = [{
        "pubkey": result["positionPubKey"],
        "min_bin_id": result["minBinId"],
        "max_bin_id": result["maxBinId"],
        "sol_deployed": deploy_sol,
        "usdc_deployed": deploy_usdc,
        "active": True,
    }]
    state["entry_price"] = result.get("solPrice") or sol_price
    state["deployed"] = True
    state["in_range"] = True
    state["last_report_hour"] = -1
    save_state(state)

    report = build_report("deploy")
    send_report(report)
    log(f"✅ Deployed: {result['positionPubKey'][:8]}...")

def cmd_status():
    state = load_state()
    positions = state.get("positions", [])
    active = [p for p in positions if p.get("active", True)]
    sol_price = get_sol_price()
    sol_bal, usdc_bal = get_balances()
    active_bin = get_active_bin()

    print(f"\n📊 DLMM Portfolio")
    print(f"{'─'*55}")
    print(f"Pool: {POOL_ADDRESS[:12]}... | SOL: ${sol_price:.2f}" if sol_price else "")

    if active:
        print(f"Positions: {len(active)} active")
        for i, pos in enumerate(active):
            pk = pos.get("pubkey","?")[:8]
            s = pos.get("sol_deployed",0)
            u = pos.get("usdc_deployed",0)
            min_b = pos.get("min_bin_id")
            max_b = pos.get("max_bin_id")
            if active_bin and min_b and max_b:
                edge = min(active_bin - min_b, max_b - active_bin)
                status = "✅" if edge >= EDGE_BINS else f"⚠️ {edge}b edge"
            else:
                status = "—"
            print(f"  #{i+1} {pk} | {s} SOL + ${u:.2f} | {status}")
    else:
        print("No active positions")

    fees = state.get("total_fees_earned", 0)
    if fees > 0 and sol_price:
        print(f"Fees: {fees:.6f} SOL (${fees * sol_price:.2f})")
    print(f"Wallet: {sol_bal:.4f} SOL + ${usdc_bal:.2f} USDC")
    print(f"Interval: {REPORT_INTERVAL}h | Telegram: {'✓' if TELEGRAM_BOT_TOKEN else '—'} | Webhook: {'✓' if REPORT_WEBHOOK_URL else '—'}")

def cmd_report():
    report = build_report("scheduled")
    send_report(report)
    log("Report sent")

def cmd_claim():
    claim_fees(send_report_after=True)

def cmd_monitor():
    # Send initial report
    report = build_report("scheduled")
    send_report(report)
    monitor_loop()

# ── Entry ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    if not WALLET_PATH or not os.path.exists(WALLET_PATH):
        print("❌ WALLET_KEYPAIR_PATH not set or file not found")
        print("   Set in .env: WALLET_KEYPAIR_PATH=/path/to/wallet.json")
        sys.exit(1)

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    commands = {"deploy": cmd_deploy, "status": cmd_status,
                "report": cmd_report, "claim-fees": cmd_claim,
                "monitor": cmd_monitor}
    fn = commands.get(cmd)
    if fn:
        fn()
    else:
        print(f"Unknown: {cmd}")
        print("Usage: python3 dlmm_bot.py [deploy|status|report|claim-fees|monitor]")
