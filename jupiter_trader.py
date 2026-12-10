"""
jupiter_trader.py
Direct On-Chain Solana Swap Execution Engine via Jupiter Swap API v1 + Solana RPC.

Replaces the paid-plan-only GMGN swap endpoint for LIVE copy-trading while keeping
private keys 100% local on the server:
  - Quotes fresh routes via Jupiter /swap/v1/quote with configurable slippage
  - Builds unsigned VersionedTransactions via Jupiter /swap/v1/swap
  - Signs locally in-memory using solders Keypair (WALLET_PRIVATE_KEY never leaves host)
  - Broadcasts directly to SOLANA_RPC_URL and confirms on-chain via getSignatureStatuses
  - Extracts real on-chain SOL and SPL token fill deltas (supports SPL Token & Token-2022)
  - Hardened escalating slippage ladder on Stop-Loss / Panic / Whale-Sell exits
"""

import asyncio
import base64
import logging
import os
import time
from typing import Any, Dict, List, Optional

import connection_pool
import jito_bundle
import jupiter_api
import settings_manager

log = logging.getLogger("JupiterTrader")

SOL_MINT = "So11111111111111111111111111111111111111112"
JUPITER_SWAP_API = os.getenv("JUPITER_SWAP_API", "https://api.jup.ag/swap/v1/swap").strip()

# Priority fee guardrails (lamports) so small trades never overpay fees while urgent exits still land
_NORMAL_MIN_PRIORITY_LAMPORTS = 50_000        # 0.00005 SOL
_NORMAL_MAX_PRIORITY_LAMPORTS = 1_500_000     # 0.00150 SOL
_URGENT_MIN_PRIORITY_LAMPORTS = 250_000       # 0.00025 SOL
_URGENT_MAX_PRIORITY_LAMPORTS = 5_000_000     # 0.00500 SOL

_DEFAULT_NORMAL_SELL_SLIPPAGE_LADDER = (300, 800, 1500)      # 3% -> 8% -> 15%
_DEFAULT_URGENT_SELL_SLIPPAGE_LADDER = (500, 1500, 3000)     # 5% -> 15% -> 30%

try:
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction
    SOLDERS_AVAILABLE = True
except ImportError:
    Keypair = None
    VersionedTransaction = None
    SOLDERS_AVAILABLE = False


def _rpc_url() -> str:
    return os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com").strip()


def _jupiter_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("JUPITER_API_KEY", "").strip()
    if api_key:
        headers["x-api-key"] = api_key
    return headers


async def _rpc_post(method: str, params: list, timeout: float = 15.0) -> Optional[Dict[str, Any]]:
    """Rate-budgeted JSON-RPC POST to SOLANA_RPC_URL."""
    await connection_pool.RPC_BUDGET.acquire(priority="high")
    client = await connection_pool.get_client()
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        resp = await client.post(_rpc_url(), json=payload, timeout=timeout)
        if resp.status_code != 200:
            log.warning(f"RPC {method} HTTP {resp.status_code}: {resp.text[:250]}")
            return None
        return resp.json()
    except Exception as e:
        log.warning(f"RPC {method} failed: {e}")
        return None


async def _resolve_priority_fee_lamports(urgent: bool = False) -> int:
    """Resolve priority fee cap in lamports safely bounded for trade size."""
    tip = 0
    try:
        if bool(settings_manager.get("JITO_ENABLED")):
            tip = int(await jito_bundle.get_effective_tip_lamports())
    except Exception:
        tip = 0

    if urgent:
        base = max(tip * 2, _URGENT_MIN_PRIORITY_LAMPORTS)
        return min(base, _URGENT_MAX_PRIORITY_LAMPORTS)

    base = max(tip, _NORMAL_MIN_PRIORITY_LAMPORTS)
    return min(base, _NORMAL_MAX_PRIORITY_LAMPORTS)


