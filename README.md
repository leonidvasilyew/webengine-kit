# WebEngine Kit

WebEngine Kit даёт Claude Code и Codex отдельный Chrome. Агент может открыть страницу, прочитать ссылки и кнопки, заполнить форму, сохранить HTML и сделать снимок. Команда `webengine fetch` сначала пробует получить страницу по HTTP. Для работы с открытой вкладкой используйте `webengine farm`.

## Установка агентом

Передайте Claude Code или Codex ссылку и попросите установить Kit в выбранную папку. Агенту нужно клонировать репозиторий, выполнить install.ps1 и сразу из корня проверить `& .\.venv\Scripts\webengine.exe farm visit example.com https://example.com/`. Если навыки ещё не появились, команда работает в текущей сессии. Для обновления списка навыков откройте новую сессию. Для маршрутов и поиска организаций вдоль пути используйте навык yandex-maps и [инструкцию](skills/yandex-maps/SKILL.md).

## Установка на Windows

Понадобятся Google Chrome, Git, Python 3.10 или новее с командой `py` и доступ к GitHub. Проверено на Python 3.14. Установите нужный вам агент отдельно. Все команды ниже выполняются в PowerShell под обычной учётной записью.

```powershell
git --version
py -3 --version
Set-Location $HOME
git clone https://github.com/leonidvasilyew/webengine-kit.git
Set-Location .\webengine-kit
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -TestBrowser
```

Ключ `-TestBrowser` сразу проверяет открытие example.com в Chrome. Если GitHub просит войти, выберите аккаунт с доступом. При установке из ZIP распакуйте архив в постоянную папку, перейдите туда и выполните последнюю команду.

Установщик создаёт `.venv` внутри проекта, ставит пакет, запускает диагностику и связывает семь папок из `skills` с каталогами `~\.claude\skills` и `~\.codex\skills`. Для Codex учитывается `CODEX_HOME`. Существующие одноимённые навыки остаются на месте. При конфликте установщик показывает путь. Ключ `-SkipSkills` после имени скрипта устанавливает только командную строку. Папку проекта оставьте на месте, иначе ссылки на навыки перестанут работать.

### Первая проверка

В том же окне выполните следующий блок. Первая строка добавляет команду в PATH только для текущего окна и запущенных из него программ.

```powershell
$env:Path = "$PWD\.venv\Scripts;$env:Path"
webengine doctor
webengine farm visit example.com https://example.com/
webengine farm ping
webengine farm snapshot example.com
```

До первого визита сообщение о незапущенной ферме нормально. При первом `visit` откроется отдельный видимый Chrome. Дождитесь заголовка **Example Domain** и ссылки **Learn more**. У `ping` должно быть `"ok": true`, а у `snapshot` появится поле `shot` с путём к PNG. Если видите другую страницу, проверьте адрес и заголовок.

### Запуск агента

В новом окне PowerShell перед запуском агента выполните первую строку и выберите одну из двух команд. При установке в другую папку поправьте путь. Перезапустите уже открытые сессии, чтобы они увидели навыки.

```powershell
$env:Path = "$HOME\webengine-kit\.venv\Scripts;$env:Path"
claude
# или
codex
```

Например, напишите агенту

> Используй навык browse из WebEngine Kit. Открой https://example.com/, назови заголовок и адрес первой ссылки. Сделай снимок и дай путь к PNG. Оставь ферму запущенной.

| Навык | Когда пригодится |
| --- | --- |
| [webengine](skills/webengine/SKILL.md) | Выбрать команду и проверить установку |
| [browse](skills/browse/SKILL.md) | Открыть сайт, нажать кнопку, прочитать результаты, сделать снимок |
| [fetch](skills/fetch/SKILL.md) | Скачать одну или несколько страниц |
| [cookies](skills/cookies/SKILL.md) | Войти в аккаунт через окно Chrome и проверить сохранение сессии |
| [site-db](skills/site-db/SKILL.md) | Добавить адрес поиска или сценарий для сайта |
| [make-parser](skills/make-parser/SKILL.md) | Извлечь поля из сохранённого HTML |

## Поиск

```powershell
webengine sources list
webengine sources url google.com --q "Python документация"
webengine farm search google.com "Python документация" --limit 10
webengine farm search yandex.ru "Python документация" --limit 10
webengine farm msearch "Python документация" --domains bing.com,duckduckgo.com
```

