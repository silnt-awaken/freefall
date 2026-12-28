import pytest


@pytest.fixture(autouse=True)
def home(tmp_path_factory, monkeypatch):
    """Accounts, locks and the links to other repos' games are kept under the home folder: never the real one here."""
    folder = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(folder))
    return folder
