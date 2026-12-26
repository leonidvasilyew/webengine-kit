"""Plan local Yandex Maps searches, collect via WebEngine farm, merge by branch."""
import argparse
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from bs4 import BeautifulSoup


def panel(path):
    tag = BeautifulSoup(path.read_bytes(), "html.parser", from_encoding="utf-8").select_one("script.state-view")
    if not tag:
        raise ValueError("missing Maps state")
    return json.loads(tag.get_text())["stack"][0]


def distance(a, b):
    x, y = math.radians(a[1]), math.radians(b[1])
    dx = math.radians(a[0] - b[0])
    h = math.sin((x-y)/2)**2 + math.cos(x)*math.cos(y)*math.sin(dx/2)**2
    return 12742000 * math.asin(math.sqrt(min(1, h)))


def anchors(route, step):
    points = route["coordinates"]
    yield "Старт", points[0]
    for path in route["paths"]:
        for leg in path["segments"]:
            for stop in leg.get("stops", []):
                yield stop["name"], stop["coordinates"]
    yield "Финиш", points[-1]
    # Fill gaps along the actual polyline, including walking sections.
    remaining = step
    for a, b in zip(points, points[1:]):
        length = distance(a, b)
        while remaining <= length:
            yield "Участок", [x + (y-x)*remaining/length for x, y in zip(a, b)]
            remaining += step
        remaining -= length


def zones(args):
    raw = [(p[0], [float(p[1]), float(p[2])]) for p in args.point]
    if args.route:
        routes = panel(args.route)["routerResponse"]["routes"]
        raw.extend(anchors(routes[args.index], args.radius))
    result = []
    for name, xy in raw:
        if not (-180 <= xy[0] <= 180 and -90 <= xy[1] <= 90):
            raise ValueError("expected longitude latitude")
        if name == "Участок" and any(distance(xy, z["xy"]) < args.radius*.45 for z in result):
            continue
        if any(name == z["name"] and distance(xy, z["xy"]) < 50 for z in result):
            continue
        result.append({"name": name, "xy": xy})
    return result


def searches(areas, queries, zooms):
    for area in areas:
        for query in queries:
            if "{place}" in query and area["name"] in {"Старт", "Финиш", "Участок"}:
                continue
            for zoom in zooms:
                params = dict(ll=",".join("%.6f" % v for v in area["xy"]), z=zoom,
                              text=query.replace("{place}", area["name"]))
                yield "https://yandex.ru/maps/?" + urlencode(params)


def visit(url, path):
    proc = subprocess.run([sys.executable, "-m", "webengine.farm", "visit", "yandex.ru",
                           url, "--out", str(path), "--no-observe"],
                          capture_output=True, encoding="utf-8", check=True, timeout=240)
    info = json.loads(proc.stdout)
    final = urlparse(info["final_url"])
    if info.get("blocked") or final.hostname != "yandex.ru" or not final.path.startswith("/maps/"):
        raise ValueError("blocked or unrelated page")
    data = panel(path)
    expected = parse_qs(urlparse(url).query)["text"][0]
    if data["request"].get("text") != expected:
        raise ValueError("unexpected search query")
    return data


def merge(report, page, areas, radius, source):
    request = page["request"]
    items = page["results"]["items"]
    if not isinstance(items, list):
        raise ValueError("invalid search results")
    hit = {"source": source, "query": request.get("text"), "center": request.get("center"),
           "zoom": request.get("zoom"), "ids": [], "new": 0, "unresolved": []}
    for item in items:
        if item.get("type") != "business":
            continue
        key = str(item.get("id") or "")
        xy = item.get("coordinates")
        if not key.isdigit() or not xy:
            hit["unresolved"].append(item.get("title"))
            continue
        meters, label = min((distance(xy, z["xy"]), z["name"]) for z in areas)
        if meters > radius:
            continue
        hit["ids"].append(key)
        if key not in report["branches"]:
            hit["new"] += 1
            report["branches"][key] = dict(name=item["title"], xy=xy, nearest=label,
                meters=round(meters), url=f"https://yandex.ru/maps/org/{key}/",
                status=item.get("status"), address="", sources=[])
        branch = report["branches"][key]
        branch["address"] = branch["address"] or item.get("address") or item.get("fullAddress") or ""
        branch["sources"].append(source)
    report["runs"].append(hit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", type=Path)
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--point", nargs=3, action="append", default=[], metavar=("NAME","LON","LAT"))
    parser.add_argument("--radius", type=int, default=600)
    parser.add_argument("--query", action="append", default=[])
    parser.add_argument("--zoom", action="append", type=int)
    parser.add_argument("--html", action="append", type=Path, default=[])
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.radius <= 0 or not (args.route or args.point) or not (args.html or args.query):
        parser.error("need positive radius, route or point, and query or html")
    areas = zones(args)
    urls = list(dict.fromkeys(searches(areas, args.query, args.zoom or [15, 17])))
    report = dict(zones=areas, radius=args.radius, plan=urls, runs=[], errors=[], branches={})
    jobs = [(str(p), p) for p in args.html]
    if args.live:
        jobs.extend((url, None) for url in urls)
    def save():
        report["pending"] = [url for url in urls if url not in completed]
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    completed = set()
    save()
    with tempfile.TemporaryDirectory() as tmp:
        for i, (source, path) in enumerate(jobs):
            try:
                data = panel(path) if path else visit(source, Path(tmp)/f"{i}.html")
                merge(report, data, areas, args.radius, source)
                completed.add(source)
            except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError) as e:
                report["errors"].append(dict(source=source, reason=str(e)))
                if "blocked" in str(e):
                    break
            finally:
                save()
    print("zones", len(areas), "planned", len(urls), "runs", len(report["runs"]),
          "branches", len(report["branches"]), "errors", len(report["errors"]))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
