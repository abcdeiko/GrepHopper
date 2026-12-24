"""Rank indexed source and assemble cited context under a size budget."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import sqlite3
import struct
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Sequence
from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache
from itertools import chain, islice, zip_longest
from pathlib import PurePosixPath
from typing import Protocol
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import go_symbols
from .http_matches import http_matches
from .index import PublishedIndex, RevisionIndex
from .lines import physical_lines
from .russian import translations, vocabulary
from .scope import (
    active_repo,
    comparison_request,
    make_scope,
    named_roots,
    source_type,
    sql_scope,
)
from .vectors import LocalE5

# Aliases broaden a query. Exact user terms still receive the largest weight.
_CONCEPTS = (
    (
        "создать создание создания создают создаёт создаётся создаются добавить добавление добавляется",
        "create creation add insert",
    ),
    ("метка метки меток метку тег теги ярлык", "label tag tags"),
    ("закрывается закрытие закрыть закрывают", "close closed dismiss"),
    ("быстрый быстро быстрого", "quick fast"),
    ("ввод ввода ввести", "input entry submit"),
    ("сохраняют", "save store persist"),
    (
        "войти авторизация авторизоваться вход логин",
        "auth authentication signin login authenticate session",
    ),
    ("регистрация зарегистрировать", "registration register signup"),
    (
        "подписка подписки подписку подписок премиум",
        "subscription subscribe premium entitlement",
    ),
    (
        "покупка покупки покупку покупок оплата оплатить платеж платёж платежи",
        "purchase billing payment pay checkout transaction",
    ),
    (
        "восстановить восстанавливает восстановление восстановлению",
        "restore recovery recover resync",
    ),
    ("возврат вернуть компенсация", "refund reimbursement reimburse"),
    (
        "уведомление уведомления уведомлений оповещение",
        "notification alert notify push",
    ),
    ("удалить удаление удаляется деактивация", "delete remove deactivate erase"),
    ("отменить отмена отменяет отмену", "cancel cancellation revoke void"),
    ("продлить продление продлевается", "renew renewal extend extension"),
    ("аккаунт аккаунта профиль учётная учетная", "account profile identity user"),
    ("корзина корзины корзину", "cart basket"),
    ("заказ заказы заказа заказов", "order orders checkout"),
    ("бесплатный пробный пробного пробном", "trial free introductory"),
    ("доставка доставки отправление", "shipping delivery shipment fulfillment"),
    ("склад остаток инвентарь", "inventory stock quantity"),
    (
        "права разрешение разрешения доступ",
        "permission access privileges authorization",
    ),
    ("ошибка ошибки ошибок сбой", "error exception failure retry"),
    ("повтор попытка повторно", "retry attempt repeat"),
    ("поиск ищет найти", "search lookup find match"),
    ("сообщение сообщения сообщений переписка", "message chat conversation messaging"),
    ("отправить отправка отправляет послать", "send transmit dispatch publish"),
    ("получить получает получение", "receive fetch load"),
    ("сохранить сохраняет сохранение сохраняются", "save store persist write"),
    ("проверка проверяет проверить", "validate verify check"),
    ("выход выйти выйти logout", "logout signout"),
    ("настройки конфигурация настроек", "settings config preferences"),
    ("срок истекает истечение истёк", "expires expiry expiration expire timeout"),
    ("лимит ограничение ограничения квота", "limit quota throttle ratelimit"),
    ("заметка заметки заметок заметку", "note memo memory"),
    (
        "устарел устаревает устаревшие устаревший неактуальный",
        "stale outdated invalidated",
    ),
    ("пометка помечает помечается помечаются маркировка", "mark flag status"),
    ("проверено проверенный подтверждённый подтверждает", "verify verified approve"),
    ("черновик черновики черновика", "draft pending"),
    ("контекст контекста контекстом", "context excerpt snippet"),
    ("число числа чисел числовой числовая целое", "number integer numeric"),
    ("строка строки строку строкой строковое строковый", "string"),
    ("байт байты байтов байта байтовый", "byte bytes"),
    ("поток потока потоке", "stream io reader writer"),
    ("срез среза срезе", "slice"),
    ("массив массива массиве", "array"),
    ("знаковый знаковое знакового", "signed"),
    ("беззнаковый беззнаковое беззнакового", "unsigned"),
    ("плавающий плавающей плавающее", "float floating"),
    ("точность точности", "precision"),
    ("длина длины длиной длине", "length size"),
    ("граница границы границу границ", "bound limit threshold"),
    ("нижний нижняя нижнюю нижней", "min minimum lower"),
    ("верхний верхняя верхнюю верхней", "max maximum upper"),
    ("кортеж кортежа кортеже", "tuple"),
    ("условие условия условный условием", "condition conditional"),
    ("ветка ветку ветки ветвь ветвления", "branch"),
    ("префикс префикса префиксов", "prefix"),
    ("индекс индекса индексом индексе", "index"),
    ("вложенный вложенной вложенного", "nested"),
    ("обязательный обязательным обязательно", "required mandatory"),
    ("отсутствие отсутствующий отсутствует", "absent missing"),
    ("маршрут маршрутизация маршрутизатор роутер", "route router routing"),
    ("обработчик обработчики", "handler handle callback"),
    ("терминал терминалы консоль", "terminal console tty"),
    ("окружение окружения", "environment env envvar"),
    ("вариант варианты вариантов", "choice option alternative"),
    ("токен токены токенов", "token tokens"),
    ("бюджет бюджета лимит", "budget cap"),
    ("файл файлов файлы файла", "file filename"),
    ("путь пути путей", "path location directory"),
    ("репозиторий репозитория репозитории", "repo repository root"),
    ("проект проекта проектов", "project workspace repo"),
    ("локальный локального локально", "local"),
    ("кэш кеш кэша кеша кэше", "cache"),
    ("исходник исходники исходный исходного исходников", "source snippet"),
    ("ссылка ссылками ссылки ссылок", "reference citation link"),
    ("изменение изменения изменился обновился обновление", "change update refresh"),
    ("сохраняется сохранена сохранён", "save store persist write remember"),
    ("граф графа графе", "graph"),
    ("ребро ребра рёбра рёбер", "edge relationship"),
    ("обход обходит проходит обходить", "traverse walk breadth traversal frontier"),
    ("входящий входящие исходящий исходящие", "incoming outgoing direction"),
    ("нормализация нормализуется канонический", "normalize canonical resolve"),
    ("параметр параметры аргумент аргументы", "parameter argument input"),
    ("валидация валидирует проверка проверяет", "validate validation"),
    ("схема схемы", "schema"),
    ("хеш хэш контрольная сумма", "hash digest checksum"),
    ("параллельность конкурентность параллельно", "concurrent concurrency parallel"),
    ("блокировка блокировки блокирует мьютекс", "lock mutex serialize"),
)
_STOP = frozenset(
    """
    a an is are the if not in to of on from this that and or as it by for with
    at be was were will should can i we you how why what where who does do
    which there when any all show me want code file implementation describe
    как что где зачем почему какой каких какие кто когда это этот эта они
    происходит нужно можешь хочу покажи расскажи опиши реализован работает
    через после перед для при если или между все всего когда
    """.split()
)
_IDENTIFIER = re.compile(r"[^\W_]+", re.UNICODE)
_CAMEL = re.compile(r"([a-z0-9])([A-Z])|([A-Z])([A-Z][a-z])")
_CODE_NAME = re.compile(
    r"(?<!\w)([A-Za-z_][A-Za-z_0-9]*(?:(?:\.|::)[A-Za-z_][A-Za-z_0-9]*)*)(\(\))?(?!\w)"
)
_GO_PACKAGE = re.compile(
    r"\A\ufeff?(?:\s|//[^\n]*\n|(?>/\*[\s\S]*?\*/))*package[ \t]+([^\W\d]\w*)\b"
)
_GO_FUNCTION = re.compile(
    r"\s*func\b\s*(?:\(\s*(?:\w+\s+)?(?:\*\s*)?(?P<receiver>[^\W\d]\w*)"
    r"(?:\s*\[[^\]]+\])?\s*(?:,\s*)?\)\s*)?(?P<name>[^\W\d]\w*)\s*[\[(]"
)
_SUPPORTING_SOURCES = re.compile(
    r"\b(?:tests?|specs?|docs?|documentation|readme|examples?|тест\w*|пример\w*|документаци\w*)\b",
    re.I,
)
_MEMBER_REFERENCE = re.compile(
    r"\b(?:where|who|calls?|invoke\w*|uses?|replace\w*|before|after|"
    r"кто|где|вызов\w*|вызвать|вызыва\w*|использ\w*|аналог\w*|замен\w*|после|перед|через)\b",
    re.I,
)
_CYRILLIC = re.compile(r"^[а-я]+$")
_DOC_SCHEMA_VERSION = "5"
_RUST_SCOPE_VERSION = "1"
_MODES = frozenset(
    {
        "explain",
        "implementation",
        "review",
        "impact",
        "research",
        "debug",
        "refactor",
        "planning",
    }
)


def _stem(token: str) -> str:
    token = token.casefold().replace("ё", "е")
    if _CYRILLIC.fullmatch(token):
        for suffix in (
            "ениями",
            "аниями",
            "ение",
            "ения",
            "ами",
            "ями",
            "ого",
            "ему",
            "ость",
            "ыми",
            "ими",
            "ать",
            "ять",
            "ить",
            "ают",
            "яет",
            "ется",
            "утся",
            "ой",
            "ый",
            "ая",
            "ие",
            "ий",
            "ом",
            "ов",
            "ах",
            "ам",
            "а",
            "я",
            "ы",
            "и",
            "у",
            "ю",
            "е",
            "о",
        ):
            if token.endswith(suffix) and len(token) - len(suffix) >= 4:
                return token[: -len(suffix)]
    elif token.isascii():
        if len(token) > 4 and token.endswith(("ies", "ied")):
            return token[:-3] + "y"
        if len(token) > 5 and token.endswith(("sses", "ches", "shes", "xes")):
            token = token[:-2]
        elif (
            len(token) > 4
            and token.endswith("s")
            and not token.endswith(("ss", "us", "is"))
        ):
            token = token[:-1]
        if len(token) > 6 and token.endswith("ation"):
            token = token[:-3]
        elif len(token) > 5 and token.endswith(("ing", "ed")):
            token = token[:-3] if token.endswith("ing") else token[:-2]
            if len(token) > 3 and token[-1] == token[-2] and token[-1] in "bdgmnprst":
                token = token[:-1]
        if len(token) > 4 and token.endswith("e") and token[-2] not in "aeiou":
            token = token[:-1]
    return token


@lru_cache(maxsize=16384)
def _word_terms(word):
    split = _CAMEL.sub(lambda m: " ".join(group for group in m.groups() if group), word)
    whole = (_stem(word),) if split != word else ()
    return whole + tuple(
        _stem(part) for part in split.split() if len(part) >= 2 and not part.isdigit()
    )


def _terms(text: str):
    for word in _IDENTIFIER.findall(text):
        # Large literals are rare and do not belong in the permanent token cache.
        if len(word) <= 120:
            yield from _word_terms(word)
        else:
            yield from _word_terms.__wrapped__(word)


_STOP = frozenset(_stem(token) for token in _STOP)
_ALIASES = tuple(
    (frozenset(_terms(russian)), frozenset(_terms(english)))
    for russian, english in _CONCEPTS
)
_RUSSIAN = vocabulary(_CONCEPTS, _terms)
_RUSSIAN_WORDS = vocabulary(_CONCEPTS, str.split)
_TRANSLATION_WINDOW = 40


_BINARY_WIDTH = re.compile(
    r"(?<!\w)(\d{1,3})[\s\-‐‑–]*(бит(?:а|ов|н\w*)?|байт(?:а|ов|н\w*)?|bits?|bytes?)\b"
)
_BYTE_COMPOUND = re.compile(r"\b(одно|двух|трех|четырех|восьми)[\-‐‑–]?байт")
_BYTE_COUNTS = {"одно": 1, "двух": 2, "трех": 3, "четырех": 4, "восьми": 8}
_PHRASAL_VERB = re.compile(
    r"\b([a-zA-Z]{2,40})[\s-]+(in|out|up|down|off|on|back|over)\b", re.I
)


def _binary_terms(query):
    """Match prose about binary widths to common integer and float type spellings."""
    text = query.casefold().replace("ё", "е")
    widths = {
        int(value) * (8 if unit.startswith(("байт", "byte")) else 1)
        for value, unit in _BINARY_WIDTH.findall(text)
    }
    widths.update(8 * _BYTE_COUNTS[word] for word in _BYTE_COMPOUND.findall(text))
    if re.search(r"\b(?:один\s+байт|one\s+byte)\b", text):
        widths.add(8)
    if re.search(r"\bплавающ\w*|\bfloating\b", text):
        if re.search(r"\bодинарн\w*|\bsingle\b", text):
            widths.add(32)
        if re.search(r"\bдвойн\w*|\bdouble\b", text):
            widths.add(64)
        prefixes = ("f",)
    elif re.search(r"\bбеззнаков\w*|\bunsigned\b", text):
        prefixes = ("u",)
    elif re.search(r"\bзнаков\w*|\bsigned\b", text):
        prefixes = ("i",)
    else:
        prefixes = ("u", "i")
    for width in sorted(widths & {8, 16, 24, 32, 48, 64, 128}):
        for prefix in prefixes:
            yield f"{prefix}{width}", 0.88 / len(prefixes)


def _query_terms(query: str) -> dict[str, float]:
    direct = {term: 1.0 for term in _terms(query[:8192]) if term not in _STOP}
    fallback = dict.fromkeys(_terms(query[:8192]), 1.0)
    if not direct:
        return dict(list(fallback.items())[:96])
    expanded = dict(direct)
    for term, weight in _binary_terms(query[:8192]):
        expanded.setdefault(term, weight)
    for russian, english in _ALIASES:
        if direct.keys() & russian:
            for term in sorted(english):
                expanded.setdefault(term, 0.52)
        if direct.keys() & english:
            for term in sorted(english):
                expanded.setdefault(term, 0.38)
            for term in sorted(russian):
                expanded.setdefault(term, 0.25)
    if not query[:8192].isascii():
        extra = dict(translations(_IDENTIFIER.findall(query[:8192]), _RUSSIAN))
        # A lone inflected clue such as "списка" should not bury an
        # explicitly named type. Keep phrases and direct aliases intact.
        mixed = len(extra) < 3 and any(t.isascii() for t in direct)
        for group, weight in extra.items():
            for term in sorted(group):
                expanded.setdefault(
                    term, weight / 4 if mixed and weight < 0.9 else weight
                )
    # Code often joins the words in "logs in", "fall back" or "shut down".
    # Keep these below literal terms and retain their original components.
    for verb, particle in _PHRASAL_VERB.findall(query[:8192]):
        base = _stem(verb)
        if base in direct:
            # The index preserves short plurals. Fold "logs" and "sets"
            # only when forming an additional, joined query term.
            if len(base) == 4 and base.endswith("s") and not base.endswith("ss"):
                base = base[:-1]
            expanded.setdefault(base + particle.lower(), 0.65)
    return dict(list(expanded.items())[:96])


def _content_query(query, hints):
    # A distinctive repository label already selects the preferred scope.
    # Keep ordinary words like "server" as part of the description.
    if len(hints) == 1:
        parts = query.split(maxsplit=1)
        if (
            len(parts) == 2
            and re.search(r"[-_.]", parts[0])
            and parts[0].casefold() == PurePosixPath(hints[0]).name.casefold()
        ):
            return parts[1]
    return query


def _prepared_query(query, *, db=None, lexical=False):
    if lexical or isinstance(db, RevisionIndex):
        return _query_terms(query), ""

    from .translation import expand

    translated = expand(query, os.environ.get("GREPHOPPER_TRANSLATE_DIR"))
    terms = _query_terms(query)
    if translated:
        for term, weight in _query_terms(translated).items():
            terms.setdefault(term, 0.82 * weight)
    return dict(list(terms.items())[:96]), translated


def _mentioned_identifiers(query):
    identifiers = {}
    for match in _CODE_NAME.finditer(query[:8192]):
        identifier, call = match.groups()
        start, end = match.span()
        quoted = start > 0 and query[start - 1] == "`" and query[end : end + 1] == "`"
        if not (
            call
            or quoted
            or _CAMEL.search(identifier)
            or "_" in identifier
            or "." in identifier
            or "::" in identifier
        ):
            continue
        owner, _, name = identifier.replace("::", ".").rpartition(".")
        identifiers[owner, name] = None
        if len(identifiers) == 8:
            break
    return identifiers


def _subject_member(query):
    """Only treat an early, unambiguous owner.member as a question's subject."""
    text = query[:8192].replace("::", ".")
    if "." not in text or _SUPPORTING_SOURCES.search(text):
        return ()
    names = _mentioned_identifiers(text)
    if len(names) != 1:
        return ()
    owner, name = next(iter(names))
    prefix = text.partition(f"{owner}.{name}")[0]
    if not owner or len(prefix.split(None, 3)) > 3 or _MEMBER_REFERENCE.search(prefix):
        return ()
    return names


