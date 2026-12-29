"""Offline tests for `python -m gemini_web2api --doctor`."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from gemini_web2api import __main__ as cli
from gemini_web2api.config import CONFIG, DEFAULT_CONFIG

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures"


@pytest.fixture(autouse=True)
def restore_config():
    original = dict(CONFIG)
    CONFIG.clear()
    CONFIG.update(DEFAULT_CONFIG)
    yield
    CONFIG.clear()
    CONFIG.update(original)


def test_doctor_cli_reports_config_and_fixtures(tmp_path):
    config_file = tmp_path / "config.json"
    config_file.write_text("{}")
    result = subprocess.run(
        [sys.executable, "-m", "gemini_web2api", "--doctor", "--config", str(config_file)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "gemini-web2api doctor" in out
    assert "api_keys:" in out and "NOT set" in out
    assert "(loopback)" in out
    assert "fixtures:" in out
    for name in cli.FIXTURE_NAMES:
        assert f"ok   {name}:" in out


def test_doctor_loads_config_file_values(tmp_path):
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"api_keys": ["test-key"], "host": "127.0.0.1", "port": 19999}))
    result = subprocess.run(
        [sys.executable, "-m", "gemini_web2api", "--doctor", "--config", str(config_file)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "set (1 key(s))" in result.stdout
    assert "19999" in result.stdout


def test_doctor_warns_when_open_on_non_loopback(capsys):
    CONFIG["api_keys"] = []
    CONFIG["host"] = "0.0.0.0"
    assert cli.run_doctor(fixtures_dir=FIXTURES) == 0
    out = capsys.readouterr().out
    assert "(NON-loopback)" in out
    assert "will refuse to start" in out


def test_doctor_warns_on_published_example_key(capsys):
    CONFIG["api_keys"] = ["sk-gemini"]
    assert cli.run_doctor(fixtures_dir=FIXTURES) == 0
    assert "published example key" in capsys.readouterr().out


def test_doctor_redacts_proxy_credentials(capsys):
    CONFIG["proxy"] = "http://user:secret@proxy:7890"
    assert cli.run_doctor(fixtures_dir=FIXTURES) == 0
    out = capsys.readouterr().out
    assert "http://[redacted]@proxy:7890" in out
    assert "secret" not in out


def test_doctor_reports_missing_fixtures(tmp_path, capsys):
    code = cli.run_doctor(fixtures_dir=tmp_path)
    assert code == 1
    out = capsys.readouterr().out
    for name in cli.FIXTURE_NAMES:
        assert f"FAIL {name}: missing" in out


def test_doctor_reports_unparseable_fixture(tmp_path, capsys):
    (tmp_path / "resp1.txt").write_text(")]}'\n\nnot json\n")
    code = cli.run_doctor(fixtures_dir=tmp_path)
    assert code == 1
    out = capsys.readouterr().out
    assert "FAIL resp1.txt: no candidate" in out
