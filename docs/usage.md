# Рабочие сценарии

## Какой режим выбрать

Все три скрипта используют одну базу для одного набора каталогов. Скрипты установки сохраняют окружения и веса моделей в локальном каталоге `.grephopper`.

| Запуск | Назначение | Установка |
|---|---|---|
| `bin/grephopper` | Быстрый локальный поиск, граф, память, работа с внешним агентом | Python 3.11+, Git |
| `bin/grephopper-semantic` | То же с многоязычным E5 на CPU | `bin/setup-vectors` |
| `bin/grephopper-local` | E5 и генерация Qwen через MLX на Apple Silicon | `bin/setup-local` или `bin/setup-local --quality` |

Для постоянного MCP-клиента рекомендую второй вариант. При долгоживущем процессе модель загружается один раз. Если основной агент уже умеет рассуждать по коду, ему достаточно инструментов поиска, чтения, графа и контекста.

<a id="gitlab"></a>

## Удалённые ветки GitLab

### Добавить проект

Для чтения GitLab нужны Git и уже настроенный доступ. Замените адрес на свой. Используйте SSH с известным ключом хоста и доступным ключом в агенте либо HTTPS с настроенным Git credential helper. В фоне интерактивный вход отключён. Не вставляйте пароли и токены в URL. Для GitLab на собственном домене действуют те же правила.

```sh
CLI="$PWD/bin/grephopper-semantic"
"$CLI" track add backend git@gitlab.example.com:team/backend.git
```

Для текстового поиска и графа достаточно `CLI="$PWD/bin/grephopper"`. Команда сразу проверит remote и построит индексы. Повтор с тем же именем и адресом сохраняет регистрацию и заданные ранее фильтры. Другое имя для того же адреса или другой адрес для занятого имени вызовет ошибку.

Можно указать путь к клону. GrepHopper один раз прочитает первый URL выбранного remote из локальной конфигурации Git. По умолчанию это `origin`. Дальше клон для обновлений не нужен. Если адрес изменился, снимите проект с отслеживания и добавьте заново.

```sh
"$CLI" track add client /path/to/client
"$CLI" track add library /path/to/library --remote upstream
"$CLI" track add billing https://gitlab.example.com/team/billing.git \
  --include trunk --include 'feature/*' --exclude 'feature/archive/*'
```

По умолчанию индексируются все `refs/heads/*`. Если переданы `--include`, достаточно совпадения с одним из них. Исключения имеют приоритет. Шаблоны учитывают регистр, `*` совпадает и с `/`. Заключайте шаблоны в кавычки. Чтобы заменить фильтры, повторите `track add` с полным набором шаблонов. Вернуть все ветки можно через `--include '*'`. Фильтры ограничивают индексацию, Git получает объекты всех голов веток. Теги и ссылки Merge Requests не индексируются.

### Запустить и остановить наблюдение на macOS

Можно запустить `"$CLI" track watch` в терминале и остановить через Ctrl+C. Для фонового запуска из корня GrepHopper выполните команды ниже. Сохраните PID для остановки.

```sh
CLI="$PWD/bin/grephopper-semantic"
nohup "$CLI" track watch --interval 300 </dev/null >"$HOME/Library/Logs/grephopper-watch.log" 2>&1 &
watch_pid=$!
echo "$watch_pid"
"$CLI" track status
```

Поле `watching` должно стать `true`. Если проверили до запуска процесса, повторите `track status`. Один наблюдатель обслуживает весь реестр. Он проверяет проекты сразу при старте и затем с заданным интервалом в секундах, по умолчанию 300. Новый проект попадает в очередь и удалённый исчезает из неё без перезапуска. Проверка проектов и построение индексов последовательны, поэтому большой проект может удлинить цикл.

Остановка в том же терминале сохраняет проекты и последние индексы. В новом терминале подставьте сохранённый PID и убедитесь, что он по-прежнему принадлежит нужному процессу.

```sh
kill "$watch_pid"
wait "$watch_pid"
"$CLI" track status
```

### Поиск и состояние индекса

