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


if __name__ == "__main__":
    unittest.main()