_TABLES = (
    """CREATE TABLE IF NOT EXISTS retrieval_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS retrieval_docs (
        id TEXT PRIMARY KEY, repo TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
        name TEXT NOT NULL, kind TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
        summary TEXT NOT NULL, description TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS retrieval_pending(repo TEXT,path TEXT,PRIMARY KEY(repo,path)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS retrieval_scopes(id TEXT PRIMARY KEY, owner TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS retrieval_terms (
        term TEXT NOT NULL, id TEXT NOT NULL, weight REAL NOT NULL, PRIMARY KEY(term, id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS retrieval_vectors (
        provider TEXT NOT NULL, id TEXT NOT NULL, vector BLOB NOT NULL,
        PRIMARY KEY(provider, id)
    ) WITHOUT ROWID""",
)

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS retrieval_docs_path ON retrieval_docs(repo, path, start)",
    "CREATE INDEX IF NOT EXISTS retrieval_terms_id ON retrieval_terms(id)",
    "CREATE INDEX IF NOT EXISTS retrieval_name ON retrieval_docs(name)",
    "CREATE INDEX IF NOT EXISTS retrieval_vector_symbol ON retrieval_vectors(id)",
)
_SCHEMA = _TABLES + _INDEXES

_COLUMNS = "id, repo, path, name, kind, start, end, summary, description"


@contextmanager
def _savepoint(db: sqlite3.Connection):
    db.execute("SAVEPOINT grephopper_retrieval")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO grephopper_retrieval")
        raise
    finally:
        db.execute("RELEASE grephopper_retrieval")


def _field_weights(name: str, path: str, summary: str, body: str) -> dict[str, float]:
    combined = Counter()
    for text, weight in ((name, 4.5), (path, 1.7), (summary, 2.4), (body, 0.85)):
        field = Counter(
            term for term in _terms(text) if term not in _STOP and len(term) <= 120
        )
        if not field:
            continue
        normalization = 0.34 if weight == 0.85 else 0.12
        length_penalty = 1.0 + normalization * math.log1p(sum(field.values()) / 30)
        for term, count in field.items():
            combined[term] += weight * (1.0 + math.log(min(8, count))) / length_penalty
    return combined


def _owners(db, repo, path, *, lines=None):
    """Resolve Rust impl owners and other enclosing scopes from the same file."""
    stack = []
    owners = {}
    rust_impls = {}
    if PurePosixPath(path).suffix.lower() == ".rs":
        from .index import _rust_impl_owners

        rust_impls = _rust_impl_owners(
            _source_lines(db, repo, path) if lines is None else lines
        )
    for row in db.execute(
        "SELECT id,name,kind,start,end FROM symbols WHERE repo=? AND path=? ORDER BY start,end DESC,name",
        (repo, path),
    ):
        if row["kind"] in {"chunk", "file", "section"}:
            continue
        while stack and (
            stack[-1]["end"] < row["end"]
            or (stack[-1]["start"] == row["start"] and stack[-1]["end"] == row["end"])
        ):
            stack.pop()
        rust_owner = rust_impls.get((row["start"], row["name"]))
        if rust_owner and row["kind"] in {"function", "method"}:
            owners[row["id"]] = rust_owner
        elif stack:
            owners[row["id"]] = ".".join(parent["name"] for parent in stack)
        stack.append(row)
    return owners


def prepare_postings(db: sqlite3.Connection) -> None:
    """Refresh lexical data before a query or publication of a read-only index."""
    if isinstance(db, PublishedIndex):
        return
    with _savepoint(db):
        for statement in _TABLES:
            db.execute(statement)
        annotations = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='annotations'"
            ).fetchone()
            is not None
        )
        meta = dict(db.execute("SELECT key,value FROM retrieval_meta"))
        rebuild = meta.get("schema") != _DOC_SCHEMA_VERSION or meta.get(
            "annotations"
        ) != str(annotations)
        if rebuild:
            for table in ("files", "symbols", "annotations"):
                for event in ("INSERT", "DELETE", "UPDATE"):
                    db.execute(
                        f"DROP TRIGGER IF EXISTS retrieval_dirty_{table}_{event}"
                    )
            for table in (
                "retrieval_pending",
                "retrieval_scopes",
                "retrieval_terms",
                "retrieval_vectors",
                "retrieval_docs",
            ):
                db.execute(f"DELETE FROM {table}")
            db.execute("INSERT INTO retrieval_pending SELECT repo,path FROM files")
            db.executemany(
                "INSERT OR REPLACE INTO retrieval_meta VALUES (?,?)",
                [("schema", _DOC_SCHEMA_VERSION), ("annotations", str(annotations))],
            )
        if meta.get("rust_scopes") != _RUST_SCOPE_VERSION:
            db.execute(
                """INSERT OR IGNORE INTO retrieval_pending
                   SELECT repo,path FROM files WHERE lower(path) LIKE '%.rs'"""
            )
            db.execute(
                "INSERT OR REPLACE INTO retrieval_meta VALUES ('rust_scopes',?)",
                (_RUST_SCOPE_VERSION,),
            )
        _watch_tables(db, annotations)
        projection = "COALESCE(a.description, '')" if annotations else "''"
        join = (
            "LEFT JOIN annotations a ON a.symbol_id=s.id AND a.digest=f.digest"
            if annotations
            else ""
        )
        pending = db.execute("SELECT repo,path FROM retrieval_pending").fetchall()
        if not rebuild:
            # Incremental deletion needs the reverse lookup indexes.
            for statement in _INDEXES:
                db.execute(statement)
            _remove_postings(db, pending)
        # Remove old symbol IDs before reinserting them at a different path.
        for key in pending:
            changed = db.execute(
                f"""SELECT s.*,f.digest,{projection} AS description
                FROM symbols s JOIN files f ON s.repo=f.repo AND s.path=f.path
                {join} WHERE s.repo=? AND s.path=? ORDER BY s.start""",
                key,
            ).fetchall()
            if not changed:
                continue
            lines = _source_lines(db, *key)
            owners = _owners(db, *key, lines=lines)
            _index_file(db, key, changed, lines, owners, incremental=not rebuild)
        if rebuild:
            # Let SQLite build each secondary index once after the bulk insert.
            for statement in _INDEXES:
                db.execute(statement)
        db.execute("DELETE FROM retrieval_pending")


def _remove_postings(db, pending):
    # A parent declaration can change how every nested symbol is indexed.
    ids = "SELECT id FROM retrieval_docs WHERE repo=? AND path=?"
    for key in pending:
        # A deletion or move drops the whole posting list. Keep surviving
        # IDs in place so edits don't split pages in the dense reverse index.
        db.execute(
            f"""DELETE FROM retrieval_terms WHERE id IN (
                {ids} EXCEPT SELECT s.id FROM symbols s JOIN files f USING (repo,path)
                WHERE s.repo=? AND s.path=?)""",
            (*key, *key),
        )
        for table in ("retrieval_vectors", "retrieval_scopes"):
            db.execute(f"DELETE FROM {table} WHERE id IN ({ids})", key)
        db.execute("DELETE FROM retrieval_docs WHERE repo=? AND path=?", key)


def _index_file(db, key, changed, lines, owners, *, incremental):
    insert = "INSERT INTO retrieval_terms (term, id, weight) VALUES (?, ?, ?)"
    if incremental:
        insert += """ ON CONFLICT(term,id) DO UPDATE SET weight=excluded.weight
                      WHERE weight != excluded.weight"""
    for row in changed:
        start, end = max(row["start"], 1), max(row["start"], row["end"])
        if row["kind"] == "chunk":
            body = "\n".join(lines[start - 1 : end])
        else:
            # Bound index work for broad symbols covering entire files.
            body = "\n".join(lines[start - 1 : min(end, start + 599)])[:24000]
        summary = row["summary"] or ""
        description = row["description"]
        owner = owners.get(row["id"], "")
        if owner:
            db.execute("INSERT INTO retrieval_scopes VALUES (?,?)", (row["id"], owner))
        weights = _field_weights(
            row["name"],
            row["path"] + " " + owner,
            summary + " " + description[:6000],
            body,
        )
        if row["kind"] == "chunk":
            # Unstructured text can mention many concepts without implementing them.
            weights = {term: weight * 0.38 for term, weight in weights.items()}
        db.execute(
            """INSERT OR REPLACE INTO retrieval_docs
                   (id, repo, path, digest, name, kind, start, end, summary, description)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row["id"],
                *key,
                row["digest"],
                row["name"],
                row["kind"],
                row["start"],
                row["end"],
                summary,
                description,
            ),
        )
        if incremental:
            # Materialize before mutating the index backing this cursor.
            previous = db.execute(
                "SELECT term FROM retrieval_terms WHERE id=?", (row["id"],)
            )
            obsolete = [(t, row["id"]) for (t,) in previous if t not in weights]
            if obsolete:
                db.executemany(
                    "DELETE FROM retrieval_terms WHERE term=? AND id=?", obsolete
                )
        db.executemany(
            insert, ((term, row["id"], weight) for term, weight in weights.items())
        )


def _watch_tables(db: sqlite3.Connection, annotations: bool) -> None:
    tables = ["symbols", "files"] + (["annotations"] if annotations else [])
    for table in tables:
        for event, versions in (
            ("INSERT", ["NEW"]),
            ("DELETE", ["OLD"]),
            ("UPDATE", ["OLD", "NEW"]),
        ):
            statements = []
            if table == "symbols" and event == "INSERT":
                # SQLite REPLACE may remove the previous row without firing DELETE.
                statements.append(
                    "INSERT INTO retrieval_pending SELECT repo,path FROM retrieval_docs WHERE id=NEW.id ON CONFLICT DO NOTHING;"
                )
            for version in versions:
                if table == "annotations":
                    source = (
                        f"SELECT repo,path FROM symbols WHERE id={version}.symbol_id"
                    )
                else:
                    source = f"VALUES ({version}.repo,{version}.path)"
                statements.append(
                    f"INSERT INTO retrieval_pending {source} ON CONFLICT DO NOTHING;"
                )
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS retrieval_dirty_{table}_{event}
                AFTER {event} ON {table} BEGIN {" ".join(statements)} END""")


def _source_lines(db: sqlite3.Connection, repo: str, path: str) -> list[str]:
    row = db.execute(
        "SELECT body FROM files WHERE repo=? AND path=?", (repo, path)
    ).fetchone()
    return physical_lines(row[0]) if row is not None else []


def _go_qualifier(lines, start, name):
    """A method is qualified by its receiver, a free function by its package."""
    if not 0 <= start < len(lines):
        return None
    declaration = _GO_FUNCTION.match(lines[start])
    if not declaration:
        # A receiver can span lines and contain comments. Bound this fallback
        # even for generated source files with very long lines.
        header = "\n".join(line[:512] for line in lines[start : start + 8])
        declaration = _GO_FUNCTION.match(go_symbols.MASK.sub(" ", header))
    if not declaration or declaration["name"] != name:
        return None
    if receiver := declaration["receiver"]:
        return receiver
    package = _GO_PACKAGE.match("\n".join(lines[:start]))
    return package[1] if package else None


def _namespace_matches(source_lines, owner, row):
    path = PurePosixPath(row["path"])
    parts = tuple(owner.split("."))
    if path.suffix == ".go":
        if len(parts) != 1:
            return False
        lines = source_lines(row["repo"], row["path"])
        return _go_qualifier(lines, row["start"] - 1, row["name"]) == owner
    if path.suffix not in {".py", ".pyi"}:
        return False
    package = path.parent.parts
    module = package if path.stem == "__init__" else (*package, path.stem)
    if parts == module[-len(parts) :]:
        return True
    if parts != package[-len(parts) :]:
        return False
    # A package member can be defined in a submodule and re-exported explicitly.
    initializer = (path.parent / ("__init__" + path.suffix)).as_posix()
    source = "\n".join(source_lines(row["repo"], initializer))
    try:
        imports = ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    return any(
        isinstance(node, ast.ImportFrom)
        and node.level == 1
        and node.module == path.stem
        and any(
            alias.name == row["name"] and alias.asname in {None, row["name"]}
            for alias in node.names
        )
        for node in imports
    )


def _identifier_matches(db, owner, name, scope, args):
    candidates = db.execute(
        f"""SELECT d.id,d.repo,d.path,d.name,d.kind,d.start,o.owner
            FROM retrieval_docs d LEFT JOIN retrieval_scopes o ON o.id=d.id
            WHERE d.name=? {scope} ORDER BY d.repo,d.path,d.start""",
        (name, *args),
    )
    if not owner:
        yield from ((row["id"], "") for row in candidates)
        return

    top_level = []
    lexical_repos = set()
    for row in candidates:
        lexical_owner = row["owner"]
        if lexical_owner and ("." + lexical_owner).endswith("." + owner):
            lexical_repos.add(row["repo"])
            yield row["id"], ""
        elif not lexical_owner and row["kind"] == "function":
            top_level.append(row)

    @lru_cache(maxsize=8)
    def source_lines(repo, path):
        return _source_lines(db, repo, path)

    for row in top_level:
        # A Go package and a method receiver are both explicit qualifiers.
        # Only inferred module paths yield to an enclosing declaration.
        if row["repo"] in lexical_repos and not row["path"].endswith(".go"):
            continue
        if _namespace_matches(source_lines, owner, row):
            yield row["id"], f"{owner}.{name}"