Команда `sources url` только собирает ссылку. Команда `farm search` открывает страницу и показывает карту элементов. Сначала она ищет сценарий `flows.search`, затем использует шаблон `urls.search`. Для Google, Bing, DuckDuckGo, GitHub (репозитории) и Stack Overflow в комплекте есть шаблоны. Для русской Википедии есть пример заполнения формы, для Яндекса ещё и парсер результатов. Файл `template.invalid.json` служит образцом для нового сайта.

Сайты могут показывать согласие на cookies, проверку или страницу входа. Прежде чем использовать результат, проверьте заголовок, адрес и содержимое. Для Google и остальных шаблонов отдельного парсера выдачи нет.

## Управление вкладкой

```powershell
webengine farm visit example.com https://example.com/ --out page.html
webengine farm observe example.com
webengine farm act example.com click --ref 1
webengine farm observe example.com
webengine farm snapshot example.com --full-page
webengine farm domains
```

Номер `1` подходит, если в свежей карте под ним указана нужная ссылка. После перехода или обновления страницы получите карту снова. Команды обращаются к вкладке по исходному ключу домена, даже если ссылка увела на другой сайт. При параллельной работе проверьте URL вкладки перед действием.

Для выгрузки HTML и разбора выдачи Яндекса используйте

```powershell
webengine fetch "https://example.com/" --out page.html
webengine fetch "https://example.com/" --strategy farm --out rendered.html
webengine farm scrape yandex.ru "https://yandex.ru/search/?text=python"
```

Для нового сайта сначала сохраните HTML. Команда `scrape` требует подходящего парсера. Как добавить его, описано в [make-parser](skills/make-parser/SKILL.md).

## Вход и личные данные

```powershell
webengine farm window show
webengine farm login github.com --url https://github.com/login
webengine cookies list
webengine farm window minimized
webengine where
```

Запускайте вход из интерактивного терминала. Введите пароль и код самостоятельно в окне Chrome и только после входа нажмите Enter в терминале. Ферма использует отдельный профиль. Агенты, подключённые к одной ферме, видят одни и те же сессии. По умолчанию профиль, cookies, журналы и снимки находятся в `%LOCALAPPDATA%\webengine`. Не отправляйте эту папку, HTML личных страниц и данные авторизации другим людям. Оставьте порт фермы доступным только локально.

## Если что-то пошло не так

| Симптом | Что проверить |
| --- | --- |
| GitHub сообщает Repository not found | Проверьте адрес репозитория |
| PowerShell не находит webengine | В папке проекта выполните `.\.venv\Scripts\webengine.exe doctor`. Для короткой команды добавьте PATH как выше |
| Агент не видит навык | Проверьте предупреждения установщика, путь к папке навыков и перезапустите агент из подготовленного терминала |
| Chrome не найден | Установите Google Chrome под тем же пользователем и повторите установку |
| `farm_down` или долго нет ответа | Проверьте `webengine doctor`, `webengine farm ping` и последние строки журнала командой ниже. Порт по умолчанию 8787 |
| `blocked: true` или пустая выдача | Покажите окно через `webengine farm window show`, пройдите проверку вручную и повторите `observe` |
| `settled: false` | Страница ещё менялась на момент чтения. Проверьте её повторно через `observe` и `snapshot` |

```powershell
Get-Content "$env:LOCALAPPDATA\webengine\logs\farm.log" -Tail 30 -Encoding UTF8
webengine farm --help
webengine farm visit --help
```

## Обновление

Ферма общая для работающих с ней сессий. После обычной задачи оставляйте её запущенной. Перед обновлением владелец может завершить **свою ферму Kit** командой `webengine farm stop --force`, когда ей никто не пользуется. Уже работающий процесс продолжает использовать старый код до перезапуска.

```powershell
Set-Location "$HOME\webengine-kit"
git pull --ff-only
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

[История изменений](CHANGELOG.md) · [Лицензия MIT](LICENSE)

При запуске Chrome открывается видимым. Если основной экран по обеим сторонам не превышает 1920×1080 логических пикселей, окно разворачивается, иначе размер окна 1920×1080. Обычные вкладки оставляют вручную свёрнутое окно свёрнутым. В Windows после завершения процесса Chrome демон по умолчанию освобождает порт. Новый запуск не запоминает сворачивание. Задать другой режим можно через WEBENGINE_FARM_WINDOW (normal, minimized, hidden).
