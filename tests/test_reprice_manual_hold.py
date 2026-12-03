import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "batch_smart_reprice.py"


def _load():
    spec = importlib.util.spec_from_file_location("batch_smart_reprice_hold", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_missing_hold_file_means_no_holds(tmp_path):
    mod = _load()
    assert mod.load_manual_hold_skus(tmp_path / "nope.txt") == set()


def test_hold_file_parses_skus_and_ignores_comments(tmp_path):
    mod = _load()
    f = tmp_path / "hold.txt"
    f.write_text("# header\n\nN704P526146A  # 130/40\n  W3163P379374\n#W999\n", encoding="utf-8")
    held = mod.load_manual_hold_skus(f)
    assert {"N704P526146A", "W3163P379374"} <= held
    assert not any("W999" in s for s in held)


def test_env_override_points_at_custom_file(tmp_path, monkeypatch):
    mod = _load()
    f = tmp_path / "custom.txt"
    monkeypatch.setenv(mod.MANUAL_HOLD_FILE_ENV, str(f))
    assert mod.manual_hold_path() == f
