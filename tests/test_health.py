import json
import subprocess
from unittest.mock import patch

import pytest

from things_mcp import url_scheme
from things_mcp.server import _things_is_running, _wal_age_seconds, health


@pytest.fixture(autouse=True)
def reset_dispatch():
    """Dispatch state is module-level; keep tests from leaking into each other."""
    url_scheme._last_dispatch.update({"at": None, "ok": None, "error": None})
    yield
    url_scheme._last_dispatch.update({"at": None, "ok": None, "error": None})


async def health_response():
    response = await health(None)  # pyright: ignore[reportArgumentType]
    return response.status_code, json.loads(bytes(response.body))


async def health_json():
    return (await health_response())[1]


@pytest.fixture
def ambient_health():
    """Pin the machine-dependent halves of the report.

    Tests that care only about the dispatch record still render the whole
    response, and without this they read the real process list and the real
    database file.
    """
    with patch("things_mcp.server._things_is_running", return_value=True), patch(
        "things_mcp.server._wal_age_seconds", return_value=12.0
    ):
        yield


class TestDispatchRecording:
    def test_records_success(self):
        with patch("subprocess.run"):
            url_scheme.execute_url("things:///show?id=inbox")
        record = url_scheme.last_dispatch()
        assert record["ok"] is True
        assert record["error"] is None
        assert record["at"] is not None

    def test_records_failure_and_still_raises(self):
        # Both the osascript path and the direct fallback fail.
        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "open"),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                url_scheme.execute_url("things:///add?title=x")
        record = url_scheme.last_dispatch()
        assert record["ok"] is False
        assert record["error"]

    def test_fallback_success_is_recorded_as_success(self):
        # osascript fails, the plain `open -g` fallback succeeds.
        with patch(
            "subprocess.run",
            side_effect=[subprocess.CalledProcessError(1, "osascript"), None],
        ):
            url_scheme.execute_url("things:///add?title=x")
        assert url_scheme.last_dispatch()["ok"] is True

    def test_last_dispatch_returns_a_copy(self):
        url_scheme.last_dispatch()["ok"] = "tampered"
        assert url_scheme.last_dispatch()["ok"] is None


class TestHelpers:
    def test_things_running_true(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)):
            assert _things_is_running() is True

    def test_things_running_false(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1)):
            assert _things_is_running() is False

    def test_wal_age_is_a_number(self):
        age = _wal_age_seconds()
        assert age is None or age >= 0

    def test_wal_age_none_when_missing(self):
        with patch("things_mcp.server.Path") as fake_path:
            fake_path.return_value.stat.side_effect = OSError
            assert _wal_age_seconds() is None

    def test_wal_age_none_when_database_path_does_not_exist(self, monkeypatch):
        monkeypatch.setenv("THINGSDB", "/nonexistent/main.sqlite")
        assert _wal_age_seconds() is None

    def test_wal_age_falls_back_to_the_default_database_path(self, monkeypatch, tmp_path):
        # things.py 1.1.0 removed DEFAULT_FILEPATH; with THINGSDB unset the
        # path now comes from get_default_database_filepath().
        db = tmp_path / "main.sqlite"
        (tmp_path / "main.sqlite-wal").write_text("")
        monkeypatch.delenv("THINGSDB", raising=False)
        with patch("things_mcp.server.get_default_database_filepath", return_value=str(db)):
            age = _wal_age_seconds()
        assert age is not None and age >= 0

    def test_wal_age_does_not_open_the_database(self):
        # The endpoint reports on an unreachable database, so reading the path
        # must not go through Database(), whose constructor opens SQLite.
        with patch("things.database.Database", side_effect=AssertionError("opened")):
            _wal_age_seconds()


