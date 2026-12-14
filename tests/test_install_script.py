"""Install script (install.sh) — subprocess tests in temp dirs.

Fake token only; --no-start everywhere; crontab and systemd unit dir
are redirected to temp files via MASHTI_CRONTAB_FILE / SYSTEMD_UNIT_DIR
so no real cron/systemd/host state is touched and no network is used.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"
FAKE_TOKEN = "123456789:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-NO"


def run_install(args, env_extra=None, cwd=None):
    env = dict(os.environ)
    # isolate from any real credentials in the developer environment
    for key in list(env):
        if key.startswith("MASHTI_") or key in (
                "BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "ADMIN_IDS",
                "ADMIN_TELEGRAM_IDS", "BRAND_NAME", "INSTALL_DIR", "MODE",
                "PYTHON_BIN", "SYSTEMD_UNIT_DIR"):
            env.pop(key, None)
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(INSTALL)] + args,
        capture_output=True, text=True, cwd=str(cwd or ROOT),
        env=env, stdin=subprocess.DEVNULL, timeout=120)


class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.dir = self.base / "install"
        self.crontab = self.base / "crontab"
        self.env = {
            "BOT_TOKEN": FAKE_TOKEN,
            "ADMIN_IDS": "۱۲۳۴۵۶۷۸۹, 987654321",  # Persian digits normalized
            "BRAND_NAME": "فروشگاه تست",
            "MASHTI_CRONTAB_FILE": str(self.crontab),
        }

    def tearDown(self):
        def _fix(func, path, _exc):
            try:
                os.chmod(path, stat.S_IRWXU)
                func(path)
            except OSError:
                pass
        try:
            self.tmp.cleanup()
        except OSError:
            shutil.rmtree(self.base, onerror=_fix)

    def install_shared(self, extra_args=(), env=None):
        return run_install(
            ["--mode", "shared", "--dir", str(self.dir),
             "--yes", "--no-start", *extra_args],
            env_extra=env or self.env)

    def test_bash_syntax_and_help(self):
        r = subprocess.run(["bash", "-n", str(INSTALL)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run_install(["--help"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("اسکریپت نصب", r.stdout)
        self.assertIn("--cron-mode", r.stdout)
        self.assertIn("uninstall", r.stdout)

    def test_noninteractive_install_shared(self):
        r = self.install_shared()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ("bot.py", "panels.py", "install.sh", "watchdog.sh",
                     ".env", ".env.example", ".install-state"):
            self.assertTrue((self.dir / name).exists(), name)
        env_text = (self.dir / ".env").read_text(encoding="utf-8")
        self.assertIn(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}", env_text)
        self.assertIn("ADMIN_TELEGRAM_IDS=123456789,987654321", env_text)
        self.assertIn("BRAND_NAME=فروشگاه تست", env_text)
        mode = stat.S_IMODE(os.stat(self.dir / ".env").st_mode)
        self.assertEqual(mode, 0o600)
        # token never echoed to stdout/stderr
        self.assertNotIn(FAKE_TOKEN, r.stdout + r.stderr)
        # watchdog cron installed once, with marker, no secret in it
        cron = self.crontab.read_text(encoding="utf-8")
        self.assertEqual(cron.count("mashti-bot-watchdog"), 1)
        self.assertIn("watchdog.sh", cron)
        self.assertNotIn(FAKE_TOKEN, cron)
        # idempotent re-run: still one cron line, .env preserved
        r2 = self.install_shared()
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        cron = self.crontab.read_text(encoding="utf-8")
        self.assertEqual(cron.count("mashti-bot-watchdog"), 1)

    def test_update_preserves_env_db_tenants_and_backs_up(self):
        self.assertEqual(self.install_shared().returncode, 0)
        env_path = self.dir / ".env"
        env_path.write_text(
            env_path.read_text(encoding="utf-8") + "CUSTOM_KEY=keep-me\n",
            encoding="utf-8")
        (self.dir / "mashti_bot.db").write_bytes(b"fake-db-content")
        (self.dir / "tenants").mkdir(exist_ok=True)
        (self.dir / "tenants" / "1.db").write_bytes(b"tenant-db")
        # update without providing token/admin again: nothing is lost
        env = {"MASHTI_CRONTAB_FILE": str(self.crontab)}
        r = run_install(["update", "--mode", "shared", "--dir", str(self.dir),
                         "--yes", "--no-start"], env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        env_text = env_path.read_text(encoding="utf-8")
        self.assertIn(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}", env_text)
        self.assertIn("CUSTOM_KEY=keep-me", env_text)
        self.assertEqual((self.dir / "mashti_bot.db").read_bytes(),
                         b"fake-db-content")
        self.assertEqual((self.dir / "tenants" / "1.db").read_bytes(),
                         b"tenant-db")
        backups = list(self.dir.glob(".env.bak-*"))
        self.assertTrue(backups, "env backup missing")
        self.assertEqual(
            stat.S_IMODE(os.stat(backups[0]).st_mode), 0o600)
        db_backups = list((self.dir / "backups").glob("db-*/mashti_bot.db"))
        self.assertTrue(db_backups, "db backup missing")

    def test_cron_mode_prints_four_staggered_lines(self):
        r = run_install(["--cron-mode", "--dir", str(self.dir),
                         "--yes", "--no-start"], env_extra=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertEqual(out.count("--cron --cron-seconds 12"), 4)
        self.assertIn(f'cd "{self.dir}"', out)
        for sleep in ("sleep 15;", "sleep 30;", "sleep 45;"):
            self.assertIn(sleep, out)
        self.assertIn("bot.py --cron", out)

    def test_invalid_token_and_admin_rejected(self):
        env = dict(self.env, BOT_TOKEN="not-a-token")
        r = self.install_shared(env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.dir / ".env").exists())
        env = dict(self.env, ADMIN_IDS="abc")
        r = self.install_shared(env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.dir / ".env").exists())
        # token via CLI flag is refused (would leak in ps/history)
        r = run_install(["--token", FAKE_TOKEN], env_extra=self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(FAKE_TOKEN, r.stdout)

    def test_install_from_zip_and_bad_zip_rejected(self):
        zip_path = self.base / "release.zip"
        with zipfile.ZipFile(zip_path, "w") as z:
            for name in ("bot.py", "panels.py", "qrgen.py", "gateways.py",
                         "webapp.py", "install.sh", ".env.example",
                         "README.md", "INSTALL.md", "LICENSE"):
                z.write(ROOT / name, f"mashti-bot/{name}")
        r = run_install(["--mode", "shared", "--dir", str(self.dir),
                         "--zip", str(zip_path), "--yes", "--no-start"],
                        env_extra=self.env, cwd=self.base)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.dir / "bot.py").exists())
        bad = self.base / "bad.zip"
        bad.write_bytes(b"not a zip at all")
        r = run_install(["--mode", "shared", "--dir", str(self.base / "x"),
                         "--zip", str(bad), "--yes", "--no-start"],
                        env_extra=self.env, cwd=self.base)
        self.assertNotEqual(r.returncode, 0)

    def test_systemd_mode_writes_unit_no_start(self):
        unit_dir = self.base / "systemd"
        # simulate root + test mode: no real sudo re-exec on CI runners
        env = dict(self.env, SYSTEMD_UNIT_DIR=str(unit_dir),
                   MASHTI_UID_OVERRIDE="0", MASHTI_TEST_MODE="1")
        r = run_install(["--mode", "systemd", "--dir", str(self.dir),
                         "--yes", "--no-start"], env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        unit = (unit_dir / "mashti-bot.service").read_text(encoding="utf-8")
        self.assertIn(f"WorkingDirectory={self.dir}", unit)
        self.assertIn("bot.py", unit)
        self.assertIn("Restart=always", unit)
        self.assertNotIn(FAKE_TOKEN, unit)

    def test_status_and_uninstall_preserve_then_purge(self):
        self.assertEqual(self.install_shared().returncode, 0)
        r = run_install(["status", "--dir", str(self.dir)],
                        env_extra=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("shared", r.stdout)
        # uninstall keeps data
        r = run_install(["uninstall", "--dir", str(self.dir), "--yes"],
                        env_extra=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.dir / "bot.py").exists())
        self.assertTrue((self.dir / ".env").exists())
        self.assertTrue((self.dir / "mashti_bot.db").exists())
        cron = self.crontab.read_text(encoding="utf-8") \
            if self.crontab.exists() else ""
        self.assertNotIn("mashti-bot-watchdog", cron)
        # reinstall then purge removes everything
        self.assertEqual(self.install_shared().returncode, 0)
        r = run_install(["uninstall", "--purge", "--dir", str(self.dir),
                         "--yes"], env_extra=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.dir.exists())

    def test_world_readable_env_is_fixed(self):
        self.assertEqual(self.install_shared().returncode, 0)
        os.chmod(self.dir / ".env", 0o644)
        env = {"MASHTI_CRONTAB_FILE": str(self.crontab)}
        r = run_install(["update", "--mode", "shared", "--dir", str(self.dir),
                         "--yes", "--no-start"], env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(
            stat.S_IMODE(os.stat(self.dir / ".env").st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
