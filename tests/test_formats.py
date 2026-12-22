# -*- coding: utf-8 -*-
"""Zapis do FlatGeobuf, GeoParquet, Shapefile i GeoJSON: osobny plik na warstwę, dopisywanie, błędy."""
import importlib
import os

import pytest

from conftest import PLUGIN_NAME
from test_dock_smoke import ScopeTab, _layer, _wait, dock  # noqa: F401 – fixture panelu


def mod(name):
    return importlib.import_module(f"{PLUGIN_NAME}.{name}")


def _formats():
    """Formaty plikowe dostępne w tej instalacji (np. GeoParquet bywa niedostępny)."""
    return [f for f in mod("core.files").available() if f.key != "gpkg"]


def _feats(ids, x0=560000):
    return [{"geom": f"POLYGON(({x0 + i * 10} 240000.123, {x0 + i * 10 + 9.5} 240000.123, "
                     f"{x0 + i * 10 + 9.5} 240009, {x0 + i * 10} 240000.123))",
             "attrs": {"ID_DZIALKI": str(i), "NUMER_DZIALKI": f"0{i}", "NUMER_DZIALKI_STARY": "ąż",
                       "data": "2024-01-02", "pusty": None}} for i in ids]


def _source():
    return mod("core.catalog").egib_dzialki()


def _download(tmp_path, fmt, *batches, **out_kw):
    layers, files = mod("core.layers"), mod("core.files")
    out = layers.Output(files=files.Folder(str(tmp_path), fmt), **out_kw)
    w = layers.StreamWriter(_source(), out, scope="test", tag="T")
    for b in batches:
        w.append(b)
    return w


def _clear():
    from qgis.core import QgsProject
    QgsProject.instance().removeAllMapLayers()


def _tree(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir())


def test_available_formats_follow_gdal(monkeypatch):
    from osgeo import gdal
    files = mod("core.files")
    keys = [f.key for f in files.available()]
    assert keys[0] == "gpkg" and {"fgb", "shp", "geojson"} <= set(keys)
    assert ("parquet" in keys) == (gdal.GetDriverByName("Parquet") is not None)
    real = gdal.GetDriverByName
    monkeypatch.setattr(gdal, "GetDriverByName", lambda n: None if n == "FlatGeobuf" else real(n))
    assert files.by_key("fgb") is None and files.by_key("shp") is not None


def test_write_append_and_reopen_each_format(tmp_path):
    from qgis.core import QgsProject, QgsVectorLayer
    files = mod("core.files")
    for fmt in _formats():
        _clear()
        folder = tmp_path / fmt.key
        w = _download(folder, fmt, _feats([1, 2]), _feats([2, 3]))
        working = next(iter(w.layers.values()))
        assert working.providerType() == "memory" and not (folder / f"Dzialki{fmt.ext}").exists()
        [vl] = w.finish()
        path = folder / f"Dzialki{fmt.ext}"
        assert vl is working and vl.providerType() == "ogr" and vl.isValid() and path.exists(), fmt.key
        assert vl.featureCount() == 3 and vl.crs().authid() == fmt.crs, fmt.key
        assert not [n for n in _tree(folder) if n.startswith(".")], "pliki tymczasowe zostały"
        assert vl.metadata().history() and vl.labelsEnabled()

        # kolejne pobranie: ta sama warstwa projektu, bez powtórzeń
        w = _download(folder, fmt, _feats([3, 4]))
        assert w.total == 1
        assert w.finish()[0] is vl and vl.featureCount() == 4
        assert len(QgsProject.instance().mapLayers()) == 1

        # nowa sesja: warstwy nie ma w projekcie, jest tylko plik
        _clear()
        w = _download(folder, fmt, _feats([4, 5]))
        [vl] = w.finish()
        got = {f[0]: f for f in vl.getFeatures()}
        assert sorted(got) == ["1", "2", "3", "4", "5"], fmt.key
        names = files._file_names(fmt, ["ID_DZIALKI", "NUMER_DZIALKI", "NUMER_DZIALKI_STARY", "data", "pusty"])
        assert set(names.values()) <= set(vl.fields().names())
        f = got["5"]
        assert f[names["NUMER_DZIALKI"]] == "05" and f[names["NUMER_DZIALKI_STARY"]] == "ąż"
        # współrzędne po trzech zapisach i odczytach – poniżej milimetra
        other = QgsVectorLayer(files._uri(str(path), fmt), "x", "ogr")
        assert other.featureCount() == 5
        _, feats, _ = files._read(str(path), fmt, vl.fields())
        g = next(f for f in feats if f[0] == "1").geometry()
        v = min(g.vertices(), key=lambda p: (p.x(), p.y()))
        assert abs(v.x() - 560010) < 0.001 and abs(v.y() - 240000.123) < 0.001, fmt.key
    _clear()


