import runpy
from pathlib import Path

scan = runpy.run_path(str(Path(__file__).resolve().parents[1] / "skills/yandex-maps/scripts/scan.py"))


def test_overlapping_searches_keep_distinct_branches():
    areas = [{"name": "station", "xy": [0, 0]}]
    report = {"branches": {}, "runs": []}
    def page(*ids):
        items = [dict(type="business", title="chain", id=i, coordinates=[0, 0]) for i in ids]
        items.append(dict(type="business", title="ad", id=99, coordinates=[1, 1]))
        return dict(request={}, results=dict(items=items))
    for n, ids in enumerate([(1,), (1, 2)]):
        scan["merge"](report, page(*ids), areas, 500, str(n))
    assert set(report["branches"]) == {"1", "2"}
    assert report["branches"]["1"]["sources"] == ["0", "1"]
    assert [r["new"] for r in report["runs"]] == [1, 1]


def test_route_preserves_stations_and_fills_long_gaps():
    stops = [{"name": "station", "coordinates": [0, 0.01]}]
    route = dict(coordinates=[[0, 0], [0, 0], [0, 0.02]], paths=[dict(segments=[dict(stops=stops)])])
    points = list(scan["anchors"](route, 500))
    assert ("station", [0, 0.01]) in points
    assert len(points) == 7
    urls = list(scan["searches"]([dict(name="A & B", xy=[0, 0])], ["shop", "shop {place}"], [15, 17]))
    assert len(set(urls)) == 4
    assert "A+%26+B" in urls[-1]
