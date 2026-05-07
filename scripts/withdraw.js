#!/usr/bin/env node
/**
 * Meteora DLMM Withdraw — Removes all liquidity from a position and closes it.
 * Handles single-sided positions (shouldClaimAndClose=true).
 *
 * Usage: node scripts/withdraw.js <keypair_path> <position_pubkey>
 *
 * Environment variables (optional):
 *   RPC_URL          - Solana RPC (default: https://api.mainnet-beta.solana.com)
 *   POOL_ADDRESS     - Meteora DLMM pool address
 */

const { Connection, Keypair, PublicKey, ComputeBudgetProgram, TransactionMessage, VersionedTransaction } = require('@solana/web3.js');
const DLMM = require('@meteora-ag/dlmm');
const BN = require('bn.js');
const fs = require('fs');
const path = require('path');

const RPC_URL = process.env.RPC_URL || 'https://api.mainnet-beta.solana.com';
const POOL_ADDRESS = process.env.POOL_ADDRESS;
const FIXED_CU = 400000;

async function main() {
  if (!POOL_ADDRESS) {
    console.error('❌ POOL_ADDRESS not set.');
    process.exit(1);
  }

  const args = process.argv.slice(2);
  const kpPath = args[0];
  const positionPubKeyStr = args[1];

  if (!kpPath || !positionPubKeyStr) {
    console.error('❌ Usage: node scripts/withdraw.js <keypair_path> <position_pubkey>');
    process.exit(1);
  }

  const rawData = JSON.parse(fs.readFileSync(kpPath, 'utf-8'));
  const wallet = Keypair.fromSecretKey(new Uint8Array(rawData.secret_key || rawData));
  console.error(`🔑 Wallet: ${wallet.publicKey.toBase58()}`);
  console.error(`📋 Position: ${positionPubKeyStr}`);

  const conn = new Connection(RPC_URL, 'confirmed');
  const pool = await DLMM.create(conn, new PublicKey(POOL_ADDRESS));
  const positionPubKey = new PublicKey(positionPubKeyStr);

  // Check if position exists
  const posAccountInfo = await conn.getAccountInfo(positionPubKey);
  if (!posAccountInfo) {
    console.error('ℹ️ Position not found on-chain — already closed.');
    console.log(JSON.stringify({ status: 'already_closed' }));
    process.exit(0);
  }

  let txs;
  try {
    txs = await pool.removeLiquidity({
      user: wallet.publicKey,
      position: positionPubKey,
      bps: new BN(10000),  // 100%
      shouldClaimAndClose: true,
    });
  } catch (buildError) {
    console.error(`ℹ️ Could not build withdraw tx: ${buildError.message.slice(0, 200)}`);
    console.log(JSON.stringify({ status: 'already_closed' }));
    process.exit(0);
  }

  if (!Array.isArray(txs) || txs.length === 0) {
    console.error('⚠️ No transactions returned — position empty');
    process.exit(0);
  }

  console.error(`   Got ${txs.length} transaction(s)`);

  const signatures = [];
  for (let i = 0; i < txs.length; i++) {
    const legacyTx = txs[i];
    const instructions = legacyTx.instructions;

    let adjustedIxs;
    if (instructions.length > 0 &&
        instructions[0].programId &&
        instructions[0].programId.toBase58() === 'ComputeBudget111111111111111111111111111111') {
      adjustedIxs = [ComputeBudgetProgram.setComputeUnitLimit({ units: FIXED_CU }), ...instructions.slice(1)];
    } else {
      adjustedIxs = [ComputeBudgetProgram.setComputeUnitLimit({ units: FIXED_CU }), ...instructions];
    }

    const { blockhash } = await conn.getLatestBlockhash();
    const message = new TransactionMessage({
      payerKey: wallet.publicKey,
      recentBlockhash: blockhash,
      instructions: adjustedIxs,
    }).compileToV0Message();

    const vTx = new VersionedTransaction(message);
    vTx.sign([wallet]);

    console.error(`\n⏳ Sending tx ${i+1}/${txs.length}...`);
    const sig = await conn.sendRawTransaction(vTx.serialize(), {
      skipPreflight: true,
      maxRetries: 5,
    });

    console.error(`   Sig: ${sig}`);
    signatures.push(sig);

    // Wait for confirmation
    for (let j = 0; j < 60; j++) {
      await new Promise(r => setTimeout(r, 1000));
      try {
        const status = await conn.getSignatureStatus(sig);
        if (status && status.value && status.value.confirmationStatus) {
          console.error(`   Confirmed: ${status.value.confirmationStatus}`);
          break;
        }
      } catch {}
    }
  }

  console.log(JSON.stringify({ status: 'withdrawn', signatures }));
  console.error(`\n✅ WITHDRAW COMPLETE`);
}

main().catch(e => { console.error(`\n❌ ${e.message}`); process.exit(1); });
