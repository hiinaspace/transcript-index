import pytest


@pytest.fixture(autouse=True)
def _tail_follows_synthetic_cwds(monkeypatch):
    """Fixtures use invented cwds that do not exist here; the foreign-transcript skip is tested on its own."""
    from tix.live import tail

    monkeypatch.setattr(tail, "INCLUDE_FOREIGN", True)
