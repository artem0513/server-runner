# server-runner

Задачи, которые работают на сервере без включённого ПК. Сейчас их две:

- **scout** — ищет рекрутеров по вашему профилю и отправляет им приглашения в LinkedIn из залогиненного браузера на сервере;
- **post** — пишет технические посты, подбирает к ним настоящую картинку из веба, публикует по расписанию и учится на реакциях.

Обе задачи используют один и тот же браузер на сервере (`scout-browser.service`) и общую блокировку `/run/lock/linkedin-browser.lock`, поэтому браузером никогда не управляют две задачи одновременно.

## Устройство репозитория

| Путь | Что там |
|---|---|
| `server_runner.py` | единая точка входа: `scout`, `post`, `tidy-tabs` |
| `runner/scout/` | поиск рекрутеров (DeepSeek, Codex), подборки в SQLite, приглашения в LinkedIn: `candidates.py` — разбор карточек, приоритеты и тексты заметок, `invite_store.py` — история попыток, `scout_linkedin.py` — сценарий в браузере |
| `runner/poster/` | генерация текста, поиск картинок, публикация и метрики постов |
| `runner/browser/` | общая работа с Chrome через DevTools: клиент `cdp.py` (им пользуются и приглашения, и постер), `linkedin_ui.py` для постера, `tidy_tabs.py`; `linkedin_page.py` — все адреса, селекторы и надписи кнопок LinkedIn в одном месте; `diagnostics.py` — сохранение страницы при сбое |
| `deploy/systemd/` | юниты и таймеры всех задач |
| `deploy/scout-browser/` | сервис виртуального рабочего стола с Chrome; его демо-страница запускается через `/opt/server-runner/server_runner.py scout` |
| `deploy/migrate-from-recruiter-scout.sh` | разовый перенос сервера со старой установки |
| `tests/` | тесты |

```sh
python -B server_runner.py --help
python -B server_runner.py scout --help
python -B server_runner.py post --help
python -B server_runner.py tidy-tabs
```

Нужен Python 3.11+. Задаче `scout` хватает стандартной библиотеки. Задаче `post` нужны `requests` и `Pillow`; на сервере стоят системные пакеты `requests` 2.31.0 и `Pillow` 10.2.0. Модули постера импортируются только при вызове `post`, поэтому `scout` и тесты работают без них.

## scout: поиск рекрутеров

