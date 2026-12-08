"""
decoder.py
Parses and decodes raw Solana transactions on-chain.

Key features:
  - Takes a transaction signature and fetches the parsed JSON from Helius.
  - Examines pre and post token balances to determine what was bought/sold.
  - Extracts the main signer (the whale).
  - Normalizes amounts based on token decimals.

Credentials loaded from .env:
  SOLANA_RPC_URL
"""

import os
import time
import logging
import asyncio
import random
from dotenv import load_dotenv

try:
    from solana.rpc.async_api import AsyncClient
    from solders.signature import Signature
    SOLANA_INSTALLED = True
except ImportError:
    AsyncClient = None
    Signature = None
    SOLANA_INSTALLED = False

load_dotenv()
log = logging.getLogger("WhaleDecoder")

RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")

from connection_pool import get_rpc_client, create_fallback_rpc_client, get_client, RPC_BUDGET

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MAX_SUPPORTED_TX_VERSION = 1


async def _fetch_tx_raw_json_rpc(rpc_url: str, signature_str: str) -> dict | None:
    """
    Direct JSON-RPC getTransaction call with maxSupportedTransactionVersion=1.
    Used as a resilient fallback when solders fails to deserialize v1 transactions
    on older solana-py/solders installations.
    """
    try:
        client = await get_client()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransaction",
            "params": [
                signature_str,
                {
                    "encoding": "jsonParsed",
                    "commitment": "confirmed",
                    "maxSupportedTransactionVersion": MAX_SUPPORTED_TX_VERSION,
                },
            ],
        }
        resp = await client.post(rpc_url, json=payload, timeout=10.0)
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict) and body.get("result"):
                return body["result"]
    except Exception as e:
        log.debug(f"Raw HTTP getTransaction fallback error for {signature_str[:10]}: {e}")
    return None

# ---------------------------------------------------------------------------
# Decode Metrics (exposed via web_server /api/stats)
# ---------------------------------------------------------------------------
_decode_stats = {
    "total_attempts": 0,
    "success": 0,
    "failed_after_retries": 0,
    "fallback_success": 0,
    "fallback_attempts": 0,
}

def get_decode_stats() -> dict:
    """Return a copy of decode metrics for dashboard display."""
    return dict(_decode_stats)

# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------
MAX_RETRIES = 10
INITIAL_SLEEP = 1.5       # seconds before first RPC attempt (WSS→RPC indexing gap)
BASE_BACKOFF = 1.5        # exponential base
MAX_SINGLE_WAIT = 30.0    # cap per-retry wait
JITTER_RANGE = 0.5        # ±0.5s random jitter

