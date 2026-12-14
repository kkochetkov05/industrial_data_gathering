import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from industry_store import Store
from industry_store.industrials_install import install_industrials
from industry_store.industrials_parse import BASE as INDUSTRIALS_BASE, LIST as INDUSTRIALS_LIST
from industry_store.msp_install import release_link, selected_rows
from industry_store.osm_install import extract_region
from industry_store.package import PackageError
from industry_store.package_osm import build_package
from industry_store.package_sources import publish_install, write_slice
from industry_store.productcenter_install import install_productcenter
from industry_store.productcenter_parse import BASE, LIST
from industry_store.progress import ImportProgress
from industry_store.roszheldor_install import install_roszheldor
from industry_store.source_download import download
from industry_store.source_slices import EXTRACT

ACQUIRED = "2026-12-10T09:00:00+00:00"


class Reply(io.BytesIO):
    def __init__(self, value, bounds, tag='"v1"'):
        super().__init__(value)
        self.status = 206
        self.headers = {"ETag": tag, "Content-Range": bounds}

    def geturl(self):
        return "https://file.nalog.ru/file"


class InstallerTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name).resolve()
        self.store = Store(self.root)
        self.progress = ImportProgress(self.root / "progress.json")

    def test_roszheldor_leaves_previous_package_when_publisher_substitutes_pdf(self):
        packages = self.root / "var/packages"
        packages.mkdir()
        previous = packages / "SRC-004.zip"
        previous.write_bytes(b"previous")
        with patch("industry_store.roszheldor_install.small_response", return_value=b"%PDF-other"):
            with self.assertRaisesRegex(PackageError, "другой выпуск"):
                install_roszheldor(self.store, "changed", None)
        self.assertEqual(previous.read_bytes(), b"previous")
        self.assertEqual(self.store.records(), [])

    def test_industrials_stops_before_requesting_disallowed_branch(self):
        pages = {
            INDUSTRIALS_BASE + "/robots.txt": b"User-agent: *\nDisallow: /zavody/orsk",
            INDUSTRIALS_LIST: """<h1>Оренбургская область</h1>
                <div class="list-folders"><a href="/zavody/orsk">Орск</a></div>
                <div class="item-factory"><div class="tit-factory">
                <a href="/proizvoditel/prime">Предприятие</a></div></div>
                <a href="?page=1">2</a>""".encode(),
        }
        with patch("industry_store.industrials_install.sleep"), patch(
            "industry_store.industrials_install.small_response",
            side_effect=lambda url, destination, **kwargs: pages[url],
        ) as request:
            with self.assertRaisesRegex(PackageError, "Правила Industrials запрещают"):
                install_industrials(self.store, "restricted", None)
            self.assertEqual([call.args[0] for call in request.call_args_list], list(pages))

    def test_partial_transfer_continues_with_pinned_version(self):
        with patch("industry_store.source_download.open_publisher", side_effect=[
            Reply(b"ab", "bytes 0-5/6"), Reply(b"cdef", "bytes 2-5/6"),
        ]) as opener:
            destination = self.root / "original.zip"
            receipt = download("https://file.nalog.ru/file", destination, self.progress, limit=8, ranges=True)
            self.assertEqual(destination.read_bytes(), b"abcdef")
            self.assertEqual(receipt["bytes"], 6)
            self.assertEqual(opener.call_args.args[1], {"Range": "bytes=2-", "If-Range": '"v1"'})

    def test_transfer_refuses_changed_validator(self):
        with patch("industry_store.source_download.open_publisher", side_effect=[
            Reply(b"ab", "bytes 0-1/4"), Reply(b"cd", "bytes 2-3/4", tag='"v2"'),
        ]):
            destination = self.root / "original.zip"
            with self.assertRaises(PackageError):
                download("https://file.nalog.ru/file", destination, self.progress, limit=8, ranges=True)
            self.assertFalse(destination.exists())

    def test_msp_filters_and_uses_release_period_then_imports(self):
        release, url = release_link(b"https://file.nalog.ru/opendata/7707329152-rsmp/data-10022027-structure-12052026.zip\n"
                                    b"https://file.nalog.ru/opendata/7707329152-rsmp/data-10122026-structure-12052026.zip")
        self.assertEqual(release, "2027-02-10")
        def subject(region, code, number):
            return f"""<Документ ДатаСост="10.02.2027" ИдДок="{number}" ВидСубМСП="1" КатСубМСП="1" ДатаВклМСП="01.01.2020" ССЧР="0">
<ОргВклМСП ИННЮЛ="5600000001" ОГРН="100000000000{number}"/><СведМН КодРегион="{region}"/>
<СвОКВЭД><СвОКВЭДОсн ВерсОКВЭД="2014" КодОКВЭД="{code}"/></СвОКВЭД></Документ>"""
        archive = self.root / "official.zip"
        with ZipFile(archive, "w") as file:
            body = subject("56", "10.1", 1) + subject("16", "10.1", 2) + subject("56", "46", 3)
            file.writestr("source.xml", '<Файл ТипИнф="РЕЕСТРМСП" ВерсФорм="4.06" КолДок="3">'
                          '<ИдОтпр><ФИООтв Имя="Имя"/></ИдОтпр>' + body + '</Файл>')
        rows, evidence = selected_rows(archive, release, url, ACQUIRED, self.progress)
        [row] = rows
        self.assertEqual(row["source_key"], "ul:1000000000001")
        claim = next(item for item in json.loads(row["claims_json"]) if item["property"] == "annual_average_headcount")
        self.assertEqual((claim["value"], claim["fact_period"]), (0, "2025"))
        package = self.root / "compiled.zip"
        write_slice(package, "SRC-005", rows, {EXTRACT: evidence}, ACQUIRED)
        self.assertEqual(publish_install(self.store, "SRC-005", package, self.progress), 1)
        self.assertFalse(self.store.records())
        installed = self.root / "var/packages/SRC-005.zip"
        run = self.store.import_slice("SRC-005", installed)
        self.assertEqual(self.store.run(run)["selected"], 1)
        [record] = self.store.records(run)
        self.assertIn(b"source.xml", self.store.evidence_line(record["version"], run))

    def test_osm_builds_boundary_and_keeps_real_geometry_and_roles(self):
        source = self.root / "test.osm"
        source.write_text("""<osm version="0.6" generator="test">
<node id="1" version="1" lat="50.0" lon="54.0"/>
<node id="2" version="1" lat="50.0" lon="55.0"/>
<node id="3" version="1" lat="51.0" lon="55.0"/>
<node id="4" version="1" lat="51.0" lon="54.0"/>
<node id="5" version="1" lat="50.3" lon="54.3"><tag k="man_made" v="works"/></node>
<node id="6" version="1" lat="52.0" lon="54.3"><tag k="man_made" v="works"/></node>
<node id="7" version="1" lat="50.1" lon="54.1"/>
<node id="8" version="1" lat="50.1" lon="54.2"/>
<node id="9" version="1" lat="50.2" lon="54.2"/>
<node id="10" version="1" lat="50.2" lon="54.1"/>
<way id="10" version="1"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/></way>
<way id="11" version="1"><nd ref="7"/><nd ref="8"/><nd ref="9"/><nd ref="10"/><nd ref="7"/><tag k="building" v="industrial"/></way>
<relation id="20" version="1"><member type="way" ref="10" role="outer"/><tag k="type" v="boundary"/><tag k="boundary" v="administrative"/><tag k="ISO3166-2" v="RU-ORE"/><tag k="admin_level" v="4"/></relation>
</osm>""", encoding="utf-8")
        stage = self.root / "osm"
        stage.mkdir()
        rows = extract_region(source, stage, dict(finished_at=ACQUIRED, final_url="test.osm", sha256="test"),
                              "2026-12-09T20:25:00Z", self.progress)
        package = build_package(rows, stage)
        self.assertEqual(publish_install(self.store, "SRC-OSM", package, self.progress), 2)
        self.assertFalse(self.store.records())
        run = self.store.import_osm(self.root / "var/packages/SRC-OSM.zip")
        records = {row["key"]: row for row in self.store.records(run)}
        self.assertEqual(set(records), {"node/5", "way/11"})
        self.assertTrue(records["node/5"]["site_candidate"])
        self.assertEqual(records["way/11"]["geometry"]["type"], "MultiPolygon")

    def test_productcenter_follows_listings_and_keeps_previous_package_after_failure(self):
        def listing(number):
            return f"""<h1>Производители Оренбургской области</h1>
<div class="card_item firm"><a href="/producers/{number}/test">Карточка</a></div>
<div class="page_links"><a href="/producers/r-orienburgskaia-obl-197/page-2">2</a></div>""".encode()

        pages = {f"{BASE}/robots.txt": b"User-agent: *\nDisallow: /admin/",
                 LIST: listing(1), LIST + "/page-2": listing(2)}
        for number in (1, 2):
            pages[f"{BASE}/producers/{number}/test"] = (
                f'<h1>Карточка</h1><div class="iv_content">'
                f'<span data-item-type="1" data-item-id="{number}"></span></div>'
                '<script src="https://api-maps.yandex.ru/2.1/"></script>'
                "<script>geometry: {type: 'Point', coordinates:[51,55]}</script>"
            ).encode()

        def fetch(url, destination, **kwargs):
            if url not in pages:
                raise PackageError("HTTP 503")
            return pages[url]

        with patch("industry_store.productcenter_install.sleep"), patch(
            "industry_store.productcenter_install.small_response", side_effect=fetch
        ):
            self.assertEqual(install_productcenter(self.store, "first", None), 2)
            path = self.store.var / "packages/SRC-002.zip"
            previous = path.read_bytes()
            del pages[f"{BASE}/producers/2/test"]
            with self.assertRaises(PackageError):
                install_productcenter(self.store, "second", None)
            self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(self.store.records(), [])
        run = self.store.import_slice("SRC-002", path)
        self.assertEqual(self.store.run(run)["selected"], 2)
        self.assertEqual(self.store.records(run)[0]["geometry"]["coordinates"], [55, 51])