После отправки ветки коллегой дождитесь, пока её `state` станет `ready`, а `published_sha` совпадёт с нужным коммитом.

```sh
"$CLI" track branches backend
"$CLI" --project backend --branch feature/payments search restore_payment
"$CLI" --project backend --branch feature/payments get_context 'Как проходит оплата?'
"$CLI" --project backend --branch feature/payments read payments.py --start 1 --end 20
"$CLI" --project backend search restore_payment
```

Подставьте в `read` относительный путь из поиска. В ответе `project`, `branch` и `sha` относятся ко всему `result`, а `path`, `start` и `end` указывают место в коде. Нумерация строк начинается с единицы. В последней команде выбрана ветка из remote HEAD. Она индексируется первой, если проходит фильтр. Если HEAD не определён или исключён, укажите ветку явно. При смене SHA между запросами сверяйте цитаты повторно.

| Поле | Что проверить |
|---|---|
| `last_success`, `error`, `failures` проекта | Время последней успешной проверки Git в UTC, причина последнего сбоя и число последовательных отказов. При сбое старый список веток сохраняется. Пауза растёт от 2 до 64 интервалов, остальные проекты продолжают обновляться. |
| `detected_sha`, `published_sha` | Последний обнаруженный коммит и коммит доступного индекса. После force-push возможен переход к более раннему SHA. |
| `state`, `error` ветки | При `indexing` или `error` по-прежнему доступен последний успешный индекс. Если публикации ещё нет, запрос сообщит об этом. Удалённая ветка исчезает после успешной проверки. |
| `vectors` | Отдельный прогресс E5 для опубликованного SHA. Возможны `disabled`, `queued`, `warming`, `ready` и `error`. Для полного покрытия дождитесь `pending=0`. Текст и граф доступны раньше. |

Для фонового расчёта запускайте именно `bin/grephopper-semantic track watch`. Один дополнительный поток обходит опубликованные SHA партиями до 128 документов и продолжает после перезапуска. При запуске через `bin/grephopper` без E5 векторы не рассчитываются. Поиск по веткам использует только локальную E5 и готовые векторы. Обычный поиск по `--root` или `--db` работает как прежде и видит локальные правки.

Внеплановая проверка возможна и без наблюдателя. При ошибке регистрации на этапе синхронизации или при сбое обновления проверьте JSON и код возврата. Исправив доступ к Git, повторите проверку.

```sh
"$CLI" track sync backend
```

### Подключить ветки к Codex

В примере для `config.toml` замените `/path/to/GrepHopper` на путь к клону GrepHopper. Проект должен быть зарегистрирован до запуска сервера.

```toml
[mcp_servers.grephopper_gitlab]
command = "/path/to/GrepHopper/bin/grephopper-semantic"
args = ["--project", "backend", "serve"]
```

Для нескольких разрешённых проектов повторите `--project` перед `serve`. Тогда аргумент `project` обязателен в каждом вызове. Сервер закрепляет доступ за конкретной регистрацией. Если удалить проект и добавить другой с тем же именем, заново запустите этот MCP для выдачи доступа. Новые ветки и коммиты видны существующему подключению.

| Инструмент | Пример аргументов |
|---|---|
| `list_branches` | `{"project":"backend","limit":50,"offset":0}` |
| `search` | `{"project":"backend","branch":"feature/payments","query":"restore_payment"}` |
| `get_context` | `{"project":"backend","branch":"feature/payments","query":"Как проходит оплата?"}` |
| `read` | `{"project":"backend","branch":"feature/payments","path":"payments.py","start":1,"end":20}` |

В `list_branches` передавайте `next_offset` как следующий `offset`, пока он не станет `null`. Ветка выбирается на один вызов. Дополнительно доступны `grep`, `overview`, `trace`, `impact`, `flow` и `path_between`. Сервер открывает опубликованную базу только для чтения и не вызывает GitLab. Для локальных файлов, памяти или исследования с моделью настройте отдельный сервер с `--root` или `--db`.

### Хранение и удаление

