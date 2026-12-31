"""Tests for the Python move classifier.

Ports the JS-based classification tests to pure Python.
Tests classify_move() directly — no Playwright, no browser.
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from chess_self_coach.classifier import classify_move, score_classifier, MIN_SCORE


# --- Checkmate classification ---


def test_checkmate_classified_as_best_black():
    """Checkmate delivered by black must be 'best'."""
    move = {
        "eval_before": {"score_cp": -10000, "is_mate": True, "mate_in": -1},
        "eval_after": {"score_cp": -10000, "is_mate": True, "mate_in": 0},
    }
    result = classify_move(move, "black", None)
    assert result is not None
    assert result["c"] == "best"


def test_checkmate_classified_as_best_white():
    """Checkmate delivered by white must be 'best'."""
    move = {
        "eval_before": {"score_cp": 10000, "is_mate": True, "mate_in": 1},
        "eval_after": {"score_cp": 10000, "is_mate": True, "mate_in": 0},
    }
    result = classify_move(move, "white", None)
    assert result is not None
    assert result["c"] == "best"


# --- Brilliant detection ---


def test_sacrifice_is_brilliant():
    """A sacrifice (material loss in PV chain) is brilliant when it improves position."""
    move = {
        "fen_before": "r1bqk2r/pppp1ppp/2n2n2/4p3/1bB1P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 4 4",
        "move_uci": "d2d4",
        "move_san": "d4",
        "eval_before": {
            "score_cp": 50, "is_mate": False, "mate_in": None,
            "best_move_uci": "d2d4",
            "pv_uci": ["d2d4", "e5d4", "e4e5", "d4d3"],
        },
        "eval_after": {"score_cp": 60, "is_mate": False, "mate_in": None},
        "in_opening": False,
    }
    tactics = {"isSacrifice": True}
    result = classify_move(move, "white", None, tactics)
    assert result is not None
    assert result["c"] == "brilliant"


def test_non_sacrifice_not_brilliant():
    """Best move that isn't a sacrifice should NOT be brilliant."""
    move = {
        "eval_before": {"score_cp": 50, "is_mate": False, "mate_in": None, "best_move_uci": "e2e4"},
        "eval_after": {"score_cp": 60, "is_mate": False, "mate_in": None},
        "move_uci": "e2e4",
        "in_opening": False,
    }
    tactics = {"isSacrifice": False}
    result = classify_move(move, "white", None, tactics)
    assert result is not None
    assert result["c"] != "brilliant"


def test_sacrifice_in_dominating_position_not_brilliant():
    """Sacrifice when already dominating (wpBefore > 0.95) is not brilliant."""
    move = {
        "eval_before": {"score_cp": 800, "is_mate": False, "mate_in": None, "best_move_uci": "d2d4"},
        "eval_after": {"score_cp": 850, "is_mate": False, "mate_in": None},
        "move_uci": "d2d4",
        "in_opening": False,
    }
    tactics = {"isSacrifice": True}
    result = classify_move(move, "white", None, tactics)
    assert result is None or result["c"] != "brilliant"


def test_exchange_sacrifice_is_brilliant():
    """An exchange sacrifice (rook for minor piece) with modest eval gain is brilliant."""
    move = {
        "eval_before": {"score_cp": -10, "is_mate": False, "mate_in": None},
        "eval_after": {"score_cp": 0, "is_mate": False, "mate_in": None},
        "in_opening": False,
    }
    tactics = {"isSacrifice": True, "isExchangeSacrifice": True}
    result = classify_move(move, "white", None, tactics)
    assert result is not None
    assert result["c"] == "brilliant"


def test_sacrifice_without_exchange_needs_strict_threshold():
    """Non-exchange sacrifice with modest eval gain should NOT be brilliant."""
    # epl ~ -0.007, passes relaxed (-0.005) but not strict (-0.012)
    move = {
        "eval_before": {"score_cp": 150, "is_mate": False, "mate_in": None},
        "eval_after": {"score_cp": 160, "is_mate": False, "mate_in": None},
        "in_opening": False,
    }
    tactics = {"isSacrifice": True, "isExchangeSacrifice": False}
    result = classify_move(move, "white", None, tactics)
    assert result is not None
    assert result["c"] != "brilliant"


# --- Great detection ---


@patch("chess_self_coach.classifier._predict_great", return_value=True)
def test_response_to_blunder_is_great(_mock_predict):
    """When XGBoost predicts great, classify_move returns great."""
    prev_move = {
        "eval_before": {"score_cp": -200, "is_mate": False, "mate_in": None},
        "eval_after": {"score_cp": 200, "is_mate": False, "mate_in": None},
    }
    move = {
        "eval_before": {"score_cp": 200, "is_mate": False, "mate_in": None},
        "eval_after": {"score_cp": 195, "is_mate": False, "mate_in": None},
        "in_opening": False,
    }
    result = classify_move(move, "white", prev_move)
    assert result is not None
    assert result["c"] == "great"