def _lexical(db, terms, repos, pool):
    if not terms:
        return {}, {}
    scope, values = sql_scope(db, repos)
    placeholders = ",".join("?" for _ in terms)
    total = db.execute(
        f"SELECT count(*) FROM retrieval_docs d WHERE 1 {scope}", values
    ).fetchone()[0]
    if not total:
        return {}, {}
    join = ""
    if repos is not None:
        # Without SQLite statistics, a repo filter can make both queries probe
        # every document for every term. Drive them from the term postings,
        # but let SQLite start with the documents if the whole scope fits.
        order = "CROSS JOIN" if total > pool else "JOIN"
        join = f"{order} retrieval_docs d ON p.id=d.id"
    matches = db.execute(
        f"""SELECT p.term, count(*) FROM retrieval_terms p {join}
            WHERE p.term IN ({placeholders}) {scope} GROUP BY p.term""",
        (*terms, *values),
    )
    weights = [
        (term, terms[term] * (0.25 + math.log1p((total - count + 0.5) / (count + 0.5))))
        for term, count in matches
    ]
    if not weights:
        return {}, {}
    weighted_terms = ",".join("(?,?)" for _ in weights)
    params = tuple(value for pair in weights for value in pair)
    hits = db.execute(
        f"""WITH q(term, weight) AS (VALUES {weighted_terms})
            SELECT p.id, sum(p.weight * q.weight) AS score, group_concat(p.term) AS matched
            FROM q CROSS JOIN retrieval_terms p ON q.term=p.term {join}
            WHERE 1 {scope} GROUP BY p.id ORDER BY score DESC,p.id LIMIT ?""",
        (*params, *values, pool),
    ).fetchall()
    if not hits:
        return {}, {}
    peak = hits[0]["score"]
    matched = {hit["id"]: sorted(hit["matched"].split(",")) for hit in hits}
    scores = {
        hit["id"]: (
            hit["score"] / peak,
            ["lexical: " + ", ".join(matched[hit["id"]][:12])],
        )
        for hit in hits
    }
    return scores, matched


class EmbeddingProvider(Protocol):
    """Provide equivalent document and query embeddings from a versioned model."""

    identity: str

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OllamaEmbeddingProvider:
    """Optional embedding client that sends data only to a loopback Ollama endpoint."""

    def __init__(self, model: str, url: str = "http://127.0.0.1:11434"):
        target = urlsplit(url)
        if (
            target.scheme != "http"
            or target.hostname not in ("127.0.0.1", "::1")
            or target.path not in ("", "/")
            or target.username
            or target.password
            or target.query
            or target.fragment
        ):
            raise ValueError(
                "GREPHOPPER_OLLAMA_URL must be an HTTP loopback origin using 127.0.0.1 or [::1]"
            )
        self.identity = f"ollama:{target.netloc}:{model}"
        self._model = model
        self._endpoint = f"http://{target.netloc}/api/embed"
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        data = json.dumps(
            {"model": self._model, "input": list(texts), "truncate": True}
        ).encode()
        request = Request(
            self._endpoint, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with self._opener.open(request, timeout=30) as response:
                raw = response.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise ValueError("embedding response exceeded 32 MiB")
            return json.loads(raw)["embeddings"]
        except (URLError, OSError, TypeError, KeyError, ValueError) as exc:
            raise ValueError(
                f"Ollama embedding request failed ({type(exc).__name__})"
            ) from exc


def configured_embeddings() -> EmbeddingProvider | None:
    directory = os.environ.get("GREPHOPPER_E5_DIR", "").strip()
    if directory:
        from .vectors import local_e5

        return local_e5(directory)
    model = os.environ.get("GREPHOPPER_EMBED_MODEL", "").strip()
    if not model:
        return None
    return OllamaEmbeddingProvider(
        model, os.environ.get("GREPHOPPER_OLLAMA_URL", "http://127.0.0.1:11434")
    )


def _query_embeddings(db, embeddings=None):
    if isinstance(db, RevisionIndex):
        return None
    if embeddings:
        return embeddings
    if not isinstance(db, PublishedIndex):
        return configured_embeddings()
    # Branch queries only use the local model and already published vectors.
    # Even a broken model installation must leave text and graph available.
    if os.environ.get("GREPHOPPER_E5_DIR", "").strip():
        try:
            return configured_embeddings()
        except Exception:
            return None


def _normalize(raw: Sequence[float]) -> tuple[float, ...]:
    if not 1 <= len(raw) <= 8192:
        raise ValueError("Embedding dimensions must be in the range 1 through 8192")
    values = tuple(float(value) for value in raw)
    norm = math.hypot(*values)
    if not norm or not math.isfinite(norm):
        raise ValueError("Embedding values must be finite and have a nonzero norm")
    return tuple(value / norm for value in values)


def _embedding_text(db, row):
    body = _source_lines(db, row["repo"], row["path"])
    start = max(row["start"], 1)
    # Keep leading Rust attributes in citations without displacing declaration prose.
    if row["path"].lower().endswith(".rs") and row["kind"] not in {"chunk", "file"}:
        while start < min(row["end"], len(body)) and body[
            start - 1
        ].lstrip().startswith("#["):
            start += 1
    excerpt = "\n".join(body[start - 1 : min(row["end"], start + 79)])[:4000]
    # Natural-language encoders benefit from prose before syntax-heavy bodies.
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", row["name"]).replace("_", " ").strip()
    summary = row["summary"].strip()
    description = row["description"].strip()
    prose = " ".join((description, summary)).strip()
    context = row["path"].rsplit("/", 1)[-1].split(".")[0].replace("_", " ")
    owner = db.execute(
        "SELECT owner FROM retrieval_scopes WHERE id=?", (row["id"],)
    ).fetchone()
    if owner:
        context = owner[0] + ", " + context
    comments = " ".join(
        line.strip().lstrip("#/ ")
        for line in physical_lines(excerpt)
        if line.strip().startswith(("#", "//"))
    )
    # Retain short behavioral cues from the implementation even when a useful
    # docstring exists. Preserve prose first under the model's input limit.
    words_in_body = dict.fromkeys(
        token for token in _terms(excerpt) if token not in _STOP and len(token) <= 40
    )
    actions = " ".join(words_in_body)[:650]
    return f"{words} ({context}). {prose} {comments[:500]}\n{row['name']} {actions}"


def _cache_vectors(db, provider, batch, dimensions=None):
    new = 0
    for offset in range(0, len(batch), 16):
        chunk = batch[offset : offset + 16]
        vectors = provider.embed([_embedding_text(db, row) for row in chunk])
        if len(vectors) != len(chunk):
            raise ValueError(
                "Embedding provider returned an unexpected number of document vectors"
            )
        prepared = []
        for row, vector in zip(chunk, vectors, strict=True):
            normalized = _normalize(vector)
            if dimensions is None:
                dimensions = len(normalized)
            if len(normalized) != dimensions:
                raise ValueError("Embedding provider returned inconsistent dimensions")
            prepared.append(
                (
                    provider.identity,
                    row["id"],
                    struct.pack(f"<{dimensions}f", *normalized),
                )
            )
        with _savepoint(db):
            cursor = db.executemany(
                "INSERT OR IGNORE INTO retrieval_vectors VALUES (?, ?, ?)", prepared
            )
            new += cursor.rowcount
    return new


def prepare_search(db: sqlite3.Connection) -> dict:
    """Prepare lexical search and describe existing vector caches without loading models."""
    # Only the explicit preparation step borrows a larger page cache. Respect
    # custom connection settings and return to the default even on failure.
    default_cache = db.execute("PRAGMA cache_size").fetchone()[0] == -2000
    if default_cache:
        db.execute("PRAGMA cache_size=-8192")
    try:
        prepare_postings(db)
    finally:
        if default_cache:
            db.execute("PRAGMA cache_size=-2000")
    total = db.execute("SELECT count(*) FROM retrieval_docs").fetchone()[0]
    cached = db.execute(
        "SELECT provider, count(*) FROM retrieval_vectors GROUP BY provider ORDER BY provider"
    )
    return {
        "search_prepared": True,
        "search_documents": total,
        "vector_cache": [
            dict(provider=name, covered=n, pending=total - n) for name, n in cached
        ],
    }


def prewarm(db: sqlite3.Connection, limit: int = 1000) -> dict:
    """Cache embeddings for up to limit uncached symbols and report coverage."""
    if not 1 <= limit <= 10000:
        raise ValueError("Prewarm limit must be in the range 1 through 10000")
    provider = configured_embeddings()
    if provider is None:
        raise ValueError("Prewarm requires GREPHOPPER_E5_DIR or GREPHOPPER_EMBED_MODEL")
    prepare_postings(db)
    sample = db.execute(
        "SELECT length(vector) FROM retrieval_vectors WHERE provider=? LIMIT 1",
        (provider.identity,),
    ).fetchone()
    dimensions = sample[0] // 4 if sample is not None else None
    batch = db.execute(
        """SELECT d.* FROM retrieval_docs d LEFT JOIN retrieval_vectors v
           ON v.id=d.id AND v.provider=? WHERE v.id IS NULL ORDER BY d.repo,d.path,d.start,d.name,d.id LIMIT ?""",
        (provider.identity, limit),
    ).fetchall()
    new = _cache_vectors(db, provider, batch, dimensions)
    total = db.execute("SELECT count(*) FROM retrieval_docs").fetchone()[0]
    covered = db.execute(
        "SELECT count(*) FROM retrieval_vectors WHERE provider=?",
        (provider.identity,),
    ).fetchone()[0]
    return {
        "provider": provider.identity,
        "new": new,
        "covered": covered,
        "pending": total - covered,
        "total": total,
    }


def _fill_query_cache(db, provider, lexical, scope, args, dimensions):
    missing = f"""SELECT d.* FROM retrieval_docs d LEFT JOIN retrieval_vectors v
                   ON v.id=d.id AND v.provider=? WHERE v.id IS NULL {scope}"""
    # A fully covered scope needs no separate lookup of the lexical seeds.
    pending = db.execute(
        f"{missing} ORDER BY d.id LIMIT 64", (provider.identity, *args)
    ).fetchall()
    if not pending:
        return
    lexical_ids = tuple(islice(lexical, 32))
    priority = []
    if lexical_ids:
        placeholders = ",".join("?" for _ in lexical_ids)
        priority = db.execute(
            f"{missing} AND d.id IN ({placeholders}) ORDER BY d.id",
            (provider.identity, *args, *lexical_ids),
        ).fetchall()
    # Fill coverage gradually even for queries that have no lexical seed.
    ordered = {row["id"]: row for row in (*priority, *pending)}
    batch = list(ordered.values())[:64]
    _cache_vectors(db, provider, batch, dimensions)


def _missing_terms(query, translated):
    """Keep the original spellings of technical senses omitted by Marian."""
    present = set(_terms(translated))
    missing = {}
    for group, _ in translations(_IDENTIFIER.findall(query[:8192]), _RUSSIAN_WORDS):
        for word in sorted(group):
            term = _stem(word)
            if term not in present:
                missing.setdefault(term, word)
    return missing


def _vector_translation(translated, missing, matched):
    # Only use vocabulary words supported by the best scoped lexical hits.
    # Keep both the displayed translation and the number of E5 inputs intact.
    clues = set(chain.from_iterable(islice(matched.values(), 5)))
    words = (word for term, word in missing.items() if term in clues)
    prefix = " ".join(islice(words, 5))
    return f"{prefix}. {translated}" if prefix else translated


def _translation_confidence(vectors):
    """High E5 cosines alone cannot distinguish a flat neighborhood."""
    # Measure the best hit's gain over a fixed prefix, relative to the
    # distance left to a perfect match. Leave small result sets alone.
    head = list(islice(vectors.values(), _TRANSLATION_WINDOW))
    if len(head) < _TRANSLATION_WINDOW or head[-1] >= 1:
        return 1.0
    gain = (head[0] - head[-1]) / (1 - head[-1])
    return max(0.5, min(1.0, 5 * gain))


def _vector_plan(db, identity, repos):
    if not repos or not repos.roots:
        return "join"
    # Random vector reads pay off for small roots only. Use their size as
    # an upper bound so the probe never repeats the Python path filters.
    roots, args = sql_scope(db, make_scope(repos=repos.roots))
    size = db.execute(
        f"SELECT count(*) FROM retrieval_docs d WHERE 1 {roots}", args
    ).fetchone()[0]
    # Bound rows visited, not matches. A stale model may have millions of
    # entries and the active one only a few. Sample the covering (id, provider)
    # index with room for three providers. This only influences plan choice.
    covered = db.execute(
        """SELECT count(*) FROM (
            SELECT provider FROM retrieval_vectors LIMIT ?
        ) WHERE provider=?""",
        (3 * (size * 8 + 1), identity),
    ).fetchone()[0]
    if covered > 8 * size:
        return "seek"
    if covered > 2 * size:
        return "scan"
    return "join"


def _vector_scores(db, provider, query, lexical, repos, pool, translated=""):
    variants = [query, translated] if translated else [query]
    query_vectors = getattr(provider, "embed_query", provider.embed)(variants)
    if len(query_vectors) != len(variants):
        raise ValueError(
            "Embedding provider returned the wrong number of query vectors"
        )
    query_vector = _normalize(query_vectors[0])
    if translated:
        other = _normalize(query_vectors[1])
        if len(other) != len(query_vector):
            raise ValueError("Embedding dimensions changed between query variants")
        query_vector = _normalize(
            [
                source + 1.4 * target
                for source, target in zip(query_vector, other, strict=True)
            ]
        )
    fmt = struct.Struct(f"<{len(query_vector)}f")
    scope, args = sql_scope(db, repos)
    if not isinstance(db, PublishedIndex):
        _fill_query_cache(db, provider, lexical, scope, args, len(query_vector))
    candidates = []
    plan = _vector_plan(db, provider.identity, repos)
    if plan != "join":
        # For a medium-sized scope, scan this provider in key order and
        # test membership in the short ID list. Unary + prevents SQLite
        # from doing a random BLOB lookup for every member of that list.
        key = "v.id" if plan == "seek" else "+v.id"
        sql = f"""SELECT v.id, v.vector FROM retrieval_vectors v
                  WHERE v.provider=? AND {key} IN (
                      SELECT d.id FROM retrieval_docs d WHERE 1 {scope}
                  ) ORDER BY v.id"""
    else:
        sql = f"""SELECT v.id, v.vector FROM retrieval_vectors v
                  JOIN retrieval_docs d ON d.id=v.id
                  WHERE v.provider=? {scope}"""
    vectors = db.execute(sql, (provider.identity, *args))
    try:
        import numpy as np
    except ImportError:
        np = None
    while batch := vectors.fetchmany(1024):
        if any(len(row["vector"]) != fmt.size for row in batch):
            raise ValueError(
                "Embedding dimensions changed. Use a new model identity or rebuild the workspace in a new database."
            )
        if np is None:
            scores = [
                sum(
                    left * right
                    for left, right in zip(query_vector, fmt.unpack(row["vector"]))
                )
                for row in batch
            ]
        else:
            matrix = np.frombuffer(
                b"".join(row["vector"] for row in batch), dtype="<f4"
            ).reshape(len(batch), -1)
            scores = (matrix @ np.asarray(query_vector, dtype=np.float32)).tolist()
        candidates.extend(
            (score, row["id"])
            for row, score in zip(batch, scores, strict=True)
            if score > 0.18
        )
    return {
        symbol_id: score for score, symbol_id in sorted(candidates, reverse=True)[:pool]
    }


def _notes(db, terms, repos):
    if not terms or isinstance(db, RevisionIndex):
        return []
    tables = db.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('notes', 'note_sources')"
    ).fetchone()[0]
    if tables != 2:
        return []
    rows = db.execute(
        """SELECT n.id, n.title, n.body, s.repo, s.path, s.digest, f.digest AS current
           FROM notes n JOIN note_sources s ON s.note_id=n.id
           LEFT JOIN files f ON f.repo=s.repo AND f.path=s.path
           WHERE n.status='verified' ORDER BY n.id, s.repo, s.path"""
    )
    notes = {}
    stale = set()
    for row in rows:
        if (
            row["current"] is None
            or row["current"] != row["digest"]
            or (repos is not None and not repos.allows(row["repo"], row["path"]))
        ):
            stale.add(row["id"])
            continue
        note = notes.setdefault(
            row["id"],
            {
                "id": row["id"],
                "lookup": {"tool": "memory_detail", "arguments": {"id": row["id"]}},
                "title": row["title"],
                "body": row["body"],
                "sources": [],
            },
        )
        note["sources"].append({key: row[key] for key in ("repo", "path", "digest")})
    ranked = []
    for note in notes.values():
        if note["id"] in stale:
            continue
        title_terms = set(_terms(note["title"]))
        body_terms = set(_terms(note["body"][:12000]))
        score = sum(
            weight * (2 * (term in title_terms) + (term in body_terms))
            for term, weight in terms.items()
        )
        if score > 0:
            ranked.append((score, note))
    return sorted(ranked, key=lambda pair: (-pair[0], pair[1]["id"]))[:5]


