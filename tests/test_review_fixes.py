# -*- coding: utf-8 -*-
"""
Poprawki z przeglądu kodu (grudzień 2026):
- błąd na kaflu nie uruchamia pobierania całego zakresu od nowa (dublowanie obiektów),
- „Pobierz mimo to” ponawia też wcześniejsze nieudane zapytania,
- anulowane sprawdzanie obrębów w ULDK kończy się komunikatem, a gmina nie jest sprawdzana dwa razy naraz.
"""
import dataclasses
import importlib
import os
import time

from conftest import PLUGIN_NAME
from fake_wfs import FakeWfs
from test_dock_smoke import ScopeTab, _wait, dock  # noqa: F401 – fixture panelu

os.environ["NO_PROXY"] = "127.0.0.1,localhost"


def mod(name):
    return importlib.import_module(f"{PLUGIN_NAME}.{name}")


def _area_query(source):
    from qgis.core import QgsGeometry
    area = QgsGeometry.fromWkt("POLYGON((283990 365990, 284700 365990, 284700 368100, "
                               "283990 368100, 283990 365990))")
    [q] = mod("core.scope").geometry_queries(source, [area], "test")
    assert "Intersects" in q.filter_xml
    return q


def _streamed_run(source, query):
    task = mod("core.tasks").WfsDownloadTask(source, [query], stream=True)
    streamed = []
    task.batch_ready.connect(lambda b: streamed.extend(b.features))
    task.run()
    return task, streamed


def test_tile_error_does_not_restart_whole_query(monkeypatch):
    wfs, catalog = mod("core.wfs"), mod("core.catalog")
    srv = FakeWfs(total=3000, spatial=True)
    try:
        src = dataclasses.replace(catalog.egib_dzialki(), url=srv.url)
        real = wfs.WfsClient.page
        tiles = {"n": 0}

        def page(self, flt, start=0, count=1000, attributes=None):
            if "BBOX" in flt and count > 1:
                tiles["n"] += 1
                if tiles["n"] == 3:            # chwilowy błąd serwera na jednym kaflu
                    raise RuntimeError("Serwer zwrócił błąd: msQueryByRect(): timeout")
            return real(self, flt, start, count, attributes)
        monkeypatch.setattr(wfs.WfsClient, "page", page)
        task, streamed = _streamed_run(src, _area_query(src))
        ids = [f["attrs"]["ID_DZIALKI"] for f in streamed]
        assert len(ids) == len(set(ids)), "obiekty wysłane do zapisu dwa razy"
        assert task.result.count == len(ids) < 3000
        assert len(task.result.failed) == 1 and task.result.errors   # do „Ponów”, nie po cichu
    finally:
        srv.close()


def test_rejected_polygon_filter_still_falls_back_to_rectangle():
    catalog = mod("core.catalog")
    srv = FakeWfs(total=3000, spatial=True, reject_intersects=True)
    try:
        src = dataclasses.replace(catalog.egib_dzialki(), url=srv.url)
        task, streamed = _streamed_run(src, _area_query(src))
        ids = [f["attrs"]["ID_DZIALKI"] for f in streamed]
        assert not task.result.errors and len(ids) == len(set(ids)) == task.result.count > 0
    finally:
        srv.close()


def test_download_anyway_retries_earlier_failed_queries(dock, monkeypatch):  # noqa: F811
    ui_dock, catalog = mod("ui.dock"), mod("core.catalog")
    monkeypatch.setattr(ui_dock, "LARGE_DOWNLOAD", 2)
    srv = FakeWfs(total=5, exception_filters=["FAILME"])
    try:
        monkeypatch.setitem(catalog.SOURCES_BY_LABEL, "dzialki (EGIB)", dataclasses.replace(
            catalog.SOURCES_BY_LABEL["dzialki (EGIB)"], url=srv.url))
        dock.sources.select_labels(["dzialki (EGIB)"])
        dock.scope.tabs.setCurrentIndex(ScopeTab.IDS)
        # 11 identyfikatorów = 2 zapytania: pierwsze nieudane, drugie „za duże”
        dock.scope.txt_ids.setPlainText("\n".join(["FAILME"] + [f"022602_1.0003.{i}" for i in range(10)]))
        dock.start()
        _wait(dock)
        row = dock.tasks.rows.itemAt(0).widget()
        assert row.btn_retry.text() == "Pobierz mimo to" and "nieudane" in row.result.text()
        before = len(srv.requests)
        row.btn_retry.click()
        _wait(dock)
        assert any("FAILME" in q.get("filter", "") for q in srv.requests[before:])
        done = dock.tasks.rows.itemAt(0).widget()
        assert not done.btn_retry.isHidden()            # nadal nieudane → „Ponów”, nie zielony znak
    finally:
        srv.close()


def test_cancelled_uldk_check_ends_with_note_and_no_duplicate_tasks(dock, monkeypatch):  # noqa: F811
    from qgis.core import QgsApplication
    uldk, tasks = mod("core.uldk"), mod("core.tasks")
    monkeypatch.setattr(uldk, "ENABLED", True)
    started = []

    def slow_run(self):                     # ULDK odpowiada wolno, użytkownik anuluje
        started.append(self)
        while not self.isCanceled():
            time.sleep(0.02)
        return False
    monkeypatch.setattr(tasks.RegionsTask, "run", slow_run)

    def spin(cond, timeout=5.0):
        t0 = time.time()
        while not cond() and time.time() - t0 < timeout:
            QgsApplication.processEvents()
            time.sleep(0.02)

    w, mw = dock.scope.teryt, next(g for g in dock.units.gminy if g.endswith("_3"))
    dock.scope.tabs.setCurrentIndex(ScopeTab.UNIT)
    w.set_teryt(mw)                         # wpisany kod wybiera gminę dwa razy
    spin(lambda: started)
    assert len(dock.scope._uldk_tasks) == 1 and "sprawdzam" in w.lbl_obreby.text()
    started[0].cancel()
    spin(lambda: not dock.scope._uldk_tasks)
    assert not dock.scope._uldk_tasks
    assert "przerwane" in w.lbl_obreby.text() and w.cmb_obreb.count() > 1   # lista ze słownika
