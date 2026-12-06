# -*- coding: utf-8 -*-
"""
1.9.22: działka wskazana na mapie i po adresie (ULDK → id, usługa zbiorcza → dane),
bufor wokół obiektów warstwy (także linie i punkty), przygotowanie obiektów EZiUDP w tle.
"""
import dataclasses
import importlib
import json
import os
import time

import pytest

from conftest import PLUGIN_NAME
from fake_wfs import FakeWfs

os.environ["NO_PROXY"] = "127.0.0.1,localhost"


def mod(name):
    return importlib.import_module(f"{PLUGIN_NAME}.{name}")


# ---------------------------------------------------------------- ULDK i geokodowanie

def test_uldk_parcel_id_parsing():
    uldk = mod("core.uldk")
    assert uldk.parse_parcel_id("0\n146510_8.0503.139/1\n") == "146510_8.0503.139/1"
    assert uldk.parse_parcel_id("0\r\n146510_8.0503.139/1|146510_8\r\n") == "146510_8.0503.139/1"
    assert uldk.parse_parcel_id("-1 brak wyników\n") == ""
    with pytest.raises(RuntimeError):
        uldk.parse_parcel_id("")
    with pytest.raises(RuntimeError):
        uldk.parse_parcel_id("<html>błąd</html>")


def test_uldk_parcel_request_uses_easting_northing(monkeypatch):
    uldk, net = mod("core.uldk"), mod("core.net")
    asked = []

    class Resp:
        text = "0\n146510_8.0503.139/1"
    monkeypatch.setattr(net, "get", lambda session, url, params, timeout=0: asked.append(params) or Resp())
    assert uldk.parcel_id_at(None, 637000.123, 486000.5) == "146510_8.0503.139/1"
    assert asked[0]["request"] == "GetParcelByXY" and asked[0]["xy"] == "637000.12,486000.50,2180"


UUG_ONE = {"results": {"1": {"city": "Warszawa", "street": "ulica Wspólna", "number": "2", "teryt": "146501",
                             "code": "00-505", "jednostka": "{Polska,mazowieckie,Warszawa,Warszawa}",
                             "x": "637933.2", "y": "486653.98"}}}


def test_geocode_parsing():
    geocode = mod("core.geocode")
    [a] = geocode.parse(json.dumps(UUG_ONE))
    assert (a.x, a.y) == (637933.2, 486653.98)
    assert a.label == "Warszawa, ulica Wspólna 2 (00-505)" and a.unit == "mazowieckie, Warszawa"
    assert geocode.parse('{"results": null}') == []
    bad = {"results": {"1": {"city": "X", "x": "?", "y": "1"}}}
    assert geocode.parse(json.dumps(bad)) == []
    with pytest.raises(RuntimeError):
        geocode.parse("<html>")


# ---------------------------------------------------------------- bufor

def test_scope_geometries_buffer_points_lines_polygons():
    from qgis.core import QgsGeometry
    scope = mod("core.scope")
    poly = QgsGeometry.fromWkt("POLYGON((0 0, 100 0, 100 100, 0 100, 0 0))")
    point = QgsGeometry.fromWkt("POINT(50 50)")
    line = QgsGeometry.fromWkt("LINESTRING(0 0, 1000 0)")
    same, tiny_point, thin_line = scope.scope_geometries([poly, point, line, QgsGeometry()])
    assert same.equals(poly)                                    # poligon bez bufora bez zmian
    assert tiny_point.area() < 0.001 and tiny_point.contains(point)
    assert thin_line.area() < 30 and thin_line.intersects(line)
    poly_b, point_b, line_b = scope.scope_geometries([poly, point, line], 50)
    assert poly_b.area() > 100 * 100 + 4 * 100 * 49
    assert 7700 < point_b.area() < 7860                         # koło r = 50 m
    assert 1000 * 100 < line_b.area() < 1000 * 100 + 7860


# ---------------------------------------------------------------- szybka ścieżka zapisu do GeoPackage

def test_prepared_features_go_straight_into_geopackage(tmp_path):
    from qgis.core import QgsProject
    layers = mod("core.layers")
    feats = [{"geom": f"POLYGON(({x} 0, {x + 1} 0, {x + 1} 1, {x} 1, {x} 0))",
              "attrs": {"gml_id": f"d.{x}", "nr": str(x)}} for x in range(3)]
    prepared = layers.prepare(feats, "MultiPolygon", unique_field="gml_id")
    gpkg = str(tmp_path / "wynik.gpkg")
    built = []
    real = layers.make_features
    layers_make = lambda *a, **k: built.append(1) or real(*a, **k)   # noqa: E731
    try:
        layers.make_features = layers_make
        vl = layers.write(feats, "Dzialki_test", "MultiPolygon", "gml_id", load_style=False,
                          gpkg_path=gpkg, prepared=prepared)
        # ponowny zapis tych samych obiektów: duplikaty pominięte
        layers.write(feats, "Dzialki_test", "MultiPolygon", "gml_id", load_style=False,
                     gpkg_path=gpkg, prepared=prepared)
    finally:
        layers.make_features = real
    assert not built, "obiekty przygotowane w tle nie powinny być budowane drugi raz"
    assert vl.featureCount() == 3
    got = sorted((f["gml_id"], f["nr"]) for f in vl.getFeatures())
    assert got == [("d.0", "0"), ("d.1", "1"), ("d.2", "2")]
    assert all(abs(f.geometry().area() - 1.0) < 1e-9 for f in vl.getFeatures())
    QgsProject.instance().removeAllMapLayers()