class TestHealthEndpoint:
    """The monitor only reads the status code, so every problem is a 503, named
    in status for whoever curls it."""

    async def test_reports_ok_when_healthy(self):
        with patch("things_mcp.server._things_is_running", return_value=True), patch(
            "things_mcp.server._wal_age_seconds", return_value=12.0
        ):
            code, body = await health_response()
        assert code == 200
        assert body["status"] == "ok"
        assert body["things_running"] is True
        assert body["database_wal_age_seconds"] == 12.0

    async def test_fails_when_things_is_not_running(self):
        # The failure that matters: writes are dispatched into nothing.
        with patch("things_mcp.server._things_is_running", return_value=False), patch(
            "things_mcp.server._wal_age_seconds", return_value=12.0
        ):
            code, body = await health_response()
        assert code == 503
        assert body["status"] == "Things 3 is not running"
        assert body["things_running"] is False

    async def test_fails_when_database_is_unreadable(self):
        with patch("things_mcp.server._things_is_running", return_value=True), patch(
            "things_mcp.server._wal_age_seconds", return_value=None
        ):
            code, body = await health_response()
        assert code == 503
        assert body["status"] == "database unreadable"

    async def test_staleness_is_off_by_default(self, monkeypatch):
        # A quiet weekend looks identical to a broken sync, so nothing alerts
        # on age unless a threshold is chosen deliberately.
        monkeypatch.delenv("THINGS_MCP_MAX_WAL_AGE", raising=False)
        with patch("things_mcp.server._things_is_running", return_value=True), patch(
            "things_mcp.server._wal_age_seconds", return_value=10_000_000.0
        ):
            code, _ = await health_response()
        assert code == 200

    async def test_fails_when_the_database_is_older_than_the_threshold(self, monkeypatch):
        monkeypatch.setenv("THINGS_MCP_MAX_WAL_AGE", "604800")
        with patch("things_mcp.server._things_is_running", return_value=True), patch(
            "things_mcp.server._wal_age_seconds", return_value=700_000.4
        ):
            code, body = await health_response()
        assert code == 503
        assert body["status"] == "database untouched for 700000s, sync may be dead"

    async def test_within_the_threshold_is_ok(self, monkeypatch):
        monkeypatch.setenv("THINGS_MCP_MAX_WAL_AGE", "604800")
        with patch("things_mcp.server._things_is_running", return_value=True), patch(
            "things_mcp.server._wal_age_seconds", return_value=3600.0
        ):
            code, _ = await health_response()
        assert code == 200

    async def test_fails_when_the_interpreter_moves(self, ambient_health, monkeypatch):
        """A uv upgrade repoints the venv's interpreter while this process keeps
        running on the old one. Flagged now, because after the next restart the
        server hangs and cannot say anything."""
        monkeypatch.setattr("things_mcp.server._STARTUP_PYTHON", "/elsewhere/bin/python3.12")
        code, body = await health_response()
        assert code == 503
        assert body["status"] == "interpreter moved, re-grant Full Disk Access"

    async def test_lists_every_problem(self):
        with patch("things_mcp.server._things_is_running", return_value=False), patch(
            "things_mcp.server._wal_age_seconds", return_value=None
        ):
            code, body = await health_response()
        assert code == 503
        assert body["status"] == "Things 3 is not running, database unreadable"

    async def test_surfaces_a_failed_write(self, ambient_health):
        with patch(
            "subprocess.run", side_effect=subprocess.CalledProcessError(1, "open")
        ):
            with pytest.raises(subprocess.CalledProcessError):
                url_scheme.execute_url("things:///add?title=x")
        code, body = await health_response()
        assert code == 503
        assert body["status"] == "last write dispatch failed"
        assert body["last_write_dispatch"]["ok"] is False
        assert body["last_write_dispatch"]["at"] is not None
        assert body["last_write_dispatch"]["error"]

    async def test_no_writes_yet_is_not_an_error(self, ambient_health):
        code, body = await health_response()
        assert code == 200
        assert body["last_write_dispatch"] == {"at": None, "ok": None, "error": None}


class TestFailureIsNotPublishedVerbatim:
    """/health is unauthenticated. str(CalledProcessError) embeds the whole argv,
    and a Things URL carries the auth-token plus the title and notes of the item
    being written, so the raw exception must never reach the response."""

    async def test_error_omits_the_dispatched_url(self):
        url = "things:///update?id=x&auth-token=SUPERSECRET&title=Private"
        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["osascript", "-e", url]),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                url_scheme.execute_url(url)

        with patch("things_mcp.server._things_is_running", return_value=True), patch(
            "things_mcp.server._wal_age_seconds", return_value=1.0
        ):
            body = await health_json()

        error = body["last_write_dispatch"]["error"]
        assert error == "CalledProcessError: exit status 1"
        assert "SUPERSECRET" not in error
        assert "auth-token" not in error
        assert "things:///" not in error

    async def test_a_non_subprocess_failure_reports_only_its_type(self):
        with patch("subprocess.run", side_effect=OSError("/private/path not found")):
            with pytest.raises(OSError):
                url_scheme.execute_url("things:///add?title=x")

        assert url_scheme.last_dispatch()["error"] == "OSError"

    async def test_a_failed_write_is_still_visible_as_a_failure(self):
        # Sanitizing must not hide that a write failed at all.
        with patch(
            "subprocess.run", side_effect=subprocess.CalledProcessError(2, "open")
        ):
            with pytest.raises(subprocess.CalledProcessError):
                url_scheme.execute_url("things:///add?title=x")

        record = url_scheme.last_dispatch()
        assert record["ok"] is False
        assert record["error"]