По умолчанию DeepSeek ищет в публичных источниках упоминание рекрутера, ссылку на профиль LinkedIn и отдельное подтверждение активного найма. Профиль сохраняется только тогда, когда обе ссылки вернул веб-поиск. Релевантность вакансии и актуальность найма оценивает модель. [Веб-поиск DeepSeek](https://api-docs.deepseek.com/guides/web_tools/)

В SQLite попадает до 30 новых профилей за запуск. Следующая подборка возможна через два календарных дня после последней непустой подборки по часовому поясу системы. Пустой результат оставляет день доступным для повтора. Повторяющиеся ссылки с региональными доменами, параметрами или разным регистром сводятся к одному профилю. SQLite применяет ограничение на подборку и уникальность в одной транзакции.

### Запуск на Windows

Требуется API-ключ DeepSeek. Скопируйте `profile.example.md` в `profile.local.md` и заполните свои роли, навыки, регион и предпочтения. Текст профиля передаётся API для поиска. Сохраните ключ одной строкой в файл вне репозитория, например `%LOCALAPPDATA%\ServerRunner\deepseek-api-key.txt`. [Получение API-ключа](https://api-docs.deepseek.com/en/)

CLI также читает переменную `DEEPSEEK_API_KEY`, если не передан `--deepseek-key-file`.

Раздел `## Web search queries` в профиле задаёт от 1 до 8 поисковых фраз, каждая до 128 символов. С этим разделом приложение запускает прямой Search API, отбирает рекрутеров по найденным страницам и ищет их публичные URL в LinkedIn по имени и работодателю. [DeepSeek Search API](https://api-docs.deepseek.com/guides/search/)

```powershell
Copy-Item profile.example.md profile.local.md
notepad profile.local.md
python -B server_runner.py scout run --profile profile.local.md --deepseek-key-file "$env:LOCALAPPDATA\ServerRunner\deepseek-api-key.txt"
python -B server_runner.py scout list
```

`run` завершается с ошибкой, если DeepSeek не завершил веб-поиск. Если поиск выполнен и подходящих новых профилей нет, команда возвращает `no_new_profiles`. В выводе `list` запись `prepared` означает подготовленный контакт. Без `--db` данные лежат в `data/scout.sqlite3` рядом с репозиторием; `data/` и `profile.local.md` исключены из Git.

Прежний поиск через LinkedIn-плагин доступен с `scout run --provider codex --profile profile.local.md` при наличии Codex CLI с входом в ChatGPT.

### Проверка кликов на тестовой странице

```powershell
python -B server_runner.py scout demo-seed
python -B server_runner.py scout demo-serve
```

Попросите Codex открыть адрес, который напечатает `demo-serve`, и нажать **Connect** у тестового рекрутера. Страница использует только вымышленные контакты. Клик записывает `simulated` в отдельную базу `data/demo.sqlite3`. Состояние можно увидеть после обновления страницы или командой `python -B server_runner.py scout --db data/demo.sqlite3 list`.

### Режим сбора профилей рекрутеров

`scout run --mode profiles` ищет не вакансии, а самих рекрутеров: до 72 запросов `site:linkedin.com/in` по целевым регионам профиля, затем модель отбирает из найденных профилей до 30 человек и разбирает имя, работодателя, должность и локацию. В SQLite попадает до 30 профилей за запуск.

Подтверждением здесь служит публичный профиль самого рекрутера, а не отдельная вакансия. Поэтому в подборке бывают рекрутеры широкого IT-профиля, а не только те, кто прямо сейчас закрывает .NET-вакансию. Строгая проверка «имя рекрутера + отдельное подтверждение найма» остаётся в режиме по умолчанию: `--mode brief`.

На сервере `server-runner-scout.service` запускается с `--mode profiles`. Таймер срабатывает ежедневно в 09:00 по Бухаресту, интервал между непустыми подборками — два календарных дня.

### Кому не пишем

Рекрутеры компаний из списка исключений не попадают в подборку вовсе. Проверка идёт по тексту карточки, без учёта регистра и пробелов, поэтому варианты названия вроде `EPAM Anywhere` тоже отсекаются. На сервере список лежит в `/etc/server-runner/scout/exclusions.txt`, по строке на компанию; путь можно переопределить переменной `SERVER_RUNNER_SCOUT_EXCLUSIONS`.

Так же настраиваются без правки кода:

| Файл в `/etc/server-runner/scout/` | Переменная | Что задаёт |
|---|---|---|
| `exclusions.txt` | `SERVER_RUNNER_SCOUT_EXCLUSIONS` | компании, рекрутерам которых не пишем |
| `queries.txt` | `SERVER_RUNNER_SCOUT_QUERIES` | поисковые запросы People Search |
| `stack.txt` | `SERVER_RUNNER_SCOUT_STACK` | ключевые слова стека и их вес |
| `notes.txt` | `SERVER_RUNNER_SCOUT_NOTES` | тексты заметок к приглашениям |

Без файла используются значения по умолчанию из `runner/scout/scout_linkedin.py`. `SERVER_RUNNER_SCOUT_DEBUG=1` включает отладочный вывод поиска.

### Приоритет рекрутеров

Приглашения уходят не в порядке выдачи LinkedIn, а по четырём уровням из профиля:

1. Рекрутеры в Украине, которые нанимают по этому профилю или специализируются на нём.
2. Украинцы за границей (ЕС, США, Филиппины), которые нанимают международно.
3. Рекрутеры на Филиппинах.
4. Рекрутеры в США.

Остальные страны идут в конце отдельным пятым уровнем, чтобы не пропадали, но и не лезли вперёд.

Локация и заголовок берутся из карточки поиска. Украинец за границей определяется по слову Ukraine или Ukrainian в заголовке либо по украинскому имени. Совпадение стека считается по ключевым словам резюме: .NET, C#, ASP.NET, Azure, Angular, React, TypeScript, DevOps, AI, LLM, RAG, OpenAI, Python, Kubernetes, Terraform, microservices. Внутри уровня выше те, у кого совпадение по стеку сильнее.

### Приглашения из залогиненного браузера

`scout invite --limit 30` не использует API поиска: он открывает People Search в браузере на сервере (`scout-browser.service`, профиль `chrome-scout`), ищет рекрутеров по запросам из брифа, оставляет 2-й и 3-й круг и нажимает **Connect**. Приглашения уходят по одному со случайной паузой: 60–160 секунд в 70% случаев, 160–320 в 20%, 320–600 в 10%; между поисковыми запросами 20–70 секунд. За запуск не больше 30, отправленные профили пишутся в `invites.sqlite3` рядом с основной базой.

Расписание тоже случайное. Таймер `server-runner-invite.timer` срабатывает ежедневно в 09:00 по Бухаресту со случайной задержкой до десяти часов, поэтому прогон попадает в случайное время между 09:00 и 19:00. Приложение само решает, пора ли начинать: между двумя непустыми прогонами выдерживается два календарных дня, а в промежуточный день запуск завершается сразу со статусом `not_due`. Ручной запуск в обход расписания: `--force`.

Что важно знать перед включением таймера:

- LinkedIn запрещает автоматические приглашения. Аккаунт может получить ограничение или блокировку, и это единственный реальный риск всей схемы. [Правила LinkedIn](https://www.linkedin.com/help/linkedin/answer/a1341387/prohibited-software-and-extensions)
- Кнопка **Connect** в результатах поиска открывает окно приглашения. Заметку получают только те, у кого в карточке видно, что человек нанимает под этот стек: рядом со словами hiring, looking for, vacancy стоят .NET, C#, Azure, Angular, AI или RAG. Остальным уходит приглашение без текста, чтобы не рассылать одно и то же всем подряд.
- Тексты разные: под .NET, Azure и AI-стек лежат свои варианты, вариант выбирается случайно, имя подставляется в начало. Отправленный текст сохраняется в колонке `note` таблицы `invites`.
- Отправленное приглашение нельзя отредактировать, но можно отозвать: My Network → Manage invitations → Sent → Withdraw.
- Приглашение считается отправленным, только если окно закрылось и вместо него не появилось окно недельного лимита или страница входа/проверки безопасности. Лимит останавливает прогон со статусом `limit_reached`, страница входа или проверки — со статусом `blocked` и кодом выхода 3; systemd такой прогон не перезапускает, пока кто-то не войдёт в аккаунт в браузере. Люди из таких попыток остаются в очереди.
- Свой недельный потолок: за любые 7 дней не больше 80 приглашений со статусом `sent` или `unconfirmed` (у LinkedIn лимит около 100 в неделю, точное число не публикуется). Если в неделе осталось меньше 30, прогон отправляет только остаток; если не осталось ничего, запуск завершается со статусом `weekly_limit` и кодом 0, не открывая браузер и не засчитываясь как прогон. Потолок меняется через `--weekly-limit N`, `--force` его не снимает, `--dry-run` не учитывает.
- Прогон засчитывается сразу после первого отправленного приглашения, поэтому лимит, ошибка браузера, падение или автоперезапуск в тот же день второй пачки не дают.
- Браузером в каждый момент управляет одна задача: `tidy-tabs` и все задачи постера ждут `/run/lock/linkedin-browser.lock` через `flock`, а `scout invite` берёт эту же блокировку сам — в том числе при ручном запуске с `--force` или `--dry-run` (ждёт до 30 минут).

## post: технические посты в LinkedIn

1. **Тема** — `/etc/server-runner/topics.txt`, по строке на пост: `формат | тема | фраза для поиска картинки`. Уже опубликованные темы пропускаются; формат выбирается с перевесом в пользу тех, что собирали реакции и комментарии.
2. **Текст** — DeepSeek (450–850 символов, по-английски) со стилем из `/etc/server-runner/style.md`, недавними и лучшими постами и выученной заметкой о том, что работает.
3. **Картинка** — ищется на Wikimedia Commons и Openverse, скачивается и пережимается в JPEG. Каждого кандидата проверяет vision-модель на соответствие теме; сгенерированные картинки не используются. Для CC BY / CC BY-SA в alt-текст картинки добавляется атрибуция.
4. **Публикация** — залогиненный Chrome через `/sharing/compose`: текст, картинка, `Post`.
5. **Метрики** — по странице активности находится URL поста, реакции, комментарии и репосты сохраняются с отметкой времени, а сводка того, что работает, возвращается в шаг 2.

| Путь на сервере | Назначение |
|---|---|
| `/etc/server-runner/topics.txt` | очередь тем |
| `/etc/server-runner/style.md` | голос и правила |
| `/etc/server-runner/deepseek-api-key` | ключ API, только для root, передаётся как credential systemd |
| `/var/lib/server-runner/posts.sqlite3` | посты, метрики, выводы, неудачные темы |
| `/var/lib/server-runner/images/`, `drafts/` | скачанные картинки и скриншоты пробных запусков |

Переменные `POSTER_CONFIG` и `POSTER_DATA` переопределяют эти каталоги.

## Когда LinkedIn меняет страницы

Все адреса, CSS-селекторы, тексты и надписи кнопок, на которые опираются задачи, лежат в `runner/browser/linkedin_page.py` (английский интерфейс аккаунта); тест не даёт им появиться в других модулях. Если шаг в браузере не удался, задача сохраняет скриншот, HTML страницы и её адрес (`.png`, `.html`, `.txt` с общим именем `<время>-<pid>-<номер>-<задача>-<причина>`):

| Задача | Когда сохраняет | Каталог |
|---|---|---|
| `scout invite` | приглашение закончилось `no_dialog`, `no_send_button`, `unconfirmed`; поиск не нашёл ни одной карточки | `diagnostics/` рядом с `invites.sqlite3`, на сервере `/var/lib/server-runner/scout/diagnostics/` |
| `post publish` | публикация упала | `/var/lib/server-runner/diagnostics/` |
| `post metrics` | не удалось прочитать метрики поста | `/var/lib/server-runner/diagnostics/` |

За прогон сохраняется не больше 5 страниц, в каталоге остаются 60 последних, каталог создаётся с правами `0700`: в сохранённых страницах данные аккаунта. Ошибка при сохранении только пишется в журнал и задачу не останавливает. Порядок разбора: открыть `.png`, найти в `.html` нужную кнопку или текст и поправить значение в `linkedin_page.py`.

```sh
systemctl start server-runner-post.service                       # опубликовать сейчас
systemd-run -P -p User=server-runner -p LoadCredential=deepseek-api-key:/etc/server-runner/deepseek-api-key \
    /usr/bin/python3 -B /opt/server-runner/server_runner.py post publish --dry-run
runuser -u server-runner -- python3 -B /opt/server-runner/server_runner.py post status
journalctl -u server-runner-post.service -n 50 --no-pager
```

- Wikimedia жёстко ограничивает частоту запросов: поиск картинок идёт примерно раз в 3 секунды и отступает при HTTP 429. Прогон занимает 3–8 минут.
- Если подходящей картинки для темы нет, тема откладывается на 14 дней и пробуется следующая (до трёх за прогон). Пост без картинки не публикуется.
- Заметка о закономерностях появляется после трёх опубликованных постов с метриками.

## Сервер

Код лежит в `/opt/server-runner` (владелец root), все задачи работают от системного пользователя `server-runner`, браузер — от `scout-browser`.

| Таймер | Когда | Что |
|---|---|---|
| `server-runner-scout.timer` | ежедневно 09:00 Europe/Bucharest | новая подборка рекрутеров, если пора |
| `server-runner-invite.timer` | ежедневно 09:00 Europe/Bucharest + до 10 ч | приглашения, если пора |
| `server-runner-post.timer` | пн, вт, чт 12:00 Europe/Kyiv | один пост |
| `server-runner-metrics.timer` | ежедневно 19:00 Europe/Kyiv | метрики и пересборка выводов |

Данные scout лежат в `/var/lib/server-runner/scout/` (каталог `0700`): `profile.local.md`, `scout.sqlite3`, `invites.sqlite3`. Ключ DeepSeek у задач общий: `/etc/server-runner/deepseek-api-key` с владельцем root и правами `0600`; systemd передаёт его процессу как защищённый файл. [Учётные данные systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#Credentials)

Установка или обновление кода:

```sh
install -d /opt/server-runner
cp -a server_runner.py runner README.md profile.example.md /opt/server-runner/
chown -R root:root /opt/server-runner
chmod -R u=rwX,go=rX /opt/server-runner          # server-runner и scout-browser читают код, менять может только root
install -m 0755 -o root -g root deploy/scout-browser/desktop-session.sh /opt/scout-browser/desktop-session.sh
install -m 0644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now server-runner-scout.timer server-runner-invite.timer server-runner-post.timer server-runner-metrics.timer
systemctl list-timers 'server-runner-*'
```

```sh
systemctl start server-runner-scout.service
journalctl -u server-runner-scout.service -n 30
systemctl start server-runner-invite.service
journalctl -u server-runner-invite.service -n 30
```

## Migration

Раньше поиск рекрутеров стоял отдельно: код в `/opt/recruiter-scout`, пользователь `recruiter-scout`, данные в `/var/lib/recruiter-scout`, конфиги и ключ в `/etc/recruiter-scout`, переменные `RECRUITER_SCOUT_*`, юниты `recruiter-scout.*` и `recruiter-scout-invite.*`. Постер лежал плоскими файлами в `/opt/server-runner`.

`deploy/migrate-from-recruiter-scout.sh` переводит такой сервер на новую схему за один запуск от root из распакованной копии репозитория:

1. проверяет, что старый ключ DeepSeek совпадает с общим `/etc/server-runner/deepseek-api-key` (иначе scout сменил бы аккаунт) и не трогает сервер при расхождении;
1. останавливает все таймеры LinkedIn и отказывается продолжать, если какая-то задача сейчас выполняется или ждёт перезапуска (любое состояние юнита, кроме `inactive` и `failed`);
2. делает архив кода, данных, конфигов и юнитов в `/root/server-runner-migration-<время>/`;
3. выключает и убирает старые юниты `recruiter-scout*` до установки новых;
4. ставит новый код в `/opt/server-runner` (старый остаётся в `/opt/server-runner.old-<время>`) и новый `/opt/scout-browser/desktop-session.sh`, который подхватится при следующем перезапуске браузера;
5. копирует базы и профиль в `/var/lib/server-runner/scout/`, а `exclusions.txt`, `queries.txt`, `stack.txt`, `notes.txt` — в `/etc/server-runner/scout/`;
6. ставит юниты, проверяет `scout list` и `post status` от `server-runner`, включает новые таймеры;
7. проверяет, что на каждую задачу активен ровно один таймер.

Расписание приглашений хранится в `invites.sqlite3`, поэтому после переноса интервал в два дня продолжается с последнего прогона. Старые папки и пользователь `recruiter-scout` скрипт не удаляет. Если что-то падает после начала переключения, скрипт печатает команды отката по порядку: выключить новые таймеры, вернуть юниты из `units/`, вернуть `/opt/server-runner.old-<время>` и `desktop-session.sh`, включить старые таймеры. Старые данные в `/var/lib/recruiter-scout` скрипт не меняет.

## Тесты

```sh
python -B -m unittest discover -s tests -v
python -B tools/run_tests_on_host.py root@HOST --key ~/.ssh/KEY     # тот же набор на Linux-сервере
```

`tests/test_page_scripts.py` запускает скрипты постера и приглашений в настоящем headless Chrome на выдуманных страницах с той же структурой, что описана в `linkedin_page.py`. Тест проверяет сами скрипты и вызовы DevTools, но не то, что LinkedIn по-прежнему так выглядит. Без Chrome он пропускается; путь к нужному бинарнику задаёт `SERVER_RUNNER_TEST_CHROME`. Тестам постера `requests` и `Pillow` не нужны: если их нет, тесты подставляют заглушки.
