"""Ядро фетчера: публичный контракт fetch() / fetch_many().

fetch(url) сам решает КАК достать страницу. Лестница из трёх ступеней, от дешёвой к сильной:

  requests   0.3–2.5 с   статика, API, всё, что сервер отдаёт готовым
  curl_cffi  ~1 с        то же, но с TLS-отпечатком Chrome (опциональная зависимость)
  farm       4–15 с      тёплый браузер на nodriver: JS, SPA, антибот, логины, интерактив

Порядок ступеней под КОНКРЕТНЫЙ домен строит `ladder_for()` из накопленной статистики
(доля успеха → скорость), а стартуем со ступени, которая сработала в прошлый раз. Поэтому
сайт, которому хватает HTTP, не платит за браузер, а тяжёлый сайт не тратит время на
заведомо бесполезные попытки.

Блок/капчу детектит `captcha.detect`; решать её умеет ферма — в headed-окне человека зовут
один раз, и снятые куки уезжают в общий пул (cookies.py), доступный и HTTP-ступеням.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..common import RunLog
from . import captcha, cookies, http
from .memory import DomainMemory, default_memory, domain_of

# Состав лестницы и порядок по умолчанию. Реальный порядок под домен даёт ladder_for().
DEFAULT_LADDER = ["requests", "curl_cffi", "farm"]

# Приоры для домена БЕЗ статистики. Шансы считаем равными намеренно: тогда порядок решает
# цена, и незнакомый сайт сперва пробуется дёшево (0.5 с), а не сразу браузером (8 с). Как
# только по домену накопятся замеры, ladder_for поднимет реально работающую ступень наверх —
# ферме не нужен аванс в приорах, она его зарабатывает.
_PRIOR_RATE: dict[str, float] = {}
_DEFAULT_RATE = 0.5
_BASE_COST = {"requests": 1.0, "curl_cffi": 1.5, "farm": 8.0}
_MIN_ATTEMPTS = 2      # меньше попыток — доля успеха не доказательна, берём приор


def ladder_for(domain: str, base: list[str], mem: DomainMemory) -> list[str]:
    """Порядок ступеней ПОД ДОМЕН из статистики: сперва по доле успеха (бакеты по 0.25 —
    шум не рулит), затем по скорости (ema_s; без замеров — приор-цена). Так лестница «по
    силе» становится лестницей «по целесообразности» и сама замечает деградацию."""
    stats = mem.stats(domain)

    def _rate_of(s: str):
        st = stats.get(s) or {}
        n = st.get("ok", 0) + st.get("fail", 0)
        return (st.get("ok", 0) / n) if n >= _MIN_ATTEMPTS else None

    # Ступень, которую для этого домена ещё НИ РАЗУ не пробовали, получает шанс наравне с
    # лучшей известной — тогда порядок решает цена, и она пробуется первой. Иначе один заход
    # браузером навсегда закреплял бы за доменом дорогой путь: у фермы 100%, у нетронутого
    # requests — приор 0.5, и дешёвая ступень не получала ни одной попытки. Одна проба стоит
    # доли секунды, а её исход сразу попадает в статистику и больше не переигрывается.
    known = [r for r in (_rate_of(s) for s in base) if r is not None]
    best_known = max(known) if known else _DEFAULT_RATE

    def key(s: str):
        st = stats.get(s) or {}
        n = st.get("ok", 0) + st.get("fail", 0)
        if n == 0:
            rate = max(best_known, _PRIOR_RATE.get(s, _DEFAULT_RATE))
        else:
            rate = _rate_of(s)
            if rate is None:                     # попытки были, но их мало для вывода
                rate = _PRIOR_RATE.get(s, _DEFAULT_RATE)
        cost = st.get("ema_s")
        if cost is None:
            cost = _BASE_COST.get(s, 20.0)
        return (-round(rate * 4) / 4, cost)

    return sorted(base, key=key)


# Серая зона: detect() забраковал, но статус None/200 и тело не меньше этого — есть смысл
# спросить внешний валидатор. Однозначный блок (403/429/503, пусто) сюда не попадает.
GRAY_ZONE_MIN_HTML = 2000

# Сигнатуры «промежуточных» проверочных страниц с авто-редиректом: не капча и не контент, а
# прокладка. Qrator (`/__qrator/`) отдаёт ~6 КБ заставку и сам разворачивается в контент за
# ~2 с; ServicePipe — то же со спиннером. Для HTTP-ступеней (JS не исполняют) это верный
# признак «дальше только браузер»; ферма же умеет дождаться разворота сама.
_INTERSTITIAL_MARKERS = ("servicepipe.ru", "id_captcha_frame_div", "/checkjs/", "/__qrator/")


@dataclass
class FetchResult:
    """Итог фетча (публичный контракт)."""
    html: Optional[str]
    status: Optional[int]
    final_url: str
    strategy: str
    ok: bool
    meta: dict = field(default_factory=dict)
    error: Optional[str] = None


@dataclass
class FetchOptions:
    """Опции фетча. Все со здравыми дефолтами — fetch(url) работает без них."""
    wait_css: Optional[str] = None         # CSS-селектор, которого дождаться (ферма)
    wait_timeout: int = 15
    scroll: bool = False                   # прокрутить для ленивого контента (ферма)
    timeout: int = 15                      # таймаут HTTP-ступеней, сек
    flow: Optional[str] = None             # рецепт из базы источников для фермы (listing/detail)
    captcha_pause: bool = True             # звать пользователя на капчу (если не задавлено env)
    captcha_mode: Optional[str] = None     # wait | skip | service (см. captcha.resolve_mode)
    captcha_patterns: Optional[list] = None  # посайтовая сигнатура капчи (база: fetch.captcha)
    min_html_len: int = 500                # короче — считаем мусором/блоком
    force_strategy: Optional[str] = None   # принудительная ступень (игнор памяти/лестницы)
    ladder: Optional[list[str]] = None     # своя лестница (по умолчанию DEFAULT_LADDER)
    use_memory: bool = True                # стартовать со ступени из памяти домена
    # Внедряемые зависимости (для тестов/прогонов); None → общие на процесс.
    log: Optional[RunLog] = None
    memory: Optional[DomainMemory] = None
    # Опциональный валидатор страницы: (html, final_url) -> объект с .ok/.reason. Зовётся
    # ТОЛЬКО в серой зоне; ok → принять страницу и остановить лестницу. Фетчер не знает про
    # LLM — валидатор строит и прокидывает вызывающий.
    validate: Optional[Callable] = None


# --- ленивый общий RunLog на процесс (если caller не передал свой) ---
_default_log: Optional[RunLog] = None
_default_log_lock = threading.Lock()


def _get_log(opts: FetchOptions) -> RunLog:
    global _default_log
    if opts.log is not None:
        return opts.log
    with _default_log_lock:
        if _default_log is None:
            _default_log = RunLog("fetcher")
        return _default_log


def _is_success(res: FetchResult, opts: FetchOptions) -> tuple[bool, list[str]]:
    """(успех?, сигналы блока). Успех = есть HTML, статус < 400, не мусор, не капча и не
    промежуточная заставка-челлендж."""
    if res.html is None:
        return False, ["нет HTML"]
    if res.status is not None and res.status >= 400:
        return False, [f"HTTP {res.status}"]
    blocked, signals = captcha.detect(res.html, res.status, opts.captcha_patterns)
    if len(res.html) < opts.min_html_len:
        return False, signals or ["слишком короткий HTML"]
    low = res.html.lower()
    if any(m in low for m in _INTERSTITIAL_MARKERS):
        return False, (signals or []) + ["промежуточная заставка-челлендж (не контент)"]
    return (not blocked), signals


def _gray_zone(res: FetchResult) -> bool:
    """detect() забраковал, но статус None/200 и тело большое — стоит спросить валидатор."""
    return (res.html is not None
            and res.status in (None, 200)
            and len(res.html) >= GRAY_ZONE_MIN_HTML)


def _validate(validate: Callable, res: FetchResult, log: RunLog, domain: str):
    """Дёрнуть валидатор. Любой его сбой не роняет фетч — лестница эскалирует как обычно."""
    try:
        verdict = validate(res.html, res.final_url)
    except Exception as e:  # noqa: BLE001
        log.event("validate_error", domain=domain, strategy=res.strategy, error=repr(e))
        return None
    log.event("validate", domain=domain, strategy=res.strategy,
              ok=getattr(verdict, "ok", None), reason=getattr(verdict, "reason", None))
    return verdict


def _run_strategy(name: str, url: str, opts: FetchOptions, log: RunLog) -> FetchResult:
    # Куки залогиненного аккаунта из общего пула — чтобы сессия работала и в HTTP-ступенях.
    jar = cookies.load_jar(domain_of(url)) or None
    if name == "requests":
        r = http.fetch_requests(url, timeout=opts.timeout, cookies=jar)
        return FetchResult(r.html, r.status, r.final_url, name, ok=False, meta={}, error=r.error)
    if name == "curl_cffi":
        r = http.fetch_curl_cffi(url, timeout=opts.timeout, cookies=jar)
        return FetchResult(r.html, r.status, r.final_url, name, ok=False, meta={}, error=r.error)
    if name == "farm":
        return _run_farm(url, opts)
    return FetchResult(None, None, url, name, ok=False, meta={},
                       error=f"неизвестная стратегия '{name}'")


def _run_farm(url: str, opts: FetchOptions) -> FetchResult:
    """Ступень «farm»: тёплый браузер-демон.

    До этой ступени лестница доходит только тогда, когда дешёвый HTTP не справился, — то есть
    браузер действительно нужен. Поэтому демон здесь при необходимости поднимается САМ
    (`ensure_running`; выключается WEBENGINE_FARM_AUTOSTART=0). Статистику ступени пишет сам
    демон, дублировать её здесь нельзя."""
    from ..farm import ensure_running, fetch_result  # ленивый импорт (farm грузит core лениво)
    up = ensure_running()
    if not up.get("ok"):
        return FetchResult(None, None, url, "farm", ok=False, meta={"farm_down": True},
                           error=f"{up.get('error', 'ферма недоступна')}; {up.get('hint', '')}".strip("; "))
    res = fetch_result(url, flow=opts.flow)
    if res is None:
        return FetchResult(None, None, url, "farm", ok=False, meta={},
                           error="ферма не ответила (`webengine farm serve`)")
    return res


def _snapshot(log: RunLog, domain: str, res: FetchResult, *, tag: str) -> Optional[str]:
    if not res.html:
        return None
    name = f"{domain or 'page'}_{res.strategy}{tag}.html"
    try:
        path = log.artifact(name, res.html, url=res.final_url, strategy=res.strategy)
        return str(path)
    except Exception as e:  # noqa: BLE001 — архив не должен ронять фетч
        print(f"[fetcher] не смог сохранить снимок: {e}")
        return None


def fetch(url: str, opts: Optional[FetchOptions] = None) -> FetchResult:
    """Достать страницу по URL. Перебирает лестницу, начиная с запомненной для домена
    ступени; эскалирует при провале/блоке; пишет дебаг-архив. Всегда возвращает FetchResult
    (ok=False, если ни одна ступень не сработала)."""
    opts = opts or FetchOptions()
    log = _get_log(opts)
    mem = opts.memory or default_memory()
    domain = domain_of(url)

    # «Глухой» домен: вся лестница недавно не отдала контента — пропускаем сразу, не тратя
    # ступени. Снимется при успехе или по истечении cooldown.
    if not opts.force_strategy and opts.use_memory and mem.is_blocked(domain):
        log.event("fetch_skip_blocked", url=url, domain=domain,
                  blocked_for_s=round(mem.blocked_remaining(domain)))
        return FetchResult(None, None, url, "skipped", ok=False, meta={"skipped": True},
                           error="домен помечен «глухим» (даже ферма не отдавала контент); пропущен")

    ladder = list(opts.ladder or DEFAULT_LADDER)
    if opts.force_strategy:
        ladder = [opts.force_strategy]
    elif opts.use_memory:
        ladder = ladder_for(domain, ladder, mem)
    start = 0
    if not opts.force_strategy and opts.use_memory:
        remembered = mem.get(domain)
        if remembered in ladder:
            start = ladder.index(remembered)
            # …но НЕ проскакиваем ступени, которые для этого домена ещё ни разу не пробовали.
            # Иначе один заход браузером (например, `farm visit`) навсегда прописывает домену
            # дорогой путь: ферма отработала — значит «помним ферму», а дешёвый requests так
            # и не получил ни одной попытки. Разовая проба стоит доли секунды и закрывает
            # вопрос: сработает — домен подешевеет, нет — статистика это запомнит.
            stats = mem.stats(domain)
            for i in range(start):
                st = stats.get(ladder[i]) or {}
                if st.get("ok", 0) + st.get("fail", 0) == 0:
                    start = i
                    break

    t0 = time.perf_counter()
    log.event("fetch_start", url=url, domain=domain,
              start_strategy=ladder[start] if ladder else None,
              remembered=mem.get(domain))

    last: Optional[FetchResult] = None
    for i in range(start, len(ladder)):
        name = ladder[i]
        if last is not None:
            log.event("strategy_switch", url=url, domain=domain,
                      from_strategy=last.strategy, to_strategy=name)
        t_rung = time.perf_counter()
        res = _run_strategy(name, url, opts, log)
        rung_s = round(time.perf_counter() - t_rung, 2)
        last = res
        ok, signals = _is_success(res, opts)
        # Серая зона: detect() кричит «блок», но статус 200 и тело большое — спросим
        # валидатор. ok → принимаем страницу и останавливаем лестницу.
        if not ok and opts.validate is not None and _gray_zone(res):
            verdict = _validate(opts.validate, res, log, domain)
            if verdict is not None and getattr(verdict, "ok", False):
                ok, signals = True, []
        if ok:
            res.ok = True
            res.meta["elapsed_s"] = round(time.perf_counter() - t0, 2)
            if name != "farm":               # статистику фермы пишет её демон
                mem.record(domain, name, ok=True, elapsed_s=rung_s)
            ref = _snapshot(log, domain, res, tag="")
            log.event("fetch_done", url=url, domain=domain, strategy=name, ok=True,
                      status=res.status, bytes=len(res.html or ""), html_ref=ref,
                      elapsed_s=res.meta["elapsed_s"])
            return res
        blocked, _ = captcha.detect(res.html, res.status, opts.captcha_patterns)
        if blocked:
            log.event("captcha", url=url, domain=domain, strategy=name, signals=signals)
        if name != "farm":
            mem.record(domain, name, ok=False, elapsed_s=rung_s)
        _snapshot(log, domain, res, tag="_blocked" if blocked else "_fail")

    res = last or FetchResult(None, None, url, ladder[start] if ladder else "?", ok=False,
                              meta={}, error="нет стратегий")
    res.ok = False
    res.meta["elapsed_s"] = round(time.perf_counter() - t0, 2)
    # Вся лестница молчит — помечаем домен «глухим» на cooldown. Но если браузерная ступень
    # вообще не состоялась (ферму не удалось поднять), домен не виноват: не метим его, а
    # честно говорим про ферму — иначе после её запуска сайт молча пропускался бы.
    farm_down = bool(res.meta.get("farm_down"))
    if not opts.force_strategy and opts.use_memory and not farm_down:
        mem.mark_blocked(domain)
    log.event("fetch_done", url=url, domain=domain, strategy=res.strategy, ok=False,
              status=res.status, error=res.error, elapsed_s=res.meta["elapsed_s"],
              marked_blocked=(not opts.force_strategy and opts.use_memory and not farm_down))
    return res


def fetch_many(
    urls: list[str],
    opts: Optional[FetchOptions] = None,
    *,
    max_workers: int = 5,
) -> list[FetchResult]:
    """Параллельно достать список URL (порядок результатов = порядок входа). Общий RunLog и
    память на весь батч. Ферма внутри домена параллелит вкладками сама."""
    opts = opts or FetchOptions()
    if opts.log is None:
        opts.log = _get_log(opts)
    if opts.memory is None:
        opts.memory = default_memory()

    results: list[Optional[FetchResult]] = [None] * len(urls)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch, u, opts): i for i, u in enumerate(urls)}
        for fut, i in futs.items():
            try:
                results[i] = fut.result()
            except Exception as e:  # noqa: BLE001 — один URL не должен ронять батч
                results[i] = FetchResult(None, None, urls[i], "?", ok=False,
                                         meta={}, error=f"исключение: {e}")
    return results  # type: ignore[return-value]


def login(domain: str, *, url: Optional[str] = None) -> dict:
    """Дать пользователю войти в аккаунт домена в окне фермы и забрать куки в общий пул.
    Тонкая обёртка над captcha.handoff — единственный интерактивный путь в ките."""
    return captcha.handoff(domain, url=url, reason="login")


__all__ = ["fetch", "fetch_many", "login", "FetchOptions", "FetchResult", "ladder_for",
           "DEFAULT_LADDER"]
