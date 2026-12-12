"""
Tests for the command line, mostly the --json contract that scripts and agents rely on.
No network: pipeline.run is faked.
"""

import json

import pytest

from src import cli, pipeline
from src import settings as settings_mod
from src.store import Store


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    """Ignore the developer's real .env in every test."""
    monkeypatch.setattr(settings_mod, "load_dotenv", lambda *a, **k: None)
    import src.store as store_mod
    monkeypatch.setattr(store_mod, "load_dotenv", lambda *a, **k: None)
    for f in settings_mod.FIELDS:
        if f.env:
            monkeypatch.delenv(f.env, raising=False)
    monkeypatch.delenv("INSTAGRAM_SESSION_ID", raising=False)


PROFILE = {
    "username": "someone", "status": "ok", "errors": [], "found": 3, "downloaded": 2, "existing": 1,
    "failed": 0, "duplicates": 0, "rejected": 0, "optimized": 0, "captioned": 0, "caption_failed": 0,
    "kept": 3, "dataset_captioned": 0, "path": "dataset/someone",
}


@pytest.fixture
def fake_run(monkeypatch):
    """Replace the pipeline; records its arguments and returns whatever `calls["result"]` holds."""
    calls = {"result": {"status": "ok", "profiles": [PROFILE], "error": ""}}

    def run(settings, usernames, session_id, ctx, state_file=None):
        calls.update(settings=settings, usernames=usernames, session_id=session_id)
        ctx.log("📥 a log line")
        print("a stray print from some library")
        return calls["result"]

    monkeypatch.setattr(pipeline, "run", run)
    return calls


def run_cli(argv, capsys):
    """Run the CLI; return (exit code, stdout, stderr)."""
    code = 0
    try:
        cli.main(argv)
    except SystemExit as e:
        code = e.code
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("INSTAGRAM_SESSION_ID", "123%3Afake")
    return str(tmp_path / "data")


class TestJsonOutput:
    def test_stdout_is_only_the_result(self, fake_run, data_dir, capsys):
        code, out, err = run_cli(["someone", "--data-dir", data_dir, "--json"], capsys)
        assert code == 0
        result = json.loads(out)
        assert result == fake_run["result"]
        # Logs and stray prints end up on stderr, never in the JSON
        assert "a log line" in err and "a stray print" in err
        assert fake_run["usernames"] == ["someone"]
        assert fake_run["session_id"] == "123%3Afake"

    def test_quiet_silences_the_log_but_keeps_the_result(self, fake_run, data_dir, capsys):
        code, out, err = run_cli(["someone", "--data-dir", data_dir, "--json", "-q"], capsys)
        assert code == 0
        assert json.loads(out)["status"] == "ok"
        assert "a log line" not in err

    def test_verbose_settings_go_to_stderr(self, fake_run, data_dir, capsys):
        code, out, err = run_cli(["someone", "--data-dir", data_dir, "--json", "-v", "--pace", "prudente"], capsys)
        assert code == 0
        json.loads(out)
        assert "pace = 'prudente'" in err
        assert fake_run["settings"]["pace"] == "prudente"

    @pytest.mark.parametrize("status", ["failed", "cancelled"])
    def test_failed_run_exits_1_with_json(self, fake_run, data_dir, capsys, status):
        fake_run["result"] = {"status": status, "profiles": [], "error": "Sessione non valida: login_required"}
        code, out, _ = run_cli(["someone", "--data-dir", data_dir, "--json"], capsys)
        assert code == 1
        assert json.loads(out) == fake_run["result"]

    def test_partial_run_exits_0(self, fake_run, data_dir, capsys):
        failed = {"username": "gone", "status": "failed", "errors": ["Not found"]}
        fake_run["result"] = {"status": "partial", "profiles": [PROFILE, failed], "error": ""}
        code, out, _ = run_cli(["someone,gone", "--data-dir", data_dir, "--json"], capsys)
        assert code == 0
        assert [p["status"] for p in json.loads(out)["profiles"]] == ["ok", "failed"]


class TestJsonSetupErrors:
    """Setup problems still give one JSON object on stdout, with exit code 2."""

    def check(self, argv, capsys, expected):
        code, out, _ = run_cli(argv + ["--json"], capsys)
        assert code == 2
        result = json.loads(out)
        assert result["status"] == "failed" and result["profiles"] == []
        assert expected in result["error"]

    def test_unknown_job(self, fake_run, data_dir, capsys):
        self.check(["--job", "nope", "--data-dir", data_dir], capsys, "job 'nope' not found")

    def test_unknown_account(self, fake_run, data_dir, capsys):
        self.check(["someone", "--account", "nope", "--data-dir", data_dir], capsys, "non trovato")

    def test_missing_batch_file(self, fake_run, data_dir, tmp_path, capsys):
        self.check(["--batch", str(tmp_path / "missing.txt"), "--data-dir", data_dir], capsys, "cannot read")

    def test_no_session(self, fake_run, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv("INSTAGRAM_SESSION_ID", raising=False)
        self.check(["someone", "--data-dir", str(tmp_path / "data")], capsys, "no Instagram session")

    def test_nothing_to_do(self, fake_run, data_dir, capsys):
        self.check(["--data-dir", data_dir], capsys, "nothing to do")
        assert "settings" not in fake_run  # the pipeline never ran


class TestJobs:
    def test_job_usernames_and_account(self, fake_run, data_dir, capsys):
        store = Store(data_dir)
        account = store.save_account({"label": "Test", "session_id": "999%3Ajob"})
        store.save_job({"name": "Alpine", "usernames": "a.b\n@c_d", "overrides": {"max_posts": 7}})
        code, out, _ = run_cli(["--job", "Alpine", "--account", account["id"], "--data-dir", data_dir, "--json"],
                               capsys)
        assert code == 0, out
        assert fake_run["usernames"] == ["a.b", "c_d"]
        assert fake_run["settings"]["max_posts"] == 7
        assert fake_run["session_id"] == "999%3Ajob"


class TestHumanOutput:
    def test_summary_on_stdout(self, fake_run, data_dir, capsys):
        code, out, _ = run_cli(["someone", "--data-dir", data_dir], capsys)
        assert code == 0
        assert "✓ @someone → dataset/someone" in out
        assert "a log line" in out

    def test_setup_error_uses_argparse(self, fake_run, data_dir, capsys):
        code, out, err = run_cli(["--job", "nope", "--data-dir", data_dir], capsys)
        assert code == 2
        assert out == "" and "job 'nope' not found" in err
