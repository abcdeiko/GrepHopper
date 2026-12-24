import gc
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch
from weakref import ref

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


def test_thread_setting_is_validated_only_for_translation(monkeypatch):
    import pytest

    russian = "Как работает поиск?"
    with patch.object(translation, "_load", side_effect=AssertionError):
        for invalid in ("0", "-1", "65", "1.5", "four", "1_2", "1" * 5000):
            monkeypatch.setenv("GREPHOPPER_TRANSLATE_THREADS", invalid)
            assert translation.expand(russian, "") == ""
            assert translation.expand("Find a purchase", "/unused") == ""
            with pytest.raises(ValueError, match="GREPHOPPER_TRANSLATE_THREADS"):
                translation.expand(russian, "/unused")


def _fake_marian(tmp_path, monkeypatch):
    sessions = []

    def session(path, options, providers):
        assert providers == ["CPUExecutionProvider"]
        sessions.append(options.intra_op_num_threads)
        return options.intra_op_num_threads

    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        SimpleNamespace(SessionOptions=SimpleNamespace, InferenceSession=session),
    )
    monkeypatch.setitem(
        sys.modules,
        "sentencepiece",
        SimpleNamespace(SentencePieceProcessor=SimpleNamespace),
    )
    (tmp_path / "vocab.json").write_text('{"<unk>": 1}')
    (tmp_path / "config.json").write_text(
        '{"decoder_start_token_id": 2, "eos_token_id": 0}'
    )
    return sessions


def test_marian_threads_apply_to_both_sessions_and_reset_caches(tmp_path, monkeypatch):
    sessions = _fake_marian(tmp_path, monkeypatch)
    calls = []

    def translate(self, query):
        calls.append(query)
        return f"{self.encoder}/{self.decoder}"

    monkeypatch.setattr(translation.RussianTranslator, "_translate", translate)
    monkeypatch.delenv("GREPHOPPER_TRANSLATE_THREADS", raising=False)
    question = "Как работает поиск?"
    translation._load.cache_clear()
    try:
        assert translation.expand(question, tmp_path) == "4/4"
        for value in ("", " 4 "):
            monkeypatch.setenv("GREPHOPPER_TRANSLATE_THREADS", value)
            assert translation.expand(question, tmp_path) == "4/4"
        assert calls == [question]
        monkeypatch.setenv("GREPHOPPER_TRANSLATE_THREADS", "2")
        assert translation.expand(question, tmp_path) == "2/2"
        assert calls == [question, question]
        assert sessions == [4, 4, 2, 2]
    finally:
        translation._load.cache_clear()


def test_late_translation_does_not_retain_evicted_model(tmp_path, monkeypatch):
    _fake_marian(tmp_path, monkeypatch)
    started = Event()
    resume = Event()
    models = []
    question = "Как работает поиск?"

    def translate(self, query):
        models.append(ref(self))
        if self.encoder == 4:
            started.set()
            assert resume.wait(timeout=10)
        return str(self.encoder)

    monkeypatch.setattr(translation.RussianTranslator, "_translate", translate)
    monkeypatch.delenv("GREPHOPPER_TRANSLATE_THREADS", raising=False)
    translation._load.cache_clear()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(translation.expand, question, tmp_path)
            try:
                assert started.wait(timeout=10)
                monkeypatch.setenv("GREPHOPPER_TRANSLATE_THREADS", "2")
                assert translation.expand(question, tmp_path) == "2"
            finally:
                resume.set()
            assert first.result(timeout=10) == "4"
        gc.collect()
        assert models[0]() is None
        assert models[1]() is not None
        assert translation.expand(question, tmp_path) == "2"
        assert len(models) == 2
    finally:
        translation._load.cache_clear()


def test_concurrent_first_requests_share_marian_sessions(monkeypatch):
    start = Barrier(4, timeout=10)
    queries = Barrier(4, timeout=10)
    loads = []
    duplicate = Event()

    class Translator:
        def __init__(self, path, *, _threads):
            loads.append(path)
            if len(loads) > 1:
                duplicate.set()
            # Simulate the constructor releasing the GIL during model loading.
            duplicate.wait(timeout=0.1)

        def translate(self, query):
            queries.wait()
            return query

    def run(i):
        start.wait()
        return translation.expand(f"Как работает поиск {i}?", "/model")

    monkeypatch.setattr(translation, "RussianTranslator", Translator)
    monkeypatch.delenv("GREPHOPPER_TRANSLATE_THREADS", raising=False)
    translation._load.cache_clear()
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert len(set(pool.map(run, range(4)))) == 4
        assert loads == ["/model"]
    finally:
        translation._load.cache_clear()


def test_joined_verbs_supplement_literal_terms_without_changing_the_index():
    for phrase, target in (
        ("logs in", "login"),
        ("logging out", "logout"),
        ("sets up", "setup"),
        ("falls back", "fallback"),
        ("calls back", "callback"),
    ):
        terms = search._query_terms(phrase)
        assert 0 < terms[target] < 1
        assert target not in search._terms(phrase)
        assert search._query_terms(f"{phrase} {target}")[target] == 1
    assert "login" not in search._query_terms("log errors in a file")


