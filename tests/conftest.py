import pytest


@pytest.fixture(autouse=True)
def _history_in_temp_folder(tmp_path, monkeypatch):
    """Tests must not write classification history into the project."""
    try:
        import api.main as web
    except ImportError:
        return
    monkeypatch.setattr(web, "HISTORY_PATH", tmp_path / "classification_history.jsonl")