Реестр по умолчанию лежит в `~/.local/state/grephopper/tracking` либо `$XDG_STATE_HOME/grephopper/tracking`. Чтобы сменить каталог, задайте одинаковый абсолютный `GREPHOPPER_TRACK_HOME` вне клонов у CLI, наблюдателя и MCP. Смена каталога открывает отдельный реестр. Храните его на локальном диске с закрытым доступом. Git хранит историю проекта, а SQLite содержит отобранные исходники открытым текстом. Фильтры имён файлов не исключают все секреты.

На проект приходится один bare-репозиторий. GrepHopper читает Git-блобы по SHA без checkout, сборки, хуков и преобразований `.gitattributes`. Действуют [фильтры файлов](index.md), используется встроенный граф. Симлинки и содержимое подмодулей пропускаются. Для каждого отдельного SHA создаётся база SQLite. Обновление использует SQLite backup и повторно разбирает изменившиеся файлы. Учитывайте место для нескольких полных баз и временной копии. Ветки одного проекта на общем SHA используют один индекс.

После подготовки текста и графа реестр атомарно переключается на новый индекс. Если во время построения пришли изменения, GrepHopper делает ещё одну проверку после успешной сборки. Дальнейшие изменения попадут в очередной цикл. После перезапуска незавершённое построение повторяется.

Чтобы прекратить отслеживание проекта, выполните следующую команду.

```sh
"$CLI" track remove backend
```

Регистрация сразу перестаёт быть доступной для новых запросов. Полные снимки сохраняются, пока на них указывает хотя бы одна опубликованная ветка. После синхронизации, удаления и каждого цикла наблюдения GrepHopper удаляет невостребованные снимки и каталоги снятых с отслеживания проектов. При активном чтении или расчёте векторов очистка откладывается до следующего свободного прохода. Устаревшие ссылки в bare удаляются при успешном получении веток, недостижимые объекты освобождает штатная сборка мусора Git. Пользовательский клон и обычные базы GrepHopper сохраняются.

### Необязательный автозапуск на macOS

Сначала остановите ручной `watch`. Сохраните пример как `~/Library/LaunchAgents/local.grephopper.watch.plist`, указав абсолютный путь к скрипту. Если задан нестандартный каталог реестра, добавьте его в `EnvironmentVariables` как `GREPHOPPER_TRACK_HOME`. Убедитесь, что агенту доступны Git, ключи SSH или credential helper и сам каталог проекта.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>Label</key><string>local.grephopper.watch</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/GrepHopper/bin/grephopper-semantic</string>
    <string>track</string><string>watch</string><string>--interval</string><string>300</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

Для запуска при входе в систему проверьте файл и загрузите пользовательский агент.

```sh
plist="$HOME/Library/LaunchAgents/local.grephopper.watch.plist"
plutil -lint "$plist"
launchctl bootstrap "gui/$(id -u)" "$plist"
launchctl print "gui/$(id -u)/local.grephopper.watch"
"$CLI" track status
```

Для остановки выполните `launchctl bootout "gui/$(id -u)/local.grephopper.watch"`. Чтобы отключить следующий автозапуск, переместите plist из `~/Library/LaunchAgents`.

## Выбор модели для исследования

В CLI добавьте к `research` или [`save_research`](memory.md) оба флага `--synthesize --research-model ПРОФИЛЬ`. Они действуют на один запуск. Модель объясняет показанный код и может запросить дополнительные фрагменты через `SEARCH`. GrepHopper выполняет поиск, проверяет свежесть кода и идентификаторы цитат. Сверяйте смысл ответа с указанными строками.

| Профиль | Когда выбрать | Что запускается |
|---|---|---|
| `astra-low` | Исследование незнакомого кода | Codex CLI, `gpt-6.3-astra`, low |
| `terra-low` | Важна скорость ответа | Codex CLI, `gpt-6.1-terra`, low |
| `qwen-local` | Работа без передачи кода в облако | MLX из `GREPHOPPER_MLX_DIR` |

**Проверьте разрешение на передачу данных.** Astra и Terra получают вопрос и фрагменты с относительными путями и строками. Уточняющий поиск тоже может выбрать код из любого корня рабочего пространства. Держите закрытые репозитории в отдельном локальном пространстве. Фильтр замечает некоторые ключи и частные пути, но может пропустить секреты.