async def get_spl_token_balance_raw(wallet_pubkey_str: str, token_mint_str: str) -> Dict[str, Any]:
    """
    Returns exact raw base units, UI balance, and decimals for a wallet + token mint.
    Works for both classic SPL Token and Token-2022 mints via getTokenAccountsByOwner(mint=...).
    Returns {"ok": False, ...} on RPC error so callers never confuse an RPC failure with 0 balance.
    """
    if not wallet_pubkey_str or not token_mint_str:
        return {"ok": False, "raw_amount": 0, "ui_amount": 0.0, "decimals": None}

    body = await _rpc_post(
        "getTokenAccountsByOwner",
        [wallet_pubkey_str, {"mint": token_mint_str}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        timeout=10.0,
    )
    if not body or "error" in body:
        return {"ok": False, "raw_amount": 0, "ui_amount": 0.0, "decimals": None}

    accounts = (body.get("result") or {}).get("value") or []
    raw_total = 0
    ui_total = 0.0
    decimals = None
    for acc in accounts:
        info = (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        tok_amt = info.get("tokenAmount") or {}
        try:
            raw_total += int(tok_amt.get("amount") or 0)
        except (TypeError, ValueError):
            pass
        try:
            ui_total += float(tok_amt.get("uiAmount") or 0.0)
        except (TypeError, ValueError):
            pass
        if decimals is None and isinstance(tok_amt.get("decimals"), int):
            decimals = tok_amt["decimals"]

    return {
        "ok": True,
        "raw_amount": raw_total,
        "ui_amount": ui_total,
        "decimals": decimals,
    }


async def _build_swap_transaction(
    quote_response: Dict[str, Any],
    wallet_pubkey: str,
    urgent: bool = False,
) -> Dict[str, Any]:
    """Request an unsigned serialized VersionedTransaction from Jupiter /swap/v1/swap."""
    await connection_pool.JUPITER_BUDGET.acquire(priority="high")
    client = await connection_pool.get_client()
    max_lamports = await _resolve_priority_fee_lamports(urgent=urgent)
    payload = {
        "quoteResponse": quote_response,
        "userPublicKey": wallet_pubkey,
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": {
            "priorityLevelWithMaxLamports": {
                "maxLamports": max_lamports,
                "priorityLevel": "veryHigh" if urgent else "high",
            }
        },
    }
    try:
        resp = await client.post(
            JUPITER_SWAP_API,
            headers=_jupiter_headers(),
            json=payload,
            timeout=15.0,
        )
        if resp.status_code != 200:
            err_msg = resp.text[:300]
            log.error(f"Jupiter /swap/v1/swap HTTP {resp.status_code}: {err_msg}")
            return {"_error": f"jupiter_swap_http_{resp.status_code}: {err_msg}"}
        data = resp.json()
        if not data.get("swapTransaction"):
            return {"_error": f"jupiter_missing_swap_tx: {str(data)[:250]}"}
        return data
    except Exception as e:
        log.error(f"Jupiter /swap/v1/swap exception: {e}")
        return {"_error": f"jupiter_swap_exception: {e}"}


def _sign_versioned_tx_b64(swap_tx_b64: str, keypair: Any) -> tuple[str, str]:
    """Sign a base64-encoded VersionedTransaction locally and return (signed_b64, signature_str)."""
    raw_bytes = base64.b64decode(swap_tx_b64)
    unsigned_tx = VersionedTransaction.from_bytes(raw_bytes)
    signed_tx = VersionedTransaction(unsigned_tx.message, [keypair])
    signed_b64 = base64.b64encode(bytes(signed_tx)).decode("ascii")
    signature = str(signed_tx.signatures[0])
    return signed_b64, signature


async def _send_signed_tx(signed_b64: str, skip_preflight: bool = False) -> Dict[str, Any]:
    """Broadcast a signed base64 Solana transaction via sendTransaction."""
    opts: Dict[str, Any] = {
        "encoding": "base64",
        "skipPreflight": bool(skip_preflight),
        "maxRetries": 3,
    }
    if not skip_preflight:
        opts["preflightCommitment"] = "confirmed"

    body = await _rpc_post("sendTransaction", [signed_b64, opts], timeout=20.0)
    if not body:
        return {"ok": False, "submission_unknown": True, "error": "rpc_no_response"}
    if "error" in body:
        err = body["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        return {"ok": False, "submission_unknown": False, "error": msg}
    sig = body.get("result")
    if not sig:
        return {"ok": False, "submission_unknown": True, "error": "empty_signature"}
    return {"ok": True, "signature": str(sig), "submission_unknown": False, "error": None}


async def wait_for_tx_confirmed(
    signature: str,
    last_valid_block_height: Optional[int] = None,
    max_wait_seconds: float = 45.0,
) -> Dict[str, Any]:
    """
    Poll Solana RPC getSignatureStatuses until the transaction is confirmed, failed,
    expired past lastValidBlockHeight, or polling times out.
    """
    deadline = time.monotonic() + max_wait_seconds
    last_height_check = 0.0

    while time.monotonic() < deadline:
        body = await _rpc_post(
            "getSignatureStatuses",
            [[signature], {"searchTransactionHistory": True}],
            timeout=10.0,
        )
        statuses = ((body or {}).get("result") or {}).get("value") or []
        st = statuses[0] if statuses else None
        if st:
            if st.get("err") is not None:
                log.error(f"Solana tx {signature[:12]}... FAILED on-chain: {st.get('err')}")
                return {"confirmed": False, "status": "failed", "err": st.get("err")}
            conf_status = st.get("confirmationStatus")
            if conf_status in ("confirmed", "finalized"):
                log.info(f"Solana tx {signature[:12]}... {conf_status.upper()}.")
                return {"confirmed": True, "status": "confirmed", "confirmationStatus": conf_status}

        # Check blockhash expiry every ~6 seconds so dropped txs fail cleanly instead of stalling
        now = time.monotonic()
        if last_valid_block_height and (now - last_height_check >= 6.0):
            last_height_check = now
            bh_body = await _rpc_post("getBlockHeight", [{"commitment": "confirmed"}], timeout=8.0)
            cur_height = (bh_body or {}).get("result")
            if isinstance(cur_height, int) and cur_height > last_valid_block_height:
                # One final status check in case it landed right on the boundary block
                final_body = await _rpc_post(
                    "getSignatureStatuses",
                    [[signature], {"searchTransactionHistory": True}],
                    timeout=10.0,
                )
                final_statuses = ((final_body or {}).get("result") or {}).get("value") or []
                final_st = final_statuses[0] if final_statuses else None
                if final_st and final_st.get("err") is None and final_st.get("confirmationStatus") in ("confirmed", "finalized"):
                    return {"confirmed": True, "status": "confirmed"}
                log.warning(
                    f"Solana tx {signature[:12]}... EXPIRED (block height {cur_height} > {last_valid_block_height})."
                )
                return {"confirmed": False, "status": "expired"}

        await asyncio.sleep(1.5)

    log.warning(f"Solana tx {signature[:12]}... confirmation poll timed out after {max_wait_seconds:.0f}s.")
    return {"confirmed": False, "status": "poll_timeout"}


async def extract_swap_fill_deltas(
    signature: str,
    wallet_pubkey: str,
    token_mint: str,
) -> Dict[str, Any]:
    """
    Inspect a confirmed Solana transaction (v0/v1/legacy) to measure exact net
    native SOL delta (including fees) and exact SPL token delta for wallet_pubkey.
    """
    for attempt in range(3):
        body = await _rpc_post(
            "getTransaction",
            [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}],
            timeout=12.0,
        )
        tx = (body or {}).get("result")
        if tx and tx.get("meta"):
            meta = tx["meta"]
            account_keys = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
            sol_delta = None
            for idx, key in enumerate(account_keys):
                pubkey_str = key.get("pubkey") if isinstance(key, dict) else str(key)
                if pubkey_str == wallet_pubkey:
                    pre_bals = meta.get("preBalances") or []
                    post_bals = meta.get("postBalances") or []
                    if idx < len(pre_bals) and idx < len(post_bals):
                        sol_delta = (post_bals[idx] - pre_bals[idx]) / 1_000_000_000.0
                    break

            def _sum_mint(entries: list) -> tuple[float, int, Optional[int]]:
                ui_sum = 0.0
                raw_sum = 0
                dec_out = None
                for e in entries or []:
                    if e.get("owner") == wallet_pubkey and e.get("mint") == token_mint:
                        ta = e.get("uiTokenAmount") or {}
                        try:
                            ui_sum += float(ta.get("uiAmount") or 0.0)
                        except (TypeError, ValueError):
                            pass
                        try:
                            raw_sum += int(ta.get("amount") or 0)
                        except (TypeError, ValueError):
                            pass
                        if dec_out is None and isinstance(ta.get("decimals"), int):
                            dec_out = ta["decimals"]
                return ui_sum, raw_sum, dec_out

            pre_ui, pre_raw, pre_dec = _sum_mint(meta.get("preTokenBalances"))
            post_ui, post_raw, post_dec = _sum_mint(meta.get("postTokenBalances"))
            token_delta_ui = post_ui - pre_ui
            token_delta_raw = post_raw - pre_raw
            decimals = post_dec if post_dec is not None else pre_dec
            return {
                "ok": True,
                "sol_delta": sol_delta,
                "token_delta_ui": token_delta_ui,
                "token_delta_raw": token_delta_raw,
                "decimals": decimals,
                "post_token_ui": post_ui,
                "post_token_raw": post_raw,
            }
        await asyncio.sleep(1.0 * (attempt + 1))

    return {
        "ok": False,
        "sol_delta": None,
        "token_delta_ui": None,
        "token_delta_raw": None,
        "decimals": None,
    }


async def execute_jupiter_buy(
    private_key_b58: str,
    token_address: str,
    sol_lamports: int,
    slippage_bps: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Execute a LIVE SOL -> token buy directly through Jupiter Swap API v1 + Solana RPC.
    Private key is used strictly locally for VersionedTransaction signing.
    """
    if not SOLDERS_AVAILABLE:
        return {"success": False, "confirmed": False, "_error": "solders_not_installed", "submission_unknown": False}
    if not private_key_b58:
        return {"success": False, "confirmed": False, "_error": "missing_wallet_private_key", "submission_unknown": False}
    if sol_lamports <= 0:
        return {"success": False, "confirmed": False, "_error": "invalid_sol_amount", "submission_unknown": False}

    try:
        keypair = Keypair.from_base58_string(private_key_b58)
        wallet_pubkey = str(keypair.pubkey())
    except Exception as e:
        return {"success": False, "confirmed": False, "_error": f"invalid_wallet_key: {e}", "submission_unknown": False}

    if slippage_bps is None:
        try:
            slippage_bps = int(settings_manager.get("JUPITER_BUY_SLIPPAGE_BPS"))
        except Exception:
            slippage_bps = 200

    log.info(
        f"JUPITER BUY: {token_address[:8]}... | {sol_lamports / 1e9:.4f} SOL | slippage={slippage_bps / 100:.2f}%"
    )

    quote = await jupiter_api.get_swap_quote(
        SOL_MINT, token_address, sol_lamports, use_cache=False, slippage_bps=slippage_bps
    )
    if not quote or int(quote.get("outAmount", "0") or 0) <= 0:
        return {"success": False, "confirmed": False, "_error": "jupiter_no_buy_quote", "submission_unknown": False}

    swap_resp = await _build_swap_transaction(quote, wallet_pubkey, urgent=False)
    if swap_resp.get("_error"):
        return {"success": False, "confirmed": False, "_error": swap_resp["_error"], "submission_unknown": False}

    last_valid_bh = swap_resp.get("lastValidBlockHeight")
    try:
        signed_b64, expected_sig = _sign_versioned_tx_b64(swap_resp["swapTransaction"], keypair)
    except Exception as e:
        return {"success": False, "confirmed": False, "_error": f"tx_sign_failed: {e}", "submission_unknown": False}

    send_res = await _send_signed_tx(signed_b64, skip_preflight=False)
    if not send_res.get("ok"):
        log.error(f"Jupiter BUY RPC send failed for {token_address[:8]}: {send_res.get('error')}")
        return {
            "success": False,
            "confirmed": False,
            "signature": expected_sig if send_res.get("submission_unknown") else None,
            "status": "submission_unknown" if send_res.get("submission_unknown") else "send_failed",
            "_error": send_res.get("error"),
            "submission_unknown": bool(send_res.get("submission_unknown")),
            "last_valid_block_height": last_valid_bh,
        }

    signature = send_res["signature"]
    log.info(f"JUPITER BUY submitted | sig={signature[:16]}... | waiting for confirmation...")

    conf = await wait_for_tx_confirmed(signature, last_valid_block_height=last_valid_bh, max_wait_seconds=45.0)
    if not conf.get("confirmed"):
        status = str(conf.get("status") or "unknown")
        return {
            "success": False,
            "confirmed": False,
            "signature": signature,
            "status": status,
            "_error": f"buy_{status}",
            "submission_unknown": status == "poll_timeout",
            "last_valid_block_height": last_valid_bh,
        }

    deltas = await extract_swap_fill_deltas(signature, wallet_pubkey, token_address)
    sol_spent = abs(deltas["sol_delta"]) if (deltas.get("ok") and deltas.get("sol_delta") is not None and deltas["sol_delta"] < 0) else (sol_lamports / 1e9)
    tokens_received = float(deltas["token_delta_ui"]) if (deltas.get("ok") and deltas.get("token_delta_ui") and deltas["token_delta_ui"] > 0) else 0.0
    tokens_raw = int(deltas["token_delta_raw"]) if (deltas.get("ok") and deltas.get("token_delta_raw") and deltas["token_delta_raw"] > 0) else 0
    decimals = deltas.get("decimals")

    if tokens_received <= 0:
        bal = await get_spl_token_balance_raw(wallet_pubkey, token_address)
        if bal.get("ok") and bal["raw_amount"] > 0:
            tokens_received = bal["ui_amount"]
            tokens_raw = bal["raw_amount"]
            decimals = bal["decimals"]

    log.info(
        f"JUPITER BUY CONFIRMED: {token_address[:8]}... | sig={signature[:16]}... | "
        f"spent={sol_spent:.5f} SOL | received={tokens_received:.4f} tokens"
    )
    return {
        "success": True,
        "confirmed": True,
        "signature": signature,
        "status": "confirmed",
        "sol_spent": sol_spent,
        "tokens_received": tokens_received,
        "tokens_raw": tokens_raw,
        "token_decimals": decimals,
        "last_valid_block_height": last_valid_bh,
        "submission_unknown": False,
    }


async def execute_jupiter_sell_all(
    private_key_b58: str,
    token_address: str,
    urgent: bool = False,
    slippage_ladder_bps: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """
    Sell 100% of the wallet's live on-chain balance of `token_address` back to SOL via Jupiter.
    Uses an escalating slippage ladder so fast Stop-Loss / Panic / Whale-Sell exits land on-chain
    instead of reverting on slippage. Re-checks balance before every retry to prevent double-sells.
    """
    if not SOLDERS_AVAILABLE:
        return {"success": False, "confirmed": False, "_error": "solders_not_installed"}
    if not private_key_b58:
        return {"success": False, "confirmed": False, "_error": "missing_wallet_private_key"}

    try:
        keypair = Keypair.from_base58_string(private_key_b58)
        wallet_pubkey = str(keypair.pubkey())
    except Exception as e:
        return {"success": False, "confirmed": False, "_error": f"invalid_wallet_key: {e}"}

    ladder = list(
        slippage_ladder_bps
        if slippage_ladder_bps
        else (_DEFAULT_URGENT_SELL_SLIPPAGE_LADDER if urgent else _DEFAULT_NORMAL_SELL_SLIPPAGE_LADDER)
    )

    last_error = "no_attempts"
    last_sig = None
    last_status = "failed"

    for attempt_idx, slip_bps in enumerate(ladder):
        bal = await get_spl_token_balance_raw(wallet_pubkey, token_address)
        if not bal.get("ok"):
            last_error = "balance_rpc_unavailable"
            await asyncio.sleep(1.0)
            continue

        raw_amount = int(bal["raw_amount"])
        if raw_amount <= 0:
            if attempt_idx == 0:
                log.info(f"JUPITER SELL: On-chain balance for {token_address[:8]} is already 0.")
            else:
                log.info(f"JUPITER SELL: Balance for {token_address[:8]} reached 0 (prior tx landed).")
            return {
                "success": True,
                "confirmed": True,
                "signature": last_sig,
                "status": "already_zero" if attempt_idx == 0 else "confirmed",
                "already_zero": attempt_idx == 0,
                "sol_received": None,
                "tokens_sold": 0.0,
            }

        log.info(
            f"JUPITER SELL ({'URGENT ' if urgent else ''}attempt {attempt_idx + 1}/{len(ladder)}): "
            f"{token_address[:8]}... | raw={raw_amount} ({bal['ui_amount']:.4f}) | slippage={slip_bps / 100:.1f}%"
        )

        quote = await jupiter_api.get_swap_quote(
            token_address, SOL_MINT, raw_amount, use_cache=False, slippage_bps=slip_bps
        )
        if not quote or int(quote.get("outAmount", "0") or 0) <= 0:
            last_error = "jupiter_no_sell_quote"
            last_status = "no_route"
            await asyncio.sleep(1.5)
            continue

        is_urgent_tx = urgent or attempt_idx >= 1
        swap_resp = await _build_swap_transaction(quote, wallet_pubkey, urgent=is_urgent_tx)
        if swap_resp.get("_error"):
            last_error = swap_resp["_error"]
            last_status = "build_failed"
            await asyncio.sleep(1.0)
            continue

        last_valid_bh = swap_resp.get("lastValidBlockHeight")
        try:
            signed_b64, expected_sig = _sign_versioned_tx_b64(swap_resp["swapTransaction"], keypair)
        except Exception as e:
            last_error = f"tx_sign_failed: {e}"
            last_status = "sign_failed"
            continue

        # Skip preflight on retries of urgent sells to beat rapidly moving AMM states
        skip_preflight = bool(urgent and attempt_idx >= 1)
        send_res = await _send_signed_tx(signed_b64, skip_preflight=skip_preflight)
        if not send_res.get("ok"):
            last_error = str(send_res.get("error") or "send_failed")
            last_status = "submission_unknown" if send_res.get("submission_unknown") else "send_failed"
            if send_res.get("submission_unknown"):
                # Do not blindly re-submit when RPC response dropped — let caller reconcile balance/sig
                return {
                    "success": False,
                    "confirmed": False,
                    "signature": expected_sig,
                    "status": "submission_unknown",
                    "_error": last_error,
                    "submission_unknown": True,
                }
            log.warning(f"Jupiter SELL attempt {attempt_idx + 1} rejected: {last_error}")
            await asyncio.sleep(1.0)
            continue

        signature = send_res["signature"]
        last_sig = signature
        conf = await wait_for_tx_confirmed(signature, last_valid_block_height=last_valid_bh, max_wait_seconds=35.0)
        if conf.get("confirmed"):
            deltas = await extract_swap_fill_deltas(signature, wallet_pubkey, token_address)
            sol_received = (
                float(deltas["sol_delta"])
                if (deltas.get("ok") and deltas.get("sol_delta") is not None and deltas["sol_delta"] > 0)
                else (int(quote.get("outAmount", "0")) / 1e9)
            )
            tokens_sold = (
                abs(float(deltas["token_delta_ui"]))
                if (deltas.get("ok") and deltas.get("token_delta_ui"))
                else bal["ui_amount"]
            )
            log.info(
                f"JUPITER SELL CONFIRMED: {token_address[:8]}... | sig={signature[:16]}... | "
                f"received={sol_received:.5f} SOL | sold={tokens_sold:.4f} tokens"
            )
            return {
                "success": True,
                "confirmed": True,
                "signature": signature,
                "status": "confirmed",
                "sol_received": sol_received,
                "tokens_sold": tokens_sold,
                "already_zero": False,
            }

        last_status = str(conf.get("status") or "failed")
        last_error = f"sell_{last_status}"
        if last_status == "poll_timeout":
            # Transaction may still confirm; return signature so caller reconciles without double-selling
            return {
                "success": False,
                "confirmed": False,
                "signature": signature,
                "status": "poll_timeout",
                "_error": last_error,
                "submission_unknown": False,
            }
        # Confirmed failed or expired blockhash — safe to escalate slippage on next ladder rung
        await asyncio.sleep(1.0)

    return {
        "success": False,
        "confirmed": False,
        "signature": last_sig,
        "status": last_status,
        "_error": last_error,
        "submission_unknown": False,
    }
