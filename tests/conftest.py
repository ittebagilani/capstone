import pytest


@pytest.fixture(autouse=True)
def short_match_window(monkeypatch):
    """Exact-match checks re-scan for MATCH_WINDOW_S (4 s on the rig) before giving up. Tests
    that deliberately never match would each wait that long; 0.2 s exercises the same path."""
    monkeypatch.setattr("backend.state.MATCH_WINDOW_S", 0.2)
    monkeypatch.setattr("backend.state.SCAN_RETRY_DELAY_S", 0.01)
