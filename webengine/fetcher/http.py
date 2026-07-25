"""HTTP-ступени лестницы: дёшево и без браузера.

  requests   — обычный GET. 0.3–2.5 с. Берёт статические страницы, API, RSS, всё, что
               отдаётся сервером готовым.
  curl_cffi  — тот же GET, но с TLS-отпечатком настоящего Chrome (JA3/JA4). Нужен там, где
               сайт режет дефолтный TLS Python, но JS для контента не требуется.
               ОПЦИОНАЛЬНАЯ зависимость: `pip install webengine-kit[curl]`; без неё ступень
               честно сообщает об этом и лестница идёт к ферме.

Всё, что требует исполнения JS (SPA, антибот-челлендж, интерактив), — это ступень `farm`
(один тёплый браузер на nodriver), см. `webengine/farm.py`.

ПРОКСИ: HTTP-ступени ходят НАПРЯМУЮ, мимо env-прокси и системного прокси ОС
(`trust_env=False` у requests, `CURLOPT_PROXY=""` у curl_cffi — иначе libcurl всё равно
читает env). Так личный VPN не влияет на фетч. Проксировать браузер, если надо, — через
`WEBENGINE_FARM_PROXY` (ферма умеет и bypass-список).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import requests

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/149.0.0.0 Safari/537.36"
)


@dataclass
class HttpResult:
    """Итог HTTP-фетча: HTML + статус + конечный URL (после редиректов) + ошибка."""
    html: Optional[str]
    status: Optional[int]
    final_url: str
    error: Optional[str] = None


def _http_headers(extra: Optional[dict]) -> dict:
    h = {
        "User-Agent": _DEFAULT_UA,
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if extra:
        h.update(extra)
    return h


def fetch_requests(
    url: str,
    *,
    headers: Optional[dict] = None,
    cookies: Optional[dict] = None,
    timeout: int = 15,
) -> HttpResult:
    """GET через requests. Быстро; JS не исполняется."""
    try:
        with requests.Session() as s:
            s.trust_env = False        # мимо env-прокси и системного прокси ОС
            resp = s.get(url, headers=_http_headers(headers), cookies=cookies,
                         timeout=timeout, allow_redirects=True)
        return HttpResult(html=resp.text, status=resp.status_code, final_url=str(resp.url))
    except requests.exceptions.RequestException as e:
        return HttpResult(html=None, status=None, final_url=url, error=str(e))


def fetch_curl_cffi(
    url: str,
    *,
    impersonate: str = "chrome124",
    headers: Optional[dict] = None,
    cookies: Optional[dict] = None,
    timeout: int = 15,
) -> HttpResult:
    """GET с мимикрией TLS-фингерпринта Chrome. Многие фильтры смотрят на ClientHello и
    режут дефолтный TLS Python — curl_cffi шлёт тот же, что настоящий браузер."""
    try:
        from curl_cffi import CurlOpt          # noqa: PLC0415 — опциональная зависимость
        from curl_cffi import requests as _cffi  # noqa: PLC0415
    except ImportError:
        return HttpResult(html=None, status=None, final_url=url,
                          error="curl_cffi не установлен (pip install webengine-kit[curl])")
    try:
        # CURLOPT_PROXY="" — единственный надёжный способ запретить libcurl читать env-прокси
        # (trust_env/proxies=None его НЕ отключают, проверено).
        resp = _cffi.get(url, headers=_http_headers(headers), cookies=cookies,
                         timeout=timeout, impersonate=impersonate,
                         curl_options={CurlOpt.PROXY: b""})
        return HttpResult(html=resp.text, status=resp.status_code, final_url=str(resp.url))
    except Exception as e:  # noqa: BLE001 — curl_cffi кидает разные типы
        return HttpResult(html=None, status=None, final_url=url, error=str(e))


def curl_cffi_available() -> bool:
    """Стоит ли опциональная ступень curl_cffi (для CLI-диагностики и лестницы)."""
    try:
        import curl_cffi  # noqa: F401,PLC0415
    except ImportError:
        return False
    return True


__all__ = ["HttpResult", "fetch_requests", "fetch_curl_cffi", "curl_cffi_available"]
