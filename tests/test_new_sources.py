# -*- coding: utf-8 -*-
"""
Nowe źródła z wykazu usług GUGiK (grudzień 2026):
- warstwy WFS: nowe budynki i turbiny wiatrowe z BDOT10k, siatki podziału arkuszowego,
- skorowidze: obrazy intensywności, modele siatkowe 3D,
- paczki dla powiatu/województwa przez OGC API Features: BDOT10k, BDOO, modele 3D budynków i drzew.
"""
import importlib

from conftest import PLUGIN_NAME
from test_dock_smoke import ScopeTab, _Files, _wait, dock  # noqa: F401 – fixture panelu


def mod(name):
    return importlib.import_module(f"{PLUGIN_NAME}.{name}")


def _services():
    return mod("skorowidz_services").SKOROWIDZ_BY_LABEL


# ---------------------------------------------------------------- katalog WFS

def test_new_wfs_layers_have_no_teryt_field_so_are_clipped_locally():
    catalog = mod("core.catalog")
    new = [s for s in catalog.SOURCES if s.group in ("BDOT10K", "SIATKI")]
    assert len(new) == 19
    assert all(s.clip_locally and s.geom_field == "msGeometry" and s.unique_field for s in new)
    turbiny = catalog.SOURCES_BY_LABEL["Turbiny_wiatrowe (BDOT10k)"]
    assert turbiny.geom_type == "Point" and turbiny.typename == "ms:Turbiny_wiatrowe"
    assert catalog.SOURCES_BY_LABEL["Nowe_budynki_2025 (BDOT10k)"].typename == "ms:bud_2025"
    assert catalog.SOURCES_BY_LABEL["Arkusze_10k_PL-1992 (Siatki)"].typename == "ms:Ark_10k_92"


# ---------------------------------------------------------------- roczniki i warstwy

def test_service_requests_for_wfs_and_ogc():
    s = _services()
    orto = s["ortofotomapa"]
    assert orto.requests(["2025", "2024"]) == [("gugik:SkorowidzOrtofomapy2025", "2025"),
                                               ("gugik:SkorowidzOrtofomapy2024", "2024")]
    assert s["obrazy intensywności"].requests([]) == [("gugik:SkorowidzeOIWfs", "")]
    lod1 = s["modele 3D budynków LoD1 (powiat)"]
    assert lod1.year_list() == ["2024", "2022", "2021", "2019"]      # bez 2020 i 2023
    assert lod1.requests(["2022"]) == [("foto_modele_budynkow_3d_modele_3d_budynkow_lod1_2022", "2022")]
    bdoo = s["BDOO (GML, województwo)"]
    assert {c for c, _ in bdoo.requests(["2025", "2015"])} == {"topo_bdoo_wojewodztwa"}
    assert s["BDOT10k (GML, powiat)"].requests([]) == [("topo_pobieranie_bdot10k", "")]


# ---------------------------------------------------------------- OGC API: osie EPSG:2180

def test_ogc_axis_order_is_swapped_for_epsg_2180():
    from qgis.core import QgsRectangle
    ogc = mod("core.ogc")
    # QGIS: x = wschód 566000, y = północ 244000 (Kraków) → bbox w kolejności (północ, wschód)
    assert ogc.bbox_param(QgsRectangle(560000, 240000, 566000, 246000)) == \
        "240000.00,560000.00,246000.00,566000.00"
    g = ogc.geometry({"type": "Point", "coordinates": [244047.69, 560497.62]})
    assert round(g.asPoint().x()) == 560498 and round(g.asPoint().y()) == 244048
    poly = ogc.geometry({"type": "MultiPolygon", "coordinates": [[[[240000, 560000], [240000, 561000],
                                                                   [241000, 561000], [240000, 560000]]]]})
    assert poly.boundingBox().xMinimum() == 560000 and poly.boundingBox().yMaximum() == 241000
    assert ogc.geometry(None).isEmpty()