def _expand_graph(db, scored, repos):
    seeds = sorted(scored, key=lambda symbol_id: (-scored[symbol_id][0], symbol_id))[
        :12
    ]
    expansions = {}
    scope, args = sql_scope(db, repos)
    for symbol_id in seeds:
        seed_score = scored[symbol_id][0]
        for here, there in (("src", "dst"), ("dst", "src")):
            neighbors = db.execute(
                f"""SELECT e.{there} AS id, e.kind, e.confidence
                    FROM edges e JOIN retrieval_docs d ON d.id=e.{there}
                    WHERE e.{here}=? AND e.{there} != ? AND e.confidence >= 0.30 {scope}
                    ORDER BY e.confidence DESC, e.kind, e.{there} LIMIT 20""",
                (symbol_id, symbol_id, *args),
            )
            for row in neighbors:
                strength = seed_score * min(row["confidence"], 1.0)
                if strength > expansions.get(row["id"], (0, ""))[0]:
                    expansions[row["id"]] = strength, "graph: " + row["kind"]
    for symbol_id, (strength, reason) in expansions.items():
        score, reasons = scored.get(symbol_id, (0.0, []))
        scored[symbol_id] = (
            score + strength * (0.16 if reasons else 0.43),
            [*reasons, reason],
        )


def _ambiguous_member(db, names, scope, args):
    """Bare words can name a top-level function, a member or several overloads."""
    if not names or len(names) > 8:
        return False
    names = sorted(names)
    marks = ",".join("?" for _ in names)
    rows = db.execute(
        f"""SELECT d.name, count(*) AS hits, count(s.owner) AS members
            FROM retrieval_docs d LEFT JOIN retrieval_scopes s ON d.id=s.id
            WHERE d.name IN ({marks}) AND d.kind IN ('function','method') {scope}
            GROUP BY d.name""",
        (*names, *args),
    ).fetchall()
    return bool(rows) and all(row["hits"] > 1 or row["members"] for row in rows)


def _request(
    db,
    query,
    repo,
    repos,
    language,
    path_glob,
    exclude_glob,
    source,
    intent,
    *,
    active_path="",
):
    if intent not in {"auto", "definition", "usages", "behavior", "tests", "compare"}:
        raise ValueError("Unknown search intent")
    if intent == "auto" and _mentioned_identifiers(query):
        if re.search(
            r"\b(?:who calls|callers|usages|кто (?:вызыва|созда)|где вызыва)",
            query,
            re.I,
        ):
            intent = "usages"
    if (
        intent == "usages"
        and not source
        and re.search(r"\b(?:tests?|тест\w*)\b", query, re.I)
    ):
        source = "tests"
    if intent == "tests":
        if source and source != "tests":
            raise ValueError("Use source=tests with intent=tests or remove source")
        source = "tests"
    explicit_compare = intent == "compare"
    active_selection = not repo and repos is None and active_path not in ("", "*")
    # Two quoted identifiers can share the names of other projects. Only
    # leave a confirmed root for an actual request to compare repositories.
    cross = active_selection and (
        explicit_compare or intent == "auto" and comparison_request(query)
    )
    hints = []
    if not repo and repos is None:
        hints = named_roots(
            db,
            query,
            comparison=cross,
            require_pair=cross and not explicit_compare,
        )
    if intent == "auto" and (
        cross
        or len(hints) > 1
        and not active_selection
        or re.search(r"\b(?:compare|versus|vs|сравн\w*)\s+\S", query, re.I)
    ):
        intent = "compare"
    content = _content_query(query, hints)
    if active_path == "*":
        # A leading repository word can still be stripped from a lookup,
        # but must not silently narrow an explicit all-roots request.
        hints = []
    elif active_path and not repo and repos is None:
        current = active_repo(db, active_path)
        if not cross or (
            not explicit_compare and not any(root != current for root in hints)
        ):
            # A confirmed selection is a boundary. A repository word in a
            # question must never redirect _retrieve outside that selection.
            # Comparing two values in code is not a request for other roots.
            if current not in hints:
                content = query
            repo, hints = current, []
        elif len(hints) == 1:
            hints = [current, hints[0]] if hints[0] != current else []
    if intent == "compare" and not repo and repos is None and not hints:
        repos = [
            r[0] for r in db.execute("SELECT DISTINCT repo FROM files ORDER BY repo")
        ]
    if intent == "compare" and len(hints or repos or ()) > 50:
        raise ValueError("Select up to 50 repositories with repos to compare")
    scope = make_scope(
        repo,
        hints if intent == "compare" and hints else repos,
        language,
        path_glob,
        exclude_glob,
        source,
    )
    return scope, hints, intent, content


def _has_refs(db):
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE name='fc_refs'").fetchone()
        is not None
    )


def _references(db, targets, scope, args, pool):
    """Keep usage sites on their enclosing symbols, even for unresolved calls."""
    if not targets or not _has_refs(db):
        return {}

    @lru_cache(maxsize=128)
    def go_qualifier(repo, path, start, name):
        return _go_qualifier(_source_lines(db, repo, path), start - 1, name)

    refs = {}
    for owner, name in targets:
        # A bare name in fc_refs cannot establish which owner's member was used.
        if owner:
            rows = db.execute(
                f"""SELECT d.id,e.kind,t.repo,t.path,t.start,o.owner
                    FROM edges e JOIN retrieval_docs d ON d.id=e.src
                    JOIN retrieval_docs t ON t.id=e.dst LEFT JOIN retrieval_scopes o ON o.id=t.id
                    WHERE t.name=? AND (o.owner=? OR
                        (o.owner IS NULL AND t.kind='function'
                         AND t.path GLOB '*.go' AND d.path GLOB '*.go'))
                    AND lower(e.kind) IN ('calls','references')
                    AND t.repo=d.repo {scope} ORDER BY d.repo,d.path,d.start,d.id""",
                (name, owner, *args),
            )
            # Go receivers are outside lexical scopes. Verify the edge target
            # before applying the limit, even when only test callers are wanted.
            rows = (
                r
                for r in rows
                if r["owner"] is not None
                or go_qualifier(r["repo"], r["path"], r["start"], name) == owner
            )
        else:
            rows = db.execute(
                f"""SELECT d.id,r.kind FROM fc_refs r JOIN retrieval_docs d ON d.id=r.src
                    WHERE r.name=? {scope} ORDER BY d.repo,d.path,d.start,d.id LIMIT ?""",
                (name, *args, pool),
            )
        for row in islice(rows, pool):
            if row["kind"].lower() == "calls":
                refs[row["id"]] = "call"
            else:
                refs.setdefault(row["id"], "reference")
    return refs


def _creation_topic(query, terms):
    """Only expand weaker workflow verbs with an independently named object."""
    if _CODE_NAME.fullmatch(query.strip()) or not (
        "creat" in terms
        or ("save" in terms and re.search(r"\b(?:new|нов\w*)\b", query, re.I))
    ):
        return set()
    words = [word for word in _IDENTIFIER.findall(query) if not _CAMEL.search(word)]
    # Prefer the nearest noun after the action, not an identifier carried
    # over from a different implementation.
    for i, word in enumerate(words):
        if not {"creat", "save"} & _query_terms(word).keys():
            continue
        for candidate in words[i + 1 : i + 5]:
            nouns = set(_terms(candidate))
            for ru, en in _ALIASES:
                if nouns & (ru | en) and not en.intersection(
                    {"creat", "save", "send", "input", "quick"}
                ):
                    return ru | en
    return set()


def _call_terms(db, records):
    calls = defaultdict(list)
    if _has_refs(db):
        marks = ",".join("?" for _ in records)
        for uid, name in db.execute(
            f"SELECT src,name FROM fc_refs WHERE kind='calls' AND src IN ({marks})",
            tuple(records),
        ):
            calls[uid].append(set(_terms(name)))
    return calls


def _description_groups(query, terms):
    """Keep independent clues, counting a literal and its aliases just once."""
    if query[:8192].isascii():
        return []
    words = _IDENTIFIER.findall(query[:8192])
    groups = {g for g, _ in translations(words, _RUSSIAN) if g & terms.keys()}
    if len(groups) < 3:
        return []
    for word in words:
        # Literal option values still score lexically. Counting them as
        # independent actions favors unrelated code with many default values.
        if word.isascii() and word.lower() not in {
            "true",
            "false",
            "none",
            "null",
            "nil",
        }:
            literal = frozenset(t for t in _terms(word) if terms.get(t) == 1)
            if literal:
                groups.add(literal)
    return sorted(
        (g for g in groups if not any(g < other for other in groups)),
        key=sorted,
    )


def _literal_description(query, terms):
    """Keep identifier lookups and short keywords on their original scoring path."""
    if len(query[:8192].split(None, 2)) < 3:
        return False
    direct = [t for t, weight in terms.items() if weight == 1]
    return (
        len(direct) >= 3
        and all(t.isascii() for t in direct)
        and not _mentioned_identifiers(query)
    )


def _word_coverage(row, found, terms):
    # Postings contain each term once. Even a large family of aliases should
    # contribute at most one extra word to the breadth of the match.
    direct = sum(terms[t] == 1 for t in found)
    related = sum(terms[t] for t in found if terms[t] < 1)
    return _focused_coverage(row, terms, direct + min(1.0, related))


def _focused_coverage(row, terms, score):
    # Prefer an implementation unless the query asks for the container itself.
    kind = row["kind"]
    if kind not in {"function", "method"} and kind not in terms:
        score *= 0.6
    # Long containers can collect unrelated matches from different methods.
    span = max(0, row["end"] - row["start"])
    return score / (1 + 0.2 * math.log1p(span / 30))


def _translated_priority(row, groups, covered, aliases, agreed):
    """Prefer a focused declaration when synonyms and translation disagree."""
    if row["kind"] not in {"function", "method"}:
        return 1
    parts = tuple(_terms(row["name"]))
    title = set(parts)
    owner = set(_terms((row["owner"] or "").rsplit(".", 1)[-1]))
    subject = title | owner
    # A common suffix in a type name (e.g. Handler) is weak on its own.
    if title & aliases and (
        (title <= aliases and title & agreed)
        or (owner & agreed and (owner <= aliases or title & owner & aliases))
    ):
        strength = min(2, sum(bool(g & subject) for g in covered))
        # A broad name needs all the other clues. Two named concepts
        # can identify a more specific helper with partial coverage.
        return 1 + strength if strength * len(covered) >= len(groups) else 1
    if len(covered) >= 3:
        # A compound name can end with the requested object. Rely on that
        # weaker clue only if translation confirms every query concept.
        if parts and parts[-1] in agreed and all(g & agreed for g in groups):
            return 2
        # The opening sentence often describes the purpose of a helper
        # whose name alone is ambiguous or was translated incorrectly.
        lead = set(_terms(row["summary"][:1024].partition(". ")[0]))
        clues = sum(bool(g & lead) for g in covered)
        if clues >= 3:
            return 1.5
    return 1


def _implementation_support(db, scored):
    """Require independent code matches before reinforcing translated clues."""
    ids = tuple(islice(scored, _TRANSLATION_WINDOW))
    if len(ids) < 2:
        return False
    marks = ",".join("?" for _ in ids)
    implementations = defaultdict(Counter)
    code = 0
    for repo, path, kind in db.execute(
        f"SELECT repo,path,kind FROM retrieval_docs WHERE id IN ({marks})", ids
    ):
        if source_type(path) == "code":
            code += 1
            if kind in {"function", "method"}:
                implementations[repo][path] += 1
    # Matches from unrelated projects cannot corroborate one another.
    # In a mixed set, a single file and its tests can also repeat the
    # same ambiguous vocabulary. Require support beyond that file.
    for files in implementations.values():
        hits = sum(files.values())
        if len(files) >= 2 and hits * 2 >= code:
            if code == len(ids) or max(files.values()) * 2 < hits:
                return True
    return False


def _concept_weight(score, row, covered, explicit, named, prefer_code):
    if explicit:
        score *= 1 + sum(g in covered for g in explicit) / len(explicit)
    if row["name"] in named:
        score *= 2
    if row["kind"] not in {"function", "method"} or row["start"] == row["end"]:
        score *= 0.7
    if prefer_code and source_type(row["path"]) == "tests":
        score *= 0.5
    return score


def _coverage_scores(scored, coverage, weight):
    peak = max(coverage.values(), default=0)
    if not peak:
        return {uid: score for uid, (score, _) in scored.items()}
    return {
        uid: (1 - weight) * score + weight * coverage[uid] / peak
        for uid, (score, _) in scored.items()
    }


def _description_candidates(
    db, query, terms, pool, groups, scored, matched, translated
):
    """Reward coverage of distinct clues before truncation and graph expansion."""
    marks = ",".join("?" for _ in scored)
    columns = "id,kind,start,end"
    if groups:
        # Coverage only needs the union of called names. Read one row per
        # symbol and keep word boundaries when tokenizing the names together.
        calls = "NULL"
        if _has_refs(db):
            calls = """(SELECT group_concat(r.name, ' ') FROM fc_refs r
                        WHERE r.src=d.id AND r.kind='calls')"""
        columns += f",name,path,{calls} AS calls"
        if translated:
            columns += ",summary,(SELECT owner FROM retrieval_scopes s WHERE s.id=d.id) AS owner"
            words = set(_terms(translated)) - _STOP
            aliases = set().union(*groups)
            extra, agreed = words - aliases, words & aliases
        explicit = [g for g in groups if any(terms.get(t) == 1 for t in g)]
        named = {name for owner, name in _mentioned_identifiers(query) if not owner}
        prefer_code = not _SUPPORTING_SOURCES.search(query[:8192])
        weight, reason = 0.75, "Russian description: concept coverage"
    else:
        weight, reason = 0.5, "description: word coverage"
    coverage, original = {}, {}
    for row in db.execute(
        f"SELECT {columns} FROM retrieval_docs d WHERE id IN ({marks})",
        tuple(scored),
    ):
        uid = row["id"]
        if groups:
            found = set(matched[uid])
            identifiers = set(_terms(row["name"] + " " + (row["calls"] or "")))
            covered = [g for g in groups if g & found]
            # A match in a declaration or called name is stronger than a path
            # match. Count a group once even if multiple synonyms matched.
            score = len(covered) * sum(
                max(terms[t] for t in group & found) * (1 + bool(group & identifiers))
                for group in covered
            )
            if translated:
                # The document cache is shared with plain E5. Keep its fill
                # order independent of the translated query's final ranking.
                original[uid] = _concept_weight(
                    score, row, covered, explicit, named, prefer_code
                )
                # Coverage scales quadratically. Use independent words from
                # the translation as a fallback without counting synonyms twice.
                count = len(extra & found)
                if count >= 2:
                    score = max(score, count**2)
                score *= _translated_priority(row, groups, covered, aliases, agreed)
                score = _focused_coverage(row, terms, score)
            score = _concept_weight(score, row, covered, explicit, named, prefer_code)
        else:
            score = _word_coverage(row, matched[uid], terms)
        coverage[uid] = score
    scores = _coverage_scores(scored, coverage, weight)
    order = sorted(scored, key=scores.get, reverse=True)[:pool]
    seeds = order
    if original:
        prior = _coverage_scores(scored, original, weight)
        seeds = sorted(scored, key=prior.get, reverse=True)[:pool]
    ranked = {}
    for uid in order:
        reasons = scored[uid][1]
        if coverage[uid]:
            reasons.append(reason)
        ranked[uid] = scores[uid], reasons
    return ranked, {u: matched[u] for u in order}, seeds


