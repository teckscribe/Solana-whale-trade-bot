"""
trade_brain.py (Dual-Mode: Paper & Live Engine)
"""
import os
import json
import logging
import asyncio
import base64
import httpx
import random
from typing import Dict, Any, Optional
from datetime import datetime, timezone
from dotenv import load_dotenv

from telegram_notifier import send_trade_alert, send_exit_alert, send_error_alert
from jupiter_api import (
    get_token_price_usd, get_live_price, get_sol_price_usd,
    get_token_decimals, get_pool_liquidity_usd,
    price_from_quote, get_executable_price_usd, quote_price_impact_pct,
    prune_all_caches,
)
from gmgn_trader import (
    execute_gmgn_buy, wait_for_order_confirmed,
    get_strategy_status, cancel_strategy_order, execute_gmgn_sell_all
)
from jupiter_trader import (
    execute_jupiter_buy,
    execute_jupiter_sell_all,
    wait_for_tx_confirmed as wait_for_jupiter_tx_confirmed,
    extract_swap_fill_deltas as extract_jupiter_fill_deltas,
    get_spl_token_balance_raw as get_jupiter_token_balance_raw,
)

# Load Environment Variables & Settings
load_dotenv()
import settings_manager
settings_manager.migrate_from_env()

WALLET_PRIVATE_KEY = os.getenv("WALLET_PRIVATE_KEY", "").strip()
SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com").strip()
JITO_BLOCK_ENGINE_URL = os.getenv("JITO_BLOCK_ENGINE_URL", "https://mainnet.block-engine.jito.wtf").strip()

# Dynamic Runtime Settings (managed and hot-reloaded by settings_manager)
TRADE_MODE = settings_manager.get("TRADE_MODE")
ALLOCATION_PCT = float(settings_manager.get("ALLOCATION_PCT"))
ML_ENGINE_ENABLED = bool(settings_manager.get("ML_ENGINE"))
MOMENTUM_FILTER_ENABLED = bool(settings_manager.get("MOMENTUM_FILTER_ENABLED"))
ML_CONFIDENCE = float(settings_manager.get("ML_CONFIDENCE"))
MIN_TRADE_SOL = float(settings_manager.get("MIN_TRADE_SOL"))
LIVE_FEE_RESERVE_SOL = float(settings_manager.get("LIVE_FEE_RESERVE_SOL"))
TAKE_PROFIT_PCT = float(settings_manager.get("TAKE_PROFIT_PCT"))
STOP_LOSS_PCT = -abs(float(settings_manager.get("STOP_LOSS_PCT")))
TIMEOUT_ENABLED = bool(settings_manager.get("TIMEOUT_ENABLED"))
TIMEOUT_MINUTES = int(settings_manager.get("TIMEOUT_MINUTES"))
MAX_HOLD_SECONDS = TIMEOUT_MINUTES * 60
MAX_CONCURRENT_TRADES = int(settings_manager.get("MAX_CONCURRENT_TRADES"))
MIN_24H_VOLUME = float(settings_manager.get("MIN_24H_VOLUME"))
MIN_MARKET_CAP = float(settings_manager.get("MIN_MARKET_CAP"))
PAPER_FEE_PCT_PER_LEG = float(settings_manager.get("PAPER_FEE_PCT_PER_LEG"))
MAX_PRICE_IMPACT_PCT = float(settings_manager.get("MAX_PRICE_IMPACT_PCT"))
MAX_POOL_SHARE_PCT = float(settings_manager.get("MAX_POOL_SHARE_PCT"))
MAX_PORTFOLIO_EXPOSURE_PCT = float(settings_manager.get("MAX_PORTFOLIO_EXPOSURE_PCT"))
TRAILING_STOP_ENABLED = bool(settings_manager.get("TRAILING_STOP_ENABLED"))
TRAILING_STOP_ACTIVATION_PCT = float(settings_manager.get("TRAILING_STOP_ACTIVATION_PCT"))
TRAILING_STOP_CALLBACK_PCT = float(settings_manager.get("TRAILING_STOP_CALLBACK_PCT"))

WAVE_FILTER_ENABLED = bool(settings_manager.get("WAVE_FILTER_ENABLED"))
WAVE_WINDOW_SECONDS = int(settings_manager.get("WAVE_WINDOW_SECONDS"))
WAVE_MIN_WALLETS = int(settings_manager.get("WAVE_MIN_WALLETS"))
WAVE_MAX_BUY_SOL = float(settings_manager.get("WAVE_MAX_BUY_SOL"))
TOKEN_COOLDOWN_MINUTES = int(settings_manager.get("TOKEN_COOLDOWN_MINUTES"))
MAX_ENTRIES_PER_TOKEN_24H = int(settings_manager.get("MAX_ENTRIES_PER_TOKEN_24H"))
MAX_ROUND_TRIP_LOSS_PCT = float(settings_manager.get("MAX_ROUND_TRIP_LOSS_PCT"))
MAX_DAILY_LOSS_PCT = float(settings_manager.get("MAX_DAILY_LOSS_PCT"))
MAX_SIGNAL_AGE_SECONDS = float(settings_manager.get("MAX_SIGNAL_AGE_SECONDS"))
MIN_WHALE_BUY_SOL = float(settings_manager.get("MIN_WHALE_BUY_SOL") or 0.25)
LIVE_EXECUTION_ENGINE = str(settings_manager.get("LIVE_EXECUTION_ENGINE") or "JUPITER").upper()
JUPITER_BUY_SLIPPAGE_BPS = int(settings_manager.get("JUPITER_BUY_SLIPPAGE_BPS") or 200)

SOL_BASE_TX_FEE = 0.000005
PRIORITY_FEE_SOL = float(os.getenv("GMGN_PRIORITY_FEE", "0.00001"))
TIP_FEE_SOL = float(os.getenv("GMGN_TIP_FEE", "0.00001"))
ATA_RENT_SOL = float(os.getenv("ATA_RENT_SOL", "0.00204"))
ATA_RENT_RECLAIMED = bool(settings_manager.get("ATA_RENT_RECLAIMED"))

POLL_INTERVAL = max(2.0, (60 * MAX_CONCURRENT_TRADES) / 280.0)

def _is_live() -> bool:
    return str(TRADE_MODE).upper() in ("LIVE", "TRUE")

def _refresh_settings():
    """Hot-reloads settings from settings_manager without needing a bot restart."""
    global TRADE_MODE, ALLOCATION_PCT, ML_ENGINE_ENABLED, MOMENTUM_FILTER_ENABLED
    global ML_CONFIDENCE, MIN_TRADE_SOL, LIVE_FEE_RESERVE_SOL, TAKE_PROFIT_PCT
    global STOP_LOSS_PCT, TIMEOUT_ENABLED, TIMEOUT_MINUTES, MAX_HOLD_SECONDS
    global MAX_CONCURRENT_TRADES, MIN_24H_VOLUME, MIN_MARKET_CAP
    global PAPER_FEE_PCT_PER_LEG, MAX_PRICE_IMPACT_PCT, MAX_POOL_SHARE_PCT
    global MAX_PORTFOLIO_EXPOSURE_PCT, POLL_INTERVAL, LIVE_TRADES_FILE, WALLET_FILE
    global TRAILING_STOP_ENABLED, TRAILING_STOP_ACTIVATION_PCT, TRAILING_STOP_CALLBACK_PCT
    global WAVE_FILTER_ENABLED, WAVE_WINDOW_SECONDS, WAVE_MIN_WALLETS, WAVE_MAX_BUY_SOL
    global TOKEN_COOLDOWN_MINUTES, MAX_ENTRIES_PER_TOKEN_24H, MAX_ROUND_TRIP_LOSS_PCT, MAX_DAILY_LOSS_PCT, MAX_SIGNAL_AGE_SECONDS
    global ATA_RENT_RECLAIMED, LIVE_EXECUTION_ENGINE, JUPITER_BUY_SLIPPAGE_BPS, MIN_WHALE_BUY_SOL
    try:
        TRADE_MODE = settings_manager.get("TRADE_MODE")
        ALLOCATION_PCT = float(settings_manager.get("ALLOCATION_PCT"))
        ML_ENGINE_ENABLED = bool(settings_manager.get("ML_ENGINE"))
        MOMENTUM_FILTER_ENABLED = bool(settings_manager.get("MOMENTUM_FILTER_ENABLED"))
        ML_CONFIDENCE = float(settings_manager.get("ML_CONFIDENCE"))
        MIN_TRADE_SOL = float(settings_manager.get("MIN_TRADE_SOL"))
        LIVE_FEE_RESERVE_SOL = float(settings_manager.get("LIVE_FEE_RESERVE_SOL"))
        TAKE_PROFIT_PCT = float(settings_manager.get("TAKE_PROFIT_PCT"))
        STOP_LOSS_PCT = -abs(float(settings_manager.get("STOP_LOSS_PCT")))
        TIMEOUT_ENABLED = bool(settings_manager.get("TIMEOUT_ENABLED"))
        TIMEOUT_MINUTES = int(settings_manager.get("TIMEOUT_MINUTES"))
        MAX_HOLD_SECONDS = TIMEOUT_MINUTES * 60
        MAX_CONCURRENT_TRADES = int(settings_manager.get("MAX_CONCURRENT_TRADES"))
        MIN_24H_VOLUME = float(settings_manager.get("MIN_24H_VOLUME"))
        MIN_MARKET_CAP = float(settings_manager.get("MIN_MARKET_CAP"))
        PAPER_FEE_PCT_PER_LEG = float(settings_manager.get("PAPER_FEE_PCT_PER_LEG"))
        MAX_PRICE_IMPACT_PCT = float(settings_manager.get("MAX_PRICE_IMPACT_PCT"))
        MAX_POOL_SHARE_PCT = float(settings_manager.get("MAX_POOL_SHARE_PCT"))
        MAX_PORTFOLIO_EXPOSURE_PCT = float(settings_manager.get("MAX_PORTFOLIO_EXPOSURE_PCT"))
        TRAILING_STOP_ENABLED = bool(settings_manager.get("TRAILING_STOP_ENABLED"))
        TRAILING_STOP_ACTIVATION_PCT = float(settings_manager.get("TRAILING_STOP_ACTIVATION_PCT"))
        TRAILING_STOP_CALLBACK_PCT = float(settings_manager.get("TRAILING_STOP_CALLBACK_PCT"))
        WAVE_FILTER_ENABLED = bool(settings_manager.get("WAVE_FILTER_ENABLED"))
        WAVE_WINDOW_SECONDS = int(settings_manager.get("WAVE_WINDOW_SECONDS"))
        WAVE_MIN_WALLETS = int(settings_manager.get("WAVE_MIN_WALLETS"))
        WAVE_MAX_BUY_SOL = float(settings_manager.get("WAVE_MAX_BUY_SOL"))
        TOKEN_COOLDOWN_MINUTES = int(settings_manager.get("TOKEN_COOLDOWN_MINUTES"))
        MAX_ENTRIES_PER_TOKEN_24H = int(settings_manager.get("MAX_ENTRIES_PER_TOKEN_24H"))
        MAX_ROUND_TRIP_LOSS_PCT = float(settings_manager.get("MAX_ROUND_TRIP_LOSS_PCT"))
        MAX_DAILY_LOSS_PCT = float(settings_manager.get("MAX_DAILY_LOSS_PCT"))
        MAX_SIGNAL_AGE_SECONDS = float(settings_manager.get("MAX_SIGNAL_AGE_SECONDS"))
        MIN_WHALE_BUY_SOL = float(settings_manager.get("MIN_WHALE_BUY_SOL") or 0.0)
        ATA_RENT_RECLAIMED = bool(settings_manager.get("ATA_RENT_RECLAIMED"))
        LIVE_EXECUTION_ENGINE = str(settings_manager.get("LIVE_EXECUTION_ENGINE") or "JUPITER").upper()
        JUPITER_BUY_SLIPPAGE_BPS = int(settings_manager.get("JUPITER_BUY_SLIPPAGE_BPS") or 200)
        POLL_INTERVAL = max(2.0, (60 * MAX_CONCURRENT_TRADES) / 280.0)

        if TRADE_MODE == "PAPER":
            LIVE_TRADES_FILE = "paper_trades.json"
            WALLET_FILE = None
        else:
            LIVE_TRADES_FILE = "live_trades.json"
            WALLET_FILE = "live_wallet.json"
    except Exception as e:
        log.warning(f"Failed to refresh settings: {e}")

from position_state import Position, PositionState
from ml_engine import predict_trade
from momentum_filter import check_momentum

# Optional imports for live trading
try:
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction, Transaction as LegacyTransaction
    from solders.pubkey import Pubkey
    from solders.message import Message as LegacyMessage
    from solders.system_program import TransferParams, transfer as sol_transfer
    from solana.rpc.async_api import AsyncClient
    from solana.rpc.types import TokenAccountOpts, TxOpts
    LIVE_TRADING_AVAILABLE = True
except ImportError:
    LIVE_TRADING_AVAILABLE = False

log = logging.getLogger("TradeBrain")
JSON_FILE = "ml_training_data.json"

def fixed_round_trip_cost_sol() -> float:
    """Size-independent SOL cost of one complete buy+sell cycle."""
    per_leg = SOL_BASE_TX_FEE + PRIORITY_FEE_SOL + TIP_FEE_SOL
    cost = 2 * per_leg
    if not ATA_RENT_RECLAIMED:
        cost += ATA_RENT_SOL
    return cost

# ── TRAM Master In-Memory State ──────────────────────────────────────────────