def test_ogc_items_follow_next_links(monkeypatch):
    from qgis.core import QgsRectangle
    ogc, net = mod("core.ogc"), mod("core.net")
    pages = {
        "u/collections/c/items": {"features": [{"geometry": None, "properties": {"gid": "1"}}],
                                  "links": [{"rel": "next", "href": "u/next"}]},
        "u/next": {"features": [{"geometry": None, "properties": {"gid": "2"}}], "links": []},
    }
    calls = []

    class R:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    def get(session, url, params=None, timeout=0):
        calls.append((url, params))
        return R(pages[url])
    monkeypatch.setattr(net, "get", get)
    found = ogc.items(None, "u", "c", QgsRectangle(0, 0, 1, 1))
    assert [f["attrs"]["gid"] for f in found] == ["1", "2"]
    assert calls[0][1]["bbox-crs"].endswith("/2180") and calls[1][1] is None   # next ma już parametry


# ---------------------------------------------------------------- paczki: jednostki w zakresie

def _unit(code, wkt, **attrs):
    from qgis.core import QgsGeometry
    return {"geom": QgsGeometry.fromWkt(wkt), "attrs": {"teryt": code, **attrs}}


SQ = "POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))"
RIGHT = "POLYGON((10 0, 20 0, 20 10, 10 10, 10 0))"          # styka się z SQ


def test_unit_in_scope_by_code_or_real_overlap():
    from qgis.core import QgsGeometry
    tasks = mod("core.tasks")
    scope = QgsGeometry.fromWkt("POLYGON((1 1, 9 1, 9 9, 1 9, 1 1))")
    assert tasks._unit_in_scope(_unit("1206", SQ), scope, "")
    assert not tasks._unit_in_scope(_unit("1207", RIGHT), QgsGeometry.fromWkt(SQ), "")   # tylko styczny
    # wybrana jednostka: decyduje kod (gmina → jej powiat, województwo → wszystkie jego powiaty)
    assert tasks._unit_in_scope(_unit("1206", RIGHT), scope, "120601_1")
    assert not tasks._unit_in_scope(_unit("1261", SQ), scope, "1206")
    assert tasks._unit_in_scope(_unit("1261", SQ), scope, "12")
    assert tasks._unit_in_scope({"geom": None, "attrs": {"gid": "12"}}, scope, "1206")   # BDOO: województwo


def test_package_search_normalizes_links_and_file_names(monkeypatch):
    from qgis.core import QgsGeometry
    tasks, ogc = mod("core.tasks"), mod("core.ogc")
    sheets = mod("ui.sheets")
    asked = []
    woj = {"gid": "12", "jpt_nazwa_": "małopolskie",
           "url_2025": "https://opendata.geoportal.gov.pl/bdoo/2025/PL.PZGiK.201.12.zip",
           "url_2024": "https://opendata.geoportal.gov.pl/bdoo/2024/PL.PZGiK.201.12.zip"}

    def items(session, url, collection, rect, is_canceled=None):
        asked.append(collection)
        return [{"geom": QgsGeometry.fromWkt(SQ), "attrs": dict(woj)}]
    monkeypatch.setattr(ogc, "items", items)
    svc = _services()["BDOO (GML, województwo)"]
    t = tasks.SkorowidzSearchTask(svc, svc.requests(["2025", "2024", "2015"]), QgsGeometry.fromWkt(SQ))
    t.run()
    assert asked == ["topo_bdoo_wojewodztwa"]                 # jedna kolekcja dla wszystkich roczników
    found = [sheets.Sheet.from_feature(f) for f in t.features]
    assert [(s.name, s.year) for s in found] == [("12 małopolskie", "2025"), ("12 małopolskie", "2024")]
    assert [s.file_name for s in found] == ["bdoo_2025_PL.PZGiK.201.12.zip", "bdoo_2024_PL.PZGiK.201.12.zip"]
    assert not any(k.startswith("url_20") for k in found[0].attrs)   # bez linków innych roczników
    assert t.errors == []                                     # 2015 bez linku – po prostu brak paczki