def test_nothing_new_leaves_file_untouched(tmp_path):
    fmt = mod("core.files").by_key("fgb")
    _clear()
    _download(tmp_path, fmt, _feats([1])).finish()
    path = tmp_path / "Dzialki.fgb"
    os.utime(path, (1, 1))
    w = _download(tmp_path, fmt, _feats([1]))
    [vl] = w.finish()
    assert w.total == 0 and vl.providerType() == "ogr" and path.stat().st_mtime == 1
    _clear()


def test_shapefile_names_style_and_long_text(tmp_path):
    files = mod("core.files")
    assert files.short_names(["tran_cena_brutto", "tran_cena_netto", "TRAN_CENA_X", "ok"]) == {
        "tran_cena_brutto": "tran_cena_", "tran_cena_netto": "tran_cen_1", "TRAN_CENA_X": "TRAN_CEN_2", "ok": "ok"}
    _clear()
    feats = _feats([1])
    feats[0]["attrs"]["data"] = "ż" * 200          # 400 bajtów
    [vl] = _download(tmp_path, files.by_key("shp"), feats).finish()
    f = next(vl.getFeatures())
    assert f["data"] == "ż" * 127
    assert "NUMER_DZIA" in vl.labeling().settings().fieldName       # etykiety widzą skróconą nazwę
    assert "NUMER_DZIALKI" not in vl.labeling().settings().fieldName
    w = _download(tmp_path, files.by_key("shp"), _feats([2]))
    assert "NUMER_DZIALKI" in vl.labeling().settings().fieldName and "NUMER_DZIALKI" in vl.fields().names()
    w.finish()
    assert "NUMER_DZIALKI" not in vl.labeling().settings().fieldName
    _clear()


def test_failed_write_keeps_old_file_and_data(tmp_path, monkeypatch):
    files = mod("core.files")
    fmt = files.by_key("fgb")
    _clear()
    _download(tmp_path, fmt, _feats([1])).finish()
    before = (tmp_path / "Dzialki.fgb").read_bytes()
    w = _download(tmp_path, fmt, _feats([2]))

    def broken(*a):
        raise OSError("plik jest używany")
    monkeypatch.setattr(files, "_replace", broken)
    with pytest.raises(IOError, match="używany"):
        w.finish()
    [vl] = w.written()
    assert vl.providerType() == "memory" and vl.featureCount() == 2
    assert (tmp_path / "Dzialki.fgb").read_bytes() == before and _tree(tmp_path) == ["Dzialki.fgb"]
    monkeypatch.undo()
    w = _download(tmp_path, fmt, _feats([3]))      # następne pobranie zapisuje też zaległe obiekty
    assert w.finish()[0] is vl and vl.featureCount() == 3 and vl.providerType() == "ogr"
    _clear()


def test_damaged_file_is_not_overwritten(tmp_path):
    fmt = mod("core.files").by_key("fgb")
    _clear()
    (tmp_path / "Dzialki.fgb").write_bytes(b"to nie jest flatgeobuf")
    with pytest.raises(IOError, match="odczytać"):
        _download(tmp_path, fmt, _feats([1]))
    assert (tmp_path / "Dzialki.fgb").read_bytes() == b"to nie jest flatgeobuf"
    _clear()


def test_working_layer_is_not_a_temporary_layer(tmp_path):
    layers = mod("core.layers")
    _clear()
    w = _download(tmp_path, mod("core.files").by_key("fgb"), _feats([1]))
    mem = layers.write(_feats([2]), "Dzialki", "MultiPolygon", "ID_DZIALKI")
    [vl] = w.finish()
    assert mem is not vl and mem.featureCount() == 1 and vl.featureCount() == 1
    _clear()


def test_separate_layers_do_not_reuse_file_names(tmp_path):
    fmt = mod("core.files").by_key("geojson")
    _clear()
    _download(tmp_path, fmt, _feats([1]), separate=True).finish()
    _clear()
    _download(tmp_path, fmt, _feats([1]), separate=True, prefix="").finish()
    assert _tree(tmp_path) == ["Dzialki_T_1.geojson", "Dzialki_T_2.geojson"]
    _clear()


