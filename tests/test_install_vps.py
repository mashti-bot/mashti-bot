"""VPS path of install.sh — stubbed systemctl/apt/dnf/sudo/useradd.

No real systemd, package manager, sudo, or host state is touched:
stubs live in a temp dir prepended to PATH and only log + simulate.
Fake token only.
"""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"
FAKE_TOKEN = "123456789:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-NO"
REAL_PY = sys.executable


def run_install(args, env_extra=None, cwd=None):
    env = dict(os.environ)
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


class VpsInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.dir = self.base / "install"
        self.unit_dir = self.base / "systemd"
        self.stub = self.base / "stubbin"
        self.stub.mkdir()
        self.log = self.base / "stub.log"
        self.home = self.base / "home"
        self.home.mkdir()
        self.env = {
            "BOT_TOKEN": FAKE_TOKEN,
            "ADMIN_IDS": "123456789",
            "BRAND_NAME": "فروشگاه تست",
            "HOME": str(self.home),
            "SYSTEMD_UNIT_DIR": str(self.unit_dir),
            "PATH": f"{self.stub}:{os.environ['PATH']}",
            "STUB_LOG": str(self.log),
            # Hermetic on non-root CI runners: simulate root so install.sh
            # never re-execs through real sudo (which would reset PATH via
            # secure_path and run real apt/systemctl). Tests that exercise
            # sudo/user fallback override MASHTI_UID_OVERRIDE explicitly.
            "MASHTI_UID_OVERRIDE": "0",
            "MASHTI_TEST_MODE": "1",
        }
        self._systemctl_stub()
        self._identity_stubs()

    def tearDown(self):
        # Best-effort: restore write perms before deleting so a restrictive
        # .env/dir mode can never fail cleanup on a non-root runner.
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

    # ---------- stubs ----------
    def _write_stub(self, name, body):
        path = self.stub / name
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _systemctl_stub(self):
        self._write_stub("systemctl", f'''
echo "systemctl $*" >> "$STUB_LOG"
active="{self.base}/svc-active"
case "$*" in
  *"is-active --quiet"*) [ -f "$active" ] && exit 0 || exit 3 ;;
  *"is-active"*) if [ -f "$active" ]; then echo active; else echo inactive; exit 3; fi ;;
  *"enable --now"*)
    if [ -f "{self.base}/fail-enable" ]; then echo "stub enable failed" >&2; exit 1; fi
    touch "$active" ;;
  *" start "*|*" restart "*) touch "$active" ;;
  *" stop "*|*"disable"*) rm -f "$active" ;;
  *"status"*) echo "● mashti-bot.service - stub" ;;
esac
exit 0
''')

    def _pkg_stub(self, name):
        # simulates installing python: creates $PYTHON_BIN as real python
        self._write_stub(name, f'''
echo "{name} $*" >> "$STUB_LOG"
case "$*" in
  *install*)
    if [ -n "${{PYTHON_BIN:-}}" ]; then
      mkdir -p "$(dirname "$PYTHON_BIN")"
      ln -sf "{REAL_PY}" "$PYTHON_BIN"
    fi ;;
esac
exit 0
''')

    def _identity_stubs(self):
        # useradd/id/chown are always stubbed: no real user is created and
        # ownership never changes, so tmp cleanup works as any user.
        self._write_stub("useradd", f"""
echo "useradd $*" >> "$STUB_LOG"
touch "{self.base}/user-exists"
exit 0
""")
        self._write_stub("id", f"""
if [ "${{1:-}}" = "-u" ]; then echo "${{MASHTI_UID_OVERRIDE:-0}}"; exit 0; fi
if [ -f "{self.base}/user-exists" ]; then echo "uid=999($1) gid=999($1)"; exit 0; fi
exit 1
""")
        self._write_stub("chown", 'echo "chown $*" >> "$STUB_LOG"\nexit 0\n')

    def _sudo_stub(self):
        self._write_stub("sudo", '''
echo "sudo $*" >> "$STUB_LOG"
if [ "${1:-}" = "-v" ]; then exit "${SUDO_V_RC:-0}"; fi
while [ $# -gt 0 ]; do
  case "$1" in --preserve-env=*) shift ;; *) break ;; esac
done
exec env MASHTI_UID_OVERRIDE=0 "$@"
''')

    def log_text(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def install_systemd(self, extra=(), env=None, script=None):
        return run_install(
            ["--mode", "systemd", "--dir", str(self.dir), "--yes", *extra],
            env_extra=env or self.env,
            cwd=script.parent if script else None) \
            if script is None else subprocess.run(
                ["bash", str(script), "--mode", "systemd", "--dir",
                 str(self.dir), "--yes", *extra],
                capture_output=True, text=True, cwd=str(script.parent),
                env={**{k: v for k, v in os.environ.items()
                        if not k.startswith("MASHTI_")}, **(env or self.env)},
                stdin=subprocess.DEVNULL, timeout=120)

    # ---------- bootstrap ----------
    def test_fresh_vps_apt_bootstrap_missing_python(self):
        self._pkg_stub("apt-get")
        os_release = self.base / "os-release"
        os_release.write_text('ID=debian\nID_LIKE=""\n', encoding="utf-8")
        py = self.stub / "python3.11"  # missing -> bootstrap must create it
        env = dict(self.env, PYTHON_BIN=str(py),
                   MASHTI_OS_RELEASE=str(os_release))
        r = self.install_systemd(["--no-start"], env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = self.log_text()
        self.assertIn("apt-get update", log)
        self.assertIn("apt-get install -y --no-install-recommends "
                      "python3 unzip curl ca-certificates", log)
        self.assertNotIn("upgrade", log)  # never a full system upgrade
        self.assertTrue((self.unit_dir / "mashti-bot.service").exists())

    def test_fresh_vps_dnf_bootstrap_rhel_family(self):
        self._pkg_stub("dnf")
        os_release = self.base / "os-release"
        os_release.write_text('ID="rocky"\nID_LIKE="rhel centos fedora"\n',
                              encoding="utf-8")
        py = self.stub / "python3.11"
        env = dict(self.env, PYTHON_BIN=str(py),
                   MASHTI_OS_RELEASE=str(os_release))
        r = self.install_systemd(["--no-start"], env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = self.log_text()
        self.assertIn("dnf install -y python3.11 unzip curl", log)
        self.assertNotIn("apt-get", log)

    def test_no_sudo_missing_python_prints_exact_commands(self):
        self._pkg_stub("apt-get")
        env = dict(self.env, PYTHON_BIN=str(self.stub / "python3.11"),
                   MASHTI_UID_OVERRIDE="1000")
        r = self.install_systemd(["--no-sudo", "--no-start"], env=env)
        self.assertNotEqual(r.returncode, 0)
        out = r.stdout + r.stderr
        self.assertIn("sudo apt-get update", out)
        self.assertIn("sudo apt-get install -y", out)
        self.assertNotIn("apt-get", self.log_text())  # nothing was run

    # ---------- privilege / scope ----------
    def test_sudo_reexec_system_service_token_not_in_argv(self):
        self._sudo_stub()
        env = dict(self.env, MASHTI_UID_OVERRIDE="1000")
        r = self.install_systemd([], env=env)  # plain ./install.sh on a VPS
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = self.log_text()
        self.assertIn("sudo -v", log)
        self.assertIn("--preserve-env=", log)
        # stub PATH survives the sudo re-exec (test mode), so the systemctl
        # below is the stub, never the real one
        self.assertIn(f"PATH={self.stub}:", log)
        self.assertNotIn(FAKE_TOKEN, log)  # token only via environment
        self.assertNotIn(FAKE_TOKEN, r.stdout + r.stderr)
        unit = (self.unit_dir / "mashti-bot.service").read_text(
            encoding="utf-8")
        self.assertIn("User=mashti", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        state = (self.dir / ".install-state").read_text(encoding="utf-8")
        self.assertIn("SCOPE=system", state)
        self.assertIn("systemctl enable --now mashti-bot", log)
        self.assertIn("journalctl -u mashti-bot -f", r.stdout)

    def test_user_systemd_fallback_with_linger_hint(self):
        env = dict(self.env, MASHTI_UID_OVERRIDE="1000")
        env.pop("SYSTEMD_UNIT_DIR")
        r = run_install(["--mode", "systemd", "--no-sudo", "--yes"],
                        env_extra=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        install_dir = self.home / "mashti-bot"
        self.assertTrue((install_dir / "bot.py").exists())
        unit = (self.home / ".config/systemd/user/mashti-bot.service") \
            .read_text(encoding="utf-8")
        self.assertIn("WantedBy=default.target", unit)
        self.assertNotIn("User=", unit)
        self.assertIn("systemctl --user enable --now mashti-bot",
                      self.log_text())
        self.assertIn("loginctl enable-linger", r.stdout)
        state = (install_dir / ".install-state").read_text(encoding="utf-8")
        self.assertIn("SCOPE=user", state)

    def test_unit_hardening_contents(self):
        r = self.install_systemd(["--no-start"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        unit = (self.unit_dir / "mashti-bot.service").read_text(
            encoding="utf-8")
        for needle in ("After=network-online.target",
                       "Wants=network-online.target",
                       "Restart=always", "RestartSec=5",
                       f"WorkingDirectory={self.dir}",
                       f"ExecStart=", f"--env {self.dir}/.env",
                       "NoNewPrivileges=true", "PrivateTmp=true",
                       "ProtectSystem=strict",
                       f"ReadWritePaths={self.dir}",
                       "ProtectHome=true",
                       "StandardOutput=journal",
                       "StandardError=journal"):
            self.assertIn(needle, unit)
        self.assertNotIn(FAKE_TOKEN, unit)
        self.assertNotIn("EnvironmentFile", unit)  # bot.py loads .env itself

    def test_systemd_lifecycle_and_idempotent_rerun(self):
        r = self.install_systemd([])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.install_systemd([])  # re-run = update, still one unit
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(
            len(list(self.unit_dir.glob("*.service"))), 1)
        for cmd in ("status", "restart", "stop"):
            r = run_install([cmd, "--dir", str(self.dir)],
                            env_extra=self.env)
            self.assertEqual(r.returncode, 0, cmd + r.stdout + r.stderr)
        log = self.log_text()
        self.assertIn("systemctl restart mashti-bot", log)
        self.assertIn("systemctl stop mashti-bot", log)
        r = run_install(["status", "--dir", str(self.dir)],
                        env_extra=self.env)
        self.assertIn("journalctl -u mashti-bot -f", r.stdout)

    def test_uninstall_systemd_removes_unit_and_reloads(self):
        self.assertEqual(self.install_systemd([]).returncode, 0)
        unit = self.unit_dir / "mashti-bot.service"
        self.assertTrue(unit.exists())
        r = run_install(["uninstall", "--dir", str(self.dir), "--yes"],
                        env_extra=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(unit.exists())
        log = self.log_text()
        self.assertIn("disable --now mashti-bot", log)
        self.assertIn("daemon-reload", log)
        self.assertTrue((self.dir / ".env").exists())  # data preserved

    # ---------- update rollback ----------
    def _fake_source(self, bot_py_text):
        src = self.base / "fake-src"
        src.mkdir(exist_ok=True)
        for name in ("install.sh", "panels.py", ".env.example"):
            (src / name).write_bytes((ROOT / name).read_bytes())
        (src / "bot.py").write_text(bot_py_text, encoding="utf-8")
        return src

    def test_update_rollback_on_setup_check_failure(self):
        self.assertEqual(self.install_systemd([]).returncode, 0)
        # empty file = valid SQLite, so the pre-update setup-check passes
        (self.dir / "mashti_bot.db").write_bytes(b"")
        real_version = [l for l in (ROOT / "bot.py").read_text(
            encoding="utf-8").splitlines() if l.startswith("VERSION")][0]
        src = self._fake_source(
            'VERSION = "9.9.9"\n'
            "import pathlib, sys\n"
            "pathlib.Path('mashti_bot.db').write_bytes(b'corrupted')\n"
            "print('خطای دیتابیس: خراب')\n"
            "sys.exit(3)\n")
        r = self.install_systemd(["update"], script=src / "install.sh")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("rollback", r.stdout + r.stderr)
        bot_py = (self.dir / "bot.py").read_text(encoding="utf-8")
        self.assertIn(real_version, bot_py)  # old code restored
        self.assertEqual((self.dir / "mashti_bot.db").read_bytes(),
                         b"")                # DB restored
        log = self.log_text()
        self.assertIn("systemctl stop mashti-bot", log)
        self.assertIn("systemctl start mashti-bot", log)  # old svc back

    def test_update_rollback_on_service_start_failure(self):
        self.assertEqual(self.install_systemd([]).returncode, 0)
        (self.dir / "mashti_bot.db").write_bytes(b"original-db")
        real = (ROOT / "bot.py").read_text(encoding="utf-8")
        real_version = [l for l in real.splitlines()
                        if l.startswith("VERSION")][0]
        src = self._fake_source(real.replace(real_version,
                                             'VERSION = "9.9.9"', 1))
        (self.base / "fail-enable").touch()
        r = self.install_systemd(["update"], script=src / "install.sh")
        self.assertNotEqual(r.returncode, 0)
        bot_py = (self.dir / "bot.py").read_text(encoding="utf-8")
        self.assertIn(real_version, bot_py)
        self.assertEqual((self.dir / "mashti_bot.db").read_bytes(),
                         b"original-db")


if __name__ == "__main__":
    unittest.main()