def test_inflections_and_phrases_expand_only_on_the_query_side():
    for phrase in ("резервная копия", "резервной копии", "резервным копированием"):
        assert "backup" in search._query_terms(phrase)
    assert "backup" not in search._query_terms("резервная очередь и копия")
    assert "backup" not in search._terms("резервная копия")
    assert "timezon" in search._query_terms("смена часового пояса")
    assert "creat" in search._query_terms("при создании")
    assert "backup" not in search._query_terms("createCopy")
    assert search._query_terms("backup резервной копии")["backup"] == 1


def test_repository_label_is_not_a_keyword_or_a_translation_input():
    question = "Which operation applies the settings?"
    labelled = f"device-client {question}"
    assert search._content_query(labelled, ["/src/device-client"]) == question
    assert search._content_query(labelled, []) == labelled
    assert (
        search._content_query("server settings", ["/src/server"]) == "server settings"
    )
    assert search._content_query(labelled, ["/a", "/b"]) == labelled


def test_description_groups_do_not_count_repeated_synonyms_or_lose_literals():
    query = "Где при удалении правила обновляется кэш?"
    groups = search._description_groups(query, search._query_terms(query))
    repeated = query + " удалить удаление удалить"
    assert search._description_groups(repeated, search._query_terms(repeated)) == groups
    assert sum("remov" in group for group in groups) == 1
    with_options = query + " True False None null nil"
    terms = search._query_terms(with_options)
    assert "true" in terms
    assert search._description_groups(with_options, terms) == groups
    mixed = search._query_terms("Как устроен список Dict?")
    assert mixed["dict"] == 1
    assert 0 < mixed["list"] < search._query_terms("список")["list"]


def test_past_tense_and_reflexive_endings_only_expand_russian_queries():
    for form in ("завершил", "завершился", "завершилась", "завершились"):
        assert "finish" in search._query_terms(form)
    assert "record" in search._query_terms("запись")
    assert "thread" not in search._terms("поток")
    assert search._query_terms("thread") == {"thread": 1.0}
    assert {"stream", "reader", "thread"} <= search._query_terms("потоками").keys()


def test_inflected_technical_terms_and_default_phrase():
    terms = search._query_terms("Где разбираются заголовки по умолчанию?")
    assert {"pars", "header", "default"} <= terms.keys()


def _disable_models(monkeypatch):
    for name in (
        "GREPHOPPER_TRANSLATE_DIR",
        "GREPHOPPER_RERANK_DIR",
        "GREPHOPPER_E5_DIR",
        "GREPHOPPER_EMBED_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_russian_context_distinguishes_threads_from_streams(tmp_path, monkeypatch):
    _disable_models(monkeypatch)
    root = tmp_path / "worker"
    root.mkdir()
    (root / "worker.py").write_text(
        "def read_stream(reader, buffer):\n    reader.readinto(buffer)\n"
        "def start_background_thread(worker):\n    worker.start()\n"
    )
    db = workspace.connect(tmp_path / "db.sqlite3")
    try:
        workspace.refresh(db, [str(root)], "native")
        launch = search.search(db, "Где запускается фоновый поток?", limit=1)
        read = search.search(db, "Как из потока читают в буфер?", limit=1)
        assert launch[0]["name"] == "start_background_thread"
        assert "thread" in launch[0]["matched_terms"]
        assert read[0]["name"] == "read_stream"
        assert "stream" in read[0]["matched_terms"]
    finally:
        db.close()


def test_multiple_clues_rescue_the_called_action_before_top_k(tmp_path, monkeypatch):
    _disable_models(monkeypatch)
    root = tmp_path / "device-client"
    root.mkdir()
    # More than a normal five-result search's initial forty candidates.
    (root / "other.py").write_text(
        "".join(f"def delete_rule_{i}():\n    delete_rule()\n" for i in range(60))
    )
    (root / "actions.py").write_text(
        "def apply():\n    api.delete_rule()\n    cache.refresh()\n"
    )
    other = tmp_path / "server"
    other.mkdir()
    (other / "server.py").write_text(
        "def delete_rule_refresh_cache():\n    cache.refresh()\n"
    )
    db = workspace.connect(tmp_path / "db.sqlite3")
    try:
        workspace.refresh(db, [str(root), str(other)], "native")
        query = "Где обновляется кэш после удаления правила?"
        scoped = search.search(db, query, limit=5, repo=str(root))
        preferred = search.search(db, f"{root.name} {query}", limit=5)
        assert scoped[0]["name"] == "apply"
        assert any("coverage" in reason for reason in scoped[0]["reasons"])
        assert [x["id"] for x in scoped] == [x["id"] for x in preferred]
        assert all(hit["repo"] == str(root) for hit in scoped)
        context = search.context(db, query, repo=str(root), budget=600)
        assert "cache.refresh()" in context["evidence"][0]["text"]
        assert search._tokens(context) <= context["estimated_tokens"] <= 600
    finally:
        db.close()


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
