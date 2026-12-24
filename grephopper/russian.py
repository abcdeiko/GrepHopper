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
    # Concurrency. A Russian "поток" can be a thread or a stream.
    ("поток", "stream io reader writer thread"),
    ("пул", "pool"),
    ("процесс", "process"),
    ("задача", "task job"),
    ("исполнитель", "executor"),
    ("очередь", "queue"),
    ("ожидание ожидать ожидающий ждать", "wait await waiter"),
    ("будить пробудить пробуждение", "wake wakeup"),
    ("уведомлять", "notify"),
    ("запуск запускать запустить", "run start"),
    ("выполнить выполнять выполнение", "execute run"),
    ("завершить завершать завершенный", "complete finish done"),
    ("свободный", "idle free"),
    ("фоновый", "background"),
    ("семафор", "semaphore"),
    ("таймаут", "timeout"),
    # Diagnostics and error handling.
    ("журнал лог логирование", "log"),
    ("логгер", "logger"),
    ("запись", "record entry write"),
    ("уровень уровня", "level"),
    ("буфер", "buffer"),
    ("сброс сбрасывать сбросить", "flush reset"),
    ("текст", "text"),
    ("стек", "stack"),
    ("трассировка", "trace traceback"),
    ("исключение", "exception"),
    ("выбросить выбрасывать", "raise throw"),
    ("форматировать отформатированный", "format"),
    # Functions and data processing.
    ("функция", "function func"),
    ("инициализатор", "initializer"),
    ("элемент", "item element"),
    ("множество", "set"),
    ("часть порция блок", "chunk block"),
    ("слушатель", "listener"),
    ("обработка обработать обрабатывать", "process handle processing"),
    ("результат", "result"),
    ("сопоставление сопоставить", "map match"),
    ("объединить объединять объединение", "merge combine"),
    ("разбить разбивать разбиение", "split"),
    # Parsing and serialization.
    ("чтение читать прочитать", "read reader"),
    ("разбор разбирать разобрать парсинг", "parse parser"),
    ("кодирование кодировать закодировать", "encode encoding"),
    ("декодирование декодировать", "decode decoding"),
    ("преобразование преобразовать преобразовывать", "convert conversion"),
    ("сравнение сравнить сравнивать", "compare comparison"),
    ("сортировка сортировать", "sort"),
    ("символ", "char character"),
    ("разделитель", "separator delimiter"),
    ("ключ", "key"),
    ("словарь", "dictionary dict map"),
    ("заголовок заголовка", "header"),
    ("содержимое", "content"),
    ("пустой", "empty"),
    ("неверный недопустимый некорректный", "invalid"),
    ("версия", "version"),
)
_PHRASES = {
    "резервная копия": "backup",
    "резервное копирование": "backup",
    "часовой пояс": "timezone",
    "прямой эфир": "live",
    "прямая трансляция": "live",
    "электронная почта": "email",
    "база данных": "database",
    "по умолчанию": "default",
}

# Fold case endings and reflexive verbs on both sides of dictionary lookup.
# These keys never enter the index or replace a literal in the user's query.
_ENDING = re.compile(
    r"(?<=...)(?:и(?:ями|ях|ем|ю|я|е|и|й)|ями|ами|ого|его|ому|ему|ыми|ими|"
    r"ую|юю|ой|ый|ая|яя|ое|ее|ие|ые|ом|ем|ым|им|ий|ах|ях|ых|их|ей|ов|ам|ям|ют|ет|"
    r"(?<!с)ть|[ауеыяюиоь])$"
)
_REFLEXIVE = re.compile(r"(?:ся|(?<=л[аио])сь)$")
_RUSSIAN = re.compile("[а-яё]+", re.I)


def _key(word):
    normalized = word.casefold().replace("ё", "е")
    return _ENDING.sub("", _REFLEXIVE.sub("", normalized))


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
        # Try verb endings only after normal dictionary lookup. This keeps
        # nouns like "лимит" intact and maps "завершили" to "завершить".
        if key not in words and key.endswith(("ил", "ал", "ял", "ел", "ит")):
            key = key[:-1]
        if key in words:
            yield words[key], 0.52
