from pathlib import Path
from unittest.mock import patch

from grephopper import search, translation, workspace


def test_expansion_keeps_original_terms(tmp_path):
    query = "Почему restorePurchases возвращает ошибку 404?"
    original = search._query_terms(query)
    with patch.object(
        translation,
        "expand",
        return_value="Why does restorePurchases return error 404?",
    ):
        terms, translated = search._prepared_query(query)
    assert translated
    assert all(terms[word] == value for word, value in original.items())
    assert "return" in terms


def test_en_and_identifier_queries_skip_translation():
    with patch.object(translation, "_load", side_effect=AssertionError):
        assert not translation.expand("Find a purchase", "/unused")
        assert not translation.expand("restorePurchases()", "/unused")
        assert not translation.expand("ПолучитьЗаказ", "/unused")


def test_context_reports_local_expansion(tmp_path):
    root = Path(tmp_path).resolve()
    (root / "orders.py").write_text("def restorePurchases(): return 404\n")
    db = workspace.connect(root / "db.sqlite3")
    try:
        workspace.refresh(db, [str(root)], "native")
        with patch.object(translation, "expand", return_value="restore purchases"):
            result = search.context(db, "Как восстановить покупку?", budget=500)
        assert result["query_translation"] == "restore purchases"
        assert result["evidence"][0]["symbol"] == "restorePurchases"
        assert result["estimated_tokens"] <= 500
    finally:
        db.close()