# --- Miss detection ---


def test_missed_capture_is_miss():
    """Missing a capture after opponent blunder is classified as miss."""
    # Opponent (black) blunders: was ahead, now behind
    prev_move = {
        "eval_before": {"score_cp": -300, "is_mate": False, "mate_in": None},
        "eval_after": {"score_cp": 300, "is_mate": False, "mate_in": None},
    }
    # White misses the winning capture
    move = {
        "eval_before": {
            "score_cp": 300, "is_mate": False, "mate_in": None,
            "best_move_uci": "e4d5", "best_move_san": "exd5",
        },
        "eval_after": {"score_cp": 100, "is_mate": False, "mate_in": None},
        "move_uci": "a2a3",
        "in_opening": False,
    }
    tactics = {"isMissedCapture": True}
    result = classify_move(move, "white", prev_move, tactics)
    assert result is not None
    assert result["c"] == "miss"


def test_missed_positional_not_miss():
    """Missing a positional move (not a capture) is NOT classified as miss."""
    prev_move = {
        "eval_before": {"score_cp": 0, "is_mate": False, "mate_in": None},
        "eval_after": {"score_cp": -200, "is_mate": False, "mate_in": None},
    }
    move = {
        "eval_before": {
            "score_cp": 200, "is_mate": False, "mate_in": None,
            "best_move_uci": "e4e5", "best_move_san": "e5",
        },
        "eval_after": {"score_cp": 50, "is_mate": False, "mate_in": None},
        "move_uci": "a2a3",
        "in_opening": False,
    }
    tactics = {"isMissedCapture": False}
    result = classify_move(move, "white", prev_move, tactics)
    assert result is None or result["c"] != "miss"


# --- EPL thresholds ---


def test_epl_thresholds():
    """Verify EPL-based classification thresholds."""
    for cp_after, expected in [
        (55, "best"),       # epl_lost <= 0
        (45, "excellent"),  # epl_lost <= 0.02
        (30, "good"),       # epl_lost <= 0.05
        (0, "inaccuracy"),  # epl_lost <= 0.10
        (-50, "mistake"),   # epl_lost <= 0.20
        (-200, "blunder"),  # epl_lost > 0.20
    ]:
        move = {
            "eval_before": {"score_cp": 50, "is_mate": False, "mate_in": None},
            "eval_after": {"score_cp": cp_after, "is_mate": False, "mate_in": None},
            "in_opening": False,
        }
        result = classify_move(move, "white", None)
        assert result is not None, f"cp_after={cp_after} returned None"
        assert result["c"] == expected, f"cp_after={cp_after}: got '{result['c']}', expected '{expected}'"


# --- Regression test (score) ---


def test_classifier_score_regression():
    """Regularized score must not drop below threshold."""
    result = score_classifier(verbose=True)
    assert result["score"] >= MIN_SCORE, (
        f"Regularized score {result['score']:.3f} dropped below {MIN_SCORE}"
    )


def test_find_models_dir_falls_back_to_bundled(tmp_path, monkeypatch):
    """_find_models_dir falls back to bundled _models when repo models are incomplete/absent."""
    from chess_self_coach import classifier

    incomplete_repo = tmp_path / "incomplete"
    incomplete_repo.mkdir()
    (incomplete_repo / "great_xgb.json").write_text("{}")  # missing great_xgb_meta.json

    bundled = tmp_path / "_models"
    bundled.mkdir()
    (bundled / "great_xgb.json").write_text("{}")
    (bundled / "great_xgb_meta.json").write_text("{}")

    monkeypatch.setattr(classifier, "_MODELS_DIR", incomplete_repo)
    monkeypatch.setattr(classifier, "_BUNDLED_MODELS_DIR", bundled)
    assert classifier._find_models_dir() == bundled


def test_find_models_dir_prefers_repo_dir(tmp_path, monkeypatch):
    """_find_models_dir prefers repo data/models/ when both locations have all files."""
    from chess_self_coach import classifier

    repo_dir = tmp_path / "repo_models"
    repo_dir.mkdir()
    (repo_dir / "great_xgb.json").write_text("{}")
    (repo_dir / "great_xgb_meta.json").write_text("{}")

    bundled = tmp_path / "_models"
    bundled.mkdir()
    (bundled / "great_xgb.json").write_text("{}")
    (bundled / "great_xgb_meta.json").write_text("{}")

    monkeypatch.setattr(classifier, "_MODELS_DIR", repo_dir)
    monkeypatch.setattr(classifier, "_BUNDLED_MODELS_DIR", bundled)
    assert classifier._find_models_dir() == repo_dir


def test_wheel_bundles_models(tmp_path):
    """Built wheel includes serialized classifier models under _models."""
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
        "chess_self_coach/_models/great_xgb.json",
        "chess_self_coach/_models/great_xgb_meta.json",
    ):
        assert required in names, f"Missing from wheel: {required}"