Для облачных профилей нужен `codex` в `PATH` и действующий вход через ChatGPT с локальным файлом `auth.json` в `$CODEX_HOME` или по умолчанию в `~/.codex`. Для каждого раунда GrepHopper создаёт временную ссылку на этот файл без копирования данных входа. На раунд отведено 90 секунд, всего до трёх раундов. При ошибке GrepHopper завершает запрос без переключения модели.

Из корня GrepHopper создайте отдельный пример. Для нового окружения сначала выполните `./bin/setup-vectors`. Скрипты `grephopper-semantic` и `grephopper-local` задают `GREPHOPPER_E5_DIR="$PWD/.grephopper/e5"` при запуске из корня проекта.

```sh
demo=$(mktemp -d)
printf 'def fee(total):\n    return 0 if total >= 50 else 3\n' > "$demo/shop.py"
question='Что возвращают fee(50) и fee(49)?'
./bin/grephopper-semantic --root "$demo" warm
./bin/grephopper-semantic --root "$demo" research "$question" --synthesize --research-model astra-low
./bin/grephopper-semantic --root "$demo" research "$question" --synthesize --research-model terra-low
```

Каждая из двух последних команд отправляет запрос в облако. Для локального запуска на Apple Silicon подготовьте MLX через `./bin/setup-local`. Для Qwen3.6-27B-4bit установите веса отдельно. Укажите их каталог с `config.json` явно.

```sh
GREPHOPPER_MLX_DIR="$PWD/.grephopper/qwen36-27b" \
  ./bin/grephopper-local --root "$demo" research "$question" --synthesize --research-model qwen-local
```