def _workflow_signals(db, records, topic):
    """Prefer a concrete action on the requested object over shared type suffixes."""
    actions = {"creat", "add", "insert", "save", "post", "send", "submit", "commit"}
    calls = _call_terms(db, records)
    scores = {}
    for uid, row in records.items():
        if source_type(row["path"]) != "code" or row["kind"] not in {
            "function",
            "method",
        }:
            continue
        if (
            row["path"].endswith((".swift", ".kt", ".kts"))
            and row["start"] == row["end"]
            and not any(delimiter in row["summary"] for delimiter in ("{", "="))
        ):
            continue
        name = set(_terms(row["name"]))
        identifiers = [name, *calls[uid]]
        if not any(t & topic and t & actions for t in identifiers):
            continue
        # A protocol signature has no outgoing calls. Prefer the implementation
        # and callers of the same operation, including independent entry points.
        score = 1 + bool(calls[uid]) + bool(name & actions)
        score += any(t & topic and t & {"creat", "save", "post"} for t in identifiers)
        scores[uid] = score
    return scores


def _translated_implementations(records, scored, missing, terms):
    """Prefer a specific implementation over the container E5 matched."""
    for uid, row in records.items():
        score, reasons = scored[uid]
        kind = row["kind"]
        if kind in {"function", "method"}:
            # A signature or its summary can recover a sense that was lost
            # in translation. Cap the contribution of alternative spellings.
            found = missing.keys() & set(_terms(row["summary"][:1024]))
            if found:
                scored[uid] = (
                    score + 0.3 * min(2, len(found)),
                    [*reasons, "technical terms in declaration"],
                )
        elif kind not in terms and kind in {
            "class",
            "struct",
            "interface",
            "protocol",
            "trait",
            "enum",
            "module",
        }:
            scored[uid] = (score * 0.5, [*reasons, "enclosing type or module"])


def _retrieve(
    db, query, terms, limit, repos, provider, notes, translated, *, hints, **options
):
    """Keep separate candidate pools for each side of a comparison."""
    intent, trace = options["intent"], options["trace"]
    if options.get("lexical_only"):
        provider = None
    elif not options.get("fast"):
        provider = _query_embeddings(db, provider)
    if intent == "compare" and repos and repos.roots and len(repos.roots) > 1:
        groups = []
        if trace is not None:
            trace["repositories"] = {}
        for root in repos.roots:
            part = replace(repos, roots=(root,))
            part_trace = {} if trace is not None else None
            local = _rank(
                db,
                query,
                terms,
                limit,
                part,
                provider,
                _notes(db, terms, part),
                translated,
                **{
                    **options,
                    "intent": "behavior",
                    "trace": part_trace,
                    "behavioral": False,
                    "refine_translation": False,
                },
            )
            groups.append(local)
            if trace is not None:
                trace["repositories"][root] = part_trace
        return [hit for group in zip_longest(*groups) for hit in group if hit][:limit]
    if len(hints) == 1 and intent != "compare":
        preferred = (
            replace(repos, roots=tuple(hints)) if repos else make_scope(repos=hints)
        )
        hits = _rank(
            db,
            query,
            terms,
            limit,
            preferred,
            provider,
            _notes(db, terms, preferred),
            translated,
            **options,
        )
        if hits:
            return hits
        # A textual hint may be wrong. Explicit filters still apply, and a
        # different repository must not be presented as the named one.
        if trace is not None:
            trace["fallback"] = True
        hits = _rank(
            db, query, terms, limit, repos, provider, notes, translated, **options
        )
        for hit in hits:
            hit["reasons"].append("outside preferred repository")
        return hits
    return _rank(db, query, terms, limit, repos, provider, notes, translated, **options)


_NON_DECLARATIONS = frozenset({"file", "section", "chunk"})


def _definition_terms(db, anchors, terms):
    """Return local matches for one declaration, or None to rank as usual."""
    if len(anchors) != 1:
        return None
    uid, _, reason = anchors[0]
    if reason != "exact identifier":
        return None
    row = db.execute("SELECT kind FROM retrieval_docs WHERE id=?", (uid,)).fetchone()
    if not row or row["kind"] in _NON_DECLARATIONS:
        return None
    if not terms:
        return {uid: []}
    marks = ",".join("?" for _ in terms)
    rows = db.execute(
        f"SELECT term FROM retrieval_terms WHERE id=? AND term IN ({marks}) ORDER BY term",
        (uid, *terms),
    )
    return {uid: [row["term"] for row in rows]}


def _rank(
    db,
    query,
    terms,
    limit,
    repos,
    provider,
    notes,
    translated="",
    *,
    mentioned=(),
    research_names=None,
    intent="auto",
    trace=None,
    refine_translation=True,
    fast=False,
    behavioral=False,
    lexical_only=False,
):
    prepare_postings(db)
    if intent in {"auto", "behavior", "compare"}:
        routes = http_matches(db, query, repos, limit)
        if routes is not None:
            if trace is not None:
                trace.update(strategy="http", candidates=len(routes))
            return routes
    behavior = intent in {"auto", "behavior"}
    topic = _creation_topic(query, terms) if behavior else set()
    if topic:
        terms = {**dict.fromkeys(("save", "post", "submit", "commit"), 0.35), **terms}
    scope, args = sql_scope(db, repos)
    identifier = query.strip().removesuffix("()").replace("::", ".")
    owner, _, name = identifier.rpartition(".")
    targets = [(owner, name)] if _CODE_NAME.fullmatch(identifier) else []
    if intent == "auto" and not targets and not topic and not mentioned:
        mentioned = _subject_member(query)
    identifiers = {(owner, name): "exact identifier"}
    for pair in mentioned:
        identifiers.setdefault(pair, "mentioned identifier")
    anchors = [
        (symbol_id, qualified, reason)
        for (owner, name), reason in identifiers.items()
        for symbol_id, qualified in _identifier_matches(db, owner, name, scope, args)
    ]
    direct = _definition_terms(db, anchors, terms) if fast and not notes else None
    if fast and not lexical_only:
        # Defer loading the model until ambiguity or a verified note
        # requires full ranking. A direct lookup must not populate vector caches.
        provider = _query_embeddings(db, provider) if direct is None else None
    rerank_dir = None if lexical_only else os.environ.get("GREPHOPPER_RERANK_DIR")
    groups = _description_groups(query, terms) if behavior else []
    literal = behavior and not groups and _literal_description(query, terms)
    translated_search = (
        bool(translated)
        and refine_translation
        and behavior
        # A Russian question can contain only English content words. Leave
        # its wider literal retrieval and shared cache priorities intact.
        and not literal
        and isinstance(provider, LocalE5)
        and not rerank_dir
        and not (targets or anchors or topic)
        and not (repos and repos.source)
        and not _SUPPORTING_SOURCES.search(query[:8192])
    )
    # Keep weak matches deep in either list from changing the graph seeds
    # when the caller asks for a few more results from the same translation.
    pool = (
        max(_TRANSLATION_WINDOW, limit)
        if translated_search
        else max(40, min(300, limit * 8))
    )
    description = bool(groups) or literal
    # Inspect more lexical hits before truncating a description. Different
    # spellings can compete for a single clue.
    width = max(pool, 300 if groups else 100) if description else pool
    if direct is None:
        scored, matched = _lexical(db, terms, repos, width)
    else:
        # Only the normal exact-identifier boost applies. Lexical scores would
        # require the peak across the entire scope, even for one declaration.
        scored, matched = {}, direct
    use_translation_clues = translated_search and _implementation_support(db, scored)
    seeds = scored
    if description and scored:
        scored, matched, seeds = _description_candidates(
            db,
            query,
            terms,
            pool,
            groups,
            scored,
            matched,
            translated if use_translation_clues else "",
        )
    lexical_ranks = (
        {uid: i for i, uid in enumerate(scored, 1)} if trace is not None else {}
    )
    if intent in {"definition", "usages", "tests"} and not targets:
        targets = list(_mentioned_identifiers(query))
    usages = (
        _references(db, targets, scope, args, pool)
        if intent in {"usages", "tests", "auto"}
        else {}
    )
    missing = {}
    if use_translation_clues:
        # Grouped queries already give extra weight to literal code terms.
        # In that case inferred aliases can drown out the user's own words.
        if not groups or not any(
            weight == 1 and term.isascii() for term, weight in terms.items()
        ):
            missing = _missing_terms(query, translated)
    if provider is not None:
        vector_text = translated
        if missing and groups:
            vector_text = _vector_translation(translated, missing, matched)
        vectors = _vector_scores(db, provider, query, seeds, repos, pool, vector_text)
        # Without a named target, a lexical outlier (e.g. an option setter)
        # can mask callers supported by both lists. Use equal reciprocal rank
        # fusion at the same peak scale, keeping ties and weak cosines intact.
        balance = (
            research_names is not None
            and scored
            and vectors
            and not anchors
            and not any(owner for owner, _ in mentioned)
            and (bool(mentioned) or _ambiguous_member(db, research_names, scope, args))
        )
        previous = None
        for position, (symbol_id, (score, reasons)) in enumerate(scored.items()):
            if score != previous:
                rank = position
                previous = score
            lexical = (
                1.1 / (1 + rank / 60)
                if balance
                else 0.55 * score + 0.65 / (1 + rank / 5)
            )
            scored[symbol_id] = (lexical, reasons)
        scale = (
            _translation_confidence(vectors)
            if use_translation_clues and scored and not balance
            else 1.0
        )
        previous = None
        for position, (symbol_id, similarity) in enumerate(vectors.items()):
            if similarity != previous:
                rank = position
                previous = similarity
            score, reasons = scored.get(symbol_id, (0.0, []))
            confidence = scale * min(1.0, similarity / 0.65)
            semantic = (
                confidence * 1.1 / (1 + rank / 60)
                if balance
                else confidence / (1 + rank / 5)
            )
            scored[symbol_id] = (
                score + semantic,
                [*reasons, "embedding: cosine similarity"],
            )
    for score, note in notes:
        for source in note["sources"][:20]:
            hits = db.execute(
                """SELECT id FROM retrieval_docs WHERE repo=? AND path=?
                   ORDER BY start, end-start DESC, id LIMIT 6""",
                (source["repo"], source["path"]),
            )
            for row in hits:
                value, reasons = scored.get(row["id"], (0, []))
                if not any(reason.startswith("note: ") for reason in reasons):
                    reason = f"note: {note['title'][:120]}"
                    scored[row["id"]] = (
                        value + min(0.52, score * 0.16),
                        [*reasons, reason],
                    )
    qualified_names = {}
    for symbol_id, qualified, reason in anchors:
        if qualified:
            qualified_names.setdefault(symbol_id, qualified)
        score, reasons = scored.get(symbol_id, (0.0, []))
        if reason not in reasons:
            scored[symbol_id] = (
                score + (3.0 if reason == "exact identifier" else 1.25),
                [*reasons, reason],
            )
    if intent == "definition":
        scored = {uid: scored[uid] for uid, _, _ in anchors}
    elif intent == "usages" or (intent == "tests" and usages):
        scored = {
            uid: (scored.get(uid, (0.0,))[0] + (2 if role == "call" else 1), [role])
            for uid, role in usages.items()
        }
    elif (
        repos is not None
        and intent == "auto"
        and targets
        and not anchors
        and not owner
        and _CAMEL.search(name)
    ):
        # A scoped lookup for a specific code name must not be satisfied by
        # unrelated fragments that only contain its individual components.
        scored = {
            uid: value
            for uid, value in scored.items()
            if uid in usages or _stem(name) in matched.get(uid, ())
        }
    else:
        _expand_graph(db, scored, repos)
    if trace is not None:
        trace.update(
            lexical=len(lexical_ranks), identifiers=len(anchors), candidates=len(scored)
        )
    ids = sorted(
        scored,
        key=lambda symbol_id: (
            "exact identifier" not in scored[symbol_id][1],
            -scored[symbol_id][0],
            symbol_id,
        ),
    )[:512]
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    records = {
        row["id"]: dict(row)
        for row in db.execute(
            f"SELECT {_COLUMNS} FROM retrieval_docs WHERE id IN ({placeholders})", ids
        )
    }
    for symbol_id, qualified in qualified_names.items():
        if symbol_id in records:
            records[symbol_id]["qualified_name"] = qualified
    declarations = {uid for uid, _, _ in anchors}
    prefer_code = (
        behavior
        and not targets
        and not (repos and repos.source)
        and len(query[:8192].split(None, 2)) == 3
        and not _SUPPORTING_SOURCES.search(query[:8192])
    )
    for uid, row in list(records.items()):
        if uid in declarations and row["kind"] not in _NON_DECLARATIONS:
            row["role"] = "declaration"
        elif intent == "definition":
            del records[uid]
        elif uid in usages:
            row["role"] = usages[uid]
        elif prefer_code and (category := source_type(row["path"])) != "code":
            score, reasons = scored[uid]
            # Test names often repeat the entire translated behavior.
            weight = 0.2 if translated_search and category == "tests" else 0.65
            scored[uid] = (
                score * weight,
                [*reasons, "supporting source: tests or docs"],
            )
    for row in db.execute(
        f"SELECT id,owner FROM retrieval_scopes WHERE id IN ({placeholders})", ids
    ):
        hit = records.get(row["id"])
        if hit:
            hit["qualified_name"] = row["owner"] + "." + hit["name"]
    if use_translation_clues:
        _translated_implementations(records, scored, missing, terms)
    if topic and records:
        signals = _workflow_signals(db, records, topic)
        for uid, boost in signals.items():
            score, reasons = scored[uid]
            records[uid]["role"] = "implementation"
            scored[uid] = (
                score + boost,
                [*reasons, "action and object in symbol or call"],
            )
        if signals:
            # A match solely on the action (or e.g. "Editor") is insufficient.
            records = {
                uid: row
                for uid, row in records.items()
                if uid in signals
                or uid in declarations
                or topic.intersection(matched.get(uid, ()))
            }
    if (
        records
        and rerank_dir
        and not isinstance(db, RevisionIndex)
        and not any("exact identifier" in scored[s][1] for s in records)
    ):
        from .vectors import local_reranker

        finalists = [s for s in ids if s in records][:24]
        passages = [_embedding_text(db, records[s]) for s in finalists]
        logits = local_reranker(rerank_dir).scores(query, passages)
        for rank, i in enumerate(
            sorted(range(len(logits)), key=lambda i: (-logits[i], i))
        ):
            uid = finalists[i]
            value, reasons = scored[uid]
            scored[uid] = (
                value + 1.15 / (1 + rank / 5),
                [*reasons, "reranked: local cross-encoder"],
            )
    reconsider = (
        behavioral
        and behavior
        and limit >= 5
        and not (topic or targets or anchors or rerank_dir)
        and len(query.split(None, 2)) == 3
        and not _SUPPORTING_SOURCES.search(query)
    )
    count = max(20, limit) if reconsider else limit
    output, chosen_paths = [], Counter()
    while records and len(output) < count:

        def diversity_key(symbol_id):
            row = records[symbol_id]
            repeats = chosen_paths[(row["repo"], row["path"])]
            return (
                "exact identifier" not in scored[symbol_id][1],
                symbol_id in declarations and row.get("role") != "declaration",
                -scored[symbol_id][0] / (1.0 + 0.05 * repeats),
                row["path"],
                row["start"],
                symbol_id,
            )

        selected = min(records, key=diversity_key)
        row = records.pop(selected)
        score, reasons = scored[selected]
        if trace is not None:
            row["lexical_rank"] = lexical_ranks.get(selected)
            row["previous_in_file"] = chosen_paths[(row["repo"], row["path"])]
        output.append(
            {
                **row,
                "score": round(score, 6),
                "reasons": reasons
                + (["local Russian-to-English expansion"] if translated else []),
                "matched_terms": matched.get(selected, []),
            }
        )
        chosen_paths[(row["repo"], row["path"])] += 1
    if reconsider:
        from .behavior import promote

        @lru_cache(maxsize=16)
        def lines(repo, path):
            return _source_lines(db, repo, path)

        promote(output, query, terms, _terms, lambda h: lines(h["repo"], h["path"]))
        return output[:limit]
    return output


