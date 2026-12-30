"""Tests for the FastAPI backend server."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import chess
import chess.engine
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chess_self_coach import server
from chess_self_coach.config import CONFIG_FILE, DATA_DIR
from chess_self_coach.server import app


client = TestClient(app)


# --- /api/status ---


def test_status_endpoint():
    """/api/status returns mode, version, and stockfish_version."""
    resp = client.get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "app"
    assert "version" in data
    assert "stockfish_version" in data


# --- /api/stockfish/bestmove ---


def test_bestmove_valid_fen():
    """Valid FEN returns a legal UCI move."""
    resp = client.post(
        "/api/stockfish/bestmove",
        json={"fen": chess.STARTING_FEN, "depth": 5},
    )
    # May be 200 (Stockfish available) or 503 (not installed)
    if resp.status_code == 200:
        data = resp.json()
        assert "bestmove" in data
        move_str = data["bestmove"]
        # Verify it's a legal move
        board = chess.Board()
        move = chess.Move.from_uci(move_str)
        assert move in board.legal_moves, f"{move_str} is not legal"
    else:
        assert resp.status_code == 503


def test_bestmove_invalid_fen():
    """Invalid FEN returns 400."""
    resp = client.post(
        "/api/stockfish/bestmove",
        json={"fen": "not a valid fen", "depth": 5},
    )
    # 400 (invalid FEN) or 503 (no Stockfish)
    assert resp.status_code in (400, 503)


def test_bestmove_missing_fields():
    """Missing fen field returns 422 (Pydantic validation)."""
    resp = client.post("/api/stockfish/bestmove", json={"depth": 5})
    assert resp.status_code == 422


def test_bestmove_depth_too_high():
    """Depth exceeding max (30) returns 422."""
    resp = client.post(
        "/api/stockfish/bestmove",
        json={"fen": chess.STARTING_FEN, "depth": 50},
    )
    assert resp.status_code == 422


def test_bestmove_depth_zero():
    """Depth below min (1) returns 422."""
    resp = client.post(
        "/api/stockfish/bestmove",
        json={"fen": chess.STARTING_FEN, "depth": 0},
    )
    assert resp.status_code == 422


# --- Static files ---


def test_static_index_served():
    """GET / returns the PWA HTML."""
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "Chess Self-Coach" in resp.text


def test_sw_version_injected():
    """GET /sw.js returns content with __VERSION__ replaced."""
    resp = client.get("/sw.js")
    assert resp.status_code == 200
    assert "__VERSION__" not in resp.text
    assert "chess-self-coach-" in resp.text


def test_api_not_cached_by_sw():
    """sw.js excludes /api/ paths from caching."""
    resp = client.get("/sw.js")
    assert resp.status_code == 200
    assert "/api/" in resp.text


# --- /training_data.json ---


def test_training_data_served():
    """GET /training_data.json returns 200 + valid JSON when file exists."""
    resp = client.get("/training_data.json")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, (dict, list))


def test_training_data_missing(tmp_path):
    """GET /training_data.json returns 404 when file is absent."""
    (tmp_path / DATA_DIR).mkdir()
    with patch.object(server, "_project_root", tmp_path):
        resp = client.get("/training_data.json")
    assert resp.status_code == 404


# --- Port scanner ---


def test_port_scanner_finds_available():
    """_find_available_port() returns an int in the expected range."""
    port = server._find_available_port()
    assert isinstance(port, int)
    assert 8000 <= port <= 8010


# --- Crash recovery ---


def test_bestmove_crash_recovery():
    """Engine restart after EngineTerminatedError returns 200."""
    # Mock result from the restarted engine
    mock_result = MagicMock()
    mock_result.move = chess.Move.from_uci("e2e4")

    # First call raises EngineTerminatedError, second succeeds
    crashed_engine = MagicMock()
    crashed_engine.play.side_effect = chess.engine.EngineTerminatedError()

    restarted_engine = MagicMock()
    restarted_engine.play.return_value = mock_result

    original_engine = server._engine
    original_sf_path = server._sf_path
    try:
        server._engine = crashed_engine
        server._sf_path = "/usr/bin/stockfish"  # just needs to be truthy

        with patch(
            "chess.engine.SimpleEngine.popen_uci",
            return_value=restarted_engine,
        ):
            resp = client.post(
                "/api/stockfish/bestmove",
                json={"fen": chess.STARTING_FEN, "depth": 5},
            )

        assert resp.status_code == 200
        assert resp.json()["bestmove"] == "e2e4"
    finally:
        server._engine = original_engine
        server._sf_path = original_sf_path


# --- /api/analysis/start ---


def _reset_job():
    """Reset the global job state for test isolation."""
    server._current_job = None


def test_analysis_start_returns_202():
    """POST /api/analysis/start returns 202 + job_id."""
    _reset_job()

    def fake_analyze(**kwargs):
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress({"phase": "done", "message": "Done!", "percent": 100})

    with patch("chess_self_coach.analysis.analyze_games", fake_analyze):
        resp = client.post("/api/analysis/start", json={"max_games": 5})

    assert resp.status_code == 202
    data = resp.json()
    assert "job_id" in data
    assert len(data["job_id"]) == 8

    # Wait for job to finish
    time.sleep(0.2)
    _reset_job()


def test_analysis_start_rejects_concurrent():
    """Second POST returns 409 while a job is running."""
    _reset_job()
    import asyncio

    # Set up a fake running job
    server._current_job = {
        "id": "fakejob1",
        "status": "running",
        "queue": asyncio.Queue(),
        "cancel": threading.Event(),
    }

    resp = client.post("/api/analysis/start", json={"max_games": 5})
    assert resp.status_code == 409

    _reset_job()


def test_job_events_stream():
    """GET /api/jobs/{id}/events returns SSE content-type."""
    _reset_job()
    import asyncio

    queue = asyncio.Queue()
    queue.put_nowait({"phase": "init", "message": "Starting"})
    queue.put_nowait(None)  # End sentinel

    server._current_job = {
        "id": "testjob1",
        "status": "running",
        "queue": queue,
        "cancel": threading.Event(),
    }

    resp = client.get("/api/jobs/testjob1/events")
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert "Starting" in resp.text

    _reset_job()


def test_job_events_not_found():
    """GET /api/jobs/{id}/events returns 404 for unknown job."""
    _reset_job()
    resp = client.get("/api/jobs/nonexistent/events")
    assert resp.status_code == 404


def test_job_cancel_sets_event():
    """POST /api/jobs/{id}/cancel sets the cancel event."""
    _reset_job()
    import asyncio

    cancel = threading.Event()
    server._current_job = {
        "id": "canceljob1",
        "status": "running",
        "queue": asyncio.Queue(),
        "cancel": cancel,
    }

    resp = client.post("/api/jobs/canceljob1/cancel")
    assert resp.status_code == 202
    assert cancel.is_set()

    _reset_job()


def test_job_cancel_not_found():
    """POST /api/jobs/{id}/cancel returns 404 for unknown job."""
    _reset_job()
    resp = client.post("/api/jobs/nonexistent/cancel")
    assert resp.status_code == 404


def test_job_cancel_not_running():
    """POST /api/jobs/{id}/cancel returns 409 if job is not running."""
    _reset_job()
    import asyncio

    server._current_job = {
        "id": "donejob1",
        "status": "done",
        "queue": asyncio.Queue(),
        "cancel": threading.Event(),
    }

    resp = client.post("/api/jobs/donejob1/cancel")
    assert resp.status_code == 409

    _reset_job()


# --- /api/config ---


def test_get_config(tmp_path):
    """GET /api/config returns players and analysis sections."""
    config = {
        "stockfish": {"path": "/usr/bin/stockfish"},
        "players": {"lichess": "testuser", "chesscom": "testcom"},
        "analysis": {"default_depth": 18, "blunder_threshold": 1.0},
    }
    (tmp_path / DATA_DIR).mkdir()
    (tmp_path / DATA_DIR / CONFIG_FILE).write_text(json.dumps(config))

    original = server._project_root
    server._project_root = tmp_path
    try:
        resp = client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["players"]["lichess"] == "testuser"
        assert data["analysis"]["default_depth"] == 18
        # stockfish should NOT be exposed
        assert "stockfish" not in data
    finally:
        server._project_root = original


def test_get_config_no_file():
    """GET /api/config returns 404 when config.json is missing."""
    original = server._project_root
    server._project_root = Path("/nonexistent")
    try:
        resp = client.get("/api/config")
        assert resp.status_code == 404
    finally:
        server._project_root = original


def test_update_config(tmp_path):
    """POST /api/config updates players and analysis, preserves other fields."""
    config = {
        "stockfish": {"path": "/usr/bin/stockfish"},
        "players": {"lichess": "old", "chesscom": "old"},
        "analysis": {"default_depth": 18, "blunder_threshold": 1.0},
    }
    (tmp_path / DATA_DIR).mkdir()
    config_path = tmp_path / DATA_DIR / CONFIG_FILE
    config_path.write_text(json.dumps(config))

    original = server._project_root
    server._project_root = tmp_path
    try:
        resp = client.post("/api/config", json={
            "players": {"lichess": "newuser", "chesscom": "newcom"},
            "analysis": {"default_depth": 12, "blunder_threshold": 0.5},
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["players"]["lichess"] == "newuser"
        assert data["analysis"]["default_depth"] == 12

        # Verify file was written and other fields preserved
        saved = json.loads(config_path.read_text())
        assert saved["stockfish"]["path"] == "/usr/bin/stockfish"
        assert saved["players"]["lichess"] == "newuser"
    finally:
        server._project_root = original


def test_update_config_partial(tmp_path):
    """POST /api/config with only players keeps analysis unchanged."""
    config = {
        "players": {"lichess": "old", "chesscom": "old"},
        "analysis": {"default_depth": 18, "blunder_threshold": 1.0},
    }
    (tmp_path / DATA_DIR).mkdir()
    config_path = tmp_path / DATA_DIR / CONFIG_FILE
    config_path.write_text(json.dumps(config))

    original = server._project_root
    server._project_root = tmp_path
    try:
        resp = client.post("/api/config", json={
            "players": {"lichess": "newuser", "chesscom": "old"},
        })
        assert resp.status_code == 200

        saved = json.loads(config_path.read_text())
        assert saved["players"]["lichess"] == "newuser"
        assert saved["analysis"]["default_depth"] == 18  # unchanged
    finally:
        server._project_root = original


# --- PWA directory resolution ---


def test_find_pwa_dir_falls_back_to_bundled(tmp_path, monkeypatch):
    """_find_pwa_dir returns bundled _pwa dir when repo pwa/ is absent."""
    missing_repo = tmp_path / "missing" / "pwa"
    bundled = tmp_path / "_pwa"
    bundled.mkdir()
    (bundled / "index.html").write_text("<html></html>")

    monkeypatch.setattr(server, "_REPO_PWA_DIR", missing_repo)
    monkeypatch.setattr(server, "_BUNDLED_PWA_DIR", bundled)
    assert server._find_pwa_dir() == bundled


def test_find_pwa_dir_prefers_repo_dir(tmp_path, monkeypatch):
    """_find_pwa_dir prefers repo pwa/ over bundled _pwa/."""
    repo_pwa = tmp_path / "repo" / "pwa"
    repo_pwa.mkdir(parents=True)
    (repo_pwa / "index.html").write_text("<html></html>")
    bundled = tmp_path / "_pwa"
    bundled.mkdir()
    (bundled / "index.html").write_text("<html></html>")

    monkeypatch.setattr(server, "_REPO_PWA_DIR", repo_pwa)
    monkeypatch.setattr(server, "_BUNDLED_PWA_DIR", bundled)
    assert server._find_pwa_dir() == repo_pwa


def test_find_pwa_dir_returns_none_when_missing(tmp_path, monkeypatch):
    """_find_pwa_dir returns None when neither location has index.html."""
    monkeypatch.setattr(server, "_REPO_PWA_DIR", tmp_path / "missing_repo")
    monkeypatch.setattr(server, "_BUNDLED_PWA_DIR", tmp_path / "missing_bundled")
    assert server._find_pwa_dir() is None


def test_mount_static_serves_from_bundled_fallback(tmp_path, monkeypatch):
    """_mount_static serves GET / from bundled _pwa when repo pwa/ is absent."""
    bundled = tmp_path / "_pwa"
    bundled.mkdir()
    (bundled / "index.html").write_text("<html><body>bundled</body></html>")

    monkeypatch.setattr(server, "_REPO_PWA_DIR", tmp_path / "missing_repo")
    monkeypatch.setattr(server, "_BUNDLED_PWA_DIR", bundled)

    test_app = FastAPI()
    server._mount_static(test_app)
    resp = TestClient(test_app).get("/")
    assert resp.status_code == 200
    assert "bundled" in resp.text


def test_mount_static_logs_error_when_missing(tmp_path, monkeypatch, caplog):
    """_mount_static logs an explicit error when no PWA directory exists."""
    monkeypatch.setattr(server, "_REPO_PWA_DIR", tmp_path / "missing_repo")
    monkeypatch.setattr(server, "_BUNDLED_PWA_DIR", tmp_path / "missing_bundled")

    with caplog.at_level("ERROR"):
        server._mount_static(FastAPI())

    assert "PWA static files not found" in caplog.text


def test_wheel_bundles_pwa(tmp_path):
    """Built wheel includes _pwa static assets."""
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is not available")

    repo_root = Path(__file__).resolve().parent.parent
    subprocess.run(
        [uv, "build", "--wheel", "--offline", "--out-dir", str(tmp_path)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )

    wheels = list(tmp_path.glob("chess_self_coach-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())

    for required in (
        "chess_self_coach/_pwa/index.html",
        "chess_self_coach/_pwa/app.js",
        "chess_self_coach/_pwa/sw.js",
        "chess_self_coach/_pwa/stockfish/stockfish-18-lite-single.wasm",
    ):
        assert required in names, f"Missing from wheel: {required}"