async def decode_transaction(signature_str: str, whale_wallet: str):
    """
    Fetches the transaction and parses token balances to determine
    what the whale bought and sold.
    """
    log.info(f"Decoding TX: {signature_str}")
    _decode_stats["total_attempts"] += 1
    received_at = time.time()
    try:
        sig = Signature.from_string(signature_str) if Signature and hasattr(Signature, "from_string") else signature_str
        
        # Initial delay — WSS delivers notifications faster than RPC indexes them
        await asyncio.sleep(INITIAL_SLEEP)
        
        # Retry loop with exponential backoff + jitter
        response = None
        raw_json_tx = None
        rpc_client = await get_rpc_client()
        primary_rpc_url = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com").strip()
        for attempt in range(MAX_RETRIES):
            try:
                await RPC_BUDGET.acquire(priority="high")
                response = await rpc_client.get_transaction(
                    sig, 
                    commitment="confirmed",
                    max_supported_transaction_version=MAX_SUPPORTED_TX_VERSION
                )
                if response and response.value:
                    break
            except Exception as rpc_e:
                err_str = str(rpc_e)
                log.debug(f"RPC error on {signature_str[:10]}: {err_str}")
                # If solders fails to deserialize a v1/versioned payload, fall back to direct jsonParsed RPC
                if any(k in err_str for k in ("SerdeJSONError", "UnsupportedTransactionVersion", "version", "invalid value", "expected")):
                    raw_json_tx = await _fetch_tx_raw_json_rpc(primary_rpc_url, signature_str)
                    if raw_json_tx:
                        break
                RPC_BUDGET.observe_error()

            # Exponential backoff: 1.5, 2.25, 3.375, 5.06, 7.59, 11.4, 17.1, 25.6, 30, 30
            delay = min(BASE_BACKOFF ** (attempt + 1), MAX_SINGLE_WAIT)
            delay += random.uniform(-JITTER_RANGE, JITTER_RANGE)
            delay = max(0.5, delay)
            log.warning(f"TX {signature_str[:10]}... not ready. Retry {attempt+1}/{MAX_RETRIES} in {delay:.1f}s")
            await asyncio.sleep(delay)

        # Fallback: try the free public Solana RPC as a last resort
        if (not response or not response.value) and not raw_json_tx:
            log.info(f"Primary RPC exhausted for {signature_str[:10]}. Trying public fallback...")
            _decode_stats["fallback_attempts"] += 1
            fallback_client = None
            try:
                fallback_client = await create_fallback_rpc_client()
                await asyncio.sleep(2.0)  # brief pause before fallback
                response = await fallback_client.get_transaction(
                    sig,
                    commitment="confirmed",
                    max_supported_transaction_version=MAX_SUPPORTED_TX_VERSION
                )
                if response and response.value:
                    log.info(f"Fallback RPC succeeded for {signature_str[:10]}")
                    _decode_stats["fallback_success"] += 1
            except Exception as fb_e:
                log.debug(f"Fallback RPC error for {signature_str[:10]}: {fb_e}")
                raw_json_tx = await _fetch_tx_raw_json_rpc("https://api.mainnet-beta.solana.com", signature_str)
                if raw_json_tx:
                    log.info(f"Fallback HTTP JSON-RPC succeeded for {signature_str[:10]}")
                    _decode_stats["fallback_success"] += 1
            finally:
                if fallback_client:
                    try:
                        await fallback_client.close()
                    except Exception:
                        pass

        if (not response or not response.value) and not raw_json_tx:
            _decode_stats["failed_after_retries"] += 1
            log.warning(f"TX {signature_str} failed after {MAX_RETRIES} retries + fallback.")
            return None
        
        _decode_stats["success"] += 1
        decoded_at = time.time()

        changes = {} # mint -> delta amount

        if raw_json_tx is not None:
            meta = raw_json_tx.get("meta") or {}
            raw_block_time = raw_json_tx.get("blockTime")
            try:
                block_time = float(raw_block_time) if raw_block_time is not None else None
            except (TypeError, ValueError):
                block_time = None

            if meta.get("err") is not None:
                log.info(f"Transaction {signature_str} failed. Ignoring.")
                return None

            def _process_raw_balances(balances, is_post=False):
                for b in balances or []:
                    if b.get("owner") == whale_wallet:
                        mint = str(b.get("mint") or "")
                        ui_tok = b.get("uiTokenAmount") or {}
                        raw_val = ui_tok.get("uiAmount") if ui_tok.get("uiAmount") is not None else ui_tok.get("uiAmountString")
                        try:
                            amount = float(raw_val or 0.0)
                        except (TypeError, ValueError):
                            amount = 0.0
                        if mint:
                            changes[mint] = changes.get(mint, 0.0) + (amount if is_post else -amount)

            _process_raw_balances(meta.get("preTokenBalances"), is_post=False)
            _process_raw_balances(meta.get("postTokenBalances"), is_post=True)

            msg = (raw_json_tx.get("transaction") or {}).get("message") or {}
            account_keys = msg.get("accountKeys") or []
            whale_index = -1
            is_signer = False
            for i, ak in enumerate(account_keys):
                key_str = ak.get("pubkey") if isinstance(ak, dict) else str(ak)
                if key_str == whale_wallet:
                    whale_index = i
                    if isinstance(ak, dict) and ak.get("signer"):
                        is_signer = True
                    break
            if not is_signer and whale_index != -1:
                hdr = msg.get("header") or {}
                num_sigs = hdr.get("numRequiredSignatures")
                if isinstance(num_sigs, int) and whale_index < num_sigs:
                    is_signer = True

            if whale_index == -1 or not is_signer:
                log.info(
                    f"Provenance check failed: {whale_wallet[:8]} was not an authorized signer on TX {signature_str[:10]}. "
                    "Unsolicited airdrop, third-party router injection, or passive transfer. Ignoring."
                )
                return None

            pre_sol_bals = meta.get("preBalances") or []
            post_sol_bals = meta.get("postBalances") or []
            if whale_index < len(pre_sol_bals) and whale_index < len(post_sol_bals):
                sol_delta = (post_sol_bals[whale_index] - pre_sol_bals[whale_index]) / 1_000_000_000
                if abs(sol_delta) > 0.001:
                    changes[SOL_MINT] = changes.get(SOL_MINT, 0.0) + sol_delta
        else:
            tx = response.value.transaction
            meta = tx.meta
            raw_block_time = getattr(response.value, "block_time", None)
            if raw_block_time is None and isinstance(response.value, dict):
                raw_block_time = response.value.get("blockTime") or response.value.get("block_time")
            try:
                block_time = float(raw_block_time) if raw_block_time is not None else None
            except (TypeError, ValueError):
                block_time = None
            
            if meta.err is not None:
                log.info(f"Transaction {signature_str} failed. Ignoring.")
                return None
                
            pre_balances = meta.pre_token_balances
            post_balances = meta.post_token_balances
            
            # Helper to process token balances for our whale wallets
            def process_balances(balances, is_post=False):
                for b in balances or []:
                    owner = str(b.owner)
                    if owner == whale_wallet:
                        mint = str(b.mint)
                        ui_tok = b.ui_token_amount
                        raw_val = ui_tok.ui_amount if getattr(ui_tok, "ui_amount", None) is not None else getattr(ui_tok, "ui_amount_string", None)
                        try:
                            amount = float(raw_val or 0.0)
                        except (TypeError, ValueError):
                            amount = 0.0
                        if mint not in changes:
                            changes[mint] = 0.0
                        changes[mint] += amount if is_post else -amount
                        
            process_balances(pre_balances, is_post=False)
            process_balances(post_balances, is_post=True)
            
            # Extract native SOL changes and verify signer provenance for the whale
            try:
                msg = getattr(tx.transaction, "message", None)
                account_keys = getattr(msg, "account_keys", []) if msg else []
                whale_index = -1
                for i, key in enumerate(account_keys):
                    key_str = str(key.pubkey) if hasattr(key, 'pubkey') else str(key)
                    if key_str == whale_wallet:
                        whale_index = i
                        break
                
                # Signer Provenance Check (FOMO Radar defense against third-party router injection/airdrops)
                is_signer = False
                if msg is not None and whale_index != -1:
                    if hasattr(msg, "is_signer"):
                        try:
                            is_signer = bool(msg.is_signer(whale_index))
                        except Exception:
                            pass
                    if not is_signer and hasattr(msg, "header"):
                        hdr = getattr(msg, "header", None)
                        num_sigs = getattr(hdr, "num_required_signatures", None)
                        if isinstance(num_sigs, int) and whale_index < num_sigs:
                            is_signer = True
                    elif not is_signer and isinstance(msg, dict):
                        hdr = msg.get("header", {})
                        num_sigs = hdr.get("numRequiredSignatures", None) if isinstance(hdr, dict) else getattr(hdr, "num_required_signatures", None)
                        if isinstance(num_sigs, int) and whale_index < num_sigs:
                            is_signer = True
                    elif not is_signer and hasattr(account_keys[whale_index], 'signer'):
                        is_signer = bool(getattr(account_keys[whale_index], 'signer', False))

                if whale_index == -1 or not is_signer:
                    log.info(
                        f"Provenance check failed: {whale_wallet[:8]} was not an authorized signer on TX {signature_str[:10]}. "
                        "Unsolicited airdrop, third-party router injection, or passive transfer. Ignoring."
                    )
                    return None
                        
                if whale_index != -1 and meta.pre_balances and meta.post_balances:
                    pre_sol = meta.pre_balances[whale_index] / 1_000_000_000
                    post_sol = meta.post_balances[whale_index] / 1_000_000_000
                    sol_delta = post_sol - pre_sol
                    
                    # If the delta is significant (>0.001 SOL), it was likely a swap. 
                    # This ignores tiny SOL balance changes from paying network fees (~0.000005).
                    if abs(sol_delta) > 0.001:
                        if SOL_MINT not in changes:
                            changes[SOL_MINT] = 0.0
                        changes[SOL_MINT] += sol_delta
            except Exception as e:
                log.warning(f"Failed to parse native SOL balances / provenance for {signature_str}: {e}")
        
        # Identify bought and sold tokens
        bought = []
        sold = []
        for mint, delta in changes.items():
            if delta > 0.000001:  # Bought (balance increased)
                bought.append({"mint": mint, "amount": delta})
            elif delta < -0.000001: # Sold (balance decreased)
                sold.append({"mint": mint, "amount": abs(delta)})
                
        # BOTH legs are required. A balance increase on its own is not evidence the whale
        # bought anything — it is equally consistent with an airdrop, a transfer in from
        # another wallet they control, an LP receipt, or a reward claim.
        #
        # This was briefly relaxed to `if bought:` with a synthetic zero-amount SOL sell
        # appended when no sell leg existed. That turns every inbound token into a copy-trade
        # signal, which (a) is the standard way to bait copy-trading bots — dust a tracked
        # wallet with a token you control and the bot buys it — and (b) contaminates the
        # dataset with entries the whale never paid for, which is fatal while the whole point
        # of the current run is to measure whether following these whales has an edge.
        #
        # Genuine swaps always produce a sell leg: paying in SOL registers as a negative
        # SOL_MINT delta above the 0.001 threshold, and paying in any SPL token registers
        # directly. The only buys this misses are ones costing under ~0.001 SOL.
        if bought and sold:
            signal_age = round(decoded_at - block_time, 3) if block_time and decoded_at >= block_time else None
            decode_latency = round(decoded_at - received_at, 3)
            log.info(
                f"Whale Swap Detected! Bought: {bought} | Sold: {sold} "
                f"(decode={decode_latency:.2f}s, chain_age={f'{signal_age:.2f}s' if signal_age is not None else 'n/a'})"
            )
            return {
                "signature": signature_str,
                "bought": bought,
                "sold": sold,
                "wallet": whale_wallet,
                "block_time": block_time,
                "received_at": received_at,
                "decoded_at": decoded_at,
                "signal_age_seconds": signal_age,
                "decode_latency_seconds": decode_latency,
            }
        elif bought:
            log.debug(
                f"TX {signature_str[:8]} increased the whale's balance of "
                f"{[b['mint'][:8] for b in bought]} with no corresponding payment — "
                f"airdrop/transfer/claim, not a buy. Ignoring."
            )
            return None
        else:
            log.debug(f"TX {signature_str} was not a clear swap for the whale.")
            return None

            
    except Exception as e:
        log.error(f"Error decoding TX {signature_str}: {e}")
        return None