def search(
    db: sqlite3.Connection,
    query: str,
    limit: int = 10,
    *,
    repos: Collection[str] | None = None,
    repo: str = "",
    language: str = "",
    path_glob: str = "",
    exclude_glob: str = "",
    source: str = "",
    intent: str = "auto",
    diagnostics: bool = False,
    fast: bool = False,
    behavioral: bool = False,
    lexical: bool = False,
    active_path: str = "",
    embeddings: EmbeddingProvider | None = None,
    _provenance: Callable[..., dict] | None = None,
) -> list[dict] | dict:
    """Return ranked symbols from the workspace snapshot and supporting graph edges.

    With fast=True, a single unambiguous definition can use only the exact
    identifier score. Request diagnostics to retain full ranking.
    """
    if not query.strip():
        raise ValueError("Query must not be empty")
    if not 1 <= limit <= 100:
        raise ValueError("Search limit must be in the range 1 through 100")
    repos, hints, intent, content = _request(
        db,
        query,
        repo,
        repos,
        language,
        path_glob,
        exclude_glob,
        source,
        intent,
        active_path=active_path,
    )
    terms, translated = _prepared_query(content, db=db, lexical=lexical)
    fast = (
        fast
        and intent == "definition"
        and limit == 1
        and not diagnostics
        and not hints
        and not translated
        and query.strip().isascii()
        and query.strip().isidentifier()
    )
    trace = dict(intent=intent, preferred_repos=hints) if diagnostics else None
    if trace is not None and active_path:
        trace["scope"] = list(repos.roots) if repos and repos.roots else "all"
    hits = _retrieve(
        db,
        content,
        terms,
        limit,
        repos,
        embeddings,
        _notes(db, terms, repos),
        translated,
        hints=hints,
        mentioned=_mentioned_identifiers(query) if intent == "definition" else (),
        intent=intent,
        trace=trace,
        fast=fast,
        behavioral=behavioral,
        lexical_only=lexical,
    )
    if _provenance is not None:
        for hit in hits:
            hit["provenance"] = _provenance(hit["repo"], hit["path"])
    if trace is not None:
        for i, hit in enumerate(hits, 1):
            hit["rank"] = i
        return dict(
            hits=hits, diagnostics=trace, limitations=retrieval_limitations(query, hits)
        )
    return hits


def _exact_match(hit):
    return "exact identifier" in hit.get("reasons", ()) or hit.get("role") == "http"


def retrieval_limitations(query: str, hits: list[dict]) -> list[str]:
    """Describe lexical coverage of candidates without treating rank as confidence."""
    if not hits:
        return ["No candidate matched the query."]
    if any(map(_exact_match, hits)):
        return []
    identifier = query.strip()
    if re.fullmatch(r"\w+(?:(?:\.|::)\w+)+(?:\(\))?", identifier):
        return ["No exact qualified identifier matched. Check the candidate owners."]
    if re.fullmatch(r"\w+(?:\(\))?", identifier) and (
        identifier.endswith("()") or "_" in identifier or _CAMEL.search(identifier)
    ):
        return ["No exact identifier matched. Check the candidate declaration."]
    groups = {}
    for word in _IDENTIFIER.findall(query[:8192]):
        if any(term not in _STOP for term in _terms(word)):
            groups.setdefault(word.casefold(), set(_query_terms(word)))
        if len(groups) >= 96:
            break
    if not groups:
        return ["No distinctive query terms. Verify candidate relevance in source."]

    def missing(hit):
        matched = set(hit.get("matched_terms", ()))
        return [word for word, terms in groups.items() if matched.isdisjoint(terms)]

    absent = min(map(missing, hits), key=len)
    if len(absent) == len(groups):
        return [
            "No lexical match for query terms or aliases. Verify candidates in source."
        ]
    if absent:
        words = ", ".join(word[:40] for word in absent[:4])
        return [
            f"Partial lexical match. The closest lexical candidate lacks terms or aliases for {words}."
        ]
    return []


def _tokens(result: dict) -> int:
    serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    # Conservative engineering estimate for mixed prose and code without a tokenizer.
    return (len(serialized.encode("utf-8")) + 2) // 3


def _estimate(result: dict, budget: int, envelope: dict | None) -> int:
    # Reserve enough digits to serialize the final estimate at this budget.
    response = {**result, "estimated_tokens": budget}
    if envelope is not None:
        response = dict(envelope, result=response)
    return _tokens(response)


def _compact_context(result: dict) -> dict:
    """Keep distinct file metadata in first-citation order, including Git state."""
    files = []
    evidence = []
    for excerpt in result["evidence"]:
        entry = excerpt.copy()
        info = {
            key: entry.pop(key)
            for key in ("repo", "path", "digest", "provenance")
            if key in entry
        }
        try:
            index = files.index(info)
        except ValueError:
            index = len(files)
            files.append(info)
        evidence.append({"file": index, **entry})
    return {**result, "files": files, "evidence": evidence}


def _uncovered(start, end, used):
    for lo, hi in sorted(used):
        if hi < start:
            continue
        if lo > end:
            break
        if lo > start:
            yield start, lo - 1
        start = max(start, hi + 1)
    if start <= end:
        yield start, end


def _branch_calls(lines, start, end, terms, path):
    """Locate decisions and matching method calls in brace-delimited code."""
    from .packing import _masked

    # The C-like mask does not understand Python comments or docstrings.
    if end - start > 1024 or not path.endswith((".swift", ".kt", ".kts", ".go", ".rs")):
        return {}, ()
    body = "\n".join(lines[start - 1 : end])
    if len(body) > 128_000:
        return {}, ()
    code = _masked(body, path)
    decisions = []
    calls = defaultdict(set)
    for number, line in enumerate(code.split("\n"), start):
        if re.search(r"\b(?:if|switch|when|match)\b", line):
            decisions.append(number)
        if not decisions:
            continue
        for name in re.findall(r"\.\s*(\w+)\s*\(", line):
            # One compound identifier cannot count as two separate actions.
            for term in _terms(name):
                if term in terms:
                    calls[number].add(term)
                    break
    return calls, decisions


def _windows(lines, start, end, terms, used, focus=None, diverse=False, calls=None):
    # A class and one of its methods may overlap. Spend the remaining budget
    # on contiguous, previously unseen lines and keep the original coordinates.
    for lo, hi in _uncovered(start, end, used):
        prefix = [0.0]
        occurrences = defaultdict(list)
        for offset, line in enumerate(lines[lo - 1 : hi]):
            words = set(_terms(line))
            score = sum(terms.get(word, 0) for word in words)
            if focus:
                for literal in set(focus.findall(line)):
                    occurrences[literal].append(offset)
            elif diverse:
                for term in words & terms.keys():
                    occurrences[term].append(offset)
            elif calls:
                for term in calls.get(lo + offset, ()):
                    occurrences[term].append(offset)
            prefix.append(prefix[-1] + score)
        yield lo, hi, prefix, occurrences.values()


