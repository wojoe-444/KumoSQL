import json
import os
import sys
from pathlib import Path

import pytest

from kumosql import state

#: what this module saw while pytest collected it, before any test fixture ran (see test_every_test_and_collection_use_a_throwaway_folder)
AT_COLLECTION = {"home": os.environ.get("KUMOSQL_HOME"), "data_dir": state.data_dir()}
DEFAULT_DIR = state.default_dir


def _real_default(monkeypatch) -> Path:
    """The per-user folder ``state`` uses with no ``KUMOSQL_HOME``, computed without touching it."""

    with monkeypatch.context() as m:
        m.delenv("KUMOSQL_HOME", raising=False)
        return state.default_dir()


def test_state_round_trips_and_sections_are_independent():
    assert state.load_state() == {}
    state.set_section("ui", {"theme": "dark"})
    state.set_section("format", {"max_line_length": 100})
    assert state.get_section("ui") == {"theme": "dark"}
    assert state.get_section("format") == {"max_line_length": 100}
    assert state.get_section("missing", "fallback") == "fallback"


def test_corrupt_state_file_is_treated_as_empty():
    state.data_dir().mkdir(parents=True)
    state.state_path().write_text("{not json", encoding="utf-8")
    assert state.load_state() == {}
    state.set_section("ui", {"a": 1})
    assert state.get_section("ui") == {"a": 1}
    [kept] = state.data_dir().glob("state.json.unreadable-*")  # what the file held is kept beside it, for a person to read
    assert kept.read_text(encoding="utf-8") == "{not json"


def test_home_override_controls_location(tmp_path):
    assert state.data_dir() == tmp_path / "kumosql-home"


def test_concurrent_writers_do_not_lose_sections():
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: state.set_section(f"s{i}", {"i": i}), range(40)))
    assert all(state.get_section(f"s{i}") == {"i": i} for i in range(40))


# ------------------------------------------------------- never lose a section (#955: the bigquery section was lost)


def test_a_state_file_that_cannot_be_read_now_is_not_overwritten(monkeypatch):
    """Reading ``{}`` and writing one section over it would wipe every other section, the user's bigquery one included."""

    state.set_section("bigquery", {"billingProject": "my-billing"})
    before = state.state_path().read_bytes()

    def busy(path):
        raise PermissionError(13, "held by another program", str(path))

    with monkeypatch.context() as m:
        m.setattr(state, "read_bytes_shared", busy)
        m.setattr(state, "_READ_RETRY_SECONDS", 0.0)
        with pytest.raises(PermissionError):
            state.set_section("ui", {"theme": "dark"})
    assert state.state_path().read_bytes() == before
    assert state.get_section("bigquery") == {"billingProject": "my-billing"}


def test_a_write_keeps_sections_another_process_saved_meanwhile():
    state.set_section("ui", {"theme": "dark"})
    data = json.loads(state.state_path().read_text(encoding="utf-8"))
    data["bigquery"] = {"billingProject": "from-the-ui"}  # the UI server, a separate process, saved its section
    state.state_path().write_text(json.dumps(data), encoding="utf-8")
    state.set_section("format", {"max_line_length": 100})
    assert state.get_section("bigquery") == {"billingProject": "from-the-ui"} and state.get_section("ui") == {"theme": "dark"}


# ---------------------------------------------- only KumoSQL's commands and the UI write the user's real settings


@pytest.fixture
def real_location(tmp_path, monkeypatch):
    """The user's real per-user folder as an ad-hoc script sees it: no KUMOSQL_HOME, run as ``python fix_settings.py``.

    ``default_dir`` is pointed at a folder of this test, so nothing here can reach the real one either way."""

    folder = tmp_path / "appdata" / "kumosql"
    monkeypatch.delenv("KUMOSQL_HOME", raising=False)
    monkeypatch.delenv(state.ALLOW_WRITES_ENV, raising=False)
    monkeypatch.setattr(state, "default_dir", lambda: folder)
    monkeypatch.setattr(state, "_WRITES_ALLOWED", False)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "fix_settings.py")])
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(json.dumps({"bigquery": {"billingProject": "real-billing", "projects": ["p1"]}}),
                                       encoding="utf-8")
    return folder


