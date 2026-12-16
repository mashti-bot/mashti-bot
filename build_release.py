#!/usr/bin/env python3
# Copyright (C) 2026 Taha Khosravi — GPL-3.0, see LICENSE.
"""Build mashti-bot-<version>.zip (stdlib only).

Excludes secrets and runtime state: .env, databases, logs, caches.
"""
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INCLUDE = ["bot.py", "panels.py", "bank_sms.py", "qrgen.py", "gateways.py", "webapp.py", "README.md", "INSTALL.md", "CHANGELOG.md",
           "CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md", "LICENSE", ".env.example",
           "build_release.py", "install.sh"]
EXCLUDE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".log", ".pyc", ".lock"}


def version():
    text = (ROOT / "bot.py").read_text(encoding="utf-8")
    m = re.search(r'^VERSION = "([^"]+)"', text, re.M)
    return m.group(1) if m else "0.0.0"


def main():
    out = ROOT / f"mashti-bot-{version()}.zip"
    files = [ROOT / name for name in INCLUDE if (ROOT / name).exists()]
    for folder in ("examples", "tests", "web"):
        files += sorted(p for p in (ROOT / folder).rglob("*")
                        if p.is_file() and p.suffix not in EXCLUDE_SUFFIXES
                        and "__pycache__" not in p.parts)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in files:
            arc = path.relative_to(ROOT)
            assert arc.name != ".env" and arc.suffix not in EXCLUDE_SUFFIXES
            assert not arc.name.startswith("DEBUG_NOTES")
            z.write(path, arc)
    print(out.name, out.stat().st_size, "bytes")
    with zipfile.ZipFile(out) as z:
        for name in z.namelist():
            print(" ", name)


if __name__ == "__main__":
    main()