def _implementation_start(lines, hit, *, ignore_stubs=False):
    import textwrap

    if hit["kind"] not in {"function", "method"} or not hit["path"].endswith(".py"):
        return None
    start = hit["start"]
    source = "\n".join(lines[start - 1 : hit["end"]])
    try:
        nodes = ast.parse(textwrap.dedent(source)).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    if nodes and isinstance(nodes[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        node = nodes[0]
        if len(node.body) > 1 and ast.get_docstring(node, clean=False) is not None:
            statement = node.body[1]
            if (
                ignore_stubs
                and len(node.body) == 2
                and (
                    isinstance(statement, ast.Pass)
                    or isinstance(statement, ast.Expr)
                    and isinstance(statement.value, ast.Constant)
                    and statement.value.value is Ellipsis
                )
            ):
                return None
            return start + statement.lineno - 1
    return None


def _source_excerpt(
    lines, windows, size, implementation=None, prefer_boundary=False, decisions=()
):
    def candidates():
        for lo, hi, prefix, occurrences in windows:
            length = min(size, hi - lo + 1)
            for offset in range(hi - lo + 2 - length):
                stop = offset + length
                first = offset
                if decisions:
                    # The condition and both calls must be visible together.
                    pos = bisect_left(decisions, lo + offset)
                    first = decisions[pos] - lo if pos < len(decisions) else stop
                coverage = sum(
                    bisect_left(positions, first) < bisect_left(positions, stop)
                    for positions in occurrences
                )
                if decisions and coverage < 2:
                    coverage = 0
                # Award one relevance point for finishing a block after a match.
                last = lo + stop - 1
                boundary = (
                    (prefer_boundary or bool(decisions))
                    and coverage > 0
                    and (last == hi or not lines[last].strip())
                )
                # Keep the implementation and use spare lines for leading docs.
                body = (
                    0
                    if implementation is None
                    else min(length, max(0, lo + stop - implementation))
                )
                yield (
                    body,
                    coverage,
                    bool(decisions) and boundary,
                    prefix[stop] - prefix[offset] + int(boundary),
                    length,
                    -(lo + offset),
                )

    *_, length, negative_start = max(candidates())
    first = -negative_start
    return list(enumerate(lines[first - 1 : first - 1 + length], start=first))


def _fit_excerpt(result, evidence, budget, terms, context_fits, source_fits=None):
    def fits():
        return context_fits(result, budget) and (
            source_fits is None or source_fits(result["evidence"][-1])
        )

    result["evidence"].append(evidence)
    if fits():
        return True
    result["evidence"].pop()
    if evidence["start"] != evidence["end"]:
        return False
    line = evidence["text"]
    if len(line) < 150:
        return False
    first_hit = next(
        (
            word.start()
            for word in _IDENTIFIER.finditer(line)
            if terms.keys() & set(_terms(word.group()))
        ),
        0,
    )
    for width in (256, 128, 64):
        start = min(max(0, first_hit - width // 3), max(0, len(line) - width))
        end = min(start + width, len(line))
        shortened = {
            **evidence,
            "text": line[start:end],
            "column_start": start + 1,
            "column_end": end,
        }
        if "truncated" in evidence:
            shortened["truncated"] = True
        result["evidence"].append(shortened)
        if fits():
            return True
        result["evidence"].pop()
    return False


def _is_test(hit: dict) -> bool:
    return (
        any(term in {"test", "spec"} for term in _terms(hit["path"]))
        or "test" in hit["kind"].casefold()
    )


def _source_anchor(hit):
    reasons = hit["reasons"]
    return (
        hit["kind"] not in {"class", "file", "section", "chunk"}
        and not _is_test(hit)
        and any(
            reason in reasons for reason in ("exact identifier", "mentioned identifier")
        )
    )


def _research_order(ranked):
    def supplementary(hit):
        return (
            hit["kind"] in {"chunk", "file", "section"}
            or _is_test(hit)
            or not {"doc", "docs", "example", "sample", "tutorial"}.isdisjoint(
                _terms(hit["path"])
            )
        )

    if not any(_source_anchor(hit) and not supplementary(hit) for hit in ranked):
        return sorted(
            ranked,
            key=lambda hit: -hit["score"] * (0.55 if supplementary(hit) else 1.0),
        )

    def priority(hit):
        reasons = hit["reasons"]
        supporting = supplementary(hit)
        return (
            "exact identifier" not in reasons,
            "mentioned identifier" not in reasons or supporting,
            not hit["matched_terms"],
            -hit["score"] * (0.60 if supporting else 1.0),
        )

    return sorted(ranked, key=priority)


def _behavior_order(ranked):
    """Prefer implementations with several clues when no declaration was named."""

    def supporting(hit):
        return (
            _is_test(hit)
            or hit["path"].endswith((".d.ts", ".pyi"))
            or hit["name"].startswith("test_")
            or hit["kind"] in {"chunk", "section", "file"}
        )

    if any(
        "exact identifier" in hit["reasons"]
        or (_source_anchor(hit) and not supporting(hit))
        for hit in ranked
    ):
        return ranked

    def relevance(hit):
        # A name alone can dominate both retrieval channels. Bound the
        # coverage bonus so a long file cannot win by term count alone.
        score = hit["score"] * (1 + 0.16 * min(8, len(hit["matched_terms"])))
        if supporting(hit):
            # A one-line stub is weak evidence. Short production functions,
            # on the other hand, often contain the entire answer.
            score *= 0.045 if hit["end"] - hit["start"] < 2 else 0.1
        if hit["kind"] in {"class", "interface"}:
            score *= 0.62
        return score

    return sorted(ranked, key=relevance, reverse=True)


def _include_delegate_check(db, ranked, repos=None):
    """Keep the one direct implementation of a short named wrapper in view."""
    if not ranked or not _source_anchor(ranked[0]):
        return
    root = ranked[0]
    if root["end"] - root["start"] >= 16 or any(
        _source_anchor(hit) for hit in ranked[1:]
    ):
        return
    parent = root
    boundary, extra = sql_scope(db, repos)
    for depth in (1, 2):
        # A second hop is useful for a compact leaf check, not an arbitrary
        # branch of the call graph. Do not guess between multiple candidates.
        local_leaf = (
            ""
            if depth == 1
            else """
            AND d.path=? AND d.end-d.start<16
            AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.src=d.id AND lower(e.kind)='calls')
        """
        )
        args = (parent["id"], root["repo"])
        if depth == 2:
            args += (parent["path"],)
        targets = db.execute(
            f"""SELECT {_COLUMNS} FROM retrieval_docs d
                WHERE d.id IN (SELECT dst FROM edges WHERE src=?
                               AND lower(kind)='calls' AND confidence>=0.6)
                AND d.repo=? AND d.kind IN ('function','method')
                {local_leaf} {boundary} LIMIT 2""",
            (*args, *extra),
        ).fetchall()
        if len(targets) != 1:
            break
        target = targets[0]
        if _is_test(target) or any(t["id"] == target["id"] for t in ranked[:depth]):
            break
        hit = next((h for h in ranked if h["id"] == target["id"]), None)
        # Leave an already prominent direct call in its original position.
        if depth == 1 and hit in ranked[2:5]:
            break
        if hit:
            ranked.remove(hit)
        else:
            hit = {
                **target,
                "score": 0.0,
                "matched_terms": [],
                "reasons": ["graph: calls"],
            }
        ranked.insert(depth, hit)
        del ranked[32:]
        parent = hit


def _cited_excerpt(hit, digest, snippet):
    return {
        "repo": hit["repo"],
        "path": hit["path"],
        "start": snippet[0][0],
        "end": snippet[-1][0],
        "digest": digest,
        "symbol": hit["name"],
        **(
            {"qualified_name": hit["qualified_name"]} if "qualified_name" in hit else {}
        ),
        "kind": hit["kind"],
        "text": "\n".join(line for _, line in snippet),
        "reasons": hit["reasons"],
    }


def _citation_details(hit, complete):
    details = dict(
        symbol_id=hit["id"],
        rank=hit.get("rank"),
        lexical_rank=hit.get("lexical_rank"),
        score=hit["score"],
        truncated=not complete,
    )
    if "role" in hit:
        details["role"] = hit["role"]
    return details


def _reserve_named_sources(db, ranked, budget, source_cost):
    """Reserve room for small definitions explicitly named alongside the first one."""
    reserved = {}
    seen = {ranked[0].get("qualified_name", ranked[0]["name"])}
    for hit in ranked[1:]:
        if not _source_anchor(hit):
            continue
        name = hit.get("qualified_name", hit["name"])
        if name in seen:
            continue
        path = hit["repo"], hit["path"]
        row = db.execute(
            "SELECT digest, body FROM files WHERE repo=? AND path=?", path
        ).fetchone()
        if row is None:
            continue
        lines = physical_lines(row["body"])
        start, end = hit["start"], hit["end"]
        if not 1 <= start <= end <= len(lines) or end - start >= 16:
            continue
        snippet = list(enumerate(lines[start - 1 : end], start=start))
        excerpt = _cited_excerpt(hit, row["digest"], snippet)
        if source_cost is not None:
            excerpt["symbol_id"] = hit["id"]
        tokens = _tokens(excerpt) + 1
        source_bytes = source_cost(excerpt) if source_cost is not None else 0
        if tokens <= budget // 5 and source_bytes <= budget // 3:
            reserved[hit["id"]] = (tokens, source_bytes)
            seen.add(name)
            if len(reserved) == 2:
                break
    return reserved


def _line_budget(hit, source_cost, allowance):
    # Charge the longest possible line number. Each complete line, including
    # the last, then costs its UTF-8 length plus one byte.
    return allowance - source_cost({**hit, "start": hit["end"], "text": ""}) + 1


def _branch_excerpt(lines, hit, terms, room, required=None, *, tokenize=None):
    from .packing import window

    start, end = hit["start"], hit["end"]
    if not 1 <= start <= end <= len(lines) or end - start > 1024 or room < 1:
        return None
    if sum(len(s.encode()) + 1 for s in lines[start - 1 : end]) <= room:
        return list(enumerate(lines[start - 1 : end], start))
    start = _implementation_start(lines, hit, ignore_stubs=True) or start
    return window(
        lines,
        start,
        end,
        room,
        terms,
        tokenize or _terms,
        path=hit["path"],
        required=required,
        avoid_continuation=tokenize is not None,
    )


def _links(db, ranked, *, rerank, named, leading_only=False):
    from .packing import UNIQUE_CALLEES

    eligible = [
        h
        for h in ranked[: 32 if rerank else 10]
        if h["kind"] in {"function", "method", "class"}
        and not _is_test(h)
        and not h["path"].endswith((".d.ts", ".pyi"))
    ]
    if (
        len(eligible) < 2
        or (leading_only or not rerank)
        and eligible[0] is not ranked[0]
    ):
        return
    callers = eligible if rerank and not leading_only else eligible[:1]
    if named:
        # A class or test can also be explicitly requested. It must not be
        # displaced by two lower-ranked functions.
        if named != [ranked[0]] or eligible[0] is not ranked[0]:
            return
        callers = eligible[:1]
    for caller in callers:
        if caller["kind"] == "class" or (
            not _source_anchor(caller)
            and not caller.get("qualified_name")
            and any(
                h is not caller
                and h["name"] == caller["name"]
                and (
                    not rerank
                    or len(h["matched_terms"]) >= len(caller["matched_terms"])
                )
                for h in eligible
            )
        ):
            continue
        targets = {
            row[0] for row in db.execute(UNIQUE_CALLEES, (caller["id"], caller["repo"]))
        }
        for target in eligible:
            if (
                target["id"] not in targets
                or target["repo"] != caller["repo"]
                or target["name"] == caller["name"]
            ):
                continue
            if (
                target["path"] == caller["path"]
                and target["start"] <= caller["end"]
                and caller["start"] <= target["end"]
            ):
                continue
            if min(h["end"] - h["start"] for h in (caller, target)) >= 32:
                continue
            yield caller, target


def _joint_sources(
    db,
    ranked,
    terms,
    source_cost,
    budget,
    read,
    *,
    question=None,
    accept=None,
    leading_only=False,
):
    """Select a complete direct call without changing the research ranking."""
    from . import pair_rank
    from .packing import call_site

    rerank = question is not None
    named = []
    if rerank:
        terms, tokenize = pair_rank.features(question, terms, _terms)
        identifiers = {
            part
            for m in _CODE_NAME.finditer(question[:8192])
            for part in re.split(r"\.|::", m[1])
        }
        named = [
            h
            for i, h in enumerate(ranked)
            if (
                i == 0
                and (
                    "exact identifier" in h["reasons"]
                    or "mentioned identifier" in h["reasons"]
                    or h["name"] in identifiers
                )
            )
            or (_source_anchor(h) and not h["path"].endswith((".d.ts", ".pyi")))
        ]
    else:
        tokenize = None
    ranks = {h["id"]: i for i, h in enumerate(ranked, 1)}
    sites = {}
    best = []
    top = 0.0
    for pos, (caller, target) in enumerate(
        _links(db, ranked, rerank=rerank, named=named, leading_only=leading_only)
    ):
        if rerank and pos >= 32:
            break
        pair = caller, target
        if (
            rerank
            and ranked[0] not in pair
            and ranked[0]["kind"] in {"class", "function", "method"}
            and ranked[0]["end"] - ranked[0]["start"] >= 32
            and not _is_test(ranked[0])
        ):
            continue
        source, destination = read(caller), read(target)
        if not source or not destination:
            continue
        (digest_a, a), (digest_b, b) = source, destination
        if not 1 <= target["start"] <= target["end"] <= len(b):
            continue
        site = call_site(
            a,
            caller,
            target["name"],
            cache=sites,
            together=rerank,
            declaration=b[target["start"] - 1] if rerank else None,
        )
        # A long run of separate calls usually spans unrelated branches.
        if not site or (rerank and site[1] - site[0] >= 16):
            continue
        free = budget + sum(_line_budget(h, source_cost, 0) for h in pair)
        # Start evenly and transfer unused room from the shorter side.
        sizes = [
            sum(len(s.encode()) + 1 for s in lines[h["start"] - 1 : h["end"]])
            for h, lines in zip(pair, (a, b), strict=True)
        ]
        share = min(sizes[0], max(free // 2, free - sizes[1]))
        call = _branch_excerpt(a, caller, terms, share, site, tokenize=tokenize)
        result = _branch_excerpt(b, target, terms, free - share, tokenize=tokenize)
        if call and (_source_anchor(caller) or named):
            # Keep early guards as well as late results of a named caller.
            first = (
                _implementation_start(a, caller, ignore_stubs=True) or caller["start"]
            )
            if (call[0][0] > first or call[-1][0] < caller["end"]) and sum(
                len(s.encode()) + 1 for s in a[first - 1 : caller["end"]]
            ) <= _line_budget(caller, source_cost, budget):
                continue
        if not call or not result:
            continue
        if leading_only:
            if target["kind"] not in {"function", "method"}:
                continue
            if not named:
                # With no named caller, a graph edge alone is weak evidence.
                # A short caller already fits the normal excerpt. Spend its
                # neighbour's space only if the latter adds a question clue.
                calling = (
                    set(tokenize("\n".join(line for _, line in call))) & terms.keys()
                )
                called = (
                    set(tokenize("\n".join(line for _, line in result))) & terms.keys()
                )
                if (
                    not called
                    or len(calling | called) < 3
                    or (len(call) <= 48 and called <= calling)
                ):
                    continue
        pieces = [
            {**_cited_excerpt(caller, digest_a, call), "symbol_id": caller["id"]},
            {**_cited_excerpt(target, digest_b, result), "symbol_id": target["id"]},
        ]
        if not rerank:
            return pieces
        if call[0][0] == caller["start"] and call[-1][0] == caller["end"]:
            documented = _documented_excerpt(a, caller, terms, [])
            if documented:
                extended = [
                    {
                        **_cited_excerpt(caller, digest_a, documented),
                        "symbol_id": caller["id"],
                    },
                    pieces[1],
                ]
                if accept and accept(extended):
                    pieces = extended
        if accept and not accept(pieces):
            continue
        score = pair_rank.score(pieces, ranks, terms, tokenize)
        if score > top:
            top, best = score, pieces
    return best


def _documented_excerpt(lines, hit, terms, used, *, supported=False):
    """Try a short declaration with its adjacent comments and enclosing header."""
    start, end = hit["start"], hit["end"]
    if hit["kind"] not in {"function", "method", "property"} or not (
        1 <= start <= end <= len(lines) and end - start < 48
    ):
        return None
    first = start
    while first > 1 and lines[first - 2].lstrip().startswith("//"):
        first -= 1
        if start - first > 48:
            return None
    if first > 1 and re.match(
        r"\s*(?:pub\s+)?(?:impl|trait|class|interface|struct)\b.*\{\s*$",
        lines[first - 2],
    ):
        first -= 1
    if first == start or any(lo <= end and first <= hi for lo, hi in used):
        return None
    if start - first > 2 and not supported and not _source_anchor(hit):
        # Spend space on longer comments only when they add query coverage.
        extra = set(_terms("\n".join(lines[first - 1 : start - 1])))
        body = set(_terms("\n".join(lines[start - 1 : end])))
        if len((extra - body) & terms.keys()) < 2:
            return None
    return list(enumerate(lines[first - 1 : end], start=first))


_DEFAULT_BUDGET = 3000


def _adaptive_budget(query: str, intent: str) -> int:
    """Reserve more space for descriptions and cross-repository comparisons."""
    from .routes import METHODS

    if intent == "compare":
        return 4500
    text = query.strip()[:8192]
    if intent == "definition" or _CODE_NAME.fullmatch(text):
        return _DEFAULT_BUDGET
    parts = text.split()
    if len(parts) == 2 and parts[0].upper() in METHODS and "/" in parts[1]:
        return _DEFAULT_BUDGET
    # Plain names such as "peek" lack the case and separators of code names.
    # Calls, explicit function labels and questions about their return value
    # still identify the subject without running a model.
    if _mentioned_identifiers(text) or re.search(
        r"\b[A-Za-z_]\w*\(|"
        r"\b(?:function|method|функци[яию]|метод[аеу]?|как|верн[её]т|возвращает|даст)\s+[A-Za-z_]\w*\b|"
        r"\b(?:what|how) does [A-Za-z_]\w* (?:return|do|work)\b",
        text,
        re.I,
    ):
        return _DEFAULT_BUDGET
    return 4500


def context(
    db: sqlite3.Connection,
    query: str,
    budget: int | None = None,
    mode: str = "explain",
    *,
    repos: Collection[str] | None = None,
    repo: str = "",
    language: str = "",
    path_glob: str = "",
    exclude_glob: str = "",
    source: str = "",
    intent: str = "auto",
    diagnostics: bool = False,
    compact: bool = False,
    adaptive: bool = False,
    embeddings: EmbeddingProvider | None = None,
    _provenance: Callable[..., dict] | None = None,
    _source_cost: Callable[[dict], int] | None = None,
    _already_seen: Callable[[dict], bool] | None = None,
    _envelope: dict | None = None,
    active_path: str = "",
    behavioral: bool = False,
    assess: bool = False,
    lexical: bool = False,
) -> dict:
    """Return exact indexed excerpts and current verified notes within a token estimate."""
    if not query.strip():
        raise ValueError("Query must not be empty")
    if budget is not None and not 1 <= budget <= 100000:
        raise ValueError("Context budget must be in the range 1 through 100000")
    if mode not in _MODES:
        raise ValueError("Unknown context mode. Choose " + ", ".join(sorted(_MODES)))
    repos, hints, intent, content = _request(
        db,
        query,
        repo,
        repos,
        language,
        path_glob,
        exclude_glob,
        source,
        intent,
        active_path=active_path,
    )
    if budget is None:
        budget = _adaptive_budget(content, intent) if adaptive else _DEFAULT_BUDGET

    def context_fits(candidate, limit=budget):
        # Keep full excerpts for source checks, but charge exactly the format
        # sent to the client, including file references and revision metadata.
        response = _compact_context(candidate) if compact else candidate
        return _estimate(response, limit, _envelope) <= limit

    terms, translated = _prepared_query(content, db=db, lexical=lexical)
    notes = _notes(db, terms, repos)
    result = {
        "query": query[:2000],
        "mode": mode,
        "budget": budget,
        "estimated_tokens": 0,
        "evidence": [],
        "notes": [],
        "limitations": [],
    }
    # Keep a structured bounded response even for tiny budgets.
    if not context_fits(result):
        minimum = _estimate({}, budget, _envelope)
        if minimum > budget:
            if _envelope is not None:
                raise ValueError("Increase budget to include the Git revision metadata")
            raise ValueError("Context budget is too small to encode a response")
        return {"estimated_tokens": minimum}

    if assess:
        # Share space with the lexical caveat below. Most questions have
        # no specific warning and should keep their original excerpts.
        result["assessment"] = {"status": "unverified"}
        if not context_fits(result):
            result.pop("assessment")
    if translated and context_fits({**result, "query_translation": translated}):
        result["query_translation"] = translated
    mentioned = (
        _mentioned_identifiers(query)
        if mode == "research" or intent == "definition"
        else {}
    )
    source_names = (
        {match[1] for match in _CODE_NAME.finditer(query[:8192])}
        if mode == "research" and _source_cost is not None
        else set()
    )
    focus = None
    if mode == "research":
        literals = dict.fromkeys(
            [
                *(name for _, name in mentioned),
                *re.findall(r"(?<!\w)\d+(?!\w)", query[:8192]),
            ]
        )
        if literals:
            focus = re.compile(
                r"(?<!\w)(?:" + "|".join(map(re.escape, literals)) + r")(?!\w)"
            )
    trace = dict(intent=intent, preferred_repos=hints) if diagnostics else None
    if trace is not None and active_path:
        trace["scope"] = list(repos.roots) if repos and repos.roots else "all"
    ranked = _retrieve(
        db,
        content,
        terms,
        32,
        repos,
        embeddings,
        notes,
        translated,
        hints=hints,
        mentioned=mentioned,
        intent=intent,
        trace=trace,
        refine_translation=mode == "explain",
        behavioral=behavioral,
        lexical_only=lexical,
        research_names=source_names
        if mode == "research" and _source_cost is not None
        else None,
    )
    if hints and intent != "compare":
        notes = [
            pair
            for pair in notes
            if all(ref["repo"] in hints for ref in pair[1]["sources"])
        ]
    if trace is not None and context_fits({**result, "diagnostics": trace}):
        result["diagnostics"] = trace
    if "diagnostics" in result:
        for rank, hit in enumerate(ranked, 1):
            hit["rank"] = rank
    if mode == "explain" and intent in {"auto", "behavior", "compare"}:
        # Stop once the actual operation has been shown. A long enclosing
        # class, a protocol stub or a test factory adds little to this answer.
        focused = {h["repo"] for h in ranked if h.get("role") == "implementation"}
        if focused and not _SUPPORTING_SOURCES.search(query):
            ranked = [
                h
                for h in ranked
                if h["repo"] not in focused or h.get("role") == "implementation"
            ]
    guided = mode == "research" and any(_source_anchor(hit) for hit in ranked)
    if mode == "research":
        ranked = _research_order(ranked)
        if _source_cost is not None:
            if os.getenv("GREPHOPPER_BEHAVIOR") == "1" and re.search(
                "[а-яё]", query, re.I
            ):
                ranked = _behavior_order(ranked)
            _include_delegate_check(db, ranked, repos)
    if not guided:
        focus = None
    if mode in {"impact", "implementation", "review", "refactor"}:
        base_order = {hit["id"]: rank for rank, hit in enumerate(ranked)}
        ranked.sort(
            key=lambda hit: (
                "exact identifier" not in hit["reasons"],
                base_order[hit["id"]] - (2 if _is_test(hit) else 0),
            )
        )
    # An exact first match needs no lexical caveat. Reserving space for one
    # can displace the very declaration or HTTP pair that makes it unnecessary.
    reserve = [" " * (80 if "assessment" in result else 120)]
    needs_caveat = intent == "compare" or not ranked or not _exact_match(ranked[0])
    if needs_caveat and context_fits({**result, "limitations": reserve}):
        result["limitations"] = reserve
    reserved = (
        _reserve_named_sources(db, ranked, budget, _source_cost)
        if mode == "research"
        and budget >= 900
        and len(mentioned) > 1
        and ranked
        and _source_anchor(ranked[0])
        else {}
    )
    # Optional comments must wait while a later named source has no reservation.
    unreserved = (
        {hit["id"] for hit in ranked if _source_anchor(hit)} - reserved.keys()
        if mode == "research" and _source_cost is not None
        else set()
    )
    pending_named = (
        {
            hit["id"]
            for hit in ranked
            if hit["name"] in source_names
            or "mentioned identifier" in hit["reasons"]
            or "exact identifier" in hit["reasons"]
        }
        - reserved.keys()
        if mode == "research" and _source_cost is not None
        else set()
    )
    visible = []
    cache = {}
    ranges = defaultdict(list)
    remaining_source = budget

    def read(hit):
        key = hit["repo"], hit["path"]
        if key not in cache:
            row = db.execute(
                "SELECT digest, body FROM files WHERE repo=? AND path=?", key
            ).fetchone()
            cache[key] = (row["digest"], physical_lines(row["body"])) if row else None
        return cache[key]

    explain_behavior = (
        behavioral
        and mode == "explain"
        and intent in {"auto", "behavior"}
        and bool(ranked)
        and ranked[0].get("role") != "http"
        and not _SUPPORTING_SOURCES.search(query)
    )
    explain_pair = explain_behavior and len(ranked) >= 2
    rank_pairs = explain_pair or os.getenv("GREPHOPPER_PAIR_RANK") == "1"
    joint = (
        mode == "research"
        and _source_cost is not None
        and (rank_pairs or os.getenv("GREPHOPPER_JOINT_PACK") == "1")
    )
    paired = set()
    if (
        (joint or explain_pair)
        and not reserved
        and not notes
        and sum(
            _source_anchor(h) and not h["path"].endswith((".d.ts", ".pyi"))
            for h in ranked
        )
        <= 1
    ):
        by_id = {h["id"]: h for h in ranked}

        def render(pieces):
            if not explain_pair:
                return pieces
            citations = []
            for entry in pieces:
                item = entry.copy()
                hit = by_id[item.pop("symbol_id")]
                if _provenance is not None:
                    item["provenance"] = _provenance(
                        item["repo"], item["path"], item["digest"]
                    )
                if "diagnostics" in result:
                    complete = (
                        item["start"] <= hit["start"] and item["end"] >= hit["end"]
                    )
                    item.update(_citation_details(hit, complete))
                citations.append(item)
            return citations

        def acceptable(pieces):
            if explain_pair:
                return context_fits({**result, "evidence": render(pieces)})
            return (
                sum(map(_source_cost, pieces)) <= budget
                and context_fits({**result, "evidence": pieces})
                and not (_already_seen and any(map(_already_seen, pieces)))
            )

        options = dict(question=query, accept=acceptable) if rank_pairs else {}
        cost, room = _source_cost, budget
        if explain_pair:
            # The branch selector works in bytes. Charge the real JSON envelope
            # again in acceptable(), including file sharing and diagnostics.
            room = 3 * (budget - _estimate(result, budget, _envelope))

            def cost(item):
                return len((item["text"] + item["repo"] + item["path"]).encode()) + 240

        pair = _joint_sources(
            db, ranked, terms, cost, room, read, leading_only=explain_pair, **options
        )
        # Commit both pieces or neither, including on a follow-up round.
        if pair and (rank_pairs or acceptable(pair)):
            paired = {e["symbol_id"] for e in pair}
            result["evidence"].extend(render(pair))
            if joint:
                remaining_source -= sum(map(_source_cost, pair))
            for entry in pair:
                hit = by_id[entry["symbol_id"]]
                ranges[hit["repo"], hit["path"]].append((entry["start"], entry["end"]))
                visible.append(
                    {
                        **hit,
                        "matched_terms": set(_terms(entry["text"])).intersection(terms),
                    }
                )

    ordered = ranked
    if (
        explain_pair
        and not paired
        and not notes
        and not any(
            _source_anchor(h) or _exact_match(h) or h.get("role") for h in ranked
        )
    ):
        from .behavior import with_alternate

        ordered = with_alternate(db, ranked, terms, _terms, read, result["evidence"])

    for hit in ordered:
        unreserved.discard(hit["id"])
        pending_named.discard(hit["id"])
        if hit["id"] in paired:
            continue
        is_reserved = reserved.pop(hit["id"], None) is not None
        allowance = budget - sum(tokens for tokens, _ in reserved.values())
        source_allowance = remaining_source - sum(size for _, size in reserved.values())

        def source_fits(excerpt, source_allowance=source_allowance):
            return _source_cost(excerpt) <= source_allowance and (
                _already_seen is None or not _already_seen(excerpt)
            )

        key = hit["repo"], hit["path"]
        if not read(hit):
            continue
        file_digest, lines = cache[key]
        start, end = max(1, hit["start"]), min(len(lines), hit["end"])
        if start > end:
            continue
        if guided and start > 1 and not lines[start - 2].strip():
            start = max(1, start - 2)
        if any(
            start >= previous_start and end <= previous_end
            for previous_start, previous_end in ranges[key]
        ):
            continue
        # Repeated boilerplate in a large class can drown out a method that
        # matches more distinct query terms. Explicit identifiers still win.
        diverse = mode == "research" and hit["kind"] == "class" and focus is None
        capacity = max(
            1, min(32 if guided and _source_anchor(hit) else 48, budget // 60)
        )
        # A long declaration can repeat the subject throughout its fields.
        # For behavior questions prefer distinct calls near a decision.
        calls, decisions = None, ()
        if (
            mode == "explain"
            and intent in {"auto", "behavior", "compare"}
            and hit["kind"] in {"class", "method", "function"}
            and not _exact_match(hit)
            and end - start >= capacity
        ):
            calls, decisions = _branch_calls(lines, start, end, terms, hit["path"])
        windows = list(
            _windows(lines, start, end, terms, ranges[key], focus, diverse, calls)
        )
        if not windows:
            continue
        implementation = None
        if mode == "research" and (
            _source_anchor(hit) or hit["name"] in source_names and not _is_test(hit)
        ):
            implementation = _implementation_start(
                lines, hit, ignore_stubs=_source_cost is not None
            )
        excerpts = (
            _source_excerpt(lines, windows, size, implementation, diverse, decisions)
            for size in dict.fromkeys((capacity, capacity // 2, capacity // 4, 1))
            if size > 0
        )
        # A function can fit the budget even when the normal window would
        # cut off its last branch. Leave room for competing candidates.
        try_whole = (
            (
                guided
                and _source_cost is not None
                or explain_behavior
                and not _exact_match(hit)
            )
            and not pending_named
            and implementation is None
            and hit["kind"] in {"function", "method"}
            and capacity < end - hit["start"] + 1 <= 2 * capacity
        )
        if (
            try_whole
            and explain_behavior
            and len(ranked) > 1
            and not _source_anchor(hit)
        ):
            # Only spend the extra allowance on unnamed bodies. This also
            # keeps window selection independent of the citation format.
            extra = budget - _DEFAULT_BUDGET
            try_whole = (
                extra > 0
                and _tokens({"text": "\n".join(lines[start - 1 : end])}) <= extra
            )
        if (is_reserved or try_whole) and any(
            lo <= hit["start"] <= end <= hi for lo, hi, _, _ in windows
        ):
            first = hit["start"]
            complete = list(enumerate(lines[first - 1 : end], start=first))
            excerpts = chain((complete,), excerpts)
        if mode == "research" and _source_cost is not None and not unreserved:
            documented = _documented_excerpt(lines, hit, terms, ranges[key])
            if documented:
                excerpts = chain((documented,), excerpts)
            if (
                implementation is not None
                and not pending_named
                and capacity < end - implementation + 1 <= 48
                and any(lo <= implementation <= end <= hi for lo, hi, _, _ in windows)
            ):
                body = list(enumerate(lines[implementation - 1 : end], implementation))
                excerpts = chain((body,), excerpts)
        if (
            joint
            and not pending_named
            and (not visible or _source_anchor(hit))
            and hit["kind"] in {"function", "method", "class"}
            and not _is_test(hit)
            and (hit["kind"] != "class" or not guided)
            and end - hit["start"] >= capacity
            and not any(lo <= end and hi >= hit["start"] for lo, hi in ranges[key])
        ):
            room = _line_budget(hit, _source_cost, source_allowance)
            preferred = _branch_excerpt(lines, hit, terms, room)
            # Keep the focused window if a large unnamed body would be
            # reduced to a shorter block chosen only for its branch shape.
            if preferred and (
                not rank_pairs
                or guided
                or len(preferred) >= capacity
                or end - hit["start"] < 2 * capacity
            ):
                excerpts = chain((preferred,), excerpts)
        for excerpt in excerpts:
            first, last = excerpt[0][0], excerpt[-1][0]
            complete = first == hit["start"] and last == hit["end"]
            indivisible = hit.get("role") in {"http", "alternate"}
            if indivisible and not complete:
                continue
            evidence = _cited_excerpt(hit, file_digest, excerpt)
            if _provenance is not None:
                evidence["provenance"] = _provenance(*key, file_digest)
            shortest = not result["evidence"] and (
                first == last or hit.get("role") == "http"
            )
            if "diagnostics" in result:
                details = _citation_details(hit, complete)
                # When even the shortest citation would be lost, prefer
                # its source and provenance to optional retrieval diagnostics.
                if (
                    (_provenance is not None or _envelope is not None)
                    and shortest
                    and not context_fits(
                        {**result, "evidence": [{**evidence, **details}]}, allowance
                    )
                ):
                    result.pop("diagnostics")
                else:
                    evidence.update(details)
            if _envelope is not None and shortest:
                # With a long ref, release the placeholder before giving up
                # on the only citation. The actual caveat is fitted below.
                result["limitations"] = []
            if _source_cost is not None:
                evidence["symbol_id"] = hit["id"]
            fits = source_fits if _source_cost is not None else None
            if indivisible and not context_fits(
                {**result, "evidence": [*result["evidence"], evidence]}, allowance
            ):
                continue
            if _fit_excerpt(result, evidence, allowance, terms, context_fits, fits):
                ranges[key].append((first, last))
                included = result["evidence"][-1]
                if _source_cost is not None:
                    remaining_source -= _source_cost(included)
                display_terms = set(_terms(included["text"]))
                visible.append(
                    {**hit, "matched_terms": display_terms.intersection(terms)}
                )
                break

        if len(result["evidence"]) == 1 and not result["notes"]:
            for _, note in notes:
                shortened = {**note, "body": note["body"][:1200]}
                if len(note["body"]) > 1200:
                    shortened["truncated"] = True
                result["notes"].append(shortened)
                if not context_fits(result, allowance):
                    result["notes"].pop()
                else:
                    break
    result["limitations"] = (
        retrieval_limitations(query, visible)
        if visible
        else ["No source excerpt fit the budget."]
        if ranked
        else ["No candidate matched in scope. Check filters or broaden the query."]
        if repos is not None
        else ["No candidate matched the query."]
    )
    if intent == "compare" and repos and repos.roots:
        missing = set(repos.roots) - {hit["repo"] for hit in visible}
        if missing:
            names = ", ".join(sorted(missing))
            result["limitations"] = [
                f"No evidence shown for {names}. Check scope or increase budget."
            ]
    elif hints and any(hit["repo"] not in hints for hit in visible):
        result["limitations"] = [
            "No match in the named repository. Showing other repositories."
        ]
    if behavioral and mode == "explain" and _source_cost is None:
        from .behavior import COMMENT_SUPPORT

        # A comment can explain the promotion but must not displace code.
        for item, hit in zip(result["evidence"], visible, strict=True):
            if (
                COMMENT_SUPPORT not in item["reasons"]
                or "column_start" in item
                or item["start"] != hit["start"]
                or item["end"] != hit["end"]
            ):
                continue
            key = hit["repo"], hit["path"]
            earlier = [(lo, hi) for lo, hi in ranges[key] if hi < hit["start"]]
            doc = _documented_excerpt(
                cache[key][1], hit, terms, earlier, supported=True
            )
            if doc:
                previous = item.copy()
                item.update(start=doc[0][0], text="\n".join(line for _, line in doc))
                if not context_fits(result):
                    item.update(previous)

    if "assessment" in result:
        from .assessment import assess as assess_excerpts

        result["assessment"] = (
            {"status": "no_excerpt"}
            if ranked and not result["evidence"]
            else assess_excerpts(
                query, result["evidence"], translated=translated, read=read
            )
        )
        if not context_fits({**result, "limitations": []}):
            result["assessment"].pop("condition", None)
            if not context_fits({**result, "limitations": []}):
                result["assessment"] = {"status": "unverified"}
    if compact:
        result = _compact_context(result)
    if _estimate(result, budget, _envelope) > budget:
        result["limitations"] = ["Verify that these excerpts cover the query."]
    if _estimate(result, budget, _envelope) > budget:
        result["limitations"].clear()
    result["estimated_tokens"] = _estimate(result, budget, _envelope)
    if _source_cost is not None:
        # Research synthesis uses the ranked IDs for its static graph walk.
        result["_ranked"] = ranked
    return result
