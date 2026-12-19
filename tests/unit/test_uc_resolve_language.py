"""Unit tests for uc.Chrome._resolve_language (locale env derivation)."""

import locale

from flaresolverr.undetected_chromedriver import Chrome


def _resolve(language):
    # the method is pure - it never touches instance state
    return Chrome._resolve_language(None, language)


def test_explicit_language_wins(monkeypatch):
    monkeypatch.setattr(locale, "getlocale", lambda: ("de_DE", "UTF-8"))
    assert _resolve("fr-FR") == "fr-FR"


def test_environment_locale_is_used(monkeypatch):
    monkeypatch.setattr(locale, "getlocale", lambda: ("de_DE", "UTF-8"))
    assert _resolve(None) == "de-DE"


def test_empty_locale_falls_back_to_en_us(monkeypatch):
    monkeypatch.setattr(locale, "getlocale", lambda: (None, None))
    assert _resolve(None) == "en-US"


def test_locale_error_falls_back_to_en_us(monkeypatch):
    def boom():
        raise ValueError("unknown locale")

    monkeypatch.setattr(locale, "getlocale", boom)
    assert _resolve(None) == "en-US"


def test_no_deprecation_warning():
    import warnings

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        _resolve(None)
    assert not [w for w in record if "getdefaultlocale" in str(w.message)]
