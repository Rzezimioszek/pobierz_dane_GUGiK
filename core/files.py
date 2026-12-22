# -*- coding: utf-8 -*-
"""
Zapis wyników do plików innych niż GeoPackage: FlatGeobuf, GeoParquet, Shapefile, GeoJSON.

Każda warstwa to osobny plik w folderze. Tych formatów nie da się (albo nie opłaca)
dopisywać porcjami, więc na czas pobierania warstwa jest robocza – w pamięci, z obiektami
z dotychczasowego pliku – a `save` zapisuje całość do pliku tymczasowego, podmienia nim
stary i przepina na niego tę samą warstwę projektu (zostaje jej miejsce, styl i metadane).
Nieudany zapis nie rusza starego pliku, a dane zostają w warstwie roboczej.

Dostępne są tylko formaty, które potrafi zapisać GDAL danej instalacji QGIS
(np. GeoParquet wymaga GDAL z biblioteką Arrow). Wszystko tutaj działa w głównym wątku.
"""
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from typing import Optional

from qgis.core import (
    Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCoordinateTransformContext, QgsFeature,
    QgsFeatureSink, QgsField, QgsFields, QgsGeometry, QgsProject, QgsVectorFileWriter, QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QApplication
from qgis.PyQt.QtXml import QDomDocument

from . import log
from .i18n import mark, tr
from ..qt_compat import FIELD_STRING, dom_set_content

EPSG_2180 = "EPSG:2180"
SHP_NAME = 10           # długość nazwy pola w DBF
SHP_TEXT = 254          # długość tekstu w DBF [bajty]


@dataclass(frozen=True)
class Format:
    key: str                # wartość w ustawieniach
    label: str
    driver: str             # sterownik GDAL
    ext: str
    note: str = ""          # podpowiedź w panelu
    crs: str = EPSG_2180
    curves: bool = False    # czy format przyjmuje łuki
    options: tuple = ()     # opcje warstwy GDAL
    read: str = ""          # opcje otwarcia dopisywane do adresu warstwy


GPKG = Format("gpkg", "GeoPackage", "GPKG", ".gpkg", mark("Wszystkie warstwy w jednym pliku."), curves=True)

FORMATS = [
    GPKG,
    Format("fgb", "FlatGeobuf", "FlatGeobuf", ".fgb",
           mark("Osobny plik na warstwę, z indeksem przestrzennym.")),
    Format("parquet", "GeoParquet", "Parquet", ".parquet",
           mark("Osobny plik na warstwę; mały rozmiar, wygodny do analiz.")),
    Format("shp", "Shapefile", "ESRI Shapefile", ".shp",
           mark("Osobny plik na warstwę. Nazwy pól skracane do 10 znaków, teksty do 254 bajtów.")),
    # Standard GeoJSON (RFC 7946) przewiduje tylko WGS 84; 9 miejsc po przecinku to ok. 0,1 mm
    Format("geojson", "GeoJSON", "GeoJSON", ".geojson",
           mark("Osobny plik na warstwę, współrzędne w WGS 84 (EPSG:4326)."),
           crs="EPSG:4326", options=("COORDINATE_PRECISION=9",), read="|option:DATE_AS_STRING=YES"),
]


def available() -> list:
    """Formaty, które GDAL tej instalacji QGIS potrafi zapisać (GeoPackage zawsze)."""
    from osgeo import gdal
    out = []
    for f in FORMATS:
        driver = gdal.GetDriverByName(f.driver)
        if f is GPKG or (driver is not None and driver.GetMetadataItem("DCAP_CREATE") == "YES"):
            out.append(f)
    return out


def by_key(key: str) -> Optional[Format]:
    """Dostępny format o tym kluczu albo None."""
    return next((f for f in available() if f.key == key), None)


@dataclass(frozen=True)
class Folder:
    """Miejsce zapisu: folder i format; plik ma nazwę warstwy."""
    path: str
    format: Format

    def file(self, layer_name: str) -> str:
        return os.path.join(self.path, re.sub(r'[<>:"/\\|?*]+', "_", layer_name) + self.format.ext)

    def names(self) -> set:
        """Nazwy warstw, które mają już plik w tym folderze."""
        try:
            return {os.path.splitext(n)[0] for n in os.listdir(self.path)
                    if n.lower().endswith(self.format.ext)}
        except OSError:
            return set()


@dataclass
class _Work:
    """Warstwa robocza: dokąd ma trafić i czy różni się od pliku."""
    layer: QgsVectorLayer
    file: str
    format: Format
    dirty: bool = False


# id warstwy → _Work. Tylko w pamięci: po ponownym otwarciu projektu warstwa robocza jest pusta
# i nie może nadpisać pliku.
_working: dict = {}


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _work(layer) -> Optional[_Work]:
    w = _working.get(layer.id())
    return w if w is not None and w.layer is layer else None


def is_working(layer) -> bool:
    return _work(layer) is not None


def find(project: QgsProject, file: str) -> Optional[QgsVectorLayer]:
    """Warstwa projektu zapisana w tym pliku (także robocza), bez względu na nazwę."""
    for vl in project.mapLayers().values():
        if not isinstance(vl, QgsVectorLayer):
            continue
        w = _work(vl)
        if w is not None:
            if _same(w.file, file):
                return vl
        elif vl.providerType() == "ogr" and _same(vl.source().split("|")[0], file):
            return vl
    return None


# ---------------------------------------------------------------- Shapefile: nazwy pól

_PL = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")


def short_names(names: list) -> dict:
    """{nazwa pola: nazwa w DBF} – do 10 znaków, bez powtórzeń (bez względu na wielkość liter)."""
    out, taken = {}, set()
    for name in names:
        base = re.sub(r"[^0-9A-Za-z_]", "_", name.translate(_PL)) or "pole"
        short, n = base[:SHP_NAME], 1
        while short.lower() in taken:
            tail = f"_{n}"
            short, n = base[:SHP_NAME - len(tail)] + tail, n + 1
        taken.add(short.lower())
        out[name] = short
    return out


def _file_names(fmt: Format, names: list) -> dict:
    return short_names(names) if fmt.key == "shp" else {n: n for n in names}


def _rename_in_style(layer, names: dict) -> None:
    """Etykiety i symbolika odwołują się do pól po nazwie – podmienia nazwy w stylu warstwy."""
    names = {a: b for a, b in names.items() if a != b}
    if not names:
        return
    doc = QDomDocument()
    layer.exportNamedStyle(doc)
    pattern = re.compile(r"(?<!\w)(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
                         + r")(?!\w)")
    text = pattern.sub(lambda m: names[m.group(1)], doc.toString(-1))
    new = QDomDocument()
    dom_set_content(new, text)
    layer.importNamedStyle(new)


# ---------------------------------------------------------------- plik → warstwa robocza

def _uri(file: str, fmt: Format) -> str:
    return file + fmt.read


def _read(file: str, fmt: Format, incoming: QgsFields) -> tuple:
    """(pola, obiekty w EPSG:2180, typ geometrii) z pliku; skrócone nazwy pól wracają do pełnych."""
    src = QgsVectorLayer(_uri(file, fmt), "plik", "ogr")
    if not src.isValid():
        raise IOError(tr("Nie można odczytać istniejącego pliku {0} – zmień nazwę albo folder zapisu.")
                      .format(file))
    full = {short: name for name, short in _file_names(fmt, incoming.names()).items()}
    fields = QgsFields()
    for f in src.fields():
        fields.append(QgsField(full.get(f.name(), f.name()), f.type()))
    crs = QgsCoordinateReferenceSystem(EPSG_2180)
    back = (QgsCoordinateTransform(src.crs(), crs, QgsCoordinateTransformContext())
            if src.crs().isValid() and src.crs() != crs else None)
    out = []
    for f in src.getFeatures():
        feat = QgsFeature(fields)
        feat.setAttributes(f.attributes())
        if f.hasGeometry():
            g = QgsGeometry(f.geometry())
            if back is not None:
                g.transform(back)
            feat.setGeometry(g)
        out.append(feat)
    if src.featureCount() > len(out):
        raise IOError(tr("Plik {0} jest uszkodzony: odczytano {1} z {2} obiektów.").format(
            file, len(out), src.featureCount()))
    return fields, out, src.wkbType()


def _memory_uri(geom_type: str, fields: QgsFields) -> str:
    """Adres pustej warstwy tymczasowej z tymi polami."""
    vl = QgsVectorLayer(f"{geom_type}?crs={EPSG_2180}", "robocza", "memory")
    vl.dataProvider().addAttributes(fields.toList())
    vl.updateFields()
    return re.sub(r"&?uid=\{[^}]*\}", "", vl.dataProvider().dataSourceUri())


def open_for_append(project: QgsProject, folder: Folder, name: str, geom_type: str,
                    fields: QgsFields) -> tuple:
    """
    (warstwa robocza, czy nowa) dla pliku `name`: z obiektami z pliku, jeśli już istnieje.
    Nowej warstwy nie dodaje do projektu.
    """
    file = folder.file(name)
    vl = find(project, file)
    if vl is not None and is_working(vl):
        return vl, False
    if vl is not None and vl.isEditable():
        raise IOError(tr("Warstwa {0} jest w trybie edycji – zapisz zmiany i ponów.").format(vl.name()))
    # brak dostępu do folderu wychodzi od razu, a nie po długim pobieraniu
    os.makedirs(folder.path, exist_ok=True)
    if not os.access(folder.path, os.W_OK):
        raise IOError(tr("Brak prawa zapisu w folderze {0}").format(folder.path))

    old = []
    if os.path.exists(file):
        # tak jak w GeoPackage: schemat istniejącej warstwy zostaje
        fields, old, wkb = _read(file, folder.format, fields)
        if wkb not in (Qgis.WkbType.Unknown, Qgis.WkbType.NoGeometry):
            geom_type = QgsWkbTypes.displayString(wkb)
    uri = _memory_uri(geom_type, fields)
    new = vl is None
    if new:
        vl = QgsVectorLayer(uri, name, "memory")
    else:
        vl.setDataSource(uri, vl.name(), "memory")
        _rename_in_style(vl, {s: n for n, s in _file_names(folder.format, fields.names()).items()})
    if not vl.isValid():
        raise IOError(tr("Nie można utworzyć warstwy {0} w {1}: {2}").format(name, file, geom_type))
    if old:
        vl.dataProvider().addFeatures(old)
        vl.updateExtents()
    _working[vl.id()] = _Work(vl, file, folder.format)
    return vl, new


def touch(layer) -> None:
    """Do warstwy roboczej doszły obiekty – plik wymaga zapisu."""
    w = _work(layer)
    if w is not None:
        w.dirty = True


# ---------------------------------------------------------------- warstwa robocza → plik

def _cut(value, stats: dict):
    """Tekst przycięty do pojemności pola DBF (bez rozcinania znaku UTF-8)."""
    if isinstance(value, str):
        raw = value.encode("utf-8")
        if len(raw) > SHP_TEXT:
            stats["cut"] = stats.get("cut", 0) + 1
            return raw[:SHP_TEXT].decode("utf-8", "ignore")
    return value


def _text_widths(layer) -> list:
    """Szerokości pól tekstowych DBF według danych – domyślne 254 bajty na pole to setki MB pustych znaków."""
    widths = [1] * layer.fields().count()
    for f in layer.getFeatures():
        for i, v in enumerate(f.attributes()):
            if isinstance(v, str) and len(v.encode("utf-8")) > widths[i]:
                widths[i] = len(v.encode("utf-8"))
    return [min(w, SHP_TEXT) for w in widths]


def _write_file(layer, file: str, fmt: Format) -> None:
    names = _file_names(fmt, layer.fields().names())
    fields = QgsFields()
    widths = _text_widths(layer) if fmt.key == "shp" else None
    for i, f in enumerate(layer.fields()):
        field = QgsField(names[f.name()], f.type())
        if widths and f.type() == FIELD_STRING:
            field.setLength(widths[i])
        fields.append(field)
    wkb = layer.wkbType()
    if not fmt.curves:
        wkb = QgsWkbTypes.linearType(wkb)
    source, target = QgsCoordinateReferenceSystem(EPSG_2180), QgsCoordinateReferenceSystem(fmt.crs)
    ct = (QgsCoordinateTransform(source, target, QgsCoordinateTransformContext())
          if target != source else None)

    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = fmt.driver
    opts.fileEncoding = "UTF-8"
    opts.layerName = os.path.splitext(os.path.basename(file))[0]
    opts.layerOptions = list(fmt.options)
    if fmt.key == "shp":
        opts.layerOptions += ["ENCODING=UTF-8", "SPATIAL_INDEX=YES"]
    writer = QgsVectorFileWriter.create(file, fields, wkb, target, QgsCoordinateTransformContext(), opts)
    stats: dict = {}
    ok = writer.hasError() == QgsVectorFileWriter.WriterError.NoError
    if ok:
        for f in layer.getFeatures():
            feat = QgsFeature(fields)
            values = f.attributes()
            feat.setAttributes([_cut(v, stats) for v in values] if fmt.key == "shp" else values)
            g = QgsGeometry(f.geometry())
            if not fmt.curves and QgsWkbTypes.isCurvedType(g.wkbType()):
                g = QgsGeometry(g.constGet().segmentize())
                if QgsWkbTypes.isMultiType(wkb) and not g.isMultipart():
                    g.convertToMultiType()
            if ct is not None:
                g.transform(ct)
            feat.setGeometry(g)
            if not writer.addFeature(feat, QgsFeatureSink.Flag.FastInsert):
                ok = False
                break
        ok = writer.flushBuffer() and ok
    error = writer.errorMessage()
    del writer           # zamyka plik (FlatGeobuf i GeoParquet powstają dopiero teraz)
    if not ok:
        raise IOError(error or tr("nieznany błąd zapisu"))
    if stats.get("cut"):
        log.warning(f"[Plik] {os.path.basename(file)}: {stats['cut']} tekstów skrócono "
                    f"do {SHP_TEXT} bajtów (Shapefile)")
    # dopiero odczyt potwierdza, że plik jest kompletny (np. pełny dysk przy zamykaniu)
    check = QgsVectorLayer(_uri(file, fmt), "kontrola", "ogr")
    if not check.isValid() or check.featureCount() not in (-1, layer.featureCount()):
        raise IOError(tr("zapisany plik jest niekompletny"))


def _replace(tmp_dir: str, file: str) -> None:
    """Przenosi gotowe pliki (Shapefile ma ich kilka) w miejsce dotychczasowych."""
    folder, stem = os.path.dirname(file), os.path.splitext(os.path.basename(file))[0]
    fresh = sorted(os.listdir(tmp_dir))
    if file.lower().endswith(".shp"):
        # indeksy starego pliku nie pasują do nowego
        for ext in (".qix", ".sbn", ".sbx"):
            path = os.path.join(folder, stem + ext)
            if stem + ext not in fresh and os.path.exists(path):
                os.remove(path)
    for name in fresh:
        os.replace(os.path.join(tmp_dir, name), os.path.join(folder, name))


def save(layer) -> None:
    """
    Zapisuje warstwę roboczą do jej pliku i przepina na niego warstwę projektu.
    Dla innych warstw nic nie robi. Błąd zapisu = IOError; dane zostają w warstwie roboczej.
    """
    w = _work(layer)
    if w is None:
        return
    if layer.isEditable() and not layer.commitChanges():
        raise IOError(tr("Warstwa {0} jest w trybie edycji – zapisz zmiany i ponów.").format(layer.name()))
    folder = os.path.dirname(w.file)
    if w.dirty or not os.path.exists(w.file):
        tmp_dir = None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            os.makedirs(folder, exist_ok=True)
            tmp_dir = tempfile.mkdtemp(prefix=".pobierz_dane_", dir=folder)
            _write_file(layer, os.path.join(tmp_dir, os.path.basename(w.file)), w.format)
            _replace(tmp_dir, w.file)
        except Exception as exc:
            raise IOError(tr("Nie można zapisać pliku {0}: {1}. Dane są w warstwie tymczasowej {2}.").format(
                w.file, exc, layer.name())) from exc
        finally:
            QApplication.restoreOverrideCursor()
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
    names = _file_names(w.format, layer.fields().names())
    memory = layer.source()
    layer.setDataSource(_uri(w.file, w.format), layer.name(), "ogr")
    if not layer.isValid():
        layer.setDataSource(memory, layer.name(), "memory")
        raise IOError(tr("Nie można otworzyć warstwy {0} w {1}").format(layer.name(), w.file))
    del _working[layer.id()]
    _rename_in_style(layer, names)
    layer.updateExtents()
    layer.triggerRepaint()