def test_an_ad_hoc_script_reads_the_real_settings_but_cannot_change_them(real_location):
    from kumosql import equivalences

    assert state.get_section("bigquery") == {"billingProject": "real-billing", "projects": ["p1"]}  # reading is fine
    assert not state.writes_allowed()
    with pytest.raises(state.StateWriteRefused, match="KUMOSQL_HOME"):
        state.set_section("bigquery", {"billingProject": "scratch"})
    with pytest.raises(state.StateWriteRefused, match="allow_writes"):
        equivalences.add({"left": "p.d.a", "right": "p.d.b", "columns": [["x", "y"]]})
    assert json.loads((real_location / "state.json").read_text(encoding="utf-8"))["bigquery"]["billingProject"] == "real-billing"
    assert sorted(p.name for p in real_location.iterdir()) == ["state.json"]  # not even a lock or a temporary file


@pytest.mark.parametrize("argv0", ["-c", "-m", "", "C:/work/fix_settings.py", "/usr/lib/python3/site-packages/ipykernel_launcher.py"])
def test_a_script_python_c_or_a_notebook_is_not_a_command(real_location, monkeypatch, argv0):
    monkeypatch.setattr(sys, "argv", [argv0])
    assert not state.writes_allowed()


def test_kumosql_commands_the_ui_and_an_opt_in_may_write(real_location, monkeypatch):
    package = Path(state.__file__).resolve().parent
    for argv0 in ("python -m kumosql scopes", str(package / "__main__.py"), str(package / "ui.py"),
                  r"C:\venv\Scripts\kumosql-ui.exe", "/home/u/.venv/bin/kumosql-scopes", r"C:\venv\Scripts\rewrite-sql-script.py"):
        monkeypatch.setattr(sys, "argv", [argv0])
        assert state.writes_allowed(), argv0
    monkeypatch.setattr(sys, "argv", ["fix_settings.py"])
    monkeypatch.setenv(state.ALLOW_WRITES_ENV, "1")
    assert state.writes_allowed()
    monkeypatch.delenv(state.ALLOW_WRITES_ENV)
    state.allow_writes()
    state.set_section("ui", {"theme": "dark"})  # opted in: one section changes, every other one stays
    saved = json.loads((real_location / "state.json").read_text(encoding="utf-8"))
    assert saved == {"bigquery": {"billingProject": "real-billing", "projects": ["p1"]}, "ui": {"theme": "dark"}}
    state.allow_writes(False)
    assert not state.writes_allowed()


def test_a_kumosql_home_of_its_own_is_always_writable(real_location, tmp_path, monkeypatch):
    monkeypatch.setattr(state, "default_dir", DEFAULT_DIR)  # the real lookup, which KUMOSQL_HOME overrides
    monkeypatch.setenv("KUMOSQL_HOME", str(tmp_path / "scratch"))
    state.set_section("bigquery", {"billingProject": "scratch"})
    assert state.state_path() == tmp_path / "scratch" / "state.json"
    assert json.loads((real_location / "state.json").read_text(encoding="utf-8"))["bigquery"]["billingProject"] == "real-billing"


def test_the_ui_main_opts_in(monkeypatch):
    from kumosql import ui

    monkeypatch.setattr(state, "_WRITES_ALLOWED", False)
    assert ui.main(["--lookup", "model#999999"]) == 1  # returns before any server starts
    assert state._WRITES_ALLOWED


# ------------------------------------------------------------------ the tests themselves


def test_every_test_and_collection_use_a_throwaway_folder(monkeypatch):
    real = _real_default(monkeypatch)
    assert state.data_dir() != real and os.environ["KUMOSQL_HOME"]
    assert AT_COLLECTION["home"] and AT_COLLECTION["data_dir"] != real  # set for the session before collection
    assert not os.environ.get(state.ALLOW_WRITES_ENV)