def test_curved_geometry_is_linearized(tmp_path):
    layers, files = mod("core.layers"), mod("core.files")
    arc = [{"geom": "MULTISURFACE(CURVEPOLYGON(CIRCULARSTRING(0 0, 10 0, 10 10, 0 10, 0 0)))", "attrs": {"a": "1"}}]
    for fmt in _formats():
        _clear()
        vl = layers.write(arc, "Luki", "MultiSurface", files=files.Folder(str(tmp_path), fmt))
        files.save(vl)
        g = next(vl.getFeatures()).geometry()
        assert vl.featureCount() == 1 and g.constGet().nCoordinates() > 20, fmt.key
    _clear()


def test_settings_ignore_unavailable_format(tmp_path):
    from qgis.core import QgsSettings
    layers = mod("core.layers")
    s, p = QgsSettings(), layers.SETTINGS_PREFIX
    s.setValue(f"{p}/output_dir", str(tmp_path))
    s.setValue(f"{p}/output_mode", "fgb")
    assert layers.Output.from_settings().files.format.key == "fgb"
    s.setValue(f"{p}/output_mode", "nieznany")
    out = layers.Output.from_settings()
    assert out.files is None and out.gpkg_path is None
    s.remove(p)


def test_panel_downloads_to_chosen_format(dock, tmp_path):  # noqa: F811
    from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
    out = dock.output
    dock.sources.select_labels(["dzialki (EGIB)"])
    dock.scope.tabs.setCurrentIndex(ScopeTab.MAP)
    out.rb_file.setChecked(True)
    out.cmb_format.setCurrentIndex(out.cmb_format.findData("fgb"))
    assert out.fw_gpkg.isHidden() and not out.fw_dir.isHidden()
    out.fw_dir.setFilePath("")
    assert not dock.btn_download.isEnabled() and "folder" in dock.hint.text()
    out.fw_dir.setFilePath(str(tmp_path))
    dock.canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:2180"))
    dock.canvas.setExtent(QgsRectangle(284000, 366000, 284500, 366500))
    dock.start()
    _wait(dock)
    vl = _layer("Dzialki")
    assert vl.providerType() == "ogr" and vl.featureCount() == 25 and _tree(tmp_path) == ["Dzialki.fgb"]
    # wybór wraca po ponownym otwarciu panelu
    again = mod("ui.widgets").OutputPicker()
    assert again.format().key == "fgb" and again.rb_file.isChecked() and again.path() == str(tmp_path)


def test_panel_reports_failed_file(dock, tmp_path, monkeypatch):  # noqa: F811
    from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle

    def broken(*a):
        raise OSError("dysk pełny")
    monkeypatch.setattr(mod("core.files"), "_write_file", broken)
    dock.sources.select_labels(["dzialki (EGIB)"])
    dock.scope.tabs.setCurrentIndex(ScopeTab.MAP)
    dock.output.rb_file.setChecked(True)
    dock.output.cmb_format.setCurrentIndex(dock.output.cmb_format.findData("geojson"))
    dock.output.fw_dir.setFilePath(str(tmp_path))
    dock.canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:2180"))
    dock.canvas.setExtent(QgsRectangle(284000, 366000, 284500, 366500))
    dock.start()
    _wait(dock)
    text = dock.tasks.rows.itemAt(0).widget().result.text()
    assert "dysk pełny" in text and _layer("Dzialki").featureCount() == 25


def test_county_layer_saved_to_file(tmp_path):
    from qgis.core import QgsGeometry
    layers, files, ez = mod("core.layers"), mod("core.files"), mod("eziudp_wfs_task")
    _clear()
    out = layers.Output(files=files.Folder(str(tmp_path), files.by_key("shp")))
    task = ez.EziudpWfsTask([], ["bdsog_poziom"], output=out)
    f = {"geom": QgsGeometry.fromWkt("POINT(500000 300000)"), "attrs": {"gml_id": "a", "nr": "1"}}
    task._write_item({"name": "Osnowa_1465", "fields": layers.schema_for([f]), "geom_type": "Point",
                      "style": "", "features": [f]})
    assert task._report.errors == [] and task._report.written[0].providerType() == "ogr"
    assert "Osnowa_1465.shp" in _tree(tmp_path)
    _clear()
