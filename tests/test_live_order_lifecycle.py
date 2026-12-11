import os
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock


_DIR = os.path.dirname(os.path.abspath(__file__))
_WTB_DIR = os.path.dirname(_DIR)
if _WTB_DIR not in sys.path:
    sys.path.insert(0, _WTB_DIR)

import trade_brain
from position_state import Position, PositionState


TOKEN = "TokenLive11111111111111111111111111111111111"
WALLET = "WhaleLive11111111111111111111111111111111111"


class TestLiveOrderLifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        trade_brain.STATE.active.clear()
        trade_brain.STATE.closed_trades.clear()
        trade_brain.STATE.token_cooldown_until.clear()
        trade_brain.STATE.token_loss_timestamps.clear()
        trade_brain.STATE.token_consecutive_losses.clear()
        trade_brain.STATE.recent_buy_signals.clear()
        trade_brain.STATE.signal_journal_buffer.clear()

    def tearDown(self):
        trade_brain.STATE.active.clear()
        trade_brain.STATE.closed_trades.clear()

    async def test_live_close_refuses_unconfirmed_settlement(self):
        pos = Position(TOKEN, "LIVE", WALLET, 1.0, 10.0, mode="LIVE")
        trade_brain.STATE.add_position(TOKEN, pos)
        with mock.patch.object(trade_brain, "send_exit_alert") as alert, \
             mock.patch.object(trade_brain, "_persist_active_positions_now", mock.AsyncMock()):
            closed = await trade_brain.close_gmgn_trade(
                WALLET, TOKEN, datetime.now(timezone.utc), 1.0, 1.1,
                10.0, "TAKE_PROFIT", 1.0,
            )
        self.assertFalse(closed)
        self.assertIn(TOKEN, trade_brain.STATE.active)
        self.assertEqual(trade_brain.STATE.closed_trades, [])
        alert.assert_not_called()

    async def test_unconfirmed_sell_remains_pending_and_is_not_recorded(self):
        pos = Position(TOKEN, "LIVE", WALLET, 1.0, 10.0, mode="LIVE")
        trade_brain.STATE.add_position(TOKEN, pos)
        result = {"confirmed": False, "status": "poll_timeout", "order_id": "sell-1"}
        with mock.patch.object(trade_brain, "execute_gmgn_sell_all", mock.AsyncMock(return_value=result)), \
             mock.patch.object(trade_brain, "send_error_alert"), \
             mock.patch.object(trade_brain, "_persist_active_positions_now", mock.AsyncMock()):
            closed = await trade_brain._attempt_confirmed_gmgn_sell(
                WALLET, TOKEN, datetime.now(timezone.utc), 1.0, 0.9,
                10.0, "STOP_LOSS", "wallet-address",
            )
        self.assertFalse(closed)
        self.assertEqual(pos.state, PositionState.PENDING_EXIT)
        self.assertEqual(pos.exit_order_id, "sell-1")
        self.assertIn(TOKEN, trade_brain.STATE.active)
        self.assertEqual(trade_brain.STATE.closed_trades, [])

    async def test_pending_sell_is_reconciled_without_resubmission(self):
        pos = Position(TOKEN, "LIVE", WALLET, 1.0, 10.0, mode="LIVE")
        pos.begin_exit("STOP_LOSS")
        pos.exit_order_id = "sell-1"
        trade_brain.STATE.add_position(TOKEN, pos)
        confirmation = {
            "confirmed": True,
            "status": "confirmed",
            "report": {"price_usd": "0.90", "realized_profit": "-1.0"},
        }
        with mock.patch.object(trade_brain, "wait_for_order_confirmed", mock.AsyncMock(return_value=confirmation)), \
             mock.patch.object(trade_brain, "execute_gmgn_sell_all", mock.AsyncMock()) as submit, \
             mock.patch.object(trade_brain, "send_exit_alert"), \
             mock.patch.object(trade_brain, "_persist_active_positions_now", mock.AsyncMock()):
            closed = await trade_brain._attempt_confirmed_gmgn_sell(
                WALLET, TOKEN, datetime.now(timezone.utc), 1.0, 0.9,
                10.0, "STOP_LOSS", "wallet-address",
            )
        self.assertTrue(closed)
        submit.assert_not_awaited()
        self.assertNotIn(TOKEN, trade_brain.STATE.active)
        self.assertEqual(len(trade_brain.STATE.closed_trades), 1)

    async def test_unknown_sell_submission_is_not_resubmitted(self):
        pos = Position(TOKEN, "LIVE", WALLET, 1.0, 10.0, mode="LIVE")
        pos.begin_exit("STOP_LOSS")
        pos.exit_confirmation_status = "SUBMISSION_UNKNOWN"
        trade_brain.STATE.add_position(TOKEN, pos)
        with mock.patch.object(trade_brain, "get_spl_token_balance", mock.AsyncMock(return_value=5.0)), \
             mock.patch.object(trade_brain, "execute_gmgn_sell_all", mock.AsyncMock()) as submit:
            closed = await trade_brain._attempt_confirmed_gmgn_sell(
                WALLET, TOKEN, datetime.now(timezone.utc), 1.0, 0.9,
                10.0, "STOP_LOSS", "wallet-address",
            )
        self.assertFalse(closed)
        submit.assert_not_awaited()
        self.assertIn(TOKEN, trade_brain.STATE.active)

    async def test_unknown_buy_submission_reconciles_by_token_balance(self):
        pos = Position(
            TOKEN, "LIVE", WALLET, 1.0, 10.0,
            state=PositionState.PENDING_ENTRY,
            entry_order_id=None,
            entry_confirmation_status="SUBMISSION_UNKNOWN",
            mode="LIVE",
        )
        trade_brain.STATE.add_position(TOKEN, pos)
        with mock.patch.object(trade_brain, "get_spl_token_balance", mock.AsyncMock(return_value=5.0)), \
             mock.patch.object(trade_brain, "monitor_gmgn_position", mock.AsyncMock()) as monitor, \
             mock.patch.object(trade_brain, "send_trade_alert"), \
             mock.patch.object(trade_brain, "_persist_active_positions_now", mock.AsyncMock()):
            await trade_brain.monitor_pending_gmgn_buy(TOKEN, "wallet-address")
        self.assertEqual(pos.state, PositionState.OPEN)
        self.assertEqual(pos.entry_confirmation_status, "BALANCE_CONFIRMED")
        monitor.assert_awaited_once()

    def test_confirmation_fields_survive_position_round_trip(self):
        pos = Position(
            TOKEN, "LIVE", WALLET, 1.0, 10.0,
            state=PositionState.PENDING_ENTRY,
            entry_order_id="buy-1",
            entry_confirmation_status="PENDING",
            exit_order_id="sell-1",
            exit_confirmation_status="POLL_TIMEOUT",
        )
        restored = Position.from_dict(pos.to_dict())
        self.assertEqual(restored.entry_order_id, "buy-1")
        self.assertEqual(restored.entry_confirmation_status, "PENDING")
        self.assertEqual(restored.exit_order_id, "sell-1")
        self.assertEqual(restored.exit_confirmation_status, "POLL_TIMEOUT")

    async def test_gmgn_trader_buy_and_env_key_isolation(self):
        import gmgn_trader
        # Regression: _is_anti_mev_enabled() must not pass a 2nd default arg to settings_manager.get()
        self.assertIsInstance(gmgn_trader._is_anti_mev_enabled(), bool)

        captured_args = {}
        async def fake_cli(*args):
            captured_args["args"] = args
            return {"order_id": "ord-123", "strategy_order_id": "strat-456", "status": "pending"}

        with mock.patch.object(gmgn_trader, "_run_gmgn_cli", side_effect=fake_cli), \
             mock.patch("jito_bundle.get_effective_tip_lamports", mock.AsyncMock(return_value=5000)):
            res = await gmgn_trader.execute_gmgn_buy(
                "WalletPubkey1111111111111111111111111111111",
                TOKEN,
                50_000_000,
                20.0,
                10.0,
            )

        self.assertTrue(res["success"])
        self.assertEqual(res["order_id"], "ord-123")
        args_list = list(captured_args["args"])
        self.assertIn("--tip-fee", args_list)
        tip_val = float(args_list[args_list.index("--tip-fee") + 1])
        self.assertGreaterEqual(tip_val, 0.00001)

        # Regression: _run_gmgn_cli must NEVER overwrite GMGN_PRIVATE_KEY with WALLET_PRIVATE_KEY
        captured_env = {}
        fake_proc = mock.MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = mock.AsyncMock(return_value=(b'{"ok": true}', b""))
        async def fake_subproc(*cmd, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            captured_env["_cmd"] = cmd
            return fake_proc

        with mock.patch.dict(os.environ, {
                "WALLET_PRIVATE_KEY": "SolanaBase58WalletKey",
                "GMGN_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----",
                "GMGN_API_KEY": "test-api-key",
             }), \
             mock.patch("asyncio.create_subprocess_exec", side_effect=fake_subproc):
            out = await gmgn_trader._run_gmgn_cli("order", "get", "--chain", "sol", "--order-id", "123")

        self.assertEqual(out, {"ok": True})
        self.assertIn("--raw", captured_env["_cmd"])
        self.assertTrue(captured_env["GMGN_PRIVATE_KEY"].startswith("-----BEGIN PRIVATE KEY-----"))
        self.assertNotEqual(captured_env["GMGN_PRIVATE_KEY"], "SolanaBase58WalletKey")

    async def test_jupiter_buy_sign_confirm_and_delta_extraction(self):
        import jupiter_trader
        from solders.keypair import Keypair

        kp = Keypair()
        pk_b58 = str(kp)
        pubkey_str = str(kp.pubkey())
        sig_fake = "5FakeJupiterBuySig1111111111111111111111111111111111111111111111111111111111111111"

        async def fake_rpc(method, params, timeout=15.0):
            if method == "sendTransaction":
                return {"result": sig_fake}
            if method == "getSignatureStatuses":
                return {"result": {"value": [{"err": None, "confirmationStatus": "confirmed"}]}}
            if method == "getTransaction":
                return {
                    "result": {
                        "version": 0,
                        "transaction": {"message": {"accountKeys": [{"pubkey": pubkey_str}]}},
                        "meta": {
                            "preBalances": [600_000_000],
                            "postBalances": [511_000_000],  # spent 0.089 SOL incl fees
                            "preTokenBalances": [],
                            "postTokenBalances": [{
                                "owner": pubkey_str,
                                "mint": TOKEN,
                                "uiTokenAmount": {"amount": "1234500000", "uiAmount": 1234.5, "decimals": 6},
                            }],
                        },
                    }
                }
            return {"result": None}

        with mock.patch("jupiter_api.get_swap_quote", mock.AsyncMock(return_value={"outAmount": "1234500000"})) as q_mock, \
             mock.patch.object(jupiter_trader, "_build_swap_transaction", mock.AsyncMock(return_value={"swapTransaction": "AA==", "lastValidBlockHeight": 999})), \
             mock.patch.object(jupiter_trader, "_sign_versioned_tx_b64", return_value=("SIGNED_B64", sig_fake)), \
             mock.patch.object(jupiter_trader, "_rpc_post", side_effect=fake_rpc):
            res = await jupiter_trader.execute_jupiter_buy(pk_b58, TOKEN, 88_500_000, slippage_bps=200)

        self.assertTrue(res["success"])
        self.assertTrue(res["confirmed"])
        self.assertEqual(res["signature"], sig_fake)
        self.assertAlmostEqual(res["sol_spent"], 0.089, places=5)
        self.assertAlmostEqual(res["tokens_received"], 1234.5, places=4)
        self.assertEqual(res["token_decimals"], 6)
        q_mock.assert_awaited_once_with(
            jupiter_trader.SOL_MINT, TOKEN, 88_500_000, use_cache=False, slippage_bps=200
        )

    async def test_jupiter_sell_all_escalating_slippage_ladder(self):
        import jupiter_trader
        from solders.keypair import Keypair

        kp = Keypair()
        pk_b58 = str(kp)
        pubkey_str = str(kp.pubkey())
        slippages_seen = []
        skip_preflights = []

        async def fake_quote(in_mint, out_mint, amt, use_cache=False, slippage_bps=50):
            slippages_seen.append(slippage_bps)
            return {"outAmount": "79000000"}

        async def fake_send(signed_b64, skip_preflight=False):
            skip_preflights.append(skip_preflight)
            return {"ok": True, "signature": f"SellSigAttempt{len(skip_preflights)}", "submission_unknown": False}

        conf_results = [
            {"confirmed": False, "status": "failed"},     # attempt 1 (500 bps) fails on slippage
            {"confirmed": True, "status": "confirmed"},   # attempt 2 (1500 bps, skipPreflight=True) lands
        ]
        deltas_ok = {
            "ok": True, "sol_delta": 0.0792, "token_delta_ui": -1234.5,
            "token_delta_raw": -1234500000, "decimals": 6,
        }

        with mock.patch.object(jupiter_trader, "get_spl_token_balance_raw", mock.AsyncMock(return_value={"ok": True, "raw_amount": 1234500000, "ui_amount": 1234.5, "decimals": 6})), \
             mock.patch("jupiter_api.get_swap_quote", side_effect=fake_quote), \
             mock.patch.object(jupiter_trader, "_build_swap_transaction", mock.AsyncMock(return_value={"swapTransaction": "AA==", "lastValidBlockHeight": 999})), \
             mock.patch.object(jupiter_trader, "_sign_versioned_tx_b64", return_value=("SIGNED_B64", "Sig")), \
             mock.patch.object(jupiter_trader, "_send_signed_tx", side_effect=fake_send), \
             mock.patch.object(jupiter_trader, "wait_for_tx_confirmed", mock.AsyncMock(side_effect=conf_results)), \
             mock.patch.object(jupiter_trader, "extract_swap_fill_deltas", mock.AsyncMock(return_value=deltas_ok)), \
             mock.patch("asyncio.sleep", mock.AsyncMock()):
            res = await jupiter_trader.execute_jupiter_sell_all(pk_b58, TOKEN, urgent=True)

        self.assertTrue(res["confirmed"])
        self.assertEqual(slippages_seen, [500, 1500])
        self.assertEqual(skip_preflights, [False, True])
        self.assertAlmostEqual(res["sol_received"], 0.0792, places=4)

    async def test_jupiter_live_close_refuses_unconfirmed_and_reconciles_pending_sell(self):
        pos = Position(TOKEN, "LIVE", WALLET, 0.01, 5.24, tokens_held=524.0, token_decimals=6, mode="LIVE", execution_engine="JUPITER")
        trade_brain.STATE.add_position(TOKEN, pos)

        # 1. Must refuse close without confirmed on-chain settlement
        with mock.patch.object(trade_brain, "send_exit_alert") as alert, \
             mock.patch.object(trade_brain, "_persist_active_positions_now", mock.AsyncMock()):
            closed = await trade_brain.close_live_jupiter_trade(
                WALLET, TOKEN, datetime.now(timezone.utc), 0.01, 0.012, 20.0, 5.24, "TAKE_PROFIT",
                settlement_confirmed=False,
            )
        self.assertFalse(closed)
        self.assertIn(TOKEN, trade_brain.STATE.active)
        alert.assert_not_called()

        # 2. Must reconcile pending exit_order_id without calling execute_jupiter_sell_all again
        pos.begin_exit("STOP_LOSS")
        pos.exit_order_id = "PendingExitSig111111111111111111111111111111"
        with mock.patch.object(trade_brain, "wait_for_jupiter_tx_confirmed", mock.AsyncMock(return_value={"confirmed": True, "status": "confirmed"})), \
             mock.patch.object(trade_brain, "get_sol_price_usd", mock.AsyncMock(return_value=60.0)), \
             mock.patch.object(trade_brain, "extract_jupiter_fill_deltas", mock.AsyncMock(return_value={"ok": True, "sol_delta": 0.078})), \
             mock.patch.object(trade_brain, "execute_jupiter_sell_all", mock.AsyncMock()) as submit_mock, \
             mock.patch.object(trade_brain, "send_exit_alert") as alert, \
             mock.patch.object(trade_brain, "_persist_active_positions_now", mock.AsyncMock()):
            closed = await trade_brain._attempt_confirmed_jupiter_sell(
                WALLET, TOKEN, datetime.now(timezone.utc), 0.01, 0.0089, 0.0, 5.24,
                "STOP_LOSS", "WalletAddr", actual_entry_cost_usd=5.24, tokens_held=524.0, token_decimals=6,
            )
        self.assertTrue(closed)
        submit_mock.assert_not_awaited()
        self.assertNotIn(TOKEN, trade_brain.STATE.active)
        self.assertEqual(len(trade_brain.STATE.closed_trades), 1)
        rec = trade_brain.STATE.closed_trades[0]
        self.assertEqual(rec["execution_engine"], "JUPITER")
        self.assertTrue(rec["fill_data_available"])
        self.assertAlmostEqual(rec["real_exit_proceeds_usd"], 4.68, places=2)
        alert.assert_called_once()

    async def test_jupiter_live_monitor_catches_executable_stop_loss_when_mid_lags(self):
        pos = Position(
            TOKEN, "ZAP", WALLET, 0.01, 5.24,
            tokens_held=524.0, token_decimals=6,
            mode="LIVE", execution_engine="JUPITER", entry_mid_price=0.01,
        )
        trade_brain.STATE.add_position(TOKEN, pos)

        # DexScreener mid stays flat at 0.0100 (lagging), but on loop 3 Jupiter executable quote is 0.0085 (-15% <= -10% SL)
        with mock.patch("asyncio.sleep", mock.AsyncMock()), \
             mock.patch.object(trade_brain, "get_live_price", mock.AsyncMock(return_value=0.01)), \
             mock.patch.object(trade_brain, "get_sol_price_usd", mock.AsyncMock(return_value=60.0)), \
             mock.patch.object(trade_brain, "get_executable_price_usd", mock.AsyncMock(return_value=0.0085)), \
             mock.patch.object(trade_brain, "_attempt_confirmed_jupiter_sell", mock.AsyncMock(return_value=True)) as sell_mock:
            await trade_brain.monitor_jupiter_live_position(
                WALLET, TOKEN, 0.01, datetime.now(timezone.utc), 5.24, "WalletAddr",
                actual_entry_cost_usd=5.24, tokens_held=524.0, token_decimals=6, entry_mid_price=0.01,
            )

        sell_mock.assert_awaited_once()
        # Positional arg index 7 is `reason`
        self.assertEqual(sell_mock.await_args.args[7], "STOP_LOSS_EXEC")

    async def test_restore_active_trades_resumes_jupiter_live_monitor(self):
        import json, tempfile
        pos = Position(
            TOKEN, "ZAP", WALLET, 0.01, 5.24,
            tokens_held=524.0, token_decimals=6,
            mode="LIVE", execution_engine="JUPITER",
            entry_order_id="BuySig1111", entry_mid_price=0.01,
        )
        with tempfile.TemporaryDirectory() as td:
            live_file = os.path.join(td, "live_trades.json")
            with open(live_file, "w", encoding="utf-8") as f:
                json.dump([pos.to_dict()], f)

            mon_mock = mock.AsyncMock()
            with mock.patch.object(trade_brain, "LIVE_TRADES_FILE", live_file), \
                 mock.patch.object(trade_brain, "init_json"), \
                 mock.patch.object(trade_brain, "_is_live", return_value=True), \
                 mock.patch.object(trade_brain, "monitor_jupiter_live_position", mon_mock), \
                 mock.patch.object(trade_brain, "_live_dashboard_loop", mock.AsyncMock()):
                prev_dash = trade_brain._dashboard_task
                trade_brain._dashboard_task = mock.MagicMock()
                try:
                    await trade_brain.restore_active_trades()
                    await trade_brain.asyncio.sleep(0)
                finally:
                    trade_brain._dashboard_task = prev_dash

            self.assertIn(TOKEN, trade_brain.STATE.active)
            mon_mock.assert_awaited_once()

    async def test_momentum_filter_uses_dexscreener_m5_fast_path(self):
        import jupiter_api, momentum_filter, connection_pool, time
        jupiter_api._m5_change_cache[TOKEN] = (95.0, time.time())
        try:
            with mock.patch.object(connection_pool, "gecko_get", mock.AsyncMock()) as gecko_mock:
                safe_pump = await momentum_filter.check_momentum(TOKEN, max_pump_pct=80.0)
                jupiter_api._m5_change_cache[TOKEN] = (12.5, time.time())
                safe_normal = await momentum_filter.check_momentum(TOKEN, max_pump_pct=80.0)
            self.assertFalse(safe_pump)
            self.assertTrue(safe_normal)
            gecko_mock.assert_not_awaited()
        finally:
            jupiter_api._m5_change_cache.pop(TOKEN, None)

    def test_trailing_stop_uses_fill_cost_basis_when_supplied(self):
        # Mid was $1.00, actual on-chain fill was $1.04 (+4% slippage/fees)
        pos = Position(
            TOKEN, "JOHN", WALLET, entry_price=1.04, trade_size=5.29,
            mode="LIVE", execution_engine="JUPITER", entry_mid_price=1.00,
        )
        # Price rallies to $1.11 (+11% vs mid, but only +6.73% vs actual fill $1.04):
        # Must NOT activate trailing stop yet at 10% live threshold above actual fill.
        should_exit, _ = pos.update_price(
            1.11, take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_enabled=True, trailing_activation_pct=10.0,
            trailing_callback_pct=3.5, trailing_ref_price=1.04,
        )
        self.assertFalse(should_exit)
        self.assertFalse(pos.trailing_stop_active)

        # Price rallies to $1.15 (+10.58% above actual fill $1.04) -> activates trailing stop
        should_exit, _ = pos.update_price(
            1.15, take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_enabled=True, trailing_activation_pct=10.0,
            trailing_callback_pct=3.5, trailing_ref_price=1.04,
        )
        self.assertFalse(should_exit)
        self.assertTrue(pos.trailing_stop_active)

        # Pullback 3.9% to $1.105 (+6.25% above actual fill $1.04) -> locks REAL profit!
        should_exit, reason = pos.update_price(
            1.105, take_profit_pct=20.0, stop_loss_pct=-10.0,
            trailing_stop_enabled=True, trailing_activation_pct=10.0,
            trailing_callback_pct=3.5, trailing_ref_price=1.04,
        )
        self.assertTrue(should_exit)
        self.assertEqual(reason, "TRAILING_STOP")

    async def test_min_whale_buy_sol_rejects_low_conviction_dust_buy(self):
        trade_brain.STATE.signal_journal_buffer.clear()
        with mock.patch("whale_manager.get_whale_status", return_value="WHITELIST"), \
             mock.patch.object(trade_brain, "init_json"), \
             mock.patch.object(trade_brain, "MIN_WHALE_BUY_SOL", 0.25), \
             mock.patch.object(trade_brain, "get_token_price_usd", mock.AsyncMock()) as price_mock:
            prev_dash = trade_brain._dashboard_task
            trade_brain._dashboard_task = mock.MagicMock()
            try:
                await trade_brain.record_trade({
                    "wallet": WALLET,
                    "bought": [{"mint": TOKEN, "amount": 60000.0}],
                    "sold": [{"mint": trade_brain.SOL_MINT, "amount": 0.0688}],
                })
            finally:
                trade_brain._dashboard_task = prev_dash
        price_mock.assert_not_awaited()
        reasons = [r.get("reason") for r in trade_brain.STATE.signal_journal_buffer]
        self.assertIn("LOW_WHALE_CONVICTION", reasons)


if __name__ == "__main__":
    unittest.main()
