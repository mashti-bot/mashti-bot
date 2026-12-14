"""v3.1.0 speed mode: staggered short cron cycles on shared hosting."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod

ADMIN = 999


class FakeTG:
    def __init__(self, name="bot", updates=None, order=None):
        self.name = name
        self.updates = updates or []
        self.order = order
        self.timeouts = []
        self.messages = []

    def get_updates(self, offset, timeout, deadline=None):
        if self.order is not None:
            self.order.append(self.name)
        self.timeouts.append(timeout)
        if timeout:
            time.sleep(min(timeout, 0.05))  # simulate long-poll wait
        return [u for u in self.updates if u["update_id"] >= offset]

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text))
        return {"message_id": len(self.messages)}


def make_bot(tmp, tg=None, builder=False):
    cfg = botmod.Config(
        bot_token="100000001:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-",
        admin_ids={ADMIN}, admin_ids_ordered=[ADMIN],
        db_path=str(Path(tmp) / "bot.db"), brand="فروشگاه نمونه",
        builder_mode=builder, tenants_dir=str(Path(tmp) / "tenants"))
    db = botmod.DB(cfg.db_path)
    bot = botmod.ShopBot(db, tg or FakeTG(), cfg)
    return bot


class TestCycleSeconds(unittest.TestCase):
    def test_defaults_env_and_cli_precedence(self):
        self.assertEqual(botmod.resolve_cron_seconds(), 55)
        self.assertEqual(botmod.resolve_cron_seconds(env_value="12"), 12)
        self.assertEqual(botmod.resolve_cron_seconds(12, "55"), 12)
        self.assertEqual(botmod.resolve_cron_seconds(None, ""), 55)

    def test_bounds_and_invalid(self):
        self.assertEqual(botmod.resolve_cron_seconds(0), 1)
        self.assertEqual(botmod.resolve_cron_seconds(-5), 1)
        self.assertEqual(botmod.resolve_cron_seconds(999), 58)
        self.assertEqual(botmod.resolve_cron_seconds("abc", "12"), 12)
        self.assertEqual(botmod.resolve_cron_seconds("abc", "xyz"), 55)
        self.assertEqual(botmod.resolve_cron_seconds(12.9), 12)

    def test_config_reads_env(self):
        with mock.patch.dict(os.environ,
                             {"CRON_CYCLE_SECONDS": "12"}):
            cfg = botmod.Config.from_env()
        self.assertEqual(cfg.cron_cycle_seconds, 12)

    def test_adaptive_poll_timeout(self):
        self.assertEqual(botmod.adaptive_poll_timeout(0.5), 0)
        self.assertEqual(botmod.adaptive_poll_timeout(12), 10)
        self.assertEqual(botmod.adaptive_poll_timeout(5), 4)
        self.assertEqual(botmod.adaptive_poll_timeout(12, bots=4), 2)
        self.assertEqual(botmod.adaptive_poll_timeout(12, bots=20), 0)
        self.assertEqual(botmod.adaptive_poll_timeout(55, bots=3), 2)


class TestLockAndPeriodic(unittest.TestCase):
    def test_lock_wait_takeover_and_give_up(self):
        if botmod.fcntl is None:
            self.skipTest("POSIX only")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.lock"
            held = botmod.acquire_cron_lock(path, wait_seconds=0)
            self.assertIsNotNone(held)
            # Still held: short wait gives up gracefully.
            self.assertIsNone(
                botmod.acquire_cron_lock(path, wait_seconds=0.2))
            # Released shortly: waiter takes over.
            threading.Timer(0.3, held.close).start()
            taken = botmod.acquire_cron_lock(path, wait_seconds=2)
            self.assertIsNotNone(taken)
            taken.close()

    def test_periodic_claimed_once_per_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            db = bot.db
            self.assertTrue(botmod.claim_periodic(db, now=1000))
            for t in (1015, 1030, 1045):
                self.assertFalse(botmod.claim_periodic(db, now=t))
            self.assertTrue(botmod.claim_periodic(db, now=1060))
            self.assertTrue(botmod.claim_periodic(db, force=True,
                                                  now=1061))


class TestShortCycles(unittest.TestCase):
    def test_no_duplicate_processing_across_staggered_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            update = {"update_id": 7, "message": {"text": "/start"}}
            tg = FakeTG(updates=[update])
            bot = make_bot(tmp, tg)
            handled = []
            bot.handle_update = lambda u: handled.append(u) or True
            periodic = []
            bot.periodic_tasks = lambda: periodic.append(1)
            self.assertTrue(botmod.run_cron(bot, seconds=2))
            self.assertTrue(botmod.run_cron(bot, seconds=2))
            self.assertEqual(len(handled), 1)      # offset advanced
            self.assertEqual(len(periodic), 1)     # once per minute
            self.assertTrue(all(t <= 10 for t in tg.timeouts))

    def test_lock_held_slot_exits_without_processing(self):
        if botmod.fcntl is None:
            self.skipTest("POSIX only")
        with tempfile.TemporaryDirectory() as tmp:
            tg = FakeTG(updates=[{"update_id": 1, "message": {}}])
            bot = make_bot(tmp, tg)
            handled = []
            bot.handle_update = lambda u: handled.append(u) or True
            lock_path = Path(bot.cfg.db_path).with_suffix(".lock")
            held = botmod.acquire_cron_lock(lock_path, wait_seconds=0)
            try:
                # seconds=1 -> lock wait ~1s, then graceful exit.
                self.assertFalse(botmod.run_cron(bot, seconds=1))
            finally:
                held.close()
            self.assertEqual(handled, [])


class TestManagerFairness(unittest.TestCase):
    def test_builder_first_then_tenants(self):
        with tempfile.TemporaryDirectory() as tmp:
            order = []
            builder = make_bot(tmp, FakeTG("builder", order=order),
                               builder=True)
            now = botmod.now_ts()
            for i in (1, 2):
                builder.db.run(
                    "INSERT INTO tenants(owner_id,bot_id,username,brand,"
                    "token,db_path,status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?, 'active',?,?)",
                    (111, 2000 + i, f"Shop{i}Bot", "فروشگاه",
                     f"20000000{i}:AAFakeTenantToken_1234567890",
                     str(Path(tmp) / f"t{i}.db"), now, now))
            manager = botmod.BotManager(builder)
            fakes = {}

            def fake_tenant_bot(tenant):
                if tenant["id"] not in fakes:
                    shop = mock.Mock()
                    shop.tg = FakeTG(f"tenant{tenant['id']}", order=order)
                    shop.handle_update = lambda u: True
                    fakes[tenant["id"]] = shop
                return fakes[tenant["id"]]

            manager.tenant_bot = fake_tenant_bot
            manager.poll_once_all(timeout=2, tenant_timeout=1,
                                  deadline=time.monotonic() + 10)
            self.assertEqual(order[0], "builder")
            self.assertEqual(sorted(order[1:]),
                             ["tenant1", "tenant2"])
            # Tenant long-poll capped below builder's.
            for shop in fakes.values():
                self.assertTrue(all(t <= 1 for t in shop.tg.timeouts))

    def test_periodic_all_claimed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            builder = make_bot(tmp, FakeTG(), builder=True)
            manager = botmod.BotManager(builder)
            calls = []
            builder.periodic_tasks = lambda: calls.append(1)
            self.assertTrue(manager.periodic_all())
            self.assertFalse(manager.periodic_all())
            self.assertTrue(manager.periodic_all(force=True))
            self.assertEqual(len(calls), 2)


class TestStartupSpeed(unittest.TestCase):
    def test_lazy_heavy_modules(self):
        root = Path(__file__).resolve().parent.parent
        code = ("import sys, bot; "
                "print('panels' in sys.modules, 'qrgen' in sys.modules, "
                "'gateways' in sys.modules); "
                "print(bool(bot.panel_drivers.PANEL_TYPES))")
        out = subprocess.run([sys.executable, "-c", code], cwd=root,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("False False False", out.stdout)
        self.assertIn("True", out.stdout)

    def test_db_fast_path_and_settings_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.db.set_setting("welcome_text", "سلام سرعت")
            self.assertEqual(bot.db.setting("welcome_text"), "سلام سرعت")
            # Admin deletes all plans: fast startup must not reseed.
            bot.db.run("DELETE FROM plans")
            db2 = botmod.DB(bot.cfg.db_path)
            self.assertEqual(
                db2.one("SELECT COUNT(*) c FROM plans")["c"], 0)
            self.assertEqual(db2.setting("welcome_text"), "سلام سرعت")
            botmod.migrate(db2)  # fast path, no error, no reseed
            self.assertEqual(
                db2.one("SELECT COUNT(*) c FROM plans")["c"], 0)

    def test_get_updates_respects_cycle_deadline(self):
        captured = {}

        def transport(method, url, json_body=None, timeout=None):
            captured["poll"] = json_body["timeout"]
            captured["socket"] = timeout
            return 200, {"ok": True, "result": []}

        tg = botmod.Telegram(
            "100000001:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-",
            transport=transport)
        tg.get_updates(0, 10, deadline=time.monotonic() + 3)
        self.assertLessEqual(captured["poll"], 2)
        self.assertLessEqual(captured["socket"], 5)


if __name__ == "__main__":
    unittest.main()