def test_package_search_error_is_reported_per_year(monkeypatch):
    from qgis.core import QgsGeometry
    tasks, ogc = mod("core.tasks"), mod("core.ogc")

    def items(*a, **k):
        raise RuntimeError("Collection not found")
    monkeypatch.setattr(ogc, "items", items)
    svc = _services()["modele 3D budynków LoD1 (powiat)"]
    t = tasks.SkorowidzSearchTask(svc, svc.requests(["2024", "2022"]), QgsGeometry.fromWkt(SQ))
    t.run()
    assert [y for y, _ in t.errors] == ["2024", "2022"] and t.features == []


# ---------------------------------------------------------------- panel

def test_packages_have_own_group_and_explicit_years(dock):  # noqa: F811
    from qgis.PyQt.QtCore import Qt
    groups = [dock.sources.tree.topLevelItem(i).text(0) for i in range(dock.sources.tree.topLevelItemCount())]
    assert "Paczki danych: BDOT10k, BDOO, modele 3D" in groups and "Siatki podziału arkuszowego" in groups
    item = next(i for i in dock.sources._items if i.text(0) == "BDOO (GML, województwo)")
    assert item.parent().text(0) == "Paczki danych: BDOT10k, BDOO, modele 3D"
    item.setCheckState(0, Qt.CheckState.Checked)
    years = [dock.sources.year_from.itemText(i) for i in range(dock.sources.year_from.count())]
    assert years == ["2025", "2024", "2023", "2022", "2021", "2015"]
    dock.sources.year_from.setCurrentText("2021")
    dock.sources.year_to.setCurrentText("2015")
    assert dock.sources.selection().years == ["2021", "2015"]     # bez nieistniejących 2016–2020


def test_unit_scope_passes_teryt_to_package_search(dock, monkeypatch):  # noqa: F811
    tasks = mod("core.tasks")
    seen = {}

    def run(self):
        seen["code"], seen["requests"] = self.code, self.requests
        return True
    monkeypatch.setattr(tasks.SkorowidzSearchTask, "run", run)
    dock.sources.select_labels(["BDOT10k (GML, powiat)"])
    dock.scope.tabs.setCurrentIndex(ScopeTab.UNIT)
    dock.scope.teryt.set_teryt("1206")
    dock.start()
    _wait(dock)
    assert seen == {"code": "1206", "requests": [("topo_pobieranie_bdot10k", "")]}


def test_zip_package_is_saved_but_not_loaded(dock, tmp_path, monkeypatch):  # noqa: F811
    sheets = mod("ui.sheets")
    loaded = []
    monkeypatch.setattr(dock, "_load_file_as_layer", lambda path, name: loaded.append(path) or True)
    srv = _Files()
    try:
        s = sheets.Sheet("1206 powiat krakowski", f"{srv.url}/12/1206.zip", "2024", "", 0, None,
                         {"plik": "Budynki3D_LOD1_2024_12_1206.zip"})
        dock._load_rasters([s], True, folder=str(tmp_path))
        _wait(dock)
    finally:
        srv.close()
    assert [p.name for p in tmp_path.iterdir()] == ["Budynki3D_LOD1_2024_12_1206.zip"]
    assert loaded == []
    row = dock.tasks.rows.itemAt(0).widget()
    assert "Zapisano: " in row.result.text() and "Budynki3D_LOD1_2024_12_1206.zip" in row.result.text()


# ---------------------------------------------------------------- paczki GML → GeoPackage