В примере ожидаются значения 0 и 3 со ссылкой на `shop.py`. В `model_usage` проверьте выбранный профиль, модель или каталог весов, число вызовов и [расход](research.md#evidence-and-limits).

Явный профиль имеет приоритет над настройками генерации в окружении. Для прежнего режима уберите `--research-model` вместе со значением. Тогда при синтезе GrepHopper выбирает MLX, если задан `GREPHOPPER_MLX_DIR`, иначе использует настроенный HTTP-провайдер. Для исследования без генерации выполните `./bin/grephopper-semantic --root "$demo" research "$question"`.

### Выбор владельцем MCP-сервера

```sh
./bin/grephopper-semantic --root "$demo" serve --allow-synthesis --research-model astra-low
```

Профиль действует до перезапуска сервера. Для Terra замените значение на `terra-low`. Для Qwen используйте `grephopper-local`, `qwen-local` и нужный каталог весов. В конфигурации клиента замените `$demo` абсолютным путём. Для сохранения черновиков добавьте серверу `--allow-memory`.

Клиент вызывает `research` с аргументами `{"query":"Что возвращает fee(50)?","synthesize":true}`. Без `synthesize` генерации нет. Клиент не может переопределить модель в аргументах инструмента. Для возврата к настройкам окружения перезапустите сервер без `--research-model`. Уберите также `--allow-synthesis`, чтобы отключить генерацию через MCP.

## Репозитории и связи

```sh
CLI="$PWD/bin/grephopper-semantic"
"$CLI" --root /path/client --root /path/server --db "$HOME/.cache/grephopper/product.sqlite3" index
"$CLI" --db "$HOME/.cache/grephopper/product.sqlite3" warm
"$CLI" --db "$HOME/.cache/grephopper/product.sqlite3" routes
"$CLI" --db "$HOME/.cache/grephopper/product.sqlite3" get_context 'Как восстанавливается подписка?' --mode implementation --budget 2500
```

Повторите warm до нулевого pending, если нужно полное покрытие векторами. Инструмент routes показывает предполагаемые связи HTTP-клиента и обработчика с координатами обеих сторон. Проверьте окружение, адрес сервиса и фактическую маршрутизацию. Для просмотра ветвей сценария используйте `flow` с точным именем или ID из `search`. Для поиска пути между двумя конкретными символами есть `path_between`. Для поиска строки с пунктуацией используйте grep.

## Проверка результатов поиска

В `overview` проверьте корни проекта и состояние индекса. Запросите `get_context` с вопросом и режимом задачи. Для поиска по точному имени используйте `search` или `grep`. Уточните путь и ID одноимённых символов и проверьте исходные строки через `read`.

Связи между модулями можно проверить через `trace`, `impact` и `routes`. При ревью сопоставьте вывод `review` с изменениями в Git и результатами тестов.

<a id="provenance"></a>

### К какой версии относится цитата

Локальные `--root` и `--db` показывают файлы с диска, включая правки до коммита. В `overview.repositories[]` смотрите `provenance` каждого корня. У конкретного файла это поле есть в `read`, элементах `grep.matches[]`, `get_context.evidence[]` и результатах `search` (при включённой диагностике в `hits[]`). В `get_context` эти сведения входят в бюджет. При малом бюджете сервер может опустить диагностику, чтобы сохранить цитату с её источником.

Например, `grep(query="maxAttempts")` нашёл `const maxAttempts = 7`. В том же совпадении есть такие данные.

```json
{
  "provenance": {
    "source": "worktree",
    "branch": "feature/retry-policy",
    "head": "8c939f6b2bf798a94afeaec9975943481cc869c6",
    "dirty": true,
    "file_state": "modified"
  }
}
```

Семь попыток видно в рабочей копии. В примере последним коммитом этой ветки записано пять, а в `main` — три. Из `modified` нельзя узнать старое значение или установить, какая именно строка поменялась.

| `file_state` | Что можно заключить |
|---|---|
| `matches_head` | Байты всего файла совпадают с файлом в указанном `head`. В других файлах возможны правки. |
| `modified` | Содержимое отличается от версии в `head`. |
| `added` | Git уже отслеживает путь, но в базовом коммите файла нет. |
| `untracked` | Git не отслеживает файл. Например, найденный локальный тест ещё не доказывает покрытие в CI. |
| `unknown` | Для сравнения недостаточно сведений. Проверьте `source` и `reason`, если оно есть. |

Сверяйте `repo`, `path` и `digest` при переходе от поиска к чтению. При смене ветки, `head` или `digest` перепроверьте цитату. Для опубликованной `main` используйте MCP с `--project`, проверьте `list_branches` и укажите `branch="main"` в обоих вызовах. Сверьте возвращённый `sha` с коммитом, который вас интересует. [Как проверить состояние публикации](#поиск-и-состояние-индекса).

## Локальное HTTP API

Сервер слушает Unix-сокет с правами 0600. Порт TCP не открывается. Доступны инструменты чтения без генерации отчётов моделью. Если выбран профиль E5, векторный поиск сохраняется.

```sh
./bin/grephopper-semantic --root /path/project http "$HOME/.grephopper.sock"
```

Из другого терминала можно запросить схемы и выполнить поиск.

```sh
curl --unix-socket "$HOME/.grephopper.sock" http://localhost/v1/tools
curl --unix-socket "$HOME/.grephopper.sock" -H 'Content-Type: application/json' -d '{"query":"restore purchases","limit":5}' http://localhost/v1/search
```

## Локальная генерация

MLX работает внутри процесса. `./bin/setup-local` устанавливает [Qwen2.5-1.5B-Instruct-4bit](https://huggingface.co/mlx-community/Qwen2.5-1.5B-Instruct-4bit), а `./bin/setup-local --quality` — Qwen3.5-9B-4bit. Без явно заданного `GREPHOPPER_MLX_DIR` скрипт `grephopper-local` выбирает подготовленную 9B, иначе базовую модель. У моделей собственные лицензии. После установки E5 и MLX работают локально.

```sh
./bin/grephopper-local --root grephopper enrich --path workspace.py --limit 2
./bin/grephopper-local --root grephopper topics
./bin/grephopper-local --root grephopper research 'Как выбирается каталог базы?' --synthesize
```

Небольшая модель иногда ошибается при объяснении кода и нарушает формат. Если GrepHopper отклонил ответ, повторите исследование без `--synthesize` и `--research-model`, чтобы проверить исходные свидетельства.