class TradingState:
    """
    Master in-memory state store for high-frequency trading (TRAM Architecture).
    Keeps all active positions, cash balance, and closed trades in volatile RAM.
    Zero disk I/O on hot trading paths.
    """
    def __init__(self):
        self.active: Dict[str, Position] = {}
        self.processing_tokens: set = set()
        self.wallet_balance: float = 0.0
        self.initial_balance: float = 0.0
        self.paper_wallet_version: int = 0
        self.closed_trades: list = []
        # token -> exit reason. Set by record_trade() when the copied whale sells;
        # consumed by the position monitor on its next poll.
        self.exit_requests: Dict[str, str] = {}
        # token -> {wallet: signal_ts}. Whitelisted whale buys seen recently, so a second
        # whale buying the same token within the window counts as consensus.
        self.recent_buy_signals: Dict[str, Dict[str, float]] = {}
        # Anti-Seeder / Wave Attack tracking (FOMO Radar provenance algorithm)
        self.token_buy_history: Dict[str, list] = {}
        self.seeded_blacklist: set = set()
        # Per-token outcome-aware cooldown and 24h loss-streak guard
        self.token_cooldown_until: Dict[str, float] = {}
        self.token_entry_timestamps: Dict[str, list] = {}
        self.token_loss_timestamps: Dict[str, list] = {}
        self.token_consecutive_losses: Dict[str, int] = {}
        # Daily realized PnL tracking for portfolio max-drawdown circuit breaker
        self.daily_realized_pnl_usd: float = 0.0
        self.daily_pnl_date: str = ""
        # Tracks token mints with an existing ATA so re-entries don't double-pay ATA creation rent
        self.known_ata_mints: set = set()
        # Non-blocking RAM buffer for prospective signal & latency journal (flushed to data/signal_journal.jsonl)
        self.signal_journal_buffer: list = []
        self._load_seeded_blacklist()
        self._lock = asyncio.Lock()

    def record_signal_event(self, event: dict):
        """Buffers an accepted or rejected signal evaluation in RAM for asynchronous NDJSON journaling."""
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **event,
        }
        self.signal_journal_buffer.append(record)
        if len(self.signal_journal_buffer) > 2000:
            self.signal_journal_buffer = self.signal_journal_buffer[-1000:]

    def register_token_entry(self, token_address: str, now_ts: Optional[float] = None):
        """Records a new entry timestamp and marks the token's ATA as known."""
        ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
        entries = self.token_entry_timestamps.setdefault(token_address, [])
        entries = [t for t in entries if ts - t <= 86400.0]
        entries.append(ts)
        self.token_entry_timestamps[token_address] = entries
        self.known_ata_mints.add(token_address)

    def register_token_exit(
        self,
        token_address: str,
        cooldown_minutes: int = 15,
        now_ts: Optional[float] = None,
        net_profit_usd: Optional[float] = None,
    ):
        """
        Outcome-aware exit registration:
        - Winning exits (net_profit_usd > 0): 0-minute cooldown, resets consecutive loss streak
          and clears 24h loss lockouts so runner tokens can be re-entered on Wave 2 / Wave 3.
        - 1st losing exit (streak == 1): short 2-minute anti-whipsaw pause to avoid buying the
          same dump candle while remaining ready for a quick re-accumulation bounce.
        - 2+ consecutive losing exits: full cooldown_minutes + counted toward 24h loss cap.
        """
        ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
        if net_profit_usd is not None and net_profit_usd > 0.0:
            self.token_cooldown_until.pop(token_address, None)
            self.token_consecutive_losses[token_address] = 0
            self.token_loss_timestamps.pop(token_address, None)
            return

        if net_profit_usd is not None:
            streak = self.token_consecutive_losses.get(token_address, 0) + 1
            self.token_consecutive_losses[token_address] = streak
            losses = [t for t in self.token_loss_timestamps.get(token_address, []) if ts - t <= 86400.0]
            losses.append(ts)
            self.token_loss_timestamps[token_address] = losses
            effective_cd_min = min(cooldown_minutes, 2) if streak == 1 else cooldown_minutes
        else:
            effective_cd_min = cooldown_minutes

        if effective_cd_min > 0:
            self.token_cooldown_until[token_address] = ts + (effective_cd_min * 60.0)

    def is_token_on_cooldown(
        self,
        token_address: str,
        now_ts: Optional[float] = None,
        max_entries_24h: int = 2,
        is_consensus: bool = False,
    ) -> tuple[bool, str]:
        """
        Checks whether a token is blocked by a post-loss cooldown or 24h loss-streak cap.
        Winning trades never trigger cooldown or consume the 24h cap.
        Multi-whale consensus (is_consensus=True) overrides a single-loss anti-whipsaw pause.
        """
        ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
        streak = self.token_consecutive_losses.get(token_address, 0)

        if max_entries_24h > 0:
            losses = [t for t in self.token_loss_timestamps.get(token_address, []) if ts - t <= 86400.0]
            self.token_loss_timestamps[token_address] = losses
            if streak >= max_entries_24h or len(losses) >= max_entries_24h:
                return (
                    True,
                    f"Token {token_address[:8]} reached max {len(losses)}/{max_entries_24h} losing exits in 24h (loss streak={streak})",
                )

        until = self.token_cooldown_until.get(token_address, 0.0)
        if until > ts:
            if is_consensus and streak <= 1:
                return False, ""
            rem_min = (until - ts) / 60.0
            return True, f"Token {token_address[:8]} is on post-loss cooldown for another {rem_min:.1f}m"

        return False, ""

    def record_daily_pnl(self, net_profit_usd: float, now_utc: Optional[datetime] = None):
        """Updates daily realized PnL counter for the portfolio circuit breaker."""
        dt = now_utc or datetime.now(timezone.utc)
        day_key = dt.strftime("%Y-%m-%d")
        if self.daily_pnl_date != day_key:
            self.daily_pnl_date = day_key
            self.daily_realized_pnl_usd = 0.0
        self.daily_realized_pnl_usd += float(net_profit_usd)

    def is_circuit_breaker_tripped(
        self,
        max_daily_loss_pct: float,
        reference_equity: float,
        now_utc: Optional[datetime] = None,
    ) -> tuple[bool, str]:
        """Returns (True, reason) if daily realized + unrealized loss exceeds max_daily_loss_pct."""
        if max_daily_loss_pct <= 0 or reference_equity <= 0:
            return False, ""
        dt = now_utc or datetime.now(timezone.utc)
        day_key = dt.strftime("%Y-%m-%d")
        if self.daily_pnl_date != day_key:
            self.daily_pnl_date = day_key
            self.daily_realized_pnl_usd = 0.0
        unrealized = sum(
            float(pos.profit_usd if isinstance(pos, Position) else pos.get("profit_usd", 0.0))
            for pos in self.active.values()
        )
        total_daily_pnl = self.daily_realized_pnl_usd + unrealized
        if total_daily_pnl < 0:
            loss_pct = (abs(total_daily_pnl) / reference_equity) * 100.0
            if loss_pct >= max_daily_loss_pct:
                return (
                    True,
                    f"Daily circuit breaker tripped: daily loss ${abs(total_daily_pnl):.2f} "
                    f"({loss_pct:.2f}%) >= {max_daily_loss_pct:.1f}% of ${reference_equity:.2f} equity",
                )
        return False, ""

    def _save_seeded_blacklist(self):
        try:
            os.makedirs("data", exist_ok=True)
            with open(os.path.join("data", "seeded_blacklist.json"), "w") as f:
                json.dump(sorted(list(self.seeded_blacklist)), f, indent=2)
        except Exception as e:
            log.warning(f"Failed to persist seeded blacklist: {e}")

    def _load_seeded_blacklist(self):
        path = os.path.join("data", "seeded_blacklist.json")
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    self.seeded_blacklist = set(json.load(f))
            except Exception as e:
                log.warning(f"Failed to load seeded blacklist: {e}")

    def detect_seeder_wave(
        self,
        token_address: str,
        wallet: str,
        sol_spent: float,
        now_ts: float,
        window_seconds: int = 300,
        min_wallets: int = 2,
        max_buy_sol: float = 0.2
    ) -> tuple[bool, str]:
        """
        Anti-Seeder / Wave Attack Detector (adapted from FOMO Radar provenance).
        
        Detects programmatic, rapid small-size buys into multiple whitelisted
        wallets within a narrow time window designed to simulate consensus.
        """
        if token_address in self.seeded_blacklist:
            return True, f"Token {token_address[:8]} is already blacklisted as a seeded wave attack target"

        history = self.token_buy_history.setdefault(token_address, [])
        # Prune old events outside window
        history = [e for e in history if now_ts - e["ts"] <= window_seconds]
        self.token_buy_history[token_address] = history

        recent_by_wallet = {}
        for e in history:
            w = e["wallet"]
            if w not in recent_by_wallet:
                recent_by_wallet[w] = e

        all_wallets = set(recent_by_wallet.keys()) | {wallet}

        if len(all_wallets) >= min_wallets:
            all_sizes = [e.get("sol_spent", 0.0) for e in recent_by_wallet.values() if e.get("sol_spent", 0.0) > 0]
            if sol_spent > 0:
                all_sizes.append(sol_spent)

            if all_sizes:
                median_size = sorted(all_sizes)[len(all_sizes) // 2]
                all_small = all(s <= max_buy_sol for s in all_sizes)

                all_ts = sorted([e["ts"] for e in recent_by_wallet.values()] + [now_ts])
                gaps = [all_ts[i] - all_ts[i-1] for i in range(1, len(all_ts))]
                tight_queue = all(g <= 45.0 for g in gaps) if gaps else False

                if (all_small and median_size <= max_buy_sol) or (tight_queue and median_size <= max_buy_sol * 1.5):
                    reason = (
                        f"Detected {len(all_wallets)} whitelisted wallets buying {token_address[:8]} within "
                        f"{window_seconds}s with suspicious small/uniform size (median {median_size:.3f} SOL, "
                        f"queue gaps: {[round(g, 1) for g in gaps]}s). Flagged as seeder wave attack, blacklisting token."
                    )
                    self.seeded_blacklist.add(token_address)
                    self._save_seeded_blacklist()
                    return True, reason

        history.append({
            "wallet": wallet,
            "sol_spent": sol_spent,
            "ts": now_ts
        })
        return False, ""

    def request_exit(self, token: str, reason: str):
        self.exit_requests[token] = reason

    def pop_exit_request(self, token: str) -> Optional[str]:
        return self.exit_requests.pop(token, None)

    def get_open_exposure_usd(self) -> float:
        return sum(
            pos.trade_size if isinstance(pos, Position) else pos.get("trade_size", pos.get("trade_size_usd", 0.0))
            for pos in self.active.values()
        )

    def add_position(self, token: str, position: Any):
        if isinstance(position, dict):
            position = Position.from_dict(position)
        self.active[token] = position

    def get_position(self, token: str) -> Optional[Position]:
        return self.active.get(token)

    def remove_position(self, token: str) -> Optional[Any]:
        return self.active.pop(token, None)

    def update_position(self, token: str, updates: dict):
        if token in self.active:
            pos = self.active[token]
            if isinstance(pos, Position):
                for k, v in updates.items():
                    if hasattr(pos, k):
                        setattr(pos, k, v)
            else:
                pos.update(updates)

    def debit_balance(self, amount: float) -> bool:
        if self.wallet_balance < amount or amount <= 0:
            return False
        self.wallet_balance -= amount
        return True

    def credit_balance(self, amount: float):
        self.wallet_balance += amount

    def record_closed_trade(self, record: dict):
        self.closed_trades.append(record)

    def snapshot_active(self) -> list:
        return [
            pos.to_dict() if isinstance(pos, Position) else pos
            for pos in self.active.values()
        ]

STATE = TradingState()

# Aliases for backward compatibility
_active_trades = STATE.active
_processing_tokens = STATE.processing_tokens
_dashboard_lock = STATE._lock
_wallet_lock = STATE._lock

_background_tasks = set()
_pending_trades = 0
_dashboard_task = None

if TRADE_MODE == "PAPER":
    LIVE_TRADES_FILE = "paper_trades.json"
    WALLET_FILE = None
else:
    LIVE_TRADES_FILE = "live_trades.json"
    WALLET_FILE = "live_wallet.json"

SOL_MINT = "So11111111111111111111111111111111111111112"
IGNORE_MINTS = [
    SOL_MINT, # WSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB", # USDT
]

# --- System Recovery ---

async def restore_active_trades():
    """Called on startup to reload active trades into RAM and restart monitor loops."""
    import dateutil.parser
    init_json()
    
    file_to_load = LIVE_TRADES_FILE
    if not os.path.exists(file_to_load):
        log.info(f"No active trades file found ({file_to_load}). Starting fresh.")
        return
    try:
        with open(file_to_load, 'r') as f:
            trades = json.load(f)
            
        if isinstance(trades, dict):
            trades = list(trades.values())

        max_resume_hours = float(settings_manager.get("MAX_RESUME_AGE_HOURS"))
        now_utc = datetime.now(timezone.utc)
            
        for t in trades:
            token = t.get("token_address") or t.get("token")
            if not token: continue

            # Mode safety check: do not resume PAPER trades into a LIVE engine run
            trade_mode_recorded = t.get("mode", "").upper()
            if _is_live() and trade_mode_recorded == "PAPER":
                log.warning(f"Safety gate: Refusing to resume PAPER position {token[:8]} into LIVE trading run.")
                continue

            entry_time_str = t.get("timestamp_entry") or t.get("entry_time")
            try:
                entry_time = dateutil.parser.isoparse(entry_time_str)
            except Exception:
                entry_time = now_utc

            # Paper positions can be discarded after the configured simulation horizon.
            # Live positions must be reconciled regardless of age; age never proves closure.
            age_hours = (now_utc - entry_time).total_seconds() / 3600.0
            if not _is_live() and age_hours > max_resume_hours:
                log.warning(
                    f"Dropping stale orphaned trade {token[:8]} (age {age_hours:.1f}h > {max_resume_hours}h limit)."
                )
                continue

            position = Position.from_dict(t)
            async with STATE._lock:
                STATE.add_position(token, position)

            wallet = t.get("whale_wallet") or t.get("wallet", "")
            entry_price = t.get("entry_price", 0.0)
            trade_size = t.get("trade_size_usd") or t.get("trade_size", 0.0)
            actual_entry_cost_usd = t.get("actual_entry_cost_usd")
            strategy_order_id = t.get("strategy_order_id")
                
            wallet_address = ""
            if LIVE_TRADING_AVAILABLE and WALLET_PRIVATE_KEY:
                try:
                    wallet_address = str(Keypair.from_base58_string(WALLET_PRIVATE_KEY).pubkey())
                except Exception:
                    wallet_address = os.getenv("WALLET_ADDRESS", "")

            if _is_live():
                pos_engine = str(getattr(position, "execution_engine", "") or "").upper()
                if pos_engine == "JUPITER" and not strategy_order_id:
                    if position.state == PositionState.PENDING_ENTRY:
                        task = asyncio.create_task(monitor_pending_jupiter_buy(token, wallet_address))
                    else:
                        task = asyncio.create_task(
                            monitor_jupiter_live_position(
                                wallet, token, entry_price, entry_time, trade_size, wallet_address,
                                actual_entry_cost_usd=actual_entry_cost_usd,
                                tokens_held=position.tokens_held,
                                token_decimals=position.token_decimals,
                                entry_mid_price=position.entry_mid_price,
                            )
                        )
                elif position.state == PositionState.PENDING_ENTRY:
                    task = asyncio.create_task(monitor_pending_gmgn_buy(token, wallet_address))
                else:
                    task = asyncio.create_task(
                        monitor_gmgn_position(wallet, token, entry_price, entry_time, trade_size, strategy_order_id, wallet_address)
                    )
            else:
                task = asyncio.create_task(
                    monitor_position(wallet, token, entry_price, entry_time, trade_size,
                                     actual_entry_cost_usd=actual_entry_cost_usd,
                                     tokens_held=t.get("tokens_held", 0.0),
                                     token_decimals=t.get("token_decimals"),
                                     entry_mid_price=float(t.get("entry_mid_price") or 0.0))
                )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            
        log.info(f"Restored {len(STATE.active)} active trades in RAM.")
        
        global _dashboard_task
        if _dashboard_task is None:
            _dashboard_task = asyncio.create_task(_live_dashboard_loop())
            
    except Exception as e:
        log.error(f"Failed to restore active trades: {e}")


async def flush_all_state_now():
    """Immediately flushes all in-memory state to disk on bot shutdown."""
    log.info("Flushing all TRAM state to disk for clean shutdown...")
    try:
        async with STATE._lock:
            trades_list = STATE.snapshot_active()
            wallet_bal = STATE.wallet_balance
            wallet_init = STATE.initial_balance
            pending_closed = STATE.closed_trades[:]
            STATE.closed_trades.clear()
            pending_signals = STATE.signal_journal_buffer[:]
            STATE.signal_journal_buffer.clear()

        _save_json_atomic(LIVE_TRADES_FILE, trades_list)
        if TRADE_MODE == "PAPER":
            settings_manager.set_paper_wallet_balance(wallet_bal)
        elif WALLET_FILE:
            _save_json_atomic(WALLET_FILE, {"balance": wallet_bal, "initial": wallet_init})

        if pending_signals:
            try:
                os.makedirs("data", exist_ok=True)
                with open(os.path.join("data", "signal_journal.jsonl"), "a", encoding="utf-8") as sf:
                    for s_rec in pending_signals:
                        sf.write(json.dumps(s_rec) + "\n")
            except Exception as se:
                log.error(f"Failed to append to data/signal_journal.jsonl on shutdown: {se}")

        if pending_closed:
            try:
                with open("ml_training_data.jsonl", "a", encoding="utf-8") as f:
                    for r in pending_closed:
                        f.write(json.dumps(r) + "\n")
            except Exception as ne:
                log.error(f"Failed to append to ml_training_data.jsonl on shutdown: {ne}")

            try:
                existing = []
                if os.path.exists(JSON_FILE):
                    with open(JSON_FILE, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                existing.extend(pending_closed)
                _save_json_atomic(JSON_FILE, existing)
            except Exception as je:
                log.error(f"Failed to mirror to {JSON_FILE} on shutdown: {je}")

        log.info("Shutdown flush completed successfully.")
    except Exception as e:
        log.error(f"Error during shutdown flush: {e}")

# --- Live Trading Core Functions ---


async def get_sol_balance() -> int:
    """Gets the native SOL balance of the wallet in lamports."""
    if not LIVE_TRADING_AVAILABLE or not WALLET_PRIVATE_KEY:
        return 0
    try:
        from connection_pool import get_rpc_client, RPC_BUDGET
        keypair = Keypair.from_base58_string(WALLET_PRIVATE_KEY)
        wallet_pubkey = keypair.pubkey()
        await RPC_BUDGET.acquire(priority="high")
        solana_client = await get_rpc_client()
        resp = await solana_client.get_balance(wallet_pubkey)
        return resp.value
    except Exception as e:
        log.error(f"Error fetching SOL balance: {e}")
        return 0

async def get_spl_token_balance(wallet_pubkey_str: str, token_mint_str: str) -> float:
    """Returns the token balance for a wallet and mint address. Returns 0.0 if balance is 0 or missing."""
    if not LIVE_TRADING_AVAILABLE or not wallet_pubkey_str or not token_mint_str:
        return -1.0
    try:
        from connection_pool import get_rpc_client, RPC_BUDGET
        await RPC_BUDGET.acquire(priority="high")
        solana_client = await get_rpc_client()
        resp = await solana_client.get_token_accounts_by_owner_json_parsed(
            Pubkey.from_string(wallet_pubkey_str),
            TokenAccountOpts(mint=Pubkey.from_string(token_mint_str))
        )
        accounts = resp.value
        if not accounts:
            return 0.0
        amount = 0.0
        for acc in accounts:
            info = acc.account.data.parsed.get("info", {})
            token_amount = info.get("tokenAmount", {})
            amount += float(token_amount.get("uiAmount") or 0.0)
        return amount
    except Exception as e:
        log.debug(f"Error checking SPL token balance: {e}")
        return -1.0

# ─────────────────────────────────────────────────────────────────────────────
# GMGN Live Trade Management (LIVE mode only)
# ─────────────────────────────────────────────────────────────────────────────

async def close_gmgn_trade(
    wallet: str,
    token: str,
    entry_time: datetime,
    entry_price: float,
    exit_price: float,
    trade_size: float,
    reason: str,
    real_profit_usd=None,
    settlement_confirmed: bool = False,
):
    """
    Record a GMGN-executed live trade close to the ML dataset and send Telegram exit alert.
    Called by monitor_gmgn_position when the strategy fires or a timeout sell completes.
    """
    if not settlement_confirmed:
        log.error(
            f"Refusing to close live position {token[:8]} without confirmed settlement."
        )
        return False

    hold_duration = (datetime.now(timezone.utc) - entry_time).total_seconds()
    
    fill_available = real_profit_usd is not None
    if fill_available:
        net_profit_usd = float(real_profit_usd)
        net_profit_pct = (net_profit_usd / trade_size) * 100.0 if trade_size > 0 else 0.0
        real_pct = round(net_profit_pct, 2)
    else:
        # Deduct 1.0% for realistic DEX swap fee & slippage if raw price was used
        net_profit_pct = (((exit_price - entry_price) / entry_price) * 100) - 1.0 if entry_price > 0 else 0.0
        net_profit_usd = trade_size * (net_profit_pct / 100.0)
        real_pct = None

    # Remove from the live dashboard
    async with _dashboard_lock:
        pos = STATE.get_position(token)
        if pos and isinstance(pos, Position):
            pos.mark_closed(exit_price, reason)
        _active_trades.pop(token, None)
    await _persist_active_positions_now()

    if fill_available:
        log.info(
            f"GMGN close {token[:8]} → {reason} | "
            f"REAL GMGN FILL: ${real_profit_usd:.2f} ({real_pct:.2f}%)"
        )
    else:
        log.info(f"GMGN close {token[:8]} → {reason} | Quoted: {net_profit_pct:.2f}% (${net_profit_usd:.2f})")

    trade_record = {
        "timestamp_entry": entry_time.isoformat(),
        "whale_wallet": wallet,
        "token_address": token,
        "entry_usd_price": entry_price,
        "exit_usd_price": exit_price,
        "trade_size_usd": round(trade_size, 2),
        "hold_duration_seconds": int(hold_duration),
        "net_profit_percent": round(net_profit_pct, 2),
        "net_profit_usd": round(net_profit_usd, 4),
        "max_profit_percent": 0.0,   # not tracked in GMGN strategy mode
        "exit_reason": reason,
        "trade_mode": TRADE_MODE,
        "real_entry_cost_usd": None,
        "real_exit_proceeds_usd": None,
        "real_net_profit_usd": round(real_profit_usd, 4) if fill_available else None,
        "real_net_profit_percent": real_pct,
        "fill_data_available": fill_available,
        "execution_engine": "GMGN",
    }

    # Record in RAM (flushed asynchronously by state flush loop)
    STATE.register_token_exit(token, cooldown_minutes=TOKEN_COOLDOWN_MINUTES, net_profit_usd=net_profit_usd)
    STATE.record_daily_pnl(net_profit_usd)
    STATE.record_closed_trade(trade_record)
    send_exit_alert(trade_record)
    return True


def _gmgn_sell_fill(sell_result: dict, fallback_exit_price: float,
                    entry_price: float, trade_size: float):
    """Extract confirmed sell price and profit without inventing confirmation."""
    exit_price = fallback_exit_price
    real_profit = None
    report = sell_result.get("report") or {}
    price_str = report.get("price_usd") or sell_result.get("price_usd") or sell_result.get("price")
    fill_price_available = price_str not in (None, "")
    if price_str not in (None, ""):
        try:
            exit_price = float(price_str)
        except (TypeError, ValueError):
            pass
    profit_str = (
        report.get("realized_profit")
        or report.get("usdt_profit")
        or report.get("profit_usd")
        or sell_result.get("realized_profit")
    )
    if profit_str not in (None, ""):
        try:
            real_profit = float(profit_str)
        except (TypeError, ValueError):
            pass
    if real_profit is None and fill_price_available and exit_price > 0 and entry_price > 0:
        real_profit = trade_size * ((exit_price - entry_price) / entry_price)
    return exit_price, real_profit


async def _persist_active_positions_now():
    """Durably save order IDs at live submission boundaries for restart recovery."""
    async with STATE._lock:
        snapshot = STATE.snapshot_active()
    await asyncio.to_thread(_save_json_atomic, LIVE_TRADES_FILE, snapshot)


async def _attempt_confirmed_gmgn_sell(
    wallet: str,
    token: str,
    entry_time: datetime,
    entry_price: float,
    fallback_exit_price: float,
    trade_size: float,
    reason: str,
    wallet_address: str,
) -> bool:
    """Submit or reconcile one sell and close locally only after confirmation."""
    pos = STATE.get_position(token)
    pending_order_id = getattr(pos, "exit_order_id", None) if isinstance(pos, Position) else None
    new_submission = not pending_order_id

    if (
        isinstance(pos, Position)
        and pos.state == PositionState.PENDING_EXIT
        and not pending_order_id
        and pos.exit_confirmation_status == "SUBMISSION_UNKNOWN"
    ):
        balance = await get_spl_token_balance(wallet_address, token)
        if balance == 0.0:
            log.warning(
                f"GMGN sell submission for {token[:8]} had no order ID, but the on-chain "
                "token balance is now zero. Closing by balance reconciliation."
            )
            return await close_gmgn_trade(
                wallet, token, entry_time, entry_price, fallback_exit_price,
                trade_size, f"{pos.exit_reason or reason}_BALANCE_RECONCILED", None,
                settlement_confirmed=True,
            )
        return False

    if pending_order_id:
        sell_result = await wait_for_order_confirmed(pending_order_id, max_wait_seconds=15)
        sell_result["order_id"] = pending_order_id
    else:
        if isinstance(pos, Position):
            if pos.can_exit():
                pos.begin_exit(reason)
            elif pos.state != PositionState.PENDING_EXIT:
                return False
        sell_result = await execute_gmgn_sell_all(wallet_address, token)
        pending_order_id = sell_result.get("order_id")
        if isinstance(pos, Position) and pending_order_id:
            pos.exit_order_id = str(pending_order_id)
            pos.exit_confirmation_status = str(sell_result.get("status") or "PENDING")
            await _persist_active_positions_now()

    if not sell_result.get("confirmed"):
        status = str(sell_result.get("status") or sell_result.get("_error") or "UNKNOWN")
        if isinstance(pos, Position):
            pos.exit_confirmation_status = status.upper()
            if status.lower() in ("failed", "expired"):
                pos.exit_order_id = None
                pos.revert_exit()
                await _persist_active_positions_now()
            elif not pending_order_id:
                # The process may have submitted before its response timed out. Without
                # an order ID, resubmission could double-sell; reconcile by balance only.
                pos.exit_confirmation_status = "SUBMISSION_UNKNOWN"
                await _persist_active_positions_now()
        if new_submission:
            log.critical(
                f"GMGN sell for {token[:8]} is not confirmed (status={status}). "
                "Position remains open in exposure accounting; the original order will be reconciled."
            )
            send_error_alert(
                f"🚨 GMGN SELL NOT CONFIRMED\n"
                f"Token: {token[:8]}...\n"
                f"Order: {pending_order_id or 'not returned'}\n"
                f"Status: {status}\n"
                f"Position remains tracked; no duplicate close was recorded."
            )
        return False

    if isinstance(pos, Position):
        pos.exit_confirmation_status = "CONFIRMED"
    exit_price, real_profit = _gmgn_sell_fill(
        sell_result, fallback_exit_price, entry_price, trade_size
    )
    return await close_gmgn_trade(
        wallet, token, entry_time, entry_price, exit_price,
        trade_size, reason, real_profit, settlement_confirmed=True,
    )


def _gmgn_confirmed_entry_price(confirmation: dict, fallback: float) -> float:
    value = (
        confirmation.get("price_usd")
        or confirmation.get("price")
        or (confirmation.get("report") or {}).get("price_usd")
    )
    try:
        return float(value) if value not in (None, "") else fallback
    except (TypeError, ValueError):
        return fallback


async def monitor_pending_gmgn_buy(token: str, wallet_address: str):
    """Reconcile a submitted buy until it is confirmed or terminally rejected."""
    while True:
        pos = STATE.get_position(token)
        if not isinstance(pos, Position) or pos.state != PositionState.PENDING_ENTRY:
            return
        order_id = pos.entry_order_id
        if not order_id:
            balance = await get_spl_token_balance(wallet_address, token)
            if balance > 0:
                pos.entry_confirmation_status = "BALANCE_CONFIRMED"
                pos.strategy_order_id = "POLLING_FALLBACK"
                pos.transition_to(PositionState.OPEN)
                await _persist_active_positions_now()
                log.warning(
                    f"GMGN buy submission for {token[:8]} timed out without an order ID, "
                    "but an on-chain token balance is now present. Monitoring as an open position."
                )
                send_trade_alert({
                    "token": token,
                    "side": "BUY",
                    "mode": TRADE_MODE,
                    "wallet": pos.wallet,
                    "amount": f"${pos.trade_size:.2f} via GMGN (balance-confirmed after timeout)",
                })
                await monitor_gmgn_position(
                    pos.wallet, token, pos.entry_price,
                    datetime.fromisoformat(pos.entry_time), pos.trade_size,
                    pos.strategy_order_id, wallet_address,
                )
                return
            await asyncio.sleep(10.0)
            continue

        result = await wait_for_order_confirmed(order_id, max_wait_seconds=30)
        status = str(result.get("status") or "UNKNOWN")
        pos.entry_confirmation_status = status.upper()

        if result.get("confirmed"):
            pos.entry_price = _gmgn_confirmed_entry_price(result, pos.entry_price)
            pos.current_price = pos.entry_price
            pos.entry_confirmation_status = "CONFIRMED"
            pos.transition_to(PositionState.OPEN)
            await _persist_active_positions_now()
            log.info(f"Late GMGN buy confirmation reconciled for {token[:8]} (order {order_id}).")
            send_trade_alert({
                "token": token,
                "side": "BUY",
                "mode": TRADE_MODE,
                "wallet": pos.wallet,
                "amount": f"${pos.trade_size:.2f} via GMGN (late confirmation reconciled)",
            })
            await monitor_gmgn_position(
                pos.wallet, token, pos.entry_price,
                datetime.fromisoformat(pos.entry_time), pos.trade_size,
                pos.strategy_order_id, wallet_address,
            )
            return

        if status.lower() in ("failed", "expired"):
            pos.transition_to(PositionState.FAILED)
            async with _dashboard_lock:
                STATE.remove_position(token)
            await _persist_active_positions_now()
            log.error(f"GMGN buy {order_id} ended as {status}; released reserved exposure for {token[:8]}.")
            return

        await asyncio.sleep(10.0)


async def monitor_gmgn_position(
    wallet: str,
    token: str,
    entry_price: float,
    entry_time: datetime,
    trade_size: float,
    strategy_order_id,   # str | None
    wallet_address: str,
):
    """
    Monitor a live GMGN position by polling the strategy (TP/SL) order status.
    """
    log.info(
        f"GMGN MONITOR: {token[:8]}... | strategy={strategy_order_id or 'N/A (fallback mode)'}"
    )

    # ── Fallback: no strategy_order_id or POLLING_FALLBACK → price-polling + GMGN sell ──
    if not strategy_order_id or "POLLING" in str(strategy_order_id):
        log.warning(
            f"GMGN: No native strategy order for {token[:8]} ({strategy_order_id or 'None'}). "
            f"Falling back to price-polling with trailing stop & on-chain balance checks."
        )
        last_price = entry_price
        max_profit = 0.0
        last_balance_check = 0.0
        import time
        while True:
            await asyncio.sleep(POLL_INTERVAL + random.uniform(0.1, 1.5))
            elapsed = (datetime.now(timezone.utc) - entry_time).total_seconds()

            pending_pos = STATE.get_position(token)
            if isinstance(pending_pos, Position) and pending_pos.exit_order_id:
                if await _attempt_confirmed_gmgn_sell(
                    wallet, token, entry_time, entry_price, last_price,
                    trade_size, pending_pos.exit_reason or "EXIT_RECONCILIATION", wallet_address,
                ):
                    break
                continue

            # Check if GMGN natively executed the Stop-Loss / Take-Profit on-chain (balance = 0)
            if elapsed > 8.0 and (time.time() - last_balance_check > 10.0) and wallet_address:
                last_balance_check = time.time()
                bal = await get_spl_token_balance(wallet_address, token)
                if bal == 0.0:
                    if entry_price > 0 and last_price > 0:
                        move_pct = ((last_price - entry_price) / entry_price) * 100
                        inferred = "TAKE_PROFIT" if move_pct >= 0 else "STOP_LOSS"
                    else:
                        inferred = "GMGN_CLOSED"
                    log.info(
                        f"GMGN: On-chain token balance for {token[:8]} is 0 — GMGN closed the position. "
                        f"Reason inferred from last price as {inferred}."
                    )
                    await close_gmgn_trade(
                        wallet, token, entry_time, entry_price, last_price,
                        trade_size, f"{inferred}_INFERRED", None,
                        settlement_confirmed=True,
                    )
                    break

            # Panic sell check (triggered by Telegram UI → gmgn_panic.json)
            if os.path.exists("gmgn_panic.json"):
                try:
                    with open("gmgn_panic.json", "r") as f:
                        panic_data = json.load(f)
                    if panic_data.get("panic_timestamp", 0) > entry_time.timestamp():
                        log.warning(f"GMGN: PANIC SELL triggered for {token[:8]}!")
                        if await _attempt_confirmed_gmgn_sell(
                            wallet, token, entry_time, entry_price, last_price,
                            trade_size, "PANIC_SELL", wallet_address,
                        ):
                            break
                        continue
                except Exception as e:
                    log.warning(f"GMGN: Failed to read gmgn_panic.json: {e}")

            exit_reason = STATE.pop_exit_request(token)
            exit_price = last_price

            if exit_reason:
                pass
            elif TIMEOUT_ENABLED and elapsed >= MAX_HOLD_SECONDS:
                exit_reason = "TIMEOUT"
            else:
                current_price = await get_live_price(token)
                if current_price > 0:
                    last_price = current_price
                    pos = STATE.get_position(token)
                    if isinstance(pos, Position):
                        pos.elapsed = int(elapsed)
                        should_exit, trigger = pos.update_price(
                            current_price,
                            TAKE_PROFIT_PCT,
                            STOP_LOSS_PCT,
                            trailing_stop_enabled=TRAILING_STOP_ENABLED,
                            trailing_activation_pct=TRAILING_STOP_ACTIVATION_PCT,
                            trailing_callback_pct=TRAILING_STOP_CALLBACK_PCT,
                        )
                        max_profit = pos.max_profit
                        if should_exit:
                            exit_reason = trigger
                            exit_price = current_price
                    else:
                        profit_pct = ((current_price - entry_price) / entry_price) * 100
                        if profit_pct > max_profit:
                            max_profit = profit_pct
                        async with _dashboard_lock:
                            if token in _active_trades:
                                _active_trades[token]["current_price"] = current_price
                                _active_trades[token]["profit_pct"] = profit_pct
                                _active_trades[token]["max_profit"] = max_profit
                                _active_trades[token]["elapsed"] = int(elapsed)
                        if profit_pct >= TAKE_PROFIT_PCT:
                            exit_reason = "TAKE_PROFIT"
                            exit_price = current_price
                        elif profit_pct <= STOP_LOSS_PCT:
                            exit_reason = "STOP_LOSS"
                            exit_price = current_price

            if exit_reason:
                log.info(f"GMGN fallback: {exit_reason} for {token[:8]}. Selling via GMGN...")
                if await _attempt_confirmed_gmgn_sell(
                    wallet, token, entry_time, entry_price, exit_price,
                    trade_size, exit_reason, wallet_address,
                ):
                    break
                continue
        return

    # ── Strategy mode: poll GMGN every 30 seconds ─────────────────────────────
    last_gmgn_poll = 0
    max_profit = 0.0
    
    while True:
        await asyncio.sleep(POLL_INTERVAL + random.uniform(0.1, 1.5))
        
        current_time = datetime.now(timezone.utc)
        elapsed = (current_time - entry_time).total_seconds()

        pending_pos = STATE.get_position(token)
        if isinstance(pending_pos, Position) and pending_pos.exit_order_id:
            if await _attempt_confirmed_gmgn_sell(
                wallet, token, entry_time, entry_price,
                pending_pos.current_price or entry_price, trade_size,
                pending_pos.exit_reason or "EXIT_RECONCILIATION", wallet_address,
            ):
                break
            continue
        
        # 1. Update the UI Dashboard frequently
        current_price = await get_live_price(token)
        if current_price > 0:
            profit_pct = ((current_price - entry_price) / entry_price) * 100
            profit_usd = trade_size * (profit_pct / 100)
            if profit_pct > max_profit:
                max_profit = profit_pct
                
            async with _dashboard_lock:
                if token in _active_trades:
                    _active_trades[token]["current_price"] = current_price
                    _active_trades[token]["profit_pct"] = profit_pct
                    _active_trades[token]["profit_usd"] = profit_usd
                    _active_trades[token]["max_profit"] = max_profit
                    _active_trades[token]["elapsed"] = int(elapsed)

        # Timeout check
        if TIMEOUT_ENABLED and elapsed >= MAX_HOLD_SECONDS:
            log.info(f"GMGN: Timeout for {token[:8]}. Cancelling strategy + force selling...")
            await cancel_strategy_order(wallet_address, strategy_order_id)
            if await _attempt_confirmed_gmgn_sell(
                wallet, token, entry_time, entry_price, entry_price,
                trade_size, "TIMEOUT", wallet_address,
            ):
                break
            continue

        # Whale-sold / external exit request
        requested = STATE.pop_exit_request(token)
        if requested:
            log.info(f"GMGN: {requested} for {token[:8]}. Cancelling strategy + selling...")
            await cancel_strategy_order(wallet_address, strategy_order_id)
            if await _attempt_confirmed_gmgn_sell(
                wallet, token, entry_time, entry_price, entry_price,
                trade_size, requested, wallet_address,
            ):
                break
            continue

        # Panic sell check (triggered by Telegram UI → gmgn_panic.json)
        if os.path.exists("gmgn_panic.json"):
            try:
                with open("gmgn_panic.json", "r") as f:
                    panic_data = json.load(f)
                if panic_data.get("panic_timestamp", 0) > entry_time.timestamp():
                    log.warning(f"GMGN: PANIC SELL triggered for {token[:8]}!")
                    await cancel_strategy_order(wallet_address, strategy_order_id)
                    if await _attempt_confirmed_gmgn_sell(
                        wallet, token, entry_time, entry_price, entry_price,
                        trade_size, "PANIC_SELL", wallet_address,
                    ):
                        break
                    continue
            except Exception as e:
                log.warning(f"GMGN: Failed to read gmgn_panic.json: {e}")

        # Fallback Python price-polling when strategy_order_id is missing or POLLING_FALLBACK
        if not strategy_order_id or "POLLING" in str(strategy_order_id):
            current_price = await get_live_price(token)
            if current_price > 0 and entry_price > 0:
                profit_pct = ((current_price - entry_price) / entry_price) * 100
                profit_usd = trade_size * (profit_pct / 100.0)
                
                async with _dashboard_lock:
                    if token in _active_trades:
                        _active_trades[token]["current_price"] = current_price
                        _active_trades[token]["profit_pct"] = profit_pct
                        _active_trades[token]["profit_usd"] = profit_usd
                        _active_trades[token]["elapsed"] = int(elapsed)

                if profit_pct >= TAKE_PROFIT_PCT:
                    log.info(f"GMGN POLLING FALLBACK: Take Profit (+{profit_pct:.1f}%) hit for {token[:8]}! Executing sell...")
                    if await _attempt_confirmed_gmgn_sell(
                        wallet, token, entry_time, entry_price, current_price,
                        trade_size, "TAKE_PROFIT", wallet_address,
                    ):
                        break
                    continue
                elif profit_pct <= STOP_LOSS_PCT:
                    log.info(f"GMGN POLLING FALLBACK: Stop Loss ({profit_pct:.1f}%) hit for {token[:8]}! Executing sell...")
                    if await _attempt_confirmed_gmgn_sell(
                        wallet, token, entry_time, entry_price, current_price,
                        trade_size, "STOP_LOSS", wallet_address,
                    ):
                        break
                    continue
            continue

        # Poll strategy status every 30s to avoid rate limits
        if current_time.timestamp() - last_gmgn_poll >= 30.0:
            last_gmgn_poll = current_time.timestamp()
            try:
                strategy = await get_strategy_status(strategy_order_id, token)
            except Exception as e:
                log.warning(f"GMGN: Error polling strategy {strategy_order_id}: {e}. Retrying next cycle.")
                continue
    
            if strategy is None:
                log.debug(f"GMGN: Strategy {strategy_order_id[:8]} not found yet. Elapsed {elapsed:.0f}s.")
                continue
    
            status = strategy.get("status", "")
    
            if status == "closed":
                # Strategy executed — extract exit data
                close_price_str = strategy.get("close_price", "")
                exit_price = float(close_price_str) if close_price_str else entry_price
    
                reason_code = strategy.get("reason_code", "").lower()
                if "profit" in reason_code:
                    exit_reason = "TAKE_PROFIT"
                elif "loss" in reason_code:
                    exit_reason = "STOP_LOSS"
                else:
                    exit_reason = reason_code.upper() or "GMGN_CLOSED"
    
                # Real P&L from GMGN order_statistic
                stat = strategy.get("order_statistic", {})
                profit_str = stat.get("usdt_profit", "")
                real_profit_usd = float(profit_str) if profit_str else None
    
                log.info(
                    f"GMGN: Strategy {strategy_order_id[:8]} CLOSED → {exit_reason} | "
                    f"exit_price={exit_price} | real_profit=${real_profit_usd}"
                )
    
                await close_gmgn_trade(
                    wallet, token, entry_time, entry_price, exit_price,
                    trade_size, exit_reason, real_profit_usd,
                    settlement_confirmed=True,
                )
                break
    
            log.debug(
                f"GMGN strategy {strategy_order_id[:8]} for {token[:8]} → {status} | "
                f"elapsed {elapsed:.0f}s"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Direct Jupiter LIVE Trade Management (On-Chain + Hardened 2s Local Monitor)
# ─────────────────────────────────────────────────────────────────────────────

def _is_urgent_exit_reason(reason: str) -> bool:
    r = str(reason or "").upper()
    return r.startswith(("STOP_LOSS", "PANIC_SELL", "WHALE_SOLD", "DEAD_VOLUME", "DEAD_TOKEN"))


def _check_live_panic_triggered(entry_ts: float) -> bool:
    """Checks both panic.json and gmgn_panic.json written by Telegram/Web Panic Sell."""
    for fname in ("panic.json", "gmgn_panic.json"):
        if not os.path.exists(fname):
            continue
        try:
            with open(fname, "r", encoding="utf-8") as f:
                pdata = json.load(f)
            if float(pdata.get("panic_timestamp", 0) or 0) > entry_ts:
                return True
        except Exception as e:
            log.warning(f"JUPITER LIVE: Failed to read {fname}: {e}")
    return False


async def close_live_jupiter_trade(
    wallet: str,
    token: str,
    entry_time: datetime,
    entry_price: float,
    exit_price: float,
    max_profit: float,
    trade_size: float,
    reason: str,
    real_entry_cost_usd: Optional[float] = None,
    real_exit_proceeds_usd: Optional[float] = None,
    tokens_held: float = 0.0,
    token_decimals: Optional[int] = None,
    exit_signature: Optional[str] = None,
    settlement_confirmed: bool = False,
) -> bool:
    """
    Record a confirmed on-chain Jupiter LIVE trade close to the ML dataset and notify Telegram.
    Refuses to close locally unless on-chain settlement has been confirmed.
    """
    if not settlement_confirmed:
        log.error(
            f"Refusing to close live Jupiter position {token[:8]} without confirmed on-chain settlement."
        )
        return False

    hold_duration = (datetime.now(timezone.utc) - entry_time).total_seconds()
    entry_cost = float(real_entry_cost_usd) if (real_entry_cost_usd and real_entry_cost_usd > 0) else float(trade_size)
    fill_available = real_exit_proceeds_usd is not None and entry_cost > 0

    if fill_available:
        net_profit_usd = float(real_exit_proceeds_usd) - entry_cost
        net_profit_pct = (net_profit_usd / entry_cost) * 100.0 if entry_cost > 0 else 0.0
        real_pct = round(net_profit_pct, 2)
    else:
        net_profit_pct = (((exit_price - entry_price) / entry_price) * 100.0) - 1.0 if entry_price > 0 else 0.0
        net_profit_usd = entry_cost * (net_profit_pct / 100.0)
        real_pct = None

    async with _dashboard_lock:
        pos = STATE.get_position(token)
        if pos and isinstance(pos, Position):
            pos.mark_closed(exit_price, reason)
        _active_trades.pop(token, None)
    await _persist_active_positions_now()

    if fill_available:
        log.info(
            f"JUPITER LIVE close {token[:8]} → {reason} | "
            f"ON-CHAIN FILL: ${net_profit_usd:+.2f} ({real_pct:+.2f}%) | "
            f"cost=${entry_cost:.2f} proceeds=${real_exit_proceeds_usd:.2f}"
        )
    else:
        log.info(
            f"JUPITER LIVE close {token[:8]} → {reason} | "
            f"Est: {net_profit_pct:+.2f}% (${net_profit_usd:+.2f})"
        )

    trade_record = {
        "timestamp_entry": entry_time.isoformat(),
        "whale_wallet": wallet,
        "token_address": token,
        "entry_usd_price": entry_price,
        "exit_usd_price": exit_price,
        "trade_size_usd": round(trade_size, 2),
        "hold_duration_seconds": int(hold_duration),
        "net_profit_percent": round(net_profit_pct, 2),
        "net_profit_usd": round(net_profit_usd, 4),
        "max_profit_percent": round(float(max_profit or 0.0), 2),
        "exit_reason": reason,
        "trade_mode": TRADE_MODE,
        "real_entry_cost_usd": round(entry_cost, 4),
        "real_exit_proceeds_usd": round(float(real_exit_proceeds_usd), 4) if fill_available else None,
        "real_net_profit_usd": round(net_profit_usd, 4) if fill_available else None,
        "real_net_profit_percent": real_pct,
        "fill_data_available": fill_available,
        "pricing_source": "jupiter_onchain_fill" if fill_available else "dexscreener_reconciled",
        "tokens_held": tokens_held,
        "token_decimals": token_decimals,
        "exit_signature": exit_signature,
        "execution_engine": "JUPITER",
    }

    STATE.register_token_exit(token, cooldown_minutes=TOKEN_COOLDOWN_MINUTES, net_profit_usd=net_profit_usd)
    STATE.record_daily_pnl(net_profit_usd)
    STATE.record_closed_trade(trade_record)
    send_exit_alert(trade_record)
    return True


async def _attempt_confirmed_jupiter_sell(
    wallet: str,
    token: str,
    entry_time: datetime,
    entry_price: float,
    fallback_exit_price: float,
    max_profit: float,
    trade_size: float,
    reason: str,
    wallet_address: str,
    actual_entry_cost_usd: Optional[float] = None,
    tokens_held: float = 0.0,
    token_decimals: Optional[int] = None,
) -> bool:
    """
    Submit or reconcile one direct Jupiter on-chain sell and close locally ONLY after confirmation.
    Prevents double-selling by reconciling any in-flight exit signature before re-submitting.
    """
    pos = STATE.get_position(token)
    pending_sig = getattr(pos, "exit_order_id", None) if isinstance(pos, Position) else None
    new_submission = not pending_sig

    if pending_sig:
        conf = await wait_for_jupiter_tx_confirmed(pending_sig, max_wait_seconds=15.0)
        if conf.get("confirmed"):
            sol_price = await get_sol_price_usd()
            deltas = await extract_jupiter_fill_deltas(pending_sig, wallet_address, token)
            sol_rec = (
                float(deltas["sol_delta"])
                if (deltas.get("ok") and deltas.get("sol_delta") is not None and deltas["sol_delta"] > 0)
                else None
            )
            proceeds_usd = (sol_rec * sol_price) if (sol_rec is not None and sol_price > 0) else None
            exit_px = (proceeds_usd / tokens_held) if (proceeds_usd and tokens_held > 0) else fallback_exit_price
            if isinstance(pos, Position):
                pos.exit_confirmation_status = "CONFIRMED"
            return await close_live_jupiter_trade(
                wallet, token, entry_time, entry_price, exit_px, max_profit, trade_size,
                pos.exit_reason or reason if isinstance(pos, Position) else reason,
                real_entry_cost_usd=actual_entry_cost_usd,
                real_exit_proceeds_usd=proceeds_usd,
                tokens_held=tokens_held,
                token_decimals=token_decimals,
                exit_signature=pending_sig,
                settlement_confirmed=True,
            )

        status = str(conf.get("status") or "UNKNOWN")
        if status.lower() in ("failed", "expired"):
            # Confirmed not landed — safe to clear signature and retry on next cycle
            if isinstance(pos, Position):
                pos.exit_order_id = None
                pos.exit_confirmation_status = status.upper()
                pos.revert_exit()
                await _persist_active_positions_now()
            log.warning(f"JUPITER LIVE sell tx {pending_sig[:12]} ended as {status}; reverting to retry.")
            return False

        # Still pending/unknown: check if balance already hit zero
        bal = await get_jupiter_token_balance_raw(wallet_address, token)
        if bal.get("ok") and bal["raw_amount"] == 0:
            if isinstance(pos, Position):
                pos.exit_confirmation_status = "BALANCE_RECONCILED"
            return await close_live_jupiter_trade(
                wallet, token, entry_time, entry_price, fallback_exit_price, max_profit, trade_size,
                f"{(pos.exit_reason if isinstance(pos, Position) and pos.exit_reason else reason)}_BALANCE_RECONCILED",
                real_entry_cost_usd=actual_entry_cost_usd,
                real_exit_proceeds_usd=None,
                tokens_held=tokens_held,
                token_decimals=token_decimals,
                exit_signature=pending_sig,
                settlement_confirmed=True,
            )
        return False

    # Fresh sell submission
    if isinstance(pos, Position):
        if pos.can_exit():
            pos.begin_exit(reason)
        elif pos.state != PositionState.PENDING_EXIT:
            return False

    urgent = _is_urgent_exit_reason(reason)
    sell_result = await execute_jupiter_sell_all(WALLET_PRIVATE_KEY, token, urgent=urgent)
    sig = sell_result.get("signature")
    if isinstance(pos, Position) and sig:
        pos.exit_order_id = str(sig)
        pos.exit_confirmation_status = str(sell_result.get("status") or "PENDING").upper()
        await _persist_active_positions_now()

    if not sell_result.get("confirmed"):
        status = str(sell_result.get("status") or sell_result.get("_error") or "UNKNOWN")
        if isinstance(pos, Position):
            pos.exit_confirmation_status = status.upper()
            if status.lower() in ("failed", "expired", "no_route", "build_failed", "sign_failed", "send_failed"):
                pos.exit_order_id = None
                pos.revert_exit()
                await _persist_active_positions_now()
            elif not sig:
                pos.exit_confirmation_status = "SUBMISSION_UNKNOWN"
                await _persist_active_positions_now()
        if new_submission:
            log.critical(
                f"JUPITER LIVE sell for {token[:8]} not confirmed (status={status}, sig={sig or 'none'}). "
                "Position remains tracked for reconciliation/retry."
            )
            send_error_alert(
                f"🚨 JUPITER LIVE SELL NOT CONFIRMED\n"
                f"Token: {token[:8]}...\n"
                f"Reason: {reason}\n"
                f"Sig: {sig[:16] + '...' if sig else 'not returned'}\n"
                f"Status: {status}\n"
                f"Bot will keep reconciling/retrying automatically."
            )
        return False

    sol_price = await get_sol_price_usd()
    sol_received = sell_result.get("sol_received")
    proceeds_usd = (float(sol_received) * sol_price) if (sol_received is not None and sol_price > 0) else None
    tokens_sold = float(sell_result.get("tokens_sold") or tokens_held or 0.0)
    exit_px = (proceeds_usd / tokens_sold) if (proceeds_usd and tokens_sold > 0) else fallback_exit_price

    if isinstance(pos, Position):
        pos.exit_confirmation_status = "CONFIRMED"
    final_reason = f"{reason}_BALANCE_RECONCILED" if sell_result.get("already_zero") else reason
    return await close_live_jupiter_trade(
        wallet, token, entry_time, entry_price, exit_px, max_profit, trade_size, final_reason,
        real_entry_cost_usd=actual_entry_cost_usd,
        real_exit_proceeds_usd=proceeds_usd,
        tokens_held=tokens_sold or tokens_held,
        token_decimals=token_decimals,
        exit_signature=sig,
        settlement_confirmed=True,
    )


async def monitor_pending_jupiter_buy(token: str, wallet_address: str):
    """Reconcile an in-flight Jupiter LIVE buy until confirmed or terminally failed/expired."""
    while True:
        pos = STATE.get_position(token)
        if not isinstance(pos, Position) or pos.state != PositionState.PENDING_ENTRY:
            return
        sig = pos.entry_order_id

        if sig:
            conf = await wait_for_jupiter_tx_confirmed(sig, max_wait_seconds=25.0)
            status = str(conf.get("status") or "UNKNOWN")
            pos.entry_confirmation_status = status.upper()

            if conf.get("confirmed"):
                sol_price = await get_sol_price_usd()
                deltas = await extract_jupiter_fill_deltas(sig, wallet_address, token)
                if deltas.get("ok") and deltas.get("token_delta_ui") and deltas["token_delta_ui"] > 0:
                    pos.tokens_held = float(deltas["token_delta_ui"])
                if deltas.get("ok") and deltas.get("decimals") is not None:
                    pos.token_decimals = int(deltas["decimals"])
                if deltas.get("ok") and deltas.get("sol_delta") is not None and deltas["sol_delta"] < 0 and sol_price > 0:
                    pos.actual_entry_cost_usd = abs(float(deltas["sol_delta"])) * sol_price
                    if pos.tokens_held > 0:
                        pos.entry_price = pos.actual_entry_cost_usd / pos.tokens_held
                        pos.current_price = pos.entry_price
                pos.entry_confirmation_status = "CONFIRMED"
                pos.transition_to(PositionState.OPEN)
                await _persist_active_positions_now()
                log.info(f"Late JUPITER LIVE buy confirmed for {token[:8]} (sig {sig[:12]}).")
                send_trade_alert({
                    "token": token,
                    "side": "BUY",
                    "mode": TRADE_MODE,
                    "wallet": pos.wallet,
                    "amount": f"${pos.trade_size:.2f} via Jupiter (late confirmation reconciled)",
                })
                await monitor_jupiter_live_position(
                    pos.wallet, token, pos.entry_price,
                    datetime.fromisoformat(pos.entry_time), pos.trade_size, wallet_address,
                    actual_entry_cost_usd=pos.actual_entry_cost_usd,
                    tokens_held=pos.tokens_held,
                    token_decimals=pos.token_decimals,
                    entry_mid_price=pos.entry_mid_price,
                )
                return

            if status.lower() in ("failed", "expired"):
                bal = await get_jupiter_token_balance_raw(wallet_address, token)
                if not bal.get("ok") or bal["raw_amount"] == 0:
                    pos.transition_to(PositionState.FAILED)
                    async with _dashboard_lock:
                        STATE.remove_position(token)
                    await _persist_active_positions_now()
                    log.error(f"JUPITER LIVE buy {sig[:12]} ended as {status}; exposure released for {token[:8]}.")
                    return

        # Fallback balance check (if submission_unknown or RPC status lagged)
        bal = await get_jupiter_token_balance_raw(wallet_address, token)
        if bal.get("ok") and bal["raw_amount"] > 0:
            pos.tokens_held = bal["ui_amount"]
            if bal.get("decimals") is not None:
                pos.token_decimals = int(bal["decimals"])
            pos.entry_confirmation_status = "BALANCE_CONFIRMED"
            pos.transition_to(PositionState.OPEN)
            await _persist_active_positions_now()
            log.warning(f"JUPITER LIVE buy for {token[:8]} reconciled via on-chain token balance ({pos.tokens_held:.4f}).")
            send_trade_alert({
                "token": token,
                "side": "BUY",
                "mode": TRADE_MODE,
                "wallet": pos.wallet,
                "amount": f"${pos.trade_size:.2f} via Jupiter (balance-confirmed)",
            })
            await monitor_jupiter_live_position(
                pos.wallet, token, pos.entry_price,
                datetime.fromisoformat(pos.entry_time), pos.trade_size, wallet_address,
                actual_entry_cost_usd=pos.actual_entry_cost_usd,
                tokens_held=pos.tokens_held,
                token_decimals=pos.token_decimals,
                entry_mid_price=pos.entry_mid_price,
            )
            return

        await asyncio.sleep(8.0)


async def monitor_jupiter_live_position(
    wallet: str,
    token: str,
    entry_price: float,
    entry_time: datetime,
    trade_size: float,
    wallet_address: str,
    actual_entry_cost_usd: Optional[float] = None,
    tokens_held: float = 0.0,
    token_decimals: Optional[int] = None,
    entry_mid_price: float = 0.0,
):
    """
    Hardened 2-second local monitor for direct Jupiter LIVE positions:
      - Enforces TP (+TAKE_PROFIT_PCT), Hard SL (STOP_LOSS_PCT), Trailing Stop,
        Timeout, instant WHALE_SOLD exits, and Telegram PANIC_SELL.
      - Dual-source SL defense: polls DexScreener every POLL_INTERVAL (~2s) AND checks
        executable Jupiter sell quote every 3rd loop (~6s) so lagging oracles never miss a dump,
        while rejecting phantom TP/SL glitches.
      - Periodically verifies live on-chain SPL balance so manual sells reconcile cleanly.
      - Uses escalating slippage ladder (5% -> 15% -> 30%) on urgent SL/panic/whale exits.
    """
    import time as _time

    trigger_ref = entry_mid_price if entry_mid_price > 0 else entry_price
    log.info(
        f"JUPITER LIVE MONITOR started: {token[:8]}... | fill=${entry_price:.8f} (mid=${trigger_ref:.8f}) | "
        f"${trade_size:.2f} ({tokens_held:.4f} tokens) | TP +{TAKE_PROFIT_PCT:.0f}% / SL {STOP_LOSS_PCT:.0f}%"
    )
    last_price = trigger_ref
    max_profit = 0.0
    failed_api_calls = 0
    last_price_change_ts = _time.monotonic()
    loop_count = 0
    last_balance_check = 0.0
    # Use actual on-chain entry cost basis for trailing-stop activation so a pullback after
    # activation actually locks real net profit instead of exiting underwater on mid-vs-fill drift.
    live_trailing_ref = max(entry_price, trigger_ref)
    live_trailing_activation_pct = max(float(TRAILING_STOP_ACTIVATION_PCT), 10.0)

    while True:
        await asyncio.sleep(POLL_INTERVAL + random.uniform(0.05, 0.5))
        loop_count += 1
        elapsed = (datetime.now(timezone.utc) - entry_time).total_seconds()

        # 1. Reconcile any in-flight exit signature before taking new action
        pending_pos = STATE.get_position(token)
        if pending_pos is None:
            return
        if isinstance(pending_pos, Position) and pending_pos.exit_order_id:
            if await _attempt_confirmed_jupiter_sell(
                wallet, token, entry_time, entry_price, last_price, max_profit,
                trade_size, pending_pos.exit_reason or "EXIT_RECONCILIATION", wallet_address,
                actual_entry_cost_usd=actual_entry_cost_usd,
                tokens_held=pending_pos.tokens_held or tokens_held,
                token_decimals=pending_pos.token_decimals if pending_pos.token_decimals is not None else token_decimals,
            ):
                break
            continue

        # 2. Periodic on-chain balance verification (~12s) to detect manual/external closes
        if elapsed > 10.0 and (_time.time() - last_balance_check >= 12.0) and wallet_address:
            last_balance_check = _time.time()
            bal = await get_jupiter_token_balance_raw(wallet_address, token)
            if bal.get("ok"):
                if bal["raw_amount"] == 0:
                    move_pct = ((last_price - entry_price) / entry_price) * 100.0 if (entry_price > 0 and last_price > 0) else 0.0
                    inferred = "MANUAL_OR_EXTERNAL_PROFIT" if move_pct >= 0 else "MANUAL_OR_EXTERNAL_LOSS"
                    log.info(f"JUPITER LIVE: On-chain balance for {token[:8]} is 0 — closing as {inferred}.")
                    await close_live_jupiter_trade(
                        wallet, token, entry_time, entry_price, last_price, max_profit,
                        trade_size, inferred,
                        real_entry_cost_usd=actual_entry_cost_usd,
                        real_exit_proceeds_usd=None,
                        tokens_held=tokens_held,
                        token_decimals=token_decimals,
                        settlement_confirmed=True,
                    )
                    break
                elif tokens_held <= 0 and bal["ui_amount"] > 0:
                    tokens_held = bal["ui_amount"]
                    if bal.get("decimals") is not None:
                        token_decimals = int(bal["decimals"])
                    if isinstance(pending_pos, Position):
                        pending_pos.tokens_held = tokens_held
                        if token_decimals is not None:
                            pending_pos.token_decimals = token_decimals

        # 3. Determine exit trigger (Panic > Whale Sold > Timeout > Price/Executable Quote)
        exit_reason = None
        exit_price = last_price

        if _check_live_panic_triggered(entry_time.timestamp()):
            log.warning(f"🚨 JUPITER LIVE: PANIC SELL triggered for {token[:8]}!")
            exit_reason = "PANIC_SELL"
        else:
            requested = STATE.pop_exit_request(token)
            if requested:
                log.info(f"JUPITER LIVE: Exit requested for {token[:8]} ({requested}).")
                exit_reason = requested
            elif TIMEOUT_ENABLED and elapsed >= MAX_HOLD_SECONDS:
                exit_reason = "TIMEOUT"

        # 4. Price polling (DexScreener mid + periodic Jupiter executable sell quote)
        if not exit_reason:
            current_price = await get_live_price(token)
            if current_price <= 0:
                failed_api_calls += 1
                if failed_api_calls >= 30:
                    exit_reason = "DEAD_TOKEN_API"
            else:
                failed_api_calls = 0
                if current_price != last_price:
                    last_price_change_ts = _time.monotonic()
                elif (_time.monotonic() - last_price_change_ts) >= 900.0 and current_price <= live_trailing_ref:
                    # Wall-clock 15m of flat price AND not in profit (never dump a slow winner early)
                    exit_reason = "DEAD_VOLUME"
                last_price = current_price

                pos = STATE.get_position(token)
                if isinstance(pos, Position):
                    pos.elapsed = int(elapsed)
                    should_exit, trigger = pos.update_price(
                        current_price,
                        TAKE_PROFIT_PCT,
                        STOP_LOSS_PCT,
                        trailing_stop_enabled=TRAILING_STOP_ENABLED,
                        trailing_activation_pct=live_trailing_activation_pct,
                        trailing_callback_pct=TRAILING_STOP_CALLBACK_PCT,
                        trailing_ref_price=live_trailing_ref,
                    )
                    max_profit = pos.max_profit
                    if should_exit:
                        exit_reason = trigger
                        exit_price = current_price

            # Dual-source SL check every ~6s (3 loops): catch sudden crashes even if DexScreener lags
            if not exit_reason and loop_count % 3 == 0 and tokens_held > 0 and token_decimals is not None and entry_price > 0:
                sol_px = await get_sol_price_usd()
                if sol_px > 0:
                    exec_px = await get_executable_price_usd(token, tokens_held, token_decimals, sol_px)
                    if exec_px > 0:
                        exec_move_pct = ((exec_px - entry_price) / entry_price) * 100.0
                        if exec_move_pct <= STOP_LOSS_PCT:
                            log.warning(
                                f"⚡ JUPITER LIVE EXECUTABLE SL HIT for {token[:8]}: "
                                f"real DEX quote {exec_move_pct:.2f}% <= {STOP_LOSS_PCT:.1f}% (DexScreener mid lagged)."
                            )
                            exit_reason = "STOP_LOSS_EXEC"
                            exit_price = exec_px

        if not exit_reason:
            continue

        # 5. Phantom TP / Phantom SL verification against real Jupiter executable quote
        if exit_reason in ("TAKE_PROFIT", "STOP_LOSS") and tokens_held > 0 and token_decimals is not None and entry_price > 0:
            sol_px = await get_sol_price_usd()
            if sol_px > 0:
                exec_px = await get_executable_price_usd(token, tokens_held, token_decimals, sol_px)
                if exec_px > 0:
                    exec_pct = ((exec_px - entry_price) / entry_price) * 100.0
                    if exit_reason == "TAKE_PROFIT" and exec_pct < 0.0:
                        log.warning(
                            f"⚠️ JUPITER LIVE PHANTOM TP REJECTED for {token[:8]}: DexScreener triggered TP, "
                            f"but real Jupiter sell quote is {exec_pct:.2f}%. Continuing to hold."
                        )
                        continue
                    if exit_reason == "STOP_LOSS" and exec_pct >= 0.0:
                        if exec_pct >= TAKE_PROFIT_PCT:
                            log.info(
                                f"🎯 JUPITER LIVE RECLASSIFYING {token[:8]}: mid hit SL but real DEX fill is +{exec_pct:.2f}% -> TAKE_PROFIT."
                            )
                            exit_reason = "TAKE_PROFIT"
                            exit_price = exec_px
                        else:
                            log.warning(
                                f"⚠️ JUPITER LIVE PHANTOM SL REJECTED for {token[:8]}: DexScreener triggered SL, "
                                f"but real Jupiter sell quote is +{exec_pct:.2f}%. Continuing to hold."
                            )
                            continue
                elif exit_reason == "TAKE_PROFIT":
                    log.warning(f"⚠️ JUPITER LIVE PHANTOM TP REJECTED for {token[:8]}: no executable sell route right now.")
                    continue

        # 6. Execute confirmed on-chain Jupiter sell
        log.info(f"JUPITER LIVE: Triggered {exit_reason} for {token[:8]} at ${exit_price:.8f} — executing sell...")
        if await _attempt_confirmed_jupiter_sell(
            wallet, token, entry_time, entry_price, exit_price, max_profit,
            trade_size, exit_reason, wallet_address,
            actual_entry_cost_usd=actual_entry_cost_usd,
            tokens_held=tokens_held,
            token_decimals=token_decimals,
        ):
            break


async def _execute_live_jupiter_entry(
    wallet: str,
    token_address: str,
    symbol: str,
    lamports: int,
    trade_size: float,
    sol_price: float,
    entry_price: float,
    entry_mid_price: float,
    tokens_held: float,
    token_decimals: int,
    impact_pct: float,
    rt_loss_pct: float,
    sig_age: Optional[float],
    recent_whales: set,
    now_ts: float,
    trade_data: dict,
    wallet_address: str,
) -> bool:
    """Execute a LIVE entry directly via Jupiter Swap API v1 + launch hardened 2s monitor."""
    log.info(f"JUPITER LIVE: Executing direct on-chain buy for {token_address[:8]}... investing {lamports/1e9:.4f} SOL")
    buy_result = await execute_jupiter_buy(
        WALLET_PRIVATE_KEY,
        token_address,
        lamports,
        slippage_bps=JUPITER_BUY_SLIPPAGE_BPS,
    )

    if not buy_result.get("confirmed"):
        status = str(buy_result.get("status") or "failed")
        sig = buy_result.get("signature")
        if status == "poll_timeout" or buy_result.get("submission_unknown"):
            entry_time = datetime.now(timezone.utc)
            pos = Position(
                token=token_address,
                symbol=symbol,
                wallet=wallet,
                entry_price=entry_price,
                trade_size=trade_size,
                tokens_held=tokens_held,
                token_decimals=token_decimals,
                entry_price_impact_pct=impact_pct,
                actual_entry_cost_usd=trade_size,
                state=PositionState.PENDING_ENTRY,
                entry_time=entry_time.isoformat(),
                mode=TRADE_MODE,
                execution_engine="JUPITER",
                strategy_order_id=None,
                entry_order_id=sig,
                entry_confirmation_status=status.upper(),
                entry_mid_price=entry_mid_price,
            )
            pos.consensus_whales = set(recent_whales)
            async with _dashboard_lock:
                STATE.add_position(token_address, pos)
                STATE.register_token_entry(token_address, now_ts=now_ts)
            await _persist_active_positions_now()
            send_error_alert(
                f"🚨 JUPITER LIVE BUY CONFIRMATION PENDING\n"
                f"Token: {token_address[:8]}... ({symbol})\n"
                f"Sig: {sig[:16] + '...' if sig else 'unknown'}\n"
                f"Status: {status}\n"
                f"Exposure remains reserved while on-chain confirmation is reconciled."
            )
            task = asyncio.create_task(monitor_pending_jupiter_buy(token_address, wallet_address))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            return True

        log.warning(
            f"JUPITER LIVE buy failed for {token_address[:8]}: "
            f"{buy_result.get('_error', status)}. Skipping."
        )
        STATE.record_signal_event({
            "wallet": wallet, "token_address": token_address, "symbol": symbol,
            "decision": "REJECTED", "mode": TRADE_MODE, "reason": "JUPITER_BUY_FAILED",
            "detail": str(buy_result.get("_error", status))[:300],
        })
        return False

    # Confirmed on-chain buy! Use real on-chain SOL spent & exact tokens received
    sol_spent = float(buy_result.get("sol_spent") or (lamports / 1e9))
    real_entry_cost_usd = sol_spent * sol_price if sol_price > 0 else trade_size
    real_tokens_held = float(buy_result.get("tokens_received") or tokens_held or 0.0)
    real_decimals = buy_result.get("token_decimals") if buy_result.get("token_decimals") is not None else token_decimals
    real_entry_price = (real_entry_cost_usd / real_tokens_held) if (real_entry_cost_usd > 0 and real_tokens_held > 0) else entry_price
    signature = buy_result.get("signature")
    entry_time = datetime.now(timezone.utc)

    pos = Position(
        token=token_address,
        symbol=symbol,
        wallet=wallet,
        entry_price=real_entry_price,
        trade_size=real_entry_cost_usd,
        tokens_held=real_tokens_held,
        token_decimals=real_decimals,
        entry_price_impact_pct=impact_pct,
        actual_entry_cost_usd=real_entry_cost_usd,
        state=PositionState.OPEN,
        entry_time=entry_time.isoformat(),
        mode=TRADE_MODE,
        execution_engine="JUPITER",
        strategy_order_id=None,
        entry_order_id=signature,
        entry_confirmation_status="CONFIRMED",
        entry_mid_price=entry_mid_price,
    )
    pos.consensus_whales = set(recent_whales)
    async with _dashboard_lock:
        STATE.add_position(token_address, pos)
        STATE.register_token_entry(token_address, now_ts=now_ts)
        STATE.record_signal_event({
            "wallet": wallet, "token_address": token_address, "symbol": symbol,
            "decision": "ACCEPTED", "mode": TRADE_MODE, "execution_engine": "JUPITER",
            "signature": signature,
            "trade_size_usd": round(real_entry_cost_usd, 2),
            "sol_spent": round(sol_spent, 6),
            "entry_price": real_entry_price,
            "entry_mid_price": entry_mid_price,
            "entry_price_impact_pct": round(impact_pct, 3),
            "round_trip_loss_pct": round(rt_loss_pct, 3),
            "signal_age_seconds": round(float(sig_age), 3) if sig_age is not None else None,
        })
    await _persist_active_positions_now()

    log.info(
        f"JUPITER LIVE BUY CONFIRMED: {token_address[:8]}... ({symbol}) | "
        f"Whale {wallet[:8]} | {sol_spent:.5f} SOL (${real_entry_cost_usd:.2f}) | "
        f"{real_tokens_held:.4f} tokens @ ${real_entry_price:.8f} | sig={str(signature)[:16]}..."
    )

    alert_data = trade_data.copy()
    alert_data["token"] = token_address
    alert_data["side"] = "BUY"
    alert_data["mode"] = TRADE_MODE
    alert_data["amount"] = (
        f"{sol_spent:.4f} SOL (${real_entry_cost_usd:.2f}) via Jupiter "
        f"(Local TP+{int(TAKE_PROFIT_PCT)}% / SL-{int(abs(STOP_LOSS_PCT))}% / Trail)"
    )
    send_trade_alert(alert_data)

    task = asyncio.create_task(
        monitor_jupiter_live_position(
            wallet, token_address, real_entry_price, entry_time,
            real_entry_cost_usd, wallet_address,
            actual_entry_cost_usd=real_entry_cost_usd,
            tokens_held=real_tokens_held,
            token_decimals=real_decimals,
            entry_mid_price=entry_mid_price,
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return True


# --- Core ML Data Engine ---

import tempfile

def _save_json_atomic(file_path: str, data: Any):
    """Safely saves data to JSON file using an atomic replace to prevent 24/7 race conditions."""
    try:
        dir_name = os.path.dirname(os.path.abspath(file_path)) or "."
        temp_fd, temp_path = tempfile.mkstemp(dir=dir_name)
        with os.fdopen(temp_fd, "w") as f:
            json.dump(data, f, indent=4)
        os.replace(temp_path, file_path)
    except Exception as e:
        log.error(f"Failed to atomically save {file_path}: {e}")

def init_json():
    """Initializes in-memory wallet balance from disk or settings, and ensures files exist."""
    _refresh_settings()
    for file_path in [JSON_FILE, LIVE_TRADES_FILE]:
        if not os.path.exists(file_path):
            _save_json_atomic(file_path, [])

    if TRADE_MODE == "PAPER":
        legacy_paper_file = "paper_wallet.json"
        if os.path.exists(legacy_paper_file):
            try:
                with open(legacy_paper_file, "r") as f:
                    legacy_data = json.load(f)
                bal = float(legacy_data.get("balance", 0.0))
                if bal > 0:
                    settings_manager.set_paper_wallet_balance(bal)
                os.remove(legacy_paper_file)
                log.info(f"Migrated legacy {legacy_paper_file} into settings_manager and deleted file.")
            except Exception as e:
                log.debug(f"Could not migrate legacy {legacy_paper_file}: {e}")

        init_bal = float(settings_manager.get("PAPER_BALANCE_USD"))
        current_bal = float(settings_manager.get("PAPER_WALLET_BALANCE"))
        if current_bal <= 0.0:
            current_bal = init_bal
            settings_manager.set_paper_wallet_balance(current_bal)
        STATE.initial_balance = init_bal
        STATE.wallet_balance = current_bal
        STATE.paper_wallet_version = settings_manager.get_paper_wallet_version()
    else:
        if WALLET_FILE and os.path.exists(WALLET_FILE):
            try:
                with open(WALLET_FILE, "r") as f:
                    wdata = json.load(f)
                STATE.wallet_balance = float(wdata.get("balance", 0.0))
                STATE.initial_balance = float(wdata.get("initial", STATE.wallet_balance))
            except Exception as e:
                log.error(f"Failed to load wallet file {WALLET_FILE}: {e}")

async def _live_dashboard_loop():
    """
    TRAM Periodic State Flush:
    Flushes RAM state to disk snapshots every 2s for UI (Telegram / Web) and crash recovery.
    Appends completed trades to ml_training_data.jsonl without blocking the trading loop.
    """
    while True:
        try:
            await asyncio.sleep(2)
            _refresh_settings()
            prune_all_caches()
            
            # 0. Sync external paper wallet updates if any occurred outside trade_brain
            if TRADE_MODE == "PAPER":
                cur_version = settings_manager.get_paper_wallet_version()
                cfg_init = float(settings_manager.get("PAPER_BALANCE_USD"))
                last_ver = getattr(STATE, "paper_wallet_version", 0)
                if cur_version != last_ver or STATE.initial_balance != cfg_init:
                    async with STATE._lock:
                        external_bal = float(settings_manager.get("PAPER_WALLET_BALANCE"))
                        if STATE.active and STATE.initial_balance > 0:
                            delta = cfg_init - STATE.initial_balance
                            STATE.wallet_balance = max(0.0, STATE.wallet_balance + delta)
                        else:
                            STATE.wallet_balance = external_bal
                        STATE.initial_balance = cfg_init
                        STATE.paper_wallet_version = cur_version
                    log.info(f"🔄 Synced external paper wallet update: initial=${cfg_init:.2f}, balance=${STATE.wallet_balance:.2f} (v{cur_version})")

            # 1. Flush active positions to disk for Web Dashboard / Telegram Bot
            async with STATE._lock:
                trades_list = STATE.snapshot_active()
                wallet_bal = STATE.wallet_balance
                wallet_init = STATE.initial_balance
                pending_closed = STATE.closed_trades[:]
                STATE.closed_trades.clear()
                pending_signals = STATE.signal_journal_buffer[:]
                STATE.signal_journal_buffer.clear()

            _save_json_atomic(LIVE_TRADES_FILE, trades_list)

            # 2. Flush wallet state
            if TRADE_MODE == "PAPER":
                settings_manager.set_paper_wallet_balance(wallet_bal)
            elif WALLET_FILE:
                _save_json_atomic(WALLET_FILE, {"balance": wallet_bal, "initial": wallet_init})

            # 2b. Flush prospective signal & latency journal
            if pending_signals:
                try:
                    os.makedirs("data", exist_ok=True)
                    with open(os.path.join("data", "signal_journal.jsonl"), "a", encoding="utf-8") as sf:
                        for s_rec in pending_signals:
                            sf.write(json.dumps(s_rec) + "\n")
                except Exception as se:
                    log.error(f"Failed to append to data/signal_journal.jsonl: {se}")

            # 3. Flush completed trades to append-only NDJSON and mirror to JSON
            if pending_closed:
                # Append to NDJSON (crash-proof, zero read-modify-write)
                try:
                    with open("ml_training_data.jsonl", "a", encoding="utf-8") as f:
                        for record in pending_closed:
                            f.write(json.dumps(record) + "\n")
                except Exception as ne:
                    log.error(f"Failed to append to ml_training_data.jsonl: {ne}")

                # Mirror to JSON file for backward compatibility with external tools
                try:
                    existing = []
                    if os.path.exists(JSON_FILE):
                        with open(JSON_FILE, "r", encoding="utf-8") as f:
                            existing = json.load(f)
                    existing.extend(pending_closed)
                    _save_json_atomic(JSON_FILE, existing)
                except Exception as je:
                    log.error(f"Failed to mirror to {JSON_FILE}: {je}")

        except Exception as e:
            log.error(f"Error in state flush loop: {e}")

async def close_trade(wallet, token, entry_time, entry_price, exit_price, max_profit, reason, trade_size,
                      actual_entry_cost_usd=None, tokens_held: float = 0.0, token_decimals=None):
    """
    Writes the completed simulated trade to the ML dataset and updates wallet.
    Returns True if the trade was actually closed (position exited / books settled),
    False if a live sell attempt failed and the position is still open on-chain.
    Callers MUST check the return value: on False, the trade is still live and
    must keep being monitored, not treated as closed.

    `exit_price` is only the TRIGGER price (a DexScreener mid). The realised fill is
    re-derived here by quoting the actual position through a real route, so a position too
    large for its pool books the loss it would really take instead of filling at mid.
    """
    hold_duration = (datetime.now(timezone.utc) - entry_time).total_seconds()

    real_net_profit_usd = None
    real_net_profit_pct = None
    real_exit_proceeds_usd = None
    fill_data_available = False
    modeled_entry_cost_usd = float(actual_entry_cost_usd or trade_size)

    current_mode = str(TRADE_MODE).upper()
    if _is_live():
        log.error(
            f"close_trade() called for LIVE trade {token[:8]}. "
            f"Live trades must be closed via close_gmgn_trade() or monitor_gmgn_position(). "
            f"This is a bug — not recording to avoid duplicate ML entries."
        )
        return False

    # ── PAPER MODE ────────────────────────────────────────────────────────────
    sol_price = await get_sol_price_usd()
    if sol_price <= 0:
        sol_price = 150.0

    # What the position would ACTUALLY fetch right now, at its real size.
    # 0.0 means no sell route exists — the position is stuck, not worthless-by-price.
    # Both entry_price and this exit are Jupiter executable fills, so the P&L booked
    # here is fill-vs-fill; the DexScreener mid only decided WHEN to exit.
    executable_exit_price = 0.0
    if tokens_held > 0 and token_decimals is not None:
        executable_exit_price = await get_executable_price_usd(
            token, tokens_held, token_decimals, sol_price
        )

    fixed_cost_sol = fixed_round_trip_cost_sol()
    fixed_cost_usd = fixed_cost_sol * sol_price
    fixed_cost_pct = (fixed_cost_usd / trade_size * 100) if trade_size > 0 else 0.0

    if executable_exit_price <= 0:
        if reason.startswith(("TAKE_PROFIT", "TRAILING_STOP")):
            log.warning(
                f"⚠️ PHANTOM PROFIT REJECTED for {token[:8]}: Triggered by {reason}, "
                f"but Jupiter returned no executable quote at this moment. Refusing to book loss — continuing to hold."
            )
            return False
        log.warning(
            f"PAPER EXIT: no sell route for {tokens_held:.4f} of {token[:8]} "
            f"(size ${trade_size:.2f}). Position is unsellable — booking -100%."
        )
        net_profit_pct = -100.0
        net_profit_usd = -trade_size
        exit_price = 0.0
        reason = reason + "_UNSELLABLE"
        modeled_entry_cost_usd = trade_size
        real_exit_proceeds_usd = 0.0
    else:
        # Gross move measured entry-fill -> exit-fill, both size-aware and impact-inclusive.
        exit_price = executable_exit_price
        gross_pct = ((exit_price - entry_price) / entry_price) * 100 if entry_price > 0 else 0.0

        # Proportional fees on both legs (the entry leg is charged here rather than at open
        # so a single record shows the complete cost of the round trip).
        proportional_pct = 2 * PAPER_FEE_PCT_PER_LEG

        # Fixed lamport costs, converted to a percentage OF THIS TRADE. On a $2 trade an
        # unreclaimed ATA rent alone is ~7.7%; on a $200 trade it is ~0.08%. Charging it as
        # a flat percentage would hide exactly the effect that matters to a small account.
        net_profit_usd = trade_size * ((gross_pct - proportional_pct) / 100) - fixed_cost_usd
        net_profit_pct = (net_profit_usd / trade_size * 100) if trade_size > 0 else 0.0
        entry_fee_usd = trade_size * (PAPER_FEE_PCT_PER_LEG / 100.0)
        exit_fee_usd = trade_size * (PAPER_FEE_PCT_PER_LEG / 100.0)
        modeled_entry_cost_usd = trade_size + entry_fee_usd + fixed_cost_usd
        real_exit_proceeds_usd = trade_size * (1.0 + gross_pct / 100.0) - exit_fee_usd

        # ── Phantom Take-Profit Defense ───────────────────────────────────────
        # If DexScreener mid-price triggered a static profit exit,
        # but the real Jupiter executable fill nets a loss (due to illiquidity, spread, or fees),
        # refuse to label it as profit. A trailing stop remains a risk exit and is honored.
        if reason.startswith("TAKE_PROFIT") and net_profit_pct < 0.0:
            log.warning(
                f"⚠️ PHANTOM PROFIT REJECTED for {token[:8]}: Triggered by {reason}, "
                f"but real Jupiter executable quote yields net {net_profit_pct:.2f}% (${net_profit_usd:.2f}) "
                f"due to pool illiquidity/fees ({proportional_pct:.1f}% fee + ${fixed_cost_usd:.2f} fixed). "
                f"Refusing to exit at a loss on a profit signal — continuing to hold."
            )
            return False

        # ── Phantom Stop-Loss / Reclassification Defense ──────────────────────
        # If DexScreener mid-price triggered STOP_LOSS, but the real Jupiter fill is POSITIVE:
        if reason.startswith("STOP_LOSS") and net_profit_pct >= 0.0:
            if net_profit_pct >= TAKE_PROFIT_PCT:
                # The token actually reached Take-Profit territory on the real exchange!
                # Close it, but reclassify to TAKE_PROFIT so records and alerts are accurate.
                log.info(
                    f"🎯 RECLASSIFYING EXIT for {token[:8]}: Triggered as STOP_LOSS due to mid divergence, "
                    f"but Jupiter executable fill is actually +{net_profit_pct:.2f}% (>= TP {TAKE_PROFIT_PCT}%). "
                    f"Recording as TAKE_PROFIT."
                )
                reason = "TAKE_PROFIT"
                max_profit = max(max_profit, gross_pct)
            else:
                # The token is still positive / in profit.
                # Do NOT sell a winning position on a false DexScreener mid-dip!
                log.warning(
                    f"⚠️ PHANTOM STOP-LOSS REJECTED for {token[:8]}: DexScreener mid triggered STOP_LOSS, "
                    f"but real Jupiter executable fill is actually in profit ({net_profit_pct:+.2f}%). "
                    f"Refusing to stop-out a profitable position on oracle noise — continuing to hold."
                )
                return False

        if fixed_cost_pct > 2.0:
            log.warning(
                f"Fixed costs are {fixed_cost_pct:.2f}% of this ${trade_size:.2f} trade "
                f"({fixed_cost_sol:.5f} SOL{'' if ATA_RENT_RECLAIMED else ', incl. unreclaimed ATA rent'}). "
                f"Trade size is too small for the fee structure — the strategy needs to clear "
                f"{proportional_pct + fixed_cost_pct:.1f}% per round trip just to break even."
            )

    trade_record = {
        "timestamp_entry": entry_time.isoformat(),
        "whale_wallet": wallet,
        "token_address": token,
        "entry_usd_price": entry_price,
        "exit_usd_price": exit_price,
        "trade_size_usd": round(trade_size, 2),
        "hold_duration_seconds": int(hold_duration),
        "net_profit_percent": round(net_profit_pct, 2),
        "net_profit_usd": round(net_profit_usd, 4),
        "max_profit_percent": round(max_profit, 2),
        "exit_reason": reason,
        "trade_mode": current_mode,
        "real_entry_cost_usd": round(modeled_entry_cost_usd, 4),
        "real_exit_proceeds_usd": round(real_exit_proceeds_usd, 4) if real_exit_proceeds_usd is not None else None,
        "real_net_profit_usd": round(real_net_profit_usd, 4) if real_net_profit_usd is not None else None,
        "real_net_profit_percent": round(real_net_profit_pct, 2) if real_net_profit_pct is not None else None,
        "fill_data_available": fill_data_available,
        "pricing_source": "jupiter_executable_quote",
        "tokens_held": tokens_held,
        "token_decimals": token_decimals,
        "fee_pct_per_leg": PAPER_FEE_PCT_PER_LEG,
        "fixed_cost_usd": round(fixed_cost_usd, 6),
        "fixed_cost_pct_of_trade": round(fixed_cost_pct, 3),
        "ata_rent_assumed_reclaimed": ATA_RENT_RECLAIMED,
    }

    # TRAM In-Memory Close: credit balance & pop position in RAM
    async with STATE._lock:
        STATE.credit_balance(trade_size + net_profit_usd)
        if token in _active_trades:
            del _active_trades[token]
        STATE.register_token_exit(token, cooldown_minutes=TOKEN_COOLDOWN_MINUTES, net_profit_usd=net_profit_usd)
        STATE.record_daily_pnl(net_profit_usd)
        STATE.record_closed_trade(trade_record)

    if fill_data_available:
        log.info(
            f"Closing trade for {token[:8]} (Wallet: {wallet[:8]}) -> {reason}. "
            f"Quoted: {net_profit_pct:.2f}% (${net_profit_usd:.2f}) | "
            f"REAL: {real_net_profit_pct:.2f}% (${real_net_profit_usd:.2f})"
        )
    else:
        log.info(f"Closing trade for {token[:8]} (Wallet: {wallet[:8]}) -> {reason}. Quoted: {net_profit_pct:.2f}% (${net_profit_usd:.2f}) [no real fill data]")

    send_exit_alert(trade_record)
    return True


async def monitor_position(wallet: str, token: str, entry_price: float, entry_time: datetime, trade_size: float,
                           actual_entry_cost_usd=None, tokens_held: float = 0.0, token_decimals=None,
                           entry_mid_price: float = 0.0):
    """
    Background loop that polls DexScreener to simulate holding a position.

    DexScreener mid prices drive the TP/SL *trigger* only, measured against the mid that
    was quoted at entry (`entry_mid_price`) so the comparison is like-for-like. The
    realised fill is priced inside close_trade() off a real sell-side route for
    `tokens_held` against the executable `entry_price`, so exits carry their true impact.
    """
    trigger_ref = entry_mid_price if entry_mid_price > 0 else entry_price
    log.info(
        f"Started monitoring position: {token} from fill {entry_price:.8f} (mid {trigger_ref:.8f}) "
        f"with ${trade_size:.2f} ({tokens_held:.4f} tokens)"
    )
    max_profit = 0.0
    last_valid_price = trigger_ref
    failed_api_calls = 0
    stagnant_loops = 0
    close_retry_count = 0
    MAX_CLOSE_RETRIES = 15  # ~ a few minutes of retrying at POLL_INTERVAL before giving up automated retries

    async def _attempt_close(reason: str, exit_price_val: float) -> bool:
        """
        Wraps close_trade(). Returns True if the caller should stop monitoring
        (either the trade genuinely closed, or we've given up after repeated
        live-sell failures). Returns False if the caller should keep polling
        and retry the close next loop.
        """
        nonlocal close_retry_count
        pos = STATE.get_position(token)
        if pos and isinstance(pos, Position):
            if not pos.begin_exit(reason):
                log.info(f"Exit already in progress for {token[:8]} ({pos.state.value}). Skipping duplicate attempt.")
                return False

        closed = await close_trade(wallet, token, entry_time, entry_price, exit_price_val, max_profit, reason, trade_size,
                                   actual_entry_cost_usd=actual_entry_cost_usd,
                                   tokens_held=tokens_held, token_decimals=token_decimals)
        if closed:
            if pos and isinstance(pos, Position):
                pos.mark_closed(exit_price_val, reason)
            return True

        if pos and isinstance(pos, Position):
            pos.revert_exit()

        # If close was rejected intentionally (e.g. phantom profit or phantom stop-loss rejection), do NOT treat as an RPC failure
        if reason.startswith(("TAKE_PROFIT", "TRAILING_STOP", "STOP_LOSS")):
            return False

        close_retry_count += 1
        if close_retry_count >= MAX_CLOSE_RETRIES:
            log.critical(
                f"LIVE SELL FAILED {close_retry_count}x for {token}. Giving up automated retries — "
                f"wallet likely still holds this position. MANUAL INTERVENTION REQUIRED."
            )
            send_error_alert(
                f"🚨 CRITICAL: Could not sell {token[:8]}... after {close_retry_count} attempts.\n"
                f"Wallet: {wallet[:8]}...\n"
                f"The bot is giving up automated retries. This position is likely still held on-chain "
                f"and was NOT recorded in the ML dataset. Please check manually."
            )
            async with _dashboard_lock:
                _active_trades.pop(token, None)
            return True  # stop the monitor loop even though we couldn't confirm a real close

        return False

    while True:
        await asyncio.sleep(POLL_INTERVAL + random.uniform(0.1, 1.5))
        current_time = datetime.now(timezone.utc)
        elapsed = (current_time - entry_time).total_seconds()
        
        if TIMEOUT_ENABLED and elapsed >= MAX_HOLD_SECONDS:
            if await _attempt_close("TIMEOUT", last_valid_price):
                break
            continue
            
        current_price = await get_live_price(token)
        if current_price <= 0:
            failed_api_calls += 1
            # If API fails for 2.5 minutes straight (30 loops), assume rug pull / dead token
            if failed_api_calls >= 30:
                if await _attempt_close("DEAD_TOKEN_API", 0.0):
                    break
                continue
            continue
            
        failed_api_calls = 0

        # --- WHALE SOLD / EXTERNAL EXIT REQUEST ---
        requested = STATE.pop_exit_request(token)
        if requested:
            log.info(f"Exit requested for {token[:8]} ({requested}). Closing.")
            if await _attempt_close(requested, current_price):
                break
            continue

        # --- PANIC SELL CHECK ---
        if os.path.exists("panic.json"):
            try:
                with open("panic.json", "r") as f:
                    panic_data = json.load(f)
                if panic_data.get("panic_timestamp", 0) > entry_time.timestamp():
                    log.warning(f"🚨 PANIC SELL TRIGGERED FOR {token}!")
                    if await _attempt_close("PANIC_SELL", current_price):
                        break
                    continue
            except Exception as e:
                log.error(f"Failed to read panic.json: {e}")
                
        if current_price == last_valid_price:
            stagnant_loops += 1
            # If price doesn't change for 10 minutes (120 loops), exit due to dead volume
            if stagnant_loops >= 120:
                if await _attempt_close("DEAD_VOLUME", current_price):
                    break
                continue
        else:
            stagnant_loops = 0
            
        last_valid_price = current_price
            
        pos = STATE.get_position(token)
        should_exit = False
        exit_trigger = ""
        if pos and isinstance(pos, Position):
            pos.elapsed = int(elapsed)
            should_exit, exit_trigger = pos.update_price(
                current_price,
                TAKE_PROFIT_PCT,
                STOP_LOSS_PCT,
                trailing_stop_enabled=TRAILING_STOP_ENABLED,
                trailing_activation_pct=TRAILING_STOP_ACTIVATION_PCT,
                trailing_callback_pct=TRAILING_STOP_CALLBACK_PCT,
            )
            max_profit = pos.max_profit
            profit_pct = pos.profit_pct
            profit_usd = pos.profit_usd
        else:
            profit_pct = ((current_price - trigger_ref) / trigger_ref) * 100 if trigger_ref > 0 else 0.0
            profit_usd = trade_size * (profit_pct / 100)
            if profit_pct > max_profit:
                max_profit = profit_pct

        async with _dashboard_lock:
            if token in _active_trades:
                _active_trades[token]["current_price"] = current_price
                _active_trades[token]["max_profit"] = max_profit
                _active_trades[token]["profit_pct"] = profit_pct
                _active_trades[token]["profit_usd"] = profit_usd
                _active_trades[token]["elapsed"] = int(elapsed)
            
        if should_exit:
            if await _attempt_close(exit_trigger, current_price):
                break
            continue

        if profit_pct >= TAKE_PROFIT_PCT:
            if await _attempt_close("TAKE_PROFIT", current_price):
                break
            continue
            
        if profit_pct <= STOP_LOSS_PCT:
            if await _attempt_close("STOP_LOSS", current_price):
                break
            continue

async def record_trade(trade_data: dict):
    """Called by main.py when a decoded trade is found."""
    global _dashboard_task, _pending_trades
    init_json()
    if _dashboard_task is None:
        _dashboard_task = asyncio.create_task(_live_dashboard_loop())
    
    wallet = trade_data.get("wallet", "Unknown")
    import whale_manager
    status = whale_manager.get_whale_status(wallet)
    
    if status in ["BLACKLIST", "NEUTRAL"]:
        log.info(f"Ignoring trade from {status} whale: {wallet[:8]}... Bot only trades for WHITELIST.")
        return

    now_ts = datetime.now(timezone.utc).timestamp()

    # ── Whale SELL → exit signal ─────────────────────────────────────────────
    # The whale we copied leaving the trade is the strongest exit signal a copy-trader
    # has. Any sell (partial included) by the copied whale, or by any whale counted in a
    # consensus entry, requests an exit; the monitor loop executes it on its next poll.
    for sold in trade_data.get("sold", []):
        sold_mint = sold.get("mint")
        if not sold_mint or sold_mint in IGNORE_MINTS:
            continue
        async with _dashboard_lock:
            pos = STATE.get_position(sold_mint)
            if pos is None:
                continue
            followed = pos.consensus_whales if isinstance(pos, Position) else {pos.get("whale_wallet") or pos.get("wallet")}
            if wallet in followed:
                STATE.request_exit(sold_mint, "WHALE_SOLD")
                log.info(f"🐋 Whale {wallet[:8]} SOLD {sold_mint[:8]} — exit requested.")
            else:
                log.info(f"Whale {wallet[:8]} sold {sold_mint[:8]} but we followed {[w[:8] for w in followed]}. Ignoring.")

    bought_list = trade_data.get("bought", [])
    if not bought_list:
        return

    # ── Record buy signals for consensus (before any filter can reject them) ──
    CONSENSUS_WINDOW_S = 15 * 60
    for item in bought_list:
        mint = item.get("mint")
        if mint and mint not in IGNORE_MINTS:
            sigs = STATE.recent_buy_signals.setdefault(mint, {})
            sigs[wallet] = now_ts
    for mint in list(STATE.recent_buy_signals):
        sigs = {w: t for w, t in STATE.recent_buy_signals[mint].items() if now_ts - t <= CONSENSUS_WINDOW_S}
        if sigs:
            STATE.recent_buy_signals[mint] = sigs
        else:
            del STATE.recent_buy_signals[mint]

    if (len(_background_tasks) + _pending_trades) >= MAX_CONCURRENT_TRADES:
        log.warning(f"Max concurrent trades reached ({MAX_CONCURRENT_TRADES}). Skipping.")
        return

    for item in bought_list:
        if (len(_background_tasks) + _pending_trades) >= MAX_CONCURRENT_TRADES:
            log.warning(f"Max concurrent trades reached ({MAX_CONCURRENT_TRADES}). Skipping remaining tokens in batch.")
            break

        token_address = item.get("mint")
        if token_address in IGNORE_MINTS:
            log.info(f"Skipping {token_address} - Matched stablecoin/WSOL keyword.")
            continue

        async with _dashboard_lock:
            pos = STATE.get_position(token_address)
            if pos is not None:
                # Already holding. A second whale buying is still information: widen the
                # set of whales whose SELL will trigger our exit, and log the consensus.
                if isinstance(pos, Position) and wallet not in pos.consensus_whales:
                    pos.consensus_whales.add(wallet)
                    log.info(
                        f"🔥 CONSENSUS on held position {token_address[:8]}: whale {wallet[:8]} also bought. "
                        f"Now following {len(pos.consensus_whales)} whales for exit."
                    )
                else:
                    log.info(f"Token {token_address[:8]} is already being tracked. Skipping.")
                continue

        if token_address in STATE.seeded_blacklist:
            log.info(f"Skipping {token_address[:8]} - Blacklisted as seeded wave attack token.")
            STATE.record_signal_event({
                "wallet": wallet, "token_address": token_address,
                "decision": "REJECTED", "reason": "SEEDED_BLACKLIST",
            })
            continue

        # Stale-Signal Gate: reject buy signals that took too long to arrive/decode from on-chain blockTime
        raw_block_time = trade_data.get("block_time")
        sig_age = trade_data.get("signal_age_seconds")
        if sig_age is None and raw_block_time is not None:
            try:
                sig_age = max(0.0, now_ts - float(raw_block_time))
            except (TypeError, ValueError):
                sig_age = None
        if MAX_SIGNAL_AGE_SECONDS > 0 and sig_age is not None and sig_age > MAX_SIGNAL_AGE_SECONDS:
            log.warning(
                f"⏱️ Skipping stale buy signal for {token_address[:8]} from {wallet[:8]}: "
                f"signal age {sig_age:.2f}s > MAX_SIGNAL_AGE_SECONDS ({MAX_SIGNAL_AGE_SECONDS:.1f}s)."
            )
            STATE.record_signal_event({
                "wallet": wallet, "token_address": token_address,
                "decision": "REJECTED", "reason": "STALE_SIGNAL",
                "signal_age_seconds": round(float(sig_age), 3),
            })
            continue

        # Consensus: how many distinct whitelisted whales bought this token recently.
        recent_whales = set(STATE.recent_buy_signals.get(token_address, {}).keys()) | {wallet}
        is_consensus = len(recent_whales) >= 2

        # Per-token outcome-aware post-loss cooldown and 24-hour loss-streak cap defense
        on_cooldown, cd_reason = STATE.is_token_on_cooldown(
            token_address,
            now_ts=now_ts,
            max_entries_24h=MAX_ENTRIES_PER_TOKEN_24H,
            is_consensus=is_consensus,
        )
        if on_cooldown:
            log.info(f"⏳ Skipping {token_address[:8]} — {cd_reason}.")
            STATE.record_signal_event({
                "wallet": wallet, "token_address": token_address,
                "decision": "REJECTED", "reason": "TOKEN_COOLDOWN",
                "detail": cd_reason,
            })
            continue

        # Daily portfolio max-drawdown circuit breaker check
        ref_equity = STATE.initial_balance or STATE.wallet_balance
        breaker_tripped, breaker_reason = STATE.is_circuit_breaker_tripped(
            max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
            reference_equity=ref_equity,
        )
        if breaker_tripped:
            log.critical(f"🛑 CIRCUIT BREAKER HALT: {breaker_reason}. Skipping new entry for {token_address[:8]}.")
            STATE.record_signal_event({
                "wallet": wallet, "token_address": token_address,
                "decision": "REJECTED", "reason": "CIRCUIT_BREAKER",
                "detail": breaker_reason,
            })
            continue

        # Whale Conviction Filter: ignore tiny dust/micro-DCA buys (e.g. 0.04-0.10 SOL)
        # Multi-whale consensus (2+ independent whales buying) counts as conviction even on smaller clips.
        sold_items = trade_data.get("sold", []) or []
        sold_sol_entries = [s for s in sold_items if s.get("mint") == SOL_MINT]
        if MIN_WHALE_BUY_SOL > 0 and sold_sol_entries and not is_consensus:
            whale_sol_spent = sum(float(s.get("amount") or 0.0) for s in sold_sol_entries)
            if whale_sol_spent < MIN_WHALE_BUY_SOL:
                log.info(
                    f"Trade Rejected: Whale {wallet[:8]} spent only {whale_sol_spent:.4f} SOL "
                    f"< MIN_WHALE_BUY_SOL ({MIN_WHALE_BUY_SOL:.2f} SOL) on {token_address[:8]} — skipping low-conviction dust buy."
                )
                STATE.record_signal_event({
                    "wallet": wallet, "token_address": token_address,
                    "decision": "REJECTED", "reason": "LOW_WHALE_CONVICTION",
                    "whale_sol_spent": round(whale_sol_spent, 5),
                })
                continue

        # Wave / Seeder Attack Defense (FOMO Radar provenance algorithm for new entries)
        if WAVE_FILTER_ENABLED:
            sold_sol = next((s.get("amount", 0.0) for s in trade_data.get("sold", []) if s.get("mint") == SOL_MINT), 0.0)
            is_wave, wave_reason = STATE.detect_seeder_wave(
                token_address=token_address,
                wallet=wallet,
                sol_spent=sold_sol,
                now_ts=now_ts,
                window_seconds=WAVE_WINDOW_SECONDS,
                min_wallets=WAVE_MIN_WALLETS,
                max_buy_sol=WAVE_MAX_BUY_SOL
            )
            if is_wave:
                log.warning(f"⚠️ TRADE REJECTED (Seeder Wave Attack): {wave_reason}")
                continue

        if token_address in _processing_tokens:
            log.info(f"Token {token_address[:8]} is already being processed. Skipping duplicate API event.")
            continue

        if is_consensus:
            log.info(f"🔥 MULTI-WHALE CONSENSUS SIGNAL for {token_address[:8]}! Whales: {[w[:8] for w in recent_whales]}")

        _processing_tokens.add(token_address)
        _pending_trades += 1
        paper_debited = 0.0
        try:
            entry_price, symbol, name, volume_24h, market_cap = await get_token_price_usd(token_address)
            symbol_upper = symbol.upper()
            if any(keyword in symbol_upper for keyword in ["USD", "BTC", "ETH", "WRAPPED", "EUR", "STABLE"]):
                log.info(f"Skipping {token_address} ({symbol}) - Matched stablecoin/wrapped keyword.")
                continue
                
            if entry_price > 0:
                if volume_24h < MIN_24H_VOLUME:
                    log.warning(f"Trade Rejected: {token_address[:8]} has 24h volume (${volume_24h:,.0f}) < MIN (${MIN_24H_VOLUME:,.0f})")
                    STATE.record_signal_event({
                        "wallet": wallet, "token_address": token_address, "symbol": symbol,
                        "decision": "REJECTED", "reason": "LOW_24H_VOLUME",
                        "volume_24h": volume_24h, "market_cap": market_cap,
                    })
                    continue
                    
                if market_cap < MIN_MARKET_CAP:
                    log.warning(f"Trade Rejected: {token_address[:8]} has Market Cap (${market_cap:,.0f}) < MIN (${MIN_MARKET_CAP:,.0f})")
                    STATE.record_signal_event({
                        "wallet": wallet, "token_address": token_address, "symbol": symbol,
                        "decision": "REJECTED", "reason": "LOW_MARKET_CAP",
                        "volume_24h": volume_24h, "market_cap": market_cap,
                    })
                    continue

                # Real decimals are required to size any quote correctly. Refusing the trade
                # is the safe failure: guessing 6 decimals on a 9-decimal token mis-sizes every
                # downstream route by 1000x and silently defeats the exit-liquidity check.
                token_decimals = await get_token_decimals(token_address)
                if token_decimals is None:
                    log.warning(
                        f"Trade Rejected: could not resolve decimals for {token_address[:8]}. "
                        f"Refusing to size a trade on a guessed value."
                    )
                    STATE.record_signal_event({
                        "wallet": wallet, "token_address": token_address, "symbol": symbol,
                        "decision": "REJECTED", "reason": "MISSING_DECIMALS",
                    })
                    continue

                # Consensus is a signal feature, not permission to bypass a hard risk gate.
                if MOMENTUM_FILTER_ENABLED:
                    is_safe = await check_momentum(token_address)
                    if not is_safe:
                        STATE.record_signal_event({
                            "wallet": wallet, "token_address": token_address, "symbol": symbol,
                            "decision": "REJECTED", "reason": "MOMENTUM_PUMP_FILTER",
                        })
                        continue
                
                sol_mint = "So11111111111111111111111111111111111111112"

                # Keep consensus at the configured allocation until prospective results
                # demonstrate that it improves net follower returns.
                effective_alloc_pct = ALLOCATION_PCT

                # Portfolio-level exposure cap. ALLOCATION_PCT alone is a PER-TRADE limit, so
                # MAX_CONCURRENT_TRADES trades could each take their full share and put the
                # whole wallet into simultaneous illiquid micro-caps.
                async with _dashboard_lock:
                    open_exposure_usd = sum(
                        t.get("trade_size", t.get("trade_size_usd", 0.0)) for t in _active_trades.values()
                    )

                # Liquidity ceiling: what fraction of the deepest pool we're willing to be.
                #
                # When DexScreener has no liquidity figure we do NOT invent one. A previous
                # version substituted `max(market_cap * 0.15, 10000)`, which is a guess that
                # happens to authorise trading precisely on the tokens nobody can measure —
                # exactly the ones most likely to be unsellable.
                #
                # Instead the pre-size cap is skipped and the decision is deferred to
                # MAX_PRICE_IMPACT_PCT, which is computed from the real Jupiter route for this
                # exact order size a few lines below. That is a direct measurement of whether
                # the pool can absorb us, and it is strictly better evidence than any proxy.
                pool_liquidity_usd = await get_pool_liquidity_usd(token_address)
                if pool_liquidity_usd > 0:
                    liquidity_cap_usd = pool_liquidity_usd * (MAX_POOL_SHARE_PCT / 100.0)
                else:
                    liquidity_cap_usd = float("inf")
                    log.info(
                        f"Pool liquidity unknown for {token_address[:8]} — skipping the pool-share "
                        f"cap and relying on the {MAX_PRICE_IMPACT_PCT}% price-impact gate instead."
                    )

                # Calculate trade size dynamically using effective_alloc_pct
                trade_size = 0.0
                lamports = 0
                # MIN_TRADE_SOL is honoured as configured. It was previously clamped down with
                # min(MIN_TRADE_SOL, 0.001), which silently reduced a configured 0.02 floor by
                # 20x and let through trades where the fixed lamport costs are ~209% of the
                # trade value. If trades are being skipped for being too small, the balance is
                # too low to trade — lowering the floor converts that signal into slow bleed.
                min_trade_lamports = int(MIN_TRADE_SOL * 1_000_000_000)


                current_mode = str(TRADE_MODE).upper()
                if current_mode == "PAPER":
                    sol_price = await get_sol_price_usd()
                    if sol_price <= 0:
                        log.warning(f"Trade Rejected: SOL/USD price unavailable; cannot size {token_address[:8]}.")
                        continue

                    async with STATE._lock:
                        equity = STATE.wallet_balance + open_exposure_usd
                        # Size on EQUITY, capped by available cash. Sizing on cash alone
                        # shrinks each successive trade while positions are open, pushing
                        # later entries into the fee-hostile sub-$10 range.
                        trade_size = min(equity * (effective_alloc_pct / 100.0), STATE.wallet_balance)

                        # Cap 1: total equity at risk across all open positions.
                        exposure_room = (equity * (MAX_PORTFOLIO_EXPOSURE_PCT / 100.0)) - open_exposure_usd
                        if exposure_room <= 0:
                            log.warning(
                                f"Trade Rejected: portfolio exposure ${open_exposure_usd:.2f} already at the "
                                f"{MAX_PORTFOLIO_EXPOSURE_PCT}% cap of ${equity:.2f} equity."
                            )
                            continue
                        if trade_size > exposure_room:
                            log.info(f"Trimming size ${trade_size:.2f} -> ${exposure_room:.2f} (portfolio exposure cap).")
                            trade_size = exposure_room

                        # Cap 2: never be more than MAX_POOL_SHARE_PCT of the pool.
                        if trade_size > liquidity_cap_usd:
                            log.info(
                                f"Trimming size ${trade_size:.2f} -> ${liquidity_cap_usd:.2f} "
                                f"({MAX_POOL_SHARE_PCT}% of ${pool_liquidity_usd:,.0f} pool liquidity)."
                            )
                            trade_size = liquidity_cap_usd

                        if (trade_size / sol_price) < MIN_TRADE_SOL:
                            log.warning(
                                f"Skipping trade: computed size (${trade_size:.4f} ≈ "
                                f"{trade_size / sol_price:.5f} SOL) is below MIN_TRADE_SOL "
                                f"({MIN_TRADE_SOL} SOL) — fees would dominate a trade this small. "
                                f"Persistent skips mean the balance is too low to trade sensibly."
                            )
                            continue

                        if not STATE.debit_balance(trade_size):
                            log.warning("Insufficient paper balance in RAM.")
                            continue
                        paper_debited = trade_size

                    # For paper mode, we need to know how many lamports we are simulating buying to check liquidity
                    sol_amount = trade_size / sol_price
                    lamports = int(sol_amount * 1_000_000_000)
                    
                elif _is_live():
                    # Fetch balance and SOL/USD price concurrently to cut live pre-trade latency
                    real_balance_lamports, sol_price_for_caps = await asyncio.gather(
                        get_sol_balance(),
                        get_sol_price_usd(),
                    )

                    # Always leave LIVE_FEE_RESERVE_SOL un-allocated so ALLOCATION_PCT
                    # (even at 100) can never spend the wallet down to a point where
                    # there's nothing left to pay this transaction's own fees.
                    reserve_lamports = int(LIVE_FEE_RESERVE_SOL * 1_000_000_000)
                    allocatable_lamports = max(0, real_balance_lamports - reserve_lamports)
                    lamports = int(allocatable_lamports * (ALLOCATION_PCT / 100.0))

                    if lamports <= 0:
                        log.warning("Insufficient real SOL balance for LIVE trade (after fee reserve).")
                        continue

                    if sol_price_for_caps <= 0:
                        log.warning(f"Trade Rejected: SOL/USD price unavailable; cannot size {token_address[:8]}.")
                        continue

                    # Same two caps as PAPER, so live sizing can't exceed what paper validated.
                    live_equity_usd = (real_balance_lamports / 1_000_000_000) * sol_price_for_caps + open_exposure_usd
                    exposure_room = (live_equity_usd * (MAX_PORTFOLIO_EXPOSURE_PCT / 100.0)) - open_exposure_usd
                    if exposure_room <= 0:
                        log.warning(
                            f"Trade Rejected: portfolio exposure ${open_exposure_usd:.2f} already at the "
                            f"{MAX_PORTFOLIO_EXPOSURE_PCT}% cap of ${live_equity_usd:.2f} equity."
                        )
                        continue

                    size_ceiling_usd = min(exposure_room, liquidity_cap_usd)
                    ceiling_lamports = int((size_ceiling_usd / sol_price_for_caps) * 1_000_000_000)
                    if lamports > ceiling_lamports:
                        pool_cap_str = "n/a" if liquidity_cap_usd == float("inf") else f"${liquidity_cap_usd:.2f}"
                        log.info(
                            f"Trimming LIVE size {lamports / 1e9:.5f} -> {ceiling_lamports / 1e9:.5f} SOL "
                            f"(exposure cap ${exposure_room:.2f} / pool cap {pool_cap_str})."
                        )
                        lamports = max(0, ceiling_lamports)

                    if lamports < min_trade_lamports:
                        log.warning(
                            f"Skipping trade: computed size ({lamports / 1_000_000_000:.5f} SOL) is "
                            f"below MIN_TRADE_SOL ({MIN_TRADE_SOL} SOL) — fees would dominate a trade this small."
                        )
                        continue
                        
                    sol_price = sol_price_for_caps
                    trade_size_sol = lamports / 1_000_000_000
                    trade_size = trade_size_sol * sol_price
                else:
                    log.info(f"TRADE_MODE is FALSE/Watch-Only. Bot is in watch-only mode, skipping trade for {token_address}")
                    continue
                
                from jupiter_api import get_swap_quote
                log.info(f"PRE-TRADE: Checking buy liquidity for {token_address}...")
                # Uncached: this route is the entry FILL, not just an existence check.
                buy_route = await get_swap_quote(sol_mint, token_address, lamports, use_cache=False)
                if not buy_route:
                    log.warning(f"Trade Rejected: No liquidity to buy {token_address}.")
                    continue
                    
                expected_output = int(buy_route.get("outAmount", "0"))
                rt_loss_pct = 0.0
                if expected_output > 0:
                    log.info(f"PRE-TRADE: Checking Honeypot sell liquidity for {token_address}...")
                    sell_route = await get_swap_quote(token_address, sol_mint, expected_output)
                    if not sell_route:
                        log.error(f"HONEYPOT DETECTED: {token_address} allows buying but blocks selling! Trade rejected.")
                        STATE.record_signal_event({
                            "wallet": wallet, "token_address": token_address, "symbol": symbol,
                            "decision": "REJECTED", "reason": "HONEYPOT_NO_SELL_ROUTE",
                        })
                        continue
                    sell_back_lamports = int(sell_route.get("outAmount", "0") or 0)
                    if sell_back_lamports > 0 and lamports > 0 and sell_back_lamports < lamports:
                        rt_loss_pct = ((lamports - sell_back_lamports) / lamports) * 100.0
                        if MAX_ROUND_TRIP_LOSS_PCT > 0 and rt_loss_pct > MAX_ROUND_TRIP_LOSS_PCT:
                            log.warning(
                                f"Trade Rejected: {token_address[:8]} immediate round-trip buy+sell loss "
                                f"{rt_loss_pct:.2f}% > MAX_ROUND_TRIP_LOSS_PCT ({MAX_ROUND_TRIP_LOSS_PCT:.1f}%)."
                            )
                            STATE.record_signal_event({
                                "wallet": wallet, "token_address": token_address, "symbol": symbol,
                                "decision": "REJECTED", "reason": "ROUND_TRIP_LOSS_EXCEEDED",
                                "round_trip_loss_pct": round(rt_loss_pct, 3),
                            })
                            continue
                else:
                    log.warning(f"Trade Rejected: Zero output expected for {token_address}.")
                    continue

                # ── Price impact gate ─────────────────────────────────────────────────
                impact_pct = quote_price_impact_pct(buy_route)
                if impact_pct > MAX_PRICE_IMPACT_PCT:
                    log.warning(
                        f"Trade Rejected: {token_address[:8]} entry price impact {impact_pct:.2f}% "
                        f"> MAX_PRICE_IMPACT_PCT ({MAX_PRICE_IMPACT_PCT}%). Position too large for this pool."
                    )
                    STATE.record_signal_event({
                        "wallet": wallet, "token_address": token_address, "symbol": symbol,
                        "decision": "REJECTED", "reason": "PRICE_IMPACT_EXCEEDED",
                        "entry_price_impact_pct": round(impact_pct, 3),
                    })
                    continue

                # ── Entry price: the executable fill, not a DexScreener mid ───────────
                tokens_held = expected_output / (10 ** token_decimals)
                quoted_entry_price = price_from_quote(buy_route, lamports, token_decimals, sol_price)
                if quoted_entry_price <= 0:
                    log.warning(f"Trade Rejected: could not derive an executable entry price for {token_address[:8]}.")
                    continue

                # Fresh (uncached) mid at the moment of entry. This is the reference the
                # monitor compares live mids against; the screen price above may be up to
                # 5 minutes stale.
                entry_mid_price = await get_live_price(token_address)
                if entry_mid_price <= 0:
                    entry_mid_price = entry_price if entry_price > 0 else quoted_entry_price

                if entry_mid_price > 0:
                    drift_pct = ((quoted_entry_price - entry_mid_price) / entry_mid_price) * 100
                    if abs(drift_pct) > 10.0:
                        log.info(
                            f"Entry fill for {token_address[:8]}: mid ${entry_mid_price:.8f} -> "
                            f"executable ${quoted_entry_price:.8f} ({drift_pct:+.1f}%)."
                        )
                entry_price = quoted_entry_price

                # --- ML Engine Filter ---
                if ML_ENGINE_ENABLED:
                    prob = predict_trade(wallet, trade_size)
                    confidence = prob * 100.0
                    if confidence < ML_CONFIDENCE:
                        log.info(f"ML ENGINE REJECTED TRADE: {token_address}. Confidence {confidence:.2f}% < {ML_CONFIDENCE}% threshold.")
                        continue
                    else:
                        log.info(f"ML ENGINE APPROVED TRADE: {token_address}. Confidence {confidence:.2f}% >= {ML_CONFIDENCE}%.")

                # ── LIVE Execution (Direct Jupiter default, or GMGN / AUTO fallback) ─
                if _is_live():

                    try:
                        wallet_address = str(Keypair.from_base58_string(WALLET_PRIVATE_KEY).pubkey())
                    except Exception as e:
                        log.error(f"Failed to derive wallet address: {e}. Skipping trade.")
                        continue

                    live_engine = str(LIVE_EXECUTION_ENGINE or "JUPITER").upper()
                    if live_engine == "JUPITER":
                        await _execute_live_jupiter_entry(
                            wallet=wallet,
                            token_address=token_address,
                            symbol=symbol,
                            lamports=lamports,
                            trade_size=trade_size,
                            sol_price=sol_price,
                            entry_price=entry_price,
                            entry_mid_price=entry_mid_price,
                            tokens_held=tokens_held,
                            token_decimals=token_decimals,
                            impact_pct=impact_pct,
                            rt_loss_pct=rt_loss_pct,
                            sig_age=sig_age,
                            recent_whales=recent_whales,
                            now_ts=now_ts,
                            trade_data=trade_data,
                            wallet_address=wallet_address,
                        )
                        continue

                    log.info(f"GMGN LIVE: Executing buy for {token_address[:8]}... investing {lamports/1e9:.4f} SOL")
                    buy_result = await execute_gmgn_buy(
                        wallet_address,
                        token_address,
                        lamports,
                        TAKE_PROFIT_PCT,
                        abs(STOP_LOSS_PCT),
                    )

                    if not buy_result.get("success"):
                        err_str = str(buy_result.get("_error", "unknown error"))
                        if live_engine == "AUTO" and any(
                            k in err_str for k in ("PLAN_UPGRADE_REQUIRED", "HTTP 403", "gmgn_cli_not_installed")
                        ):
                            log.warning(
                                f"GMGN unavailable ({err_str[:120]}); AUTO-falling back to Direct Jupiter for {token_address[:8]}."
                            )
                            await _execute_live_jupiter_entry(
                                wallet=wallet,
                                token_address=token_address,
                                symbol=symbol,
                                lamports=lamports,
                                trade_size=trade_size,
                                sol_price=sol_price,
                                entry_price=entry_price,
                                entry_mid_price=entry_mid_price,
                                tokens_held=tokens_held,
                                token_decimals=token_decimals,
                                impact_pct=impact_pct,
                                rt_loss_pct=rt_loss_pct,
                                sig_age=sig_age,
                                recent_whales=recent_whales,
                                now_ts=now_ts,
                                trade_data=trade_data,
                                wallet_address=wallet_address,
                            )
                            continue
                        if buy_result.get("submission_unknown"):
                            entry_time = datetime.now(timezone.utc)
                            pos = Position(
                                token=token_address,
                                symbol=symbol,
                                wallet=wallet,
                                entry_price=entry_price,
                                trade_size=trade_size,
                                state=PositionState.PENDING_ENTRY,
                                entry_time=entry_time.isoformat(),
                                mode=TRADE_MODE,
                                execution_engine="GMGN",
                                strategy_order_id="POLLING_FALLBACK",
                                entry_order_id=None,
                                entry_confirmation_status="SUBMISSION_UNKNOWN",
                                entry_mid_price=entry_mid_price,
                            )
                            pos.consensus_whales = set(recent_whales)
                            async with _dashboard_lock:
                                STATE.add_position(token_address, pos)
                            await _persist_active_positions_now()
                            send_error_alert(
                                f"🚨 GMGN BUY SUBMISSION UNKNOWN\n"
                                f"Token: {token_address[:8]}...\n"
                                f"The CLI timed out without returning an order ID. "
                                f"Exposure remains reserved while token balance is reconciled."
                            )
                            task = asyncio.create_task(
                                monitor_pending_gmgn_buy(token_address, wallet_address)
                            )
                            _background_tasks.add(task)
                            task.add_done_callback(_background_tasks.discard)
                            continue
                        log.warning(
                            f"GMGN buy failed for {token_address[:8]}: "
                            f"{buy_result.get('_error', 'unknown error')}. Skipping."
                        )
                        STATE.record_signal_event({
                            "wallet": wallet, "token_address": token_address, "symbol": symbol,
                            "decision": "REJECTED", "mode": TRADE_MODE, "reason": "GMGN_BUY_FAILED",
                            "detail": str(buy_result.get("_error", "unknown error"))[:300],
                        })
                        continue

                    # Reserve exposure as soon as GMGN accepts the order. A polling timeout is
                    # an unknown outcome, not proof that the transaction failed.
                    strategy_order_id = buy_result.get("strategy_order_id") or "POLLING_FALLBACK"
                    entry_time = datetime.now(timezone.utc)
                    pos = Position(
                        token=token_address,
                        symbol=symbol,
                        wallet=wallet,
                        entry_price=entry_price,
                        trade_size=trade_size,
                        state=PositionState.PENDING_ENTRY,
                        entry_time=entry_time.isoformat(),
                        mode=TRADE_MODE,
                        execution_engine="GMGN",
                        strategy_order_id=strategy_order_id,
                        entry_order_id=buy_result["order_id"],
                        entry_confirmation_status="PENDING",
                        entry_mid_price=entry_mid_price,
                    )
                    pos.consensus_whales = set(recent_whales)
                    async with _dashboard_lock:
                        STATE.add_position(token_address, pos)
                        STATE.register_token_entry(token_address, now_ts=now_ts)
                    await _persist_active_positions_now()

                    log.info(f"GMGN: Waiting for order {buy_result['order_id']} to confirm...")
                    confirmed = await wait_for_order_confirmed(buy_result["order_id"], max_wait_seconds=90)
                    if not confirmed.get("confirmed"):
                        status = str(confirmed.get("status") or "UNKNOWN")
                        pos.entry_confirmation_status = status.upper()
                        if status.lower() in ("failed", "expired"):
                            pos.transition_to(PositionState.FAILED)
                            async with _dashboard_lock:
                                STATE.remove_position(token_address)
                            await _persist_active_positions_now()
                            log.error(f"GMGN buy {buy_result['order_id']} ended as {status}; exposure released.")
                            continue

                        log.critical(
                            f"GMGN buy {buy_result['order_id']} has an uncertain outcome "
                            f"(status={status}). Exposure remains reserved while reconciliation continues."
                        )
                        send_error_alert(
                            f"🚨 GMGN BUY CONFIRMATION PENDING\n"
                            f"Token: {token_address[:8]}...\n"
                            f"Order: {buy_result['order_id']}\n"
                            f"Status: {status}\n"
                            f"Exposure remains reserved and the original order will be reconciled."
                        )
                        task = asyncio.create_task(
                            monitor_pending_gmgn_buy(token_address, wallet_address)
                        )
                        _background_tasks.add(task)
                        task.add_done_callback(_background_tasks.discard)
                        continue

                    entry_price = _gmgn_confirmed_entry_price(confirmed, entry_price)
                    pos.entry_price = entry_price
                    pos.current_price = entry_price
                    pos.entry_confirmation_status = "CONFIRMED"
                    pos.transition_to(PositionState.OPEN)
                    STATE.record_signal_event({
                        "wallet": wallet, "token_address": token_address, "symbol": symbol,
                        "decision": "ACCEPTED", "mode": TRADE_MODE,
                        "trade_size_usd": round(trade_size, 2),
                        "entry_price": entry_price,
                        "entry_mid_price": entry_mid_price,
                        "entry_price_impact_pct": round(impact_pct, 3),
                        "round_trip_loss_pct": round(rt_loss_pct, 3),
                        "signal_age_seconds": round(float(sig_age), 3) if sig_age is not None else None,
                    })
                    log.info(f"GMGN actual buy fill price for {token_address[:8]}: ${entry_price:.8f}")

                    if strategy_order_id == "POLLING_FALLBACK":
                        log.info(f"GMGN buy confirmed for {token_address[:8]} (strategy_order_id missing). Falling back to Python price-polling monitor.")
                    else:
                        log.info(
                            f"GMGN BUY CONFIRMED: {token_address[:8]}... | "
                            f"Whale {wallet[:8]} | ${trade_size:.2f} | "
                            f"strategy={strategy_order_id}"
                        )

                    alert_data = trade_data.copy()
                    alert_data["token"] = token_address
                    alert_data["side"] = "BUY"
                    alert_data["mode"] = TRADE_MODE
                    alert_data["amount"] = f"${trade_size:.2f} via GMGN (TP+{int(TAKE_PROFIT_PCT)}% / SL-{int(abs(STOP_LOSS_PCT))}%)"
                    send_trade_alert(alert_data)

                    task = asyncio.create_task(
                        monitor_gmgn_position(
                            wallet, token_address, entry_price, entry_time,
                            trade_size, strategy_order_id, wallet_address
                        )
                    )
                    _background_tasks.add(task)
                    task.add_done_callback(_background_tasks.discard)

                # ── PAPER: Jupiter route simulation ───────────────────────────────────
                else:
                    # Entry cost including the entry-leg fee. The exit leg is charged at close.
                    actual_entry_cost_usd = trade_size * (1 + PAPER_FEE_PCT_PER_LEG / 100.0)
                    log.info(
                        f"Whale {wallet[:8]} bought {token_address[:8]}. Mode: PAPER. "
                        f"Investing ${trade_size:.2f} at executable ${entry_price:.8f} "
                        f"({tokens_held:.4f} tokens, impact {impact_pct:.2f}%)"
                    )

                    alert_data = trade_data.copy()
                    alert_data["token"] = token_address
                    alert_data["side"] = "BUY"
                    alert_data["mode"] = TRADE_MODE
                    alert_data["amount"] = f"{item.get('amount')} (Fill ${entry_price:.8f}, impact {impact_pct:.2f}%)"
                    send_trade_alert(alert_data)

                    entry_time = datetime.now(timezone.utc)
                    pos = Position(
                        token=token_address,
                        symbol=symbol,
                        wallet=wallet,
                        entry_price=entry_price,
                        trade_size=trade_size,
                        tokens_held=tokens_held,
                        token_decimals=token_decimals,
                        entry_price_impact_pct=impact_pct,
                        actual_entry_cost_usd=actual_entry_cost_usd,
                        entry_time=entry_time.isoformat(),
                        mode=TRADE_MODE,
                        execution_engine="JUPITER",
                        entry_mid_price=entry_mid_price,
                    )
                    pos.consensus_whales = set(recent_whales)
                    async with _dashboard_lock:
                        STATE.add_position(token_address, pos)
                        STATE.register_token_entry(token_address, now_ts=now_ts)
                        STATE.record_signal_event({
                            "wallet": wallet, "token_address": token_address, "symbol": symbol,
                            "decision": "ACCEPTED", "mode": TRADE_MODE,
                            "trade_size_usd": round(trade_size, 2),
                            "entry_price": entry_price,
                            "entry_mid_price": entry_mid_price,
                            "entry_price_impact_pct": round(impact_pct, 3),
                            "round_trip_loss_pct": round(rt_loss_pct, 3),
                            "signal_age_seconds": round(float(sig_age), 3) if sig_age is not None else None,
                        })
                    paper_debited = 0.0  # capital is now held by the position; do not refund

                    task = asyncio.create_task(
                        monitor_position(wallet, token_address, entry_price, entry_time,
                                         trade_size, actual_entry_cost_usd=actual_entry_cost_usd,
                                         tokens_held=tokens_held, token_decimals=token_decimals,
                                         entry_mid_price=entry_mid_price)
                    )
                    _background_tasks.add(task)
                    task.add_done_callback(_background_tasks.discard)

            else:
                log.warning(f"Could not get Jupiter entry price for {token_address}.")
        except Exception as e:
            log.error(f"Unhandled error evaluating {token_address[:8]} from {wallet[:8]}: {e!r}", exc_info=True)
            STATE.record_signal_event({
                "wallet": wallet, "token_address": token_address,
                "decision": "REJECTED", "mode": TRADE_MODE, "reason": "EVALUATION_ERROR",
                "detail": repr(e)[:300],
            })
        finally:
            if paper_debited > 0:
                async with STATE._lock:
                    STATE.credit_balance(paper_debited)
            _processing_tokens.discard(token_address)
            _pending_trades -= 1



