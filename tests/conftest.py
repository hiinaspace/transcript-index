import pytest


@pytest.fixture(autouse=True)
def _tail_follows_synthetic_cwds(monkeypatch):
    """Fixtures use invented cwds that do not exist here; the foreign-transcript skip is tested on its own."""
    from tix.live import tail

    monkeypatch.setattr(tail, "INCLUDE_FOREIGN", True)


@pytest.fixture(autouse=True)
def _leak_key_in_tmp(monkeypatch, tmp_path_factory):
    """Ingest makes the leak ledger's key on first use; keep it out of the real home."""
    monkeypatch.setenv("TIX_LEAK_KEY", str(tmp_path_factory.mktemp("leak") / "key"))
    for k in ("TIX_LEAKS", "TIX_LEAK_ALERT", "TIX_LEAK_QUIET"):
        monkeypatch.delenv(k, raising=False)
