---
name: webengine
description: Обзор кита WebEngine и полный список его команд — что вообще умеет тёплый браузер, лестница фетча, пул кук, база сайтов и парсеры. Использовать, когда встроенный веб-фетч вернул пустоту или заглушку, нужен интерактив со страницей, скриншот, вход в аккаунт, обход капчи руками пользователя, много страниц разом — или просто чтобы выбрать правильный из навыков browse / fetch / cookies / site-db / make-parser.
---

# webengine — что это и куда смотреть

В Windows используй установленный Kit сразу. Если webengine нет в PATH, определи папку Kit на два уровня выше реальной папки навыка (у junction смотри Target). В PowerShell задай $kit этим путём и выполни `$env:Path = "$kit\.venv\Scripts;$env:Path"`. Проверь `webengine doctor`. Для браузерных задач используй `webengine farm visit`, демон запускается сам.


Живой браузер и лестница фетча для случаев, где обычный веб-фетч бессилен: JS-сайты, антибот,
логины, интерактив, скриншоты. Демон поднимается сам, окно открывается видимым, состояние
(куки, память по доменам, парсеры) живёт между запусками.

**Первое, что стоит знать:** ничего запускать вручную не надо, ферма поднимается по первой
команде (~40 с холодного старта, дальше секунды). Если что-то не работает —
`webengine doctor` покажет, чего не хватает.

## Какой навык под какую задачу

| Задача | Навык |
|---|---|
| открыть сайт, кликать, заполнять формы, листать, скриншот | **browse** |
| просто достать страницу (HTML/факт) самым дешёвым способом | **fetch** |
| сайт требует вход, показал капчу, «меня не узнают» | **cookies** |
| собрать ссылку поиска/каталога с фильтрами, вспомнить, что знаем о сайте | **site-db** |
| нужны данные структурой, а парсера для сайта нет или он сломался | **make-parser** |

## Полный список команд

```
# фетч (лестница requests → curl_cffi → браузер)
webengine fetch <url> [<url2> …]           достать (несколько — параллельно)
    --out FILE|DIR   --strategy requests|curl_cffi|farm   --flow listing|detail
    --wait-css CSS   --scroll   --workers N   --no-memory   --no-pause
webengine fetch --stats [домен]            что для домена работает и как быстро

# разбор в данные
webengine scrape <url> [--listing]         фетч + парсер домена → JSON
    --strategy …   --out page.html   --captcha wait|skip|service
webengine parser <домен> <снимок.html>     написать парсер под домен (отдельный агент)

# браузер
webengine farm visit <домен> "<url>"       зайти + карта элементов
    --quick   --no-observe   --out FILE   --json
webengine farm observe <домен>             карта элементов текущей страницы
    --filter ТЕКСТ   --limit N
webengine farm act <домен> <действие>      одно действие
    click|click_text|type|press|eval|query|wait_css|scroll|html
    --ref N | --css "…"   --value "…"   --key "Enter"   --js "…"   --shot   --json
webengine farm do <домен> --steps '[…]'    пачка шагов одним вызовом
webengine farm search <домен> "<запрос>"   войти в поиск сайта по рецепту из базы
webengine farm msearch "<запрос>" --domains a,b,c     поиск сразу по нескольким сайтам
webengine farm mscrape <url…> [--detail] [--save-dir D]   пачка страниц параллельно
webengine farm net <домен> [--offers] [--filter graphql] [--save-dir D]   JSON API сайта
webengine farm snapshot <домен> [--full-page]        PNG-скриншот
webengine farm window show|minimized|hidden          показать/убрать окно браузера
webengine farm close <домен> [--full]                схлопнуть вкладки домена
webengine farm domains | ping                        что открыто / жива ли ферма
webengine farm serve [--headless] [--port N] [--prewarm a,b]   поднять вручную (обычно не нужно)
webengine farm prewarm example.com          заранее открыть домен

# сессии и доступ
webengine farm login <домен> [--url U]     ручной вход, куки → в общий пул
webengine farm unblock <домен>             капча/блок: показать окно и позвать человека
webengine cookies list                     что лежит в пуле
webengine cookies show <домен> [--reveal]  куки по одной (значения замаскированы)
webengine cookies rm <домен> [--name N …]  удалить домен целиком или отдельные куки
webengine cookies prune [домен] | clear --yes

# база знаний о сайтах
webengine sources list | show <домен> | validate
webengine sources url <домен> --q "…"
webengine farm record-filter <домен> --category C --group G --value V   выяснить кодировку фильтра
webengine farm apply-filter <домен> --category C --filters '{"группа":"значение"}'

# служебное
webengine doctor      всё ли готово (Chrome, зависимости, прокси, жива ли ферма)
webengine where       где лежит состояние: профиль, куки, память, парсеры, логи
webengine img <url|файл>   картинка → PNG, чтобы её можно было посмотреть
```

Из Python доступно то же самое: `from webengine.fetcher import fetch, fetch_many, cookies`,
`from webengine.farm import send, mscrape` — `send({"op": …})` шлёт ферме любую команду.

## Три правила, которые экономят больше всего

1. **Не ходи по одному.** Несколько URL — одной командой (`fetch url1 url2 …`, `mscrape`),
   несколько сайтов — параллельными вызовами в одном ходу. Четыре страницы одного сайта
   занимают ~5 с вместо ~20.
2. **Не разглядывай скриншоты для навигации.** `observe` даёт нумерованную карту элементов,
   `act --ref N` бьёт по номеру. PNG — только чтобы УВИДЕТЬ (фото, вёрстка, показать человеку).
3. **Записывай найденное в базу сайта.** Разобрался, как войти в поиск или как кодируется
   фильтр, — сохрани в `sources` (навык **site-db**). Следующий прогон не будет выяснять
   это заново.

## Границы

Кит ходит по сайтам браузером пользователя и под его логинами. Уважай условия сайтов и
robots.txt, держи разумный темп, не пытайся обойти защиту в лоб: правильная эскалация —
дешёвый фетч → браузер → живой человек (`unblock`). Куки из пула равны паролям: не печатай
их значения, не копируй в файлы проекта и переписку.

## Быстрая проверка

Выполни `webengine doctor`, затем `webengine farm visit example.com https://example.com/`. Если команды нет в PATH, при стандартной установке в PowerShell используй `& "$HOME\webengine-kit\.venv\Scripts\webengine.exe" doctor`. Для проверки результата нужны заголовок Example Domain и ссылка Learn more. Оставь общую ферму включённой. Для разбора выдачи с готовым парсером есть `webengine farm scrape yandex.ru "https://yandex.ru/search/?text=python"`.
