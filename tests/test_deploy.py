from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_shell_scripts_are_executable_and_syntax_valid():
    scripts = sorted((ROOT / "scripts").glob("*.sh"))
    assert [path.name for path in scripts] == ["build.sh", "init.sh", "publish.sh", "rollback.sh"]
    for script in scripts:
        assert os.access(script, os.X_OK), f"{script.name} must be executable"
        subprocess.run(["bash", "-n", str(script)], check=True)


def test_nginx_example_has_stable_entry_and_cache_policy():
    text = (ROOT / "deploy" / "nginx.conf.example").read_text(encoding="utf-8")
    assert "location = /minetiles/active/tileset.json" in text
    assert 'Cache-Control "no-store, max-age=0"' in text
    assert 'Cache-Control "public, max-age=31536000, immutable"' in text
    assert "location ~ /\\. {" in text
    assert "deny all;" in text
    assert "Access-Control-Allow-Origin" in text
    assert "b3dm" in text
    assert text.count("{") == text.count("}")


def test_systemd_units_reference_formal_build_script():
    service = (ROOT / "deploy" / "minetiles-build.service").read_text(encoding="utf-8")
    timer = (ROOT / "deploy" / "minetiles-build.timer").read_text(encoding="utf-8")
    assert "ExecStart=/opt/minetiles/scripts/build.sh" in service
    assert "Type=oneshot" in service
    assert "Unit=minetiles-build.service" in timer
    assert "OnCalendar=" in timer
