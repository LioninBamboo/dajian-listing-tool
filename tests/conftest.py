"""Shared pytest fixtures. Category-tree lookups stay offline."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

FIXTURE_TREE = Path(__file__).resolve().parent / "fixtures" / "ebay_us_category_tree_index.json"


def load_fixture_category_index() -> dict[str, tuple[str, str]]:
    raw = json.loads(FIXTURE_TREE.read_text(encoding="utf-8"))
    return {str(cid): (str(name), str(parent)) for cid, (name, parent) in raw.items()}


def _repo_root_db_paths() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[1]
    return root / "ebay_collection.db", root / "ebay_tokens.db"


def _remove_empty_repo_root_dbs() -> None:
    for path in _repo_root_db_paths():
        try:
            if path.is_file() and path.stat().st_size == 0:
                path.unlink()
        except OSError:
            pass


def pytest_sessionstart(session):
    _remove_empty_repo_root_dbs()


def pytest_sessionfinish(session, exitstatus):
    _remove_empty_repo_root_dbs()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_category_tree: use the on-disk category-tree loader instead of the fixture index",
    )
    config.addinivalue_line(
        "markers",
        "allow_runtime_tree_refresh: permit mocked runtime getCategoryTree refresh",
    )
    config.addinivalue_line(
        "markers",
        "local_store_profile: read this checkout's store_profile.local.yaml (store-specific tests)",
    )
    config.addinivalue_line(
        "markers",
        "audit_parity: run the real pre-publish audit-parity step instead of the pass-through",
    )


@pytest.fixture(autouse=True)
def _default_high_fee_blacklist(tmp_path_factory, monkeypatch):
    """Fail-closed gate needs a readable blacklist. Tests can override the env."""
    if os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"):
        yield
        return
    path = tmp_path_factory.mktemp("high_fee") / "high_fee_category_blacklist.json"
    path.write_text(
        '{"categoryIds": ["__test_sentinel_never_used__"], "categories": []}',
        encoding="utf-8",
    )
    monkeypatch.setenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH", str(path))
    yield


@pytest.fixture(autouse=True)
def _tracked_store_profile(monkeypatch, request):
    """Tests run against the tracked default profile, not this checkout's
    store_profile.local.yaml. Sub-stores keep a local profile (auto_technical
    template, ops allowlist), which failed ~50 furniture/main-profile tests
    in AutoParts and hid real regressions (2026-12-09). Tests that need a
    profile set STORE_PROFILE_PATH or patch _LOCAL_PROFILE_PATH themselves."""
    import src.utils.store_profile as sp

    if request.node.get_closest_marker("local_store_profile"):
        sp.reset_store_profile_cache()
        yield
        sp.reset_store_profile_cache()
        return
    monkeypatch.setattr(sp, "_LOCAL_PROFILE_PATH", sp._PROJECT_ROOT / "config" / "__no_local_profile_in_tests__.yaml")
    sp.reset_store_profile_cache()
    yield
    sp.reset_store_profile_cache()


@pytest.fixture(autouse=True)
def _isolated_trading_call_meter(tmp_path_factory, monkeypatch):
    """Mocked Trading calls must not add lines to the real daily call log."""
    import src.utils.trading_call_meter as meter

    monkeypatch.setattr(meter, "METER_DIR", tmp_path_factory.mktemp("trading_calls"))
    yield


@pytest.fixture(autouse=True)
def _offline_category_tree(monkeypatch, request):
    if request.node.get_closest_marker("real_category_tree"):
        yield
        return
    index = load_fixture_category_index()
    from src.utils import category_tree_cache

    real_load = category_tree_cache.load_category_index
    real_load_indexes = category_tree_cache.load_category_indexes
    default_dir = category_tree_cache.DEFAULT_CACHE_DIR

    def _load(cache_dir=None):
        if cache_dir is not None or category_tree_cache.DEFAULT_CACHE_DIR != default_dir:
            return real_load(cache_dir)
        return dict(index)

    def _load_indexes(cache_dir=None):
        if cache_dir is not None or category_tree_cache.DEFAULT_CACHE_DIR != default_dir:
            return real_load_indexes(cache_dir)
        return {"0": dict(index), "100": {}}

    monkeypatch.setattr(category_tree_cache, "load_category_index", _load)
    monkeypatch.setattr(category_tree_cache, "load_category_indexes", _load_indexes)
    yield


@pytest.fixture(autouse=True)
def _isolate_test_databases(tmp_path, monkeypatch):
    """Keep tests from creating repo-root ebay_collection.db / ebay_tokens.db."""
    collection = tmp_path / "ebay_collection.db"
    tokens = tmp_path / "ebay_tokens.db"
    monkeypatch.setenv("DAJIAN_COLLECTION_DB", str(collection))
    import src.services.ebay_auth as ebay_auth

    monkeypatch.setattr(ebay_auth, "_TOKEN_DB_PATH", str(tokens))
    import src.services.ebay_category_validator as validator_mod

    monkeypatch.setattr(validator_mod, "default_cache_db_path", lambda: str(collection))
    try:
        import src.db.collection_db as cdb
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        url = f"sqlite:///{collection}"
        engine = create_engine(url, connect_args={"check_same_thread": False})
        monkeypatch.setattr(cdb, "DATABASE_PATH", str(collection))
        monkeypatch.setattr(cdb, "DATABASE_URL", url)
        monkeypatch.setattr(cdb, "engine", engine)
        monkeypatch.setattr(cdb, "SessionLocal", sessionmaker(bind=engine))
    except Exception:
        pass
    try:
        import src.services.ebay_policy_manager as epm

        monkeypatch.setattr(epm, "_POLICY_DB_PATH", str(collection))
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _audit_parity_passthrough(monkeypatch, request):
    """Pre-publish audit parity is a pass-through unless a test opts in.

    Publish/analyze tests use synthetic drafts (no KEY FEATURES section, no
    dimensions in copy) that the full live audit would rightly block; they
    test other gates.  Parity itself is covered by test_prepublish_audit_parity.
    """
    if request.node.get_closest_marker("audit_parity"):
        yield
        return
    import src.services.prepublish_audit_parity as parity_mod

    def _passthrough(sku, draft, *, source):
        return {"draft": dict(draft), "applied": [], "blockers": [], "error": None}

    monkeypatch.setattr(parity_mod, "enforce_audit_parity", _passthrough)
    yield


@pytest.fixture(autouse=True)
def _no_live_taxonomy_refresh(monkeypatch, request):
    """Never call eBay Taxonomy from tests unless a test opts in and mocks it."""
    if request.node.get_closest_marker("allow_runtime_tree_refresh"):
        yield
        return
    from src.utils import category_tree_cache

    monkeypatch.setattr(category_tree_cache, "store_runtime_tree_ids", lambda: ())
    yield


class _BlockedSMTP:
    """Stands in for smtplib.SMTP/SMTP_SSL so no test can send real mail."""

    def __init__(self, *args, **kwargs):
        import smtplib

        raise smtplib.SMTPAuthenticationError(
            530, b"tests must not open real SMTP connections; mock send_email or smtplib"
        )


@pytest.fixture(autouse=True)
def _no_real_smtp(monkeypatch):
    """Block real SMTP in every test. Tests that need SMTP patch it with their own fake."""
    import smtplib

    monkeypatch.setattr(smtplib, "SMTP", _BlockedSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _BlockedSMTP)
    yield
