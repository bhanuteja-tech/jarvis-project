"""Tests for multi-source ApplicationResolver and aliases."""

from app.routing.app_resolver import default_app_resolver


def test_canonicalize_aliases():
    resolver = default_app_resolver
    assert resolver.canonicalize("VS Code") == "visual_studio_code"
    assert resolver.canonicalize("vscode") == "visual_studio_code"
    assert resolver.canonicalize("BS Code") == "visual_studio_code"
    assert resolver.canonicalize("Chrome") == "google_chrome"
    assert resolver.canonicalize("Google Chrome") == "google_chrome"
    assert resolver.canonicalize("Edge") == "microsoft_edge"
    assert resolver.canonicalize("Microsoft Edge") == "microsoft_edge"
    assert resolver.canonicalize("File Explorer") == "file_explorer"
    assert resolver.canonicalize("Windows Explorer") == "file_explorer"


def test_resolve_known_applications(monkeypatch):
    resolver = default_app_resolver
    # Simulate VS Code installed on PATH (platform-independent discovery).
    monkeypatch.setattr(
        "app.routing.app_resolver.shutil.which",
        lambda exe: "/usr/bin/code" if exe in {"code", "code.cmd", "code.exe"} else None,
    )
    monkeypatch.setattr("app.routing.app_resolver.Path.is_file", lambda _self: False)

    res_code = resolver.resolve("VS Code")
    assert res_code is not None
    assert res_code.canonical_name == "visual_studio_code"
    assert res_code.source == "PATH"
    assert res_code.confidence >= 0.9

    # Fuzzy STT alias keeps high confidence slightly below exact alias when installed.
    res_bs = resolver.resolve("BS Code")
    assert res_bs is not None
    assert res_bs.canonical_name == "visual_studio_code"
    assert res_bs.confidence >= 0.9

    res_edge = resolver.resolve("Microsoft Edge")
    assert res_edge is not None
    assert res_edge.canonical_name == "microsoft_edge"

    res_chrome = resolver.resolve("Chrome")
    assert res_chrome is not None
    assert res_chrome.canonical_name == "google_chrome"


def test_uninstalled_application_uses_honest_fallback_confidence(monkeypatch):
    """Uninstalled catalog apps must NOT report inflated >= 0.9 discovery confidence."""
    resolver = default_app_resolver
    monkeypatch.setattr("app.routing.app_resolver.shutil.which", lambda _exe: None)
    monkeypatch.setattr("app.routing.app_resolver.Path.is_file", lambda _self: False)
    monkeypatch.setattr(resolver, "_find_start_menu_shortcut", lambda _c, _s: None)
    monkeypatch.setattr(resolver, "_find_registry_app_path", lambda _e: None)

    res_code = resolver.resolve("VS Code")
    assert res_code is not None
    assert res_code.canonical_name == "visual_studio_code"
    assert res_code.source == "DEFAULT_FALLBACK"
    assert res_code.confidence == 0.80


def test_unknown_application():
    resolver = default_app_resolver
    res_fake = resolver.resolve("non_existent_fake_app_xyz_999")
    assert res_fake is None