# Jak w modelach 3D GUGiK: nagłówek EPSG:2180 (północ, wschód), współrzędne zapisane (wschód, północ)
_GML = """<?xml version="1.0" encoding="UTF-8"?>
<ogr:FeatureCollection xmlns:ogr="http://ogr.maptools.org/" xmlns:gml="http://www.opengis.net/gml/3.2">
  <ogr:featureMember><ogr:{layer} gml:id="b1"><ogr:nazwa>dom</ogr:nazwa>
    <ogr:geom><gml:Polygon gml:id="p1" srsName="urn:ogc:def:crs:EPSG::2180" srsDimension="3">
      <gml:exterior><gml:LinearRing><gml:posList>560000 240000 200 560010 240000 200
        560010 240010 210 560000 240000 200</gml:posList></gml:LinearRing></gml:exterior>
    </gml:Polygon></ogr:geom></ogr:{layer}></ogr:featureMember>
</ogr:FeatureCollection>"""


def _package(tmp_path, names=("OT_BUBD_A", "OT_PTLZ_A")):
    import zipfile
    path = tmp_path / "paczka.zip"
    with zipfile.ZipFile(path, "w") as z:
        for n in names:
            z.writestr(f"PL.PZGiK/BDOT10k/{n}.xml", _GML.format(layer=n))
    return str(path)


def test_convert_3d_keeps_axes_as_written_and_merges_sheets(tmp_path):
    from qgis.core import QgsVectorLayer, QgsWkbTypes
    tasks = mod("core.tasks")
    zp = _package(tmp_path, ("arkusz1", "arkusz2"))
    t = tasks.PackageConvertTask(zp, str(tmp_path / "p.gpkg"), "3d", layer="Budynki3D")
    assert t.run(), t.error
    vl = QgsVectorLayer(f"{tmp_path / 'p.gpkg'}|layername=Budynki3D", "x", "ogr")
    assert vl.featureCount() == 2 and vl.crs().authid() == "EPSG:2180"
    assert QgsWkbTypes.displayString(vl.wkbType()) == "MultiPolygonZ"
    assert round(vl.extent().xMinimum()) == 560000            # wschód jako x – bez zamiany osi
    assert not (tmp_path / "p.gpkg.part.gpkg").exists()


def test_convert_layers_keeps_one_table_per_class(tmp_path):
    from qgis.core import QgsVectorLayer
    tasks = mod("core.tasks")
    zp = _package(tmp_path)
    t = tasks.PackageConvertTask(zp, str(tmp_path / "p.gpkg"), "layers")
    assert t.run(), t.error
    vl = QgsVectorLayer(str(tmp_path / "p.gpkg"), "x", "ogr")
    names = sorted(s.split("!!::!!")[1] for s in vl.dataProvider().subLayers())
    assert names == ["OT_BUBD_A", "OT_PTLZ_A"]


def test_convert_reports_archive_without_gml(tmp_path):
    import zipfile
    tasks = mod("core.tasks")
    zp = tmp_path / "pusta.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("model.obj", "v 0 0 0")
    t = tasks.PackageConvertTask(str(zp), str(tmp_path / "p.gpkg"), "3d")
    assert not t.run() and "GML" in str(t.error) and not (tmp_path / "p.gpkg").exists()


def test_downloaded_package_is_converted_and_loaded_into_its_group(dock, tmp_path):  # noqa: F811
    from qgis.core import QgsProject
    zp = _package(tmp_path)
    dock._open_package(zp, "layers")
    _wait(dock)
    group = QgsProject.instance().layerTreeRoot().findGroup("GUGiK").findGroup("paczka")
    assert group is not None and sorted(c.name() for c in group.children()) == ["OT_BUBD_A", "OT_PTLZ_A"]
    assert "Wczytano warstw: 2" in dock.tasks.rows.itemAt(0).widget().result.text()
    # drugi raz: gotowy GeoPackage – bez ponownej konwersji
    rows = dock.tasks.rows.count()
    dock._open_package(zp, "layers")
    assert dock.tasks.rows.count() == rows and not dock.running_tasks
