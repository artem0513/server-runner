# RecruiterScout

Тулза для поиска рекрутеров по вашему профилю. По умолчанию DeepSeek ищет в публичных источниках упоминание рекрутера, ссылку на профиль LinkedIn и отдельное подтверждение активного найма. Тулза сохраняет профиль только тогда, когда обе ссылки вернул веб-поиск. Релевантность вакансии и актуальность найма оценивает модель. [Веб-поиск DeepSeek](https://api-docs.deepseek.com/guides/web_tools/)

В SQLite попадает до 30 новых профилей за запуск. Следующая подборка возможна через два календарных дня после последней непустой подборки по часовому поясу системы. Пустой результат оставляет день доступным для повтора. Повторяющиеся ссылки с региональными доменами, параметрами или разным регистром сводятся к одному профилю. SQLite применяет ограничение на подборку и уникальность в одной транзакции.

## Запуск на Windows

Требуются Python 3.11+ и API-ключ DeepSeek. Скопируйте `profile.example.md` в `profile.local.md` и заполните свои роли, навыки, регион и предпочтения. Текст профиля передаётся API для поиска. Сохраните ключ одной строкой в `%LOCALAPPDATA%\RecruiterScout\deepseek-api-key.txt`. [Получение API-ключа](https://api-docs.deepseek.com/en/)

CLI также читает переменную `DEEPSEEK_API_KEY`, если не передан `--deepseek-key-file`.

Раздел `## Web search queries` в профиле задаёт от 1 до 8 поисковых фраз, каждая до 128 символов. С этим разделом приложение запускает прямой Search API, отбирает рекрутеров по найденным страницам и ищет их публичные URL в LinkedIn по имени и работодателю. [DeepSeek Search API](https://api-docs.deepseek.com/guides/search/)

```powershell
Copy-Item profile.example.md profile.local.md
notepad profile.local.md
python -B recruiter_scout.py run --profile profile.local.md --deepseek-key-file "$env:LOCALAPPDATA\RecruiterScout\deepseek-api-key.txt"
python -B recruiter_scout.py list
```

`run` завершается с ошибкой, если DeepSeek не завершил веб-поиск. Если поиск выполнен и подходящих новых профилей нет, команда возвращает `no_new_profiles`. В выводе `list` запись `prepared` означает подготовленный контакт. `data/scout.sqlite3` и `profile.local.md` исключены из Git. DevelopmentFramework установлен локально в `.devframework`, его память живёт отдельно от данных тулзы.

Прежний поиск через LinkedIn-плагин доступен с `run --provider codex --profile profile.local.md` при наличии Codex CLI с входом в ChatGPT.

## Проверка кликов на тестовой странице

```powershell
python -B recruiter_scout.py demo-seed
python -B recruiter_scout.py demo-serve
```

Попросите Codex открыть адрес, который напечатает `demo-serve`, и нажать **Connect** у тестового рекрутера. Страница использует только вымышленные контакты. Клик записывает `simulated` в отдельную базу `data/demo.sqlite3`. Состояние можно увидеть после обновления страницы или командой `python -B recruiter_scout.py --db data/demo.sqlite3 list`.

LinkedIn запрещает автоматическое добавление контактов через браузер. Официальный API для приглашений доступен одобренным партнёрам. В этой версии кнопка **Connect** работает только на тестовой странице. [Правила LinkedIn](https://www.linkedin.com/help/linkedin/answer/a1341387/prohibited-software-and-extensions) · [Invitations API](https://learn.microsoft.com/en-us/linkedin/shared/integrations/communications/invitations)

## Подготовка Linux-сервера

В `deploy/` лежат файлы `systemd` для запуска поиска при выключенном ПК. Приложение размещается в `/opt/recruiter-scout` и запускается от системного пользователя `recruiter-scout`. Его домашний каталог `/var/lib/recruiter-scout` хранит профиль поиска и SQLite. Таймер проверяет расписание ежедневно в 09:00 по времени Бухареста. Приложение проверяет интервал между непустыми подборками в том же часовом поясе.

Поместите заполненный профиль в `/var/lib/recruiter-scout/profile.local.md` с правами чтения для пользователя сервиса. API-ключ хранится в `/etc/recruiter-scout/deepseek-api-key` с владельцем `root` и правами `0600`. Systemd передаёт его процессу как защищённый файл. Для запуска поиска через DeepSeek достаточно этого ключа. [Учётные данные systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#Credentials)

```sh
systemctl start recruiter-scout.service
journalctl -u recruiter-scout.service -n 30
```

Перед пробным запуском установите файлы сервиса и таймера из `deploy/` в `/etc/systemd/system/` и выполните `systemctl daemon-reload`. Таймер можно включить после успешного пробного поиска.

```sh
systemctl enable --now recruiter-scout.timer
systemctl list-timers recruiter-scout.timer
```

## Режим сбора профилей рекрутеров

`run --mode profiles` ищет не вакансии, а самих рекрутеров: до 72 запросов `site:linkedin.com/in` по целевым регионам профиля, затем модель отбирает из найденных профилей до 30 человек и разбирает имя, работодателя, должность и локацию. В SQLite попадает до 30 профилей за запуск.

Подтверждением здесь служит публичный профиль самого рекрутера, а не отдельная вакансия. Поэтому в подборке бывают рекрутеры широкого IT-профиля, а не только те, кто прямо сейчас закрывает .NET-вакансию. Строгая проверка «имя рекрутера + отдельное подтверждение найма» остаётся в режиме по умолчанию: `--mode brief`.

На Linux сервис запускается с `--mode profiles`. Таймер срабатывает ежедневно в 09:00 по Бухаресту, интервал между непустыми подборками — два календарных дня.

## Приглашения из залогиненного браузера

`invite --limit 30` не использует API поиска: он открывает People Search в браузере на сервере (`scout-browser.service`, профиль `chrome-scout`), ищет рекрутеров по запросам из брифа, оставляет 2-й и 3-й круг и нажимает **Connect**. Приглашения уходят по одному со случайной паузой: 60–160 секунд в 70% случаев, 160–320 в 20%, 320–600 в 10%; между поисковыми запросами 20–70 секунд. За запуск не больше 30, отправленные профили пишутся в `invites.sqlite3` рядом с основной базой.

Расписание тоже случайное. Таймер срабатывает ежедневно в 09:00 по Бухаресту со случайной задержкой до десяти часов, поэтому прогон попадает в случайное время между 09:00 и 19:00. Приложение само решает, пора ли начинать: между двумя непустыми прогонами выдерживается два календарных дня, а в промежуточный день запуск завершается сразу со статусом `not_due`. Ручной запуск в обход расписания: `--force`.

Что важно знать перед включением таймера:

- LinkedIn запрещает автоматические приглашения. Аккаунт может получить ограничение или блокировку, и это единственный реальный риск всей схемы.
- Кнопка **Connect** в результатах поиска открывает окно приглашения. Скрипт добавляет короткую заметку о поиске удалённых .NET-ролей и отправляет приглашение; текст заметки лежит в `DEFAULT_NOTE` в `scout_linkedin.py`.
- Отправленное приглашение нельзя отредактировать, но можно отозвать: My Network → Manage invitations → Sent → Withdraw.

```sh
systemctl start recruiter-scout-invite.service
journalctl -u recruiter-scout-invite.service -n 30
systemctl enable --now recruiter-scout-invite.timer
```

## Тесты

```sh
python -B -m unittest discover -s tests -v
```