def test_eziudp_layer_is_prepared_in_worker(monkeypatch):
    from qgis.core import QgsGeometry, QgsProject
    ez = mod("eziudp_wfs_task")
    feats = [{"geom": QgsGeometry.fromWkt(f"POLYGON(({x} 0, {x + 1} 0, {x + 1} 1, {x} 1, {x} 0))"),
              "attrs": {"gml_id": f"d.{x}", "teryt_powiatu": "0201"}} for x in range(4)]
    monkeypatch.setattr(ez, "_read_direct", lambda *a, **k: (None, "MultiPolygon", feats))
    task = ez.EziudpWfsTask(["0201"], ["egib_dzi"], output=mod("core.layers").Output(load_style=False))
    items = []
    task.item_ready.disconnect()
    task.item_ready.connect(items.append)
    report = task._fetch_one_layer("0201", "egib_dzi", "http://x/wfs", "http://x/wfs?x", "ms:dzialki")
    assert report.success and report.feature_count == 4
    [item] = items
    assert item["unique"] == "gml_id" and len(item["prepared"].features) == 4
    task._write_item(item)
    [vl] = task._report.written
    assert vl.featureCount() == 4 and not task._report.errors
    QgsProject.instance().removeAllMapLayers()


# ---------------------------------------------------------------- działka z mapy (ikona na pasku)

class _Bar:
    def __init__(self):
        self.messages = []

    def pushMessage(self, *a, **k):
        self.messages.append(a[1])


class _Iface:
    def __init__(self):
        from qgis.gui import QgsMapCanvas
        from qgis.core import QgsCoordinateReferenceSystem
        self._canvas = QgsMapCanvas()
        self._canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:2180"))
        self.bar = _Bar()

    def mapCanvas(self):
        return self._canvas

    def messageBar(self):
        return self.bar


def _wait(quick, timeout=30):
    from qgis.core import QgsApplication
    t0 = time.time()
    while time.time() - t0 < timeout:
        QgsApplication.processEvents()
        if not quick.running:
            QgsApplication.processEvents()
            return
        time.sleep(0.02)
    raise TimeoutError("zadanie nie skończyło się")


@pytest.fixture
def quick(monkeypatch):
    from qgis.core import QgsProject, QgsSettings
    QgsSettings().remove("pobierz_dane_GUGiK")
    server = FakeWfs(total=3)
    catalog = mod("core.catalog")
    monkeypatch.setitem(catalog.SOURCES_BY_LABEL, "dzialki (EGIB)",
                        dataclasses.replace(catalog.SOURCES_BY_LABEL["dzialki (EGIB)"], url=server.url))
    tasks = mod("core.tasks")
    clicked = []

    def parcel_at(x, y):
        clicked.append((x, y))
        return tasks.LookupTask("ULDK", lambda s: "022602_1.0003.1" if x > 0 else "")
    monkeypatch.setattr(tasks, "parcel_at", parcel_at)
    q = mod("ui.quick_parcel").QuickParcel(_Iface())
    q.server, q.clicked = server, clicked
    QgsProject.instance().removeAllMapLayers()
    yield q
    q.shutdown()
    server.close()
    QgsProject.instance().removeAllMapLayers()


def test_click_on_map_gets_id_from_uldk_and_data_from_collective_service(quick):
    from qgis.core import QgsPointXY, QgsProject
    quick.at_point(QgsPointXY(284005, 366025))
    _wait(quick)
    assert quick.clicked == [(284005, 366025)]
    flt = quick.server.requests[-1]["filter"]
    assert "022602_1.0003.1" in flt and "PropertyIsEqualTo" in flt      # zapytanie po ID, nie po punkcie
    [layer] = QgsProject.instance().mapLayersByName("Dzialki")
    n = layer.featureCount()
    assert n > 0 and "→ Dzialki" in quick.iface.bar.messages[-1]
    quick.at_point(QgsPointXY(284005, 366025))          # drugi klik w tę samą działkę – bez dubli
    _wait(quick)
    assert layer.featureCount() == n and "już w warstwie" in quick.iface.bar.messages[-1]


def test_click_outside_parcels_reports_and_downloads_nothing(quick):
    from qgis.core import QgsPointXY, QgsProject
    quick.at_point(QgsPointXY(-5, 0))
    _wait(quick)
    assert not quick.server.requests and not QgsProject.instance().mapLayersByName("Dzialki")
    assert "nie ma działki" in quick.iface.bar.messages[-1]


def test_toolbar_icon_activates_tool_and_unload_releases_it():
    from qgis.core import QgsSettings
    smoke = importlib.import_module("test_dock_smoke")
    main = mod("pobierz_dane_GUGiK")
    QgsSettings().remove("pobierz_dane_GUGiK")
    iface = smoke._PluginIface()
    plugin = main.PD_GUGiK(iface)
    plugin.initGui()
    action = plugin.parcel_action
    assert action in plugin.actions and action.isCheckable() and not action.icon().isNull()
    action.trigger()                                    # bez otwierania panelu
    assert plugin.dockwidget is None
    canvas = iface.mapCanvas()
    assert canvas.mapTool() is plugin.quick_parcel.tool and action.isChecked()
    plugin.unload()
    assert canvas.mapTool() is None and plugin.quick_parcel is None
