"""Обслуживание Chrome-профилей скрейперов, чтобы user-data-dir не пух.

Гигиена профиля Chrome — критично для ПОСТОЯННОГО браузера: профиль пухнет до
гигабайтов и роняет драйвер («chrome not reachable»). Вызывать ПОСЛЕ driver.quit(), пока
Chrome не держит файлы.

Постоянный профиль (user-data-dir) копит КЭШИ (Cache / Code Cache / GPUCache / Dawn*) —
десятки МБ за сессии. Логин/сессия сайта живёт ОТДЕЛЬНО и кэшами не является:
  Default\\Network\\Cookies, Default\\Local Storage, Default\\Login Data,
  Default\\Web Data, Default\\Preferences  (+ расширения в Default\\Extensions).
Кэши безопасно удалять — Chrome их регенерирует, логин при этом цел.

Три режима (вызывать ПОСЛЕ driver.quit()):
  prune   — удалить только кэш-подпапки (логин сохраняется). Дёшево, профиль остаётся лёгким.
  restore — снести рабочий профиль и скопировать из master (полный откат к эталону).
  wipe    — удалить профиль целиком (Chrome создаст пустой при следующем запуске).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

__all__ = ["prune_caches", "restore_from_master", "wipe", "maintain", "dir_size_mb",
           "sanitize_profile", "step_enabled"]


def step_enabled(step: str) -> bool:
    """Включён ли шаг обслуживания профиля (опция). step: 'sanitize' | 'prune'.

    Нужна не всем — оставляем как ОПЦИЮ. По умолчанию ВКЛ
    (раздутый профиль роняет Chrome). Выключить: env WEBENGINE_PROFILE_SANITIZE=0 /
    WEBENGINE_PROFILE_PRUNE=0 (значения 0/off/false/no)."""
    v = os.environ.get(f"WEBENGINE_PROFILE_{step.upper()}", "1").strip().lower()
    return v not in ("0", "off", "false", "no")

# AI-модели Chrome (on-device optimization guide) — гигабайты в корне user-data-dir,
# скрейперу не нужны; их разрастание раздувало профиль до 7+ ГБ.
_AI_MODEL_DIRS = (
    "OptGuideOnDeviceModel",
    "OptGuideOnDeviceClassifierModel",
    "OptGuideOnDeviceTextSafetyModel",
    "optimization_guide_model_store",
)

# Подпапки-КЭШИ — встречаются и в корне user-data-dir, и в Default/. Чистим в обоих.
# Только чистый кэш: всё это Chrome пересоздаёт, к логину/сессии отношения не имеет.
_CACHE_DIR_NAMES = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GraphiteDawnCache",
    "GrShaderCache",
    "ShaderCache",
    "component_crx_cache",
    "extensions_crx_cache",
    # "Service Worker" НЕ трогаем: у части сайтов держит авто-состояние логина.
)


def dir_size_mb(p: str | Path) -> float:
    """Размер папки в МБ (0, если нет)."""
    root = Path(p)
    if not root.exists():
        return 0.0
    return sum(f.stat().st_size for f in root.rglob("*") if f.is_file()) / 1024 / 1024


def prune_caches(profile_dir: str | Path) -> float:
    """Удалить кэш-подпапки в профиле (в корне и в Default/). Логин сохраняется.
    Возвращает освобождённые МБ."""
    root = Path(profile_dir)
    if not root.exists():
        return 0.0
    freed = 0.0
    for base in (root, root / "Default"):
        if not base.is_dir():
            continue
        for name in _CACHE_DIR_NAMES:
            d = base / name
            if d.is_dir():
                freed += dir_size_mb(d)
                shutil.rmtree(d, ignore_errors=True)
    return freed


def restore_from_master(profile_dir: str | Path, master_dir: str | Path) -> None:
    """Полный откат: снести рабочий профиль и скопировать эталон (master)."""
    work, master = Path(profile_dir), Path(master_dir)
    if not master.exists():
        raise FileNotFoundError(f"master-профиль не найден: {master}")
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(master, work)


def wipe(profile_dir: str | Path) -> None:
    """Удалить профиль целиком (Chrome создаст пустой при следующем запуске)."""
    work = Path(profile_dir)
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)


def sanitize_profile(profile_dir: str | Path, *, max_pref_mb: float = 5.0) -> None:
    """Починка профиля ПЕРЕД запуском, БЕЗ потери логина/прогрева (куки и кэш не трогаем).

    Лечит две поломки, из-за которых Chrome не стартует / профиль пухнет до гигабайтов:
      * Default/Preferences (норма ~КБ) иногда разрастается до ГБ → Chrome давится им на
        старте («chrome not reachable»). Больше max_pref_mb — сбрасываем, Chrome создаст
        свежий. Логин в Default/Network/Cookies — НЕ затрагивается.
      * AI-модели Chrome (OptGuide*, гигабайты) — удаляем, скрейперу не нужны.
    Прогрев (Cache, куки) сохраняется → капча не возвращается.

    Опция: при WEBENGINE_PROFILE_SANITIZE=0 шаг пропускается целиком.
    """
    if not step_enabled("sanitize"):
        return
    root = Path(profile_dir)
    pref = root / "Default" / "Preferences"
    try:
        if pref.is_file() and pref.stat().st_size > max_pref_mb * 1024 * 1024:
            mb = pref.stat().st_size / 1024 / 1024
            pref.unlink()
            print(f"[profile] Preferences раздут ({mb:.0f} МБ) — сброшен (логин/куки целы)", file=sys.stderr)
    except OSError as e:
        print(f"[profile] не смог сбросить Preferences: {e}", file=sys.stderr)
    for name in _AI_MODEL_DIRS:
        d = root / name
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def maintain(
    profile_dir: str | Path,
    mode: str | None,
    *,
    master_dir: str | Path | None = None,
    label: str = "",
) -> None:
    """Диспетчер обслуживания профиля. mode: 'prune' | 'restore' | 'wipe' | 'off'/None.

    Безопасен к ошибкам — обслуживание профиля не должно ронять скрейп."""
    tag = f"[profile{(' ' + label) if label else ''}]"
    if mode == "prune" and not step_enabled("prune"):
        return
    try:
        if mode == "prune":
            freed = prune_caches(profile_dir)
            print(f"{tag} prune: освобождено {freed:.1f} МБ, теперь {dir_size_mb(profile_dir):.1f} МБ", file=sys.stderr)
        elif mode == "restore":
            if not master_dir:
                print(f"{tag} restore пропущен: master_dir не задан", file=sys.stderr)
                return
            restore_from_master(profile_dir, master_dir)
            print(f"{tag} restore из master ({dir_size_mb(profile_dir):.1f} МБ)", file=sys.stderr)
        elif mode == "wipe":
            wipe(profile_dir)
            print(f"{tag} wipe: профиль удалён", file=sys.stderr)
        elif mode in (None, "off"):
            pass
        else:
            print(f"{tag} неизвестный режим '{mode}' — пропуск", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 — обслуживание не должно ронять пайплайн
        print(f"{tag} ошибка обслуживания ({mode}): {e}", file=sys.stderr)
