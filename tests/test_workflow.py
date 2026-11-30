"""Tests untuk workflow GitHub Actions (gate jam market).

Gate bash diuji ASLI (bukan tiruan): script `run:` diambil dari file
workflow, dijalankan dengan perintah `date` palsu, dan hasilnya
dibandingkan dengan logika skip Python di run_alert() untuk semua
kombinasi hari/jam/mode/symbol.
"""
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "xauusd_signal.yml"


def load_workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def gate_script():
    wf = load_workflow()
    steps = wf["jobs"]["signal-alert"]["steps"]
    gate = [s for s in steps if s["name"] == "Check XAU market hours"]
    assert len(gate) == 1
    return gate[0]["run"]


def run_gate(tmp_path, dow, hour, mode, symbol):
    """Jalankan script gate asli dengan `date` palsu. Return run=true/false."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_date = bindir / "date"
    fake_date.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "+%u" ]; then echo "$FAKE_DOW"; '
        'elif [ "$2" = "+%H" ]; then echo "$FAKE_HOUR"; fi\n')
    fake_date.chmod(0o755)
    out_file = tmp_path / "output.txt"
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["MODE"] = mode or "alert"  # seperti ${{ inputs.mode || 'alert' }}
    env["SYMBOL"] = symbol or "xau"
    env["FAKE_DOW"] = str(dow)
    env["FAKE_HOUR"] = f"{hour:02d}"
    env["GITHUB_OUTPUT"] = str(out_file)
    subprocess.run(["bash", "-c", gate_script()], env=env,
                   check=True, capture_output=True)
    text = out_file.read_text()
    return "run=true" in text


def expected_skip(dow, hour, mode, symbol):
    """Logika skip Python di run_alert(): weekend atau di luar 07-21 UTC.
    %u: Senin=1..Minggu=7 (Python weekday Senin=0..Minggu=6)."""
    mode = mode or "alert"
    symbol = symbol or "xau"
    if symbol != "xau" or mode != "alert":
        return False
    return dow >= 6 or hour < 7 or hour >= 21


@given(st.integers(min_value=1, max_value=7),
       st.integers(min_value=0, max_value=23),
       st.sampled_from(["alert", "daily-summary", ""]),
       st.sampled_from(["xau", "btc"]))
def test_gate_bash_sama_dengan_skip_python(dow, hour, mode, symbol):
    """Invariant: gate bash dan skip Python sepakat untuk SEMUA kombinasi.
    Kalau tidak sepakat, ada run yang di-setup sia-sia atau — lebih parah —
    run jam market yang ke-skip.

    Catatan: fixture pytest (tmp_path) tidak boleh dipakai di dalam @given
    (health check) — pakai tempfile biasa di badan tes."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        got_run = run_gate(Path(tmp), dow, hour, mode, symbol)
    assert got_run == (not expected_skip(dow, hour, mode, symbol))


def test_gate_hanya_untuk_xau_alert():
    wf = load_workflow()
    alert_steps = wf["jobs"]["signal-alert"]["steps"]
    gated = [s for s in alert_steps if "if" in s]
    assert len(gated) == 3  # checkout, setup-python, run engine (pip dihapus)
    assert all("market-hours" in s["if"] for s in gated)
    # Daily summary TIDAK di-gate (tetap jalan tiap hari 21:00 UTC).
    summary_steps = wf["jobs"]["daily-summary"]["steps"]
    assert not any(s["name"] == "Check XAU market hours" for s in summary_steps)
    assert not any("if" in s for s in summary_steps)


def test_workflow_tidak_butuh_pip_install_requests():
    """Setelah migrasi urllib, tidak ada lagi step pip install requests
    di workflow mana pun (nol dependency runtime)."""
    wf = load_workflow()
    for job in wf["jobs"].values():
        for step in job["steps"]:
            run = step.get("run", "")
            assert "pip install requests" not in run
            assert "pip install" not in run


def test_gate_adalah_step_pertama_signal_alert():
    wf = load_workflow()
    steps = wf["jobs"]["signal-alert"]["steps"]
    assert steps[0]["name"] == "Check XAU market hours"
    assert steps[0]["id"] == "market-hours"
