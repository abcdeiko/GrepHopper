"""Query-only inflection matching for Russian descriptions of code."""

import re

# These translations are directional. In particular, an English query for
# "create" should not gain a collection of unrelated Russian UI terms.
_WORDS = (
    ("сценарий", "scenario"),
    ("редактирование редактировать", "edit update"),
    ("редактор", "editor"),
    ("расписание планировщик", "schedule scheduler"),
    ("камера", "camera"),
    ("устройство", "device"),
    ("скорость", "speed"),
    ("предупреждение", "warning warn"),
    ("событие", "event"),
    ("список списка", "list"),
    ("загрузка загружать", "load"),
    ("дата", "date"),
    ("время времени", "time"),
    ("окончание завершение", "end ended"),
    ("день дни дней", "day days"),
    ("будни", "weekday"),
    ("выходные", "weekend holiday"),
    ("группировка группировать", "group"),
    ("закладка закладок", "bookmark"),
    ("смещение сдвиг", "offset"),
    ("трансляция", "stream broadcast"),
    ("страница", "page"),
    ("постраничный пагинация", "paging pagination"),
    ("следующий", "next"),
    ("правило", "rule"),
    ("идентификатор", "id identifier"),
    ("текущий", "current"),
    ("переключатель переключение", "switch toggle"),
    ("создание создать", "create"),
    ("высокий", "high"),
    ("эффективность", "efficiency"),
    ("запрос", "request"),
    ("выбранный выбрать", "select"),
    ("обновить обновлять", "update refresh"),
    ("передача", "transfer"),
    ("подключение подключить", "connect connection"),
    ("сеть сетевой сети", "network"),
    ("изображение картинка", "image"),
    ("кнопка", "button"),
    ("экран", "screen"),
    ("формат форматирование", "format"),
    ("нажатие нажать", "click tap"),
    ("фильтр фильтрация", "filter"),
    ("пользователь", "user"),
    ("пароль", "password"),
    ("размер", "size"),
)
_PHRASES = {
    "резервная копия": "backup",
    "резервное копирование": "backup",
    "часовой пояс": "timezone",
    "прямой эфир": "live",
    "прямая трансляция": "live",
    "электронная почта": "email",
    "база данных": "database",
}

# Fold case endings and reflexive verbs on both sides of dictionary lookup.
# These keys never enter the index or replace a literal in the user's query.
_ENDING = re.compile(
    r"(?<=...)(?:и(?:ями|ях|ем|ю|я|е|и|й)|ями|ами|ого|его|ому|ему|ыми|ими|"
    r"ую|юю|ой|ый|ая|яя|ое|ее|ие|ые|ом|ем|ым|им|ий|ах|ях|ов|ам|ям|ют|ет|(?<!с)ть|[ауеыяюиоь])$"
)
_RUSSIAN = re.compile("[а-яё]+", re.I)


def _key(word):
    return _ENDING.sub("", word.casefold().replace("ё", "е").removesuffix("ся"))


def vocabulary(concepts, tokenize):
    """Reuse the bilingual dictionary, then prefer more specific translations."""
    words = {
        _key(word): frozenset(tokenize(english))
        for russian, english in (*concepts, *_WORDS)
        for word in russian.split()
        if _RUSSIAN.fullmatch(word)
    }
    phrases = {
        tuple(map(_key, phrase.split())): frozenset(tokenize(english))
        for phrase, english in _PHRASES.items()
    }
    return words, phrases


def translations(tokens, vocabulary):
    words, phrases = vocabulary
    keys = [_key(w) if _RUSSIAN.fullmatch(w) else "" for w in tokens]
    for pair in zip(keys, keys[1:]):
        if pair in phrases:
            yield phrases[pair], 0.9
    for key in keys:
        if key in words:
            yield words[key], 0.52
