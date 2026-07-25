"""Скачать фото товара/сайта и привести к PNG — чтобы агент мог их ПОСМОТРЕТЬ (Read).

Зачем: на финале подбора, когда из текста уже многое ясно, полезно ГЛАЗАМИ убедиться, что
товар тот. Снимок сайта даёт session (PNG в архив), а фото товара лежат по URL из офферов.
Проблемы, которые решает этот модуль: CDN с Referer-гейтом (WB basket отдаёт .webp только с
заголовком Referer) и формат .webp, который Read не рендерит → грузим через curl_cffi с
импersonate+Referer и конвертируем в PNG (Pillow).

  python -m webengine.viewimg <url> [<url> …] [--out DIR]
Печатает пути сохранённых PNG (по строке на картинку) — их и читает агент.
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path
from urllib.parse import urlsplit


def _referer(url: str) -> str:
    if "wbbasket" in url or "wb.ru" in url:
        return "https://www.wildberries.ru/"
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}/"


def fetch_image(url: str, out_dir: Path, idx: int = 0) -> tuple[str | None, int | None]:
    """Скачать одну картинку и сохранить PNG. Возвращает (путь|None, status)."""
    from curl_cffi import requests as creq

    try:
        r = creq.get(url, headers={"Referer": _referer(url), "Accept": "image/*,*/*"},
                     impersonate="chrome", timeout=15)
    except Exception as e:  # noqa: BLE001
        return None, None
    if r.status_code != 200 or not r.content:
        return None, r.status_code
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        path = out_dir / f"img_{idx:02d}.png"
        img.save(path, "PNG")
        return str(path), 200
    except Exception:  # noqa: BLE001 — не распознали как картинку, сохраним как есть
        path = out_dir / f"img_{idx:02d}.bin"
        path.write_bytes(r.content)
        return str(path), 200


def fetch_images(urls: list[str], out_dir: Path | None = None) -> list[str]:
    """Скачать список URL → список путей PNG (для программного вызова из researcher)."""
    if out_dir is None:
        from .common.runlog import debug_root
        import time
        out_dir = debug_root() / "images" / time.strftime("%Y%m%d_%H%M%S")
    out: list[str] = []
    for i, u in enumerate(urls):
        path, _ = fetch_image(u, out_dir, i)
        if path:
            out.append(path)
    return out


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(prog="python -m webengine.viewimg",
                                 description="Скачать картинки и привести к PNG для просмотра.")
    ap.add_argument("urls", nargs="+", help="URL картинок")
    ap.add_argument("--out", help="папка для PNG (по умолчанию debug/images/<время>)")
    args = ap.parse_args(argv)

    out_dir = Path(args.out) if args.out else None
    if out_dir is None:
        from .common.runlog import debug_root
        import time
        out_dir = debug_root() / "images" / time.strftime("%Y%m%d_%H%M%S")
    for i, u in enumerate(args.urls):
        path, st = fetch_image(u, out_dir, i)
        print(path if path else f"[fail {st}] {u}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
