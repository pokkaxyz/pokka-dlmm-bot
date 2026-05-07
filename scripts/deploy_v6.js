#!/usr/bin/env node
/**
 * Meteora DLMM Deploy — Creates a ±1.4% Spot liquidity position on Meteora.
 *
 * Uses initializePositionAndAddLiquidityByStrategy with skipPreflight=true
 * to bypass CU estimation failures in the SDK.
 *
 * Usage: node scripts/deploy_v6.js <keypair_path> [sol_lamports] [usdc_raw]
 *
 * Environment variables (optional):
 *   RPC_URL          - Solana RPC (default: https://api.mainnet-beta.solana.com)
 *   POOL_ADDRESS     - Meteora DLMM pool address
 */

const { Connection, Keypair, PublicKey, LAMPORTS_PER_SOL } = require('@solana/web3.js');
const DLMM = require('@meteora-ag/dlmm');
const BN = require('bn.js');
const fs = require('fs');
const path = require('path');

const RPC_URL = process.env.RPC_URL || 'https://api.mainnet-beta.solana.com';
const POOL_ADDRESS = process.env.POOL_ADDRESS;

async function getSolPrice() {
  try {
    const https = require('https');
    return new Promise((resolve) => {
      https.get('https://api.jup.ag/price/v2?ids=SOL', (res) => {
        let data = '';
        res.on('data', (chunk) => data += chunk);
        res.on('end', () => {
          try { resolve(parseFloat(JSON.parse(data).data.SOL.price)); }
          catch { resolve(null); }
        });
      }).on('error', () => resolve(null));
    });
  } catch { return null; }
}

async function main() {
  if (!POOL_ADDRESS) {
    console.error('❌ POOL_ADDRESS not set. Export it or set in .env');
    process.exit(1);
  }

  const args = process.argv.slice(2);
  const kpPath = args[0];
  if (!kpPath) {
    console.error('❌ Usage: node scripts/deploy_v6.js <keypair_path> [sol_lamports] [usdc_raw]');
    process.exit(1);
  }

  const rawData = JSON.parse(fs.readFileSync(kpPath, 'utf-8'));
  const wallet = Keypair.fromSecretKey(new Uint8Array(rawData.secret_key || rawData));

  const solAmtArg = args[1] ? parseInt(args[1]) : 100000000;   // 0.1 SOL default
  const usdcAmtArg = args[2] ? parseInt(args[2]) : 8685000;     // ~8.685 USDC default

  console.error(`🔑 Wallet: ${wallet.publicKey.toBase58()}`);

  const conn = new Connection(RPC_URL, 'confirmed');
  const pool = await DLMM.create(conn, new PublicKey(POOL_ADDRESS));
  const activeId = pool.lbPair.activeId;
  const binStep = pool.lbPair.binStep;

  // ±35 bins = 70 total, ~1.4% range — fits within realloc limit
  const numBinsEachSide = 35;
  const minBinId = activeId - numBinsEachSide;
  const maxBinId = activeId + numBinsEachSide - 1;

  console.error(`📊 Active bin: ${activeId} | Bin step: ${binStep}`);
  console.error(`   Range: bins ${minBinId} to ${maxBinId} (${maxBinId - minBinId + 1} bins)`);
  console.error(`   Amounts: ${solAmtArg/1e9} SOL + ${usdcAmtArg/1e6} USDC`);

  const posKp = Keypair.generate();
  console.error(`   Position: ${posKp.publicKey.toBase58()}`);

  try {
    console.error(`\n⏳ Building transaction...`);

    const strategy = { minBinId, maxBinId, strategyType: 0 };
    const tx = await pool.initializePositionAndAddLiquidityByStrategy({
      positionPubKey: posKp.publicKey,
      totalXAmount: new BN(solAmtArg),
      totalYAmount: new BN(usdcAmtArg),
      strategy,
      user: wallet.publicKey,
      slippage: 0.5,
    });

    console.error(`   TX built: ${tx.instructions.length} instructions`);

    tx.partialSign(wallet);
    tx.partialSign(posKp);

    console.error(`\n⏳ Sending (skipPreflight=true)...`);
    const sig = await conn.sendRawTransaction(tx.serialize(), {
      skipPreflight: true,
      maxRetries: 5,
    });

    console.error(`⏳ Waiting for confirmation (60s)...`);
    let confirmed = false;
    for (let i = 0; i < 60; i++) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const status = await conn.getSignatureStatus(sig);
        if (status && status.value && status.value.confirmationStatus) {
          confirmed = true;
          console.error(`   Confirmed: ${status.value.confirmationStatus}`);
          break;
        }
      } catch {}
    }

    if (!confirmed) {
      console.error(`⚠️  TX sent, unconfirmed. Check: https://solscan.io/tx/${sig}`);
    }

    // Output JSON with position details to stdout
    const solPrice = await getSolPrice();
    const result = {
      signature: sig,
      positionPubKey: posKp.publicKey.toBase58(),
      pool: POOL_ADDRESS,
      minBinId, maxBinId, activeId,
      solAmount: solAmtArg / 1e9,
      usdcAmount: usdcAmtArg / 1e6,
      solPrice,
      timestamp: new Date().toISOString(),
    };
    console.log(JSON.stringify(result));

    console.error(`\n✅ DEPLOYED!`);
    console.error(`   Sig: ${sig}`);
    console.error(`   Position: ${posKp.publicKey.toBase58()}`);

  } catch (error) {
    console.error(`\n❌ Error: ${error.message}`);
    if (error.logs) {
      error.logs.forEach(l => console.error(`   ${l}`));
    }
    process.exit(1);
  }
}

main().catch(e => { console.error(`Fatal: ${e.message}`); process.exit(1); });
