"""Read official pre-bonding Sensor IV curves from the public ETL pages."""

from dataclasses import dataclass
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser
import json
import math
import re
from urllib.parse import quote, urlencode
from urllib.request import urlopen


BBQC_CATALOG = "https://etl-hybrid-bbqc.app.cern.ch/api/hybrid-catalog"
ETL = "https://prod-etl.app.cern.ch"


@dataclass(frozen=True)
class SensorIV:
    sensor: str
    serial: str
    test_id: str
    measured_on: str
    points: tuple[tuple[float, float], ...]


def get_text(url):
    with urlopen(url, timeout=20) as response:
        return response.read().decode("utf-8")


@lru_cache(maxsize=1)
def bbq_pairings():
    catalog = json.loads(get_text(BBQC_CATALOG))
    records = catalog["records"]
    if catalog["schema_version"] != 1 or catalog["record_count"] != len(records):
        raise ValueError("unexpected BBQC catalog format")
    pairs = {}
    for record in records:
        if record["lgad_serial"]:
            pairs.setdefault(record["etroc_serial"], set()).add(record["lgad_serial"])
    return pairs


def production_serial(sensor):
    match = re.fullmatch(r"(HPK|FBK)(?:[_-][A-Z0-9]+)*?-W([0-9]+)-([0-9]+|R[0-9]+C[0-9]+)", sensor, re.I)
    if not match:
        raise ValueError(f"unsupported BBQC LGAD naming format: {sensor}")
    vendor, wafer, position = match.groups()
    vendor = {"HPK": "HPK", "FBK": "FBK-LFoundry"}[vendor.upper()]
    wafer = str(int(wafer))
    prefix = "meta_data.PreProduction_LGAD."
    filters = {"vendor": vendor, prefix + "Wafer": wafer, prefix + "Geometry": "16x16"}
    if position.isdigit():
        filters[prefix + "sensor_number"] = str(int(position))
        expected = {"sensor number": str(int(position))}
    else:
        row, column = (str(int(value)) for value in re.findall(r"[0-9]+", position))
        filters.update({prefix + "Row": row, prefix + "Column": column})
        expected = {"row": row, "column": column}

    query = urlencode({"start": 0, "length": 100, **filters})
    page = json.loads(get_text(f"{ETL}/tables/api/components/category/LGAD?{query}"))
    if page["total"] != len(page["data"]):
        raise ValueError(f"too many production matches for {sensor}")
    serials = set()
    for record in page["data"]:
        metadata = {
            unescape(key).strip().casefold(): unescape(value).strip()
            for key, value in re.findall(
                r'metadata-grid__key">([^<]*)</span>\s*<span class="metadata-grid__value">([^<]*)</span>',
                record["Meta Data"],
            )
        }
        if (record["Vendor"].casefold() == vendor.casefold() and metadata.get("wafer") == wafer
                and metadata.get("geometry") == "16x16"
                and all(metadata.get(key, "").lstrip("0") == value.lstrip("0")
                        and metadata.get(key) for key, value in expected.items())):
            serials.add(record["part_sn"])
    if len(serials) != 1:
        raise ValueError(f"{sensor} matched {len(serials)} production LGADs with geometry 16x16")
    return serials.pop()


class IVPage(HTMLParser):
    """Read the QC selection and the site's Download Raw Data payload."""

    def __init__(self, page):
        super().__init__()
        self.heading = None
        self.test_name = ""
        self.official = False
        self.official_sensor_iv_ids = set()
        self.raw = None
        self.feed(page)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "h5" and "qc-test-name" in classes:
            self.heading = []
        if "qc-upload" in classes:
            self.official = False
        title = attrs.get("title") or ""
        if title.startswith(("The official QC result", "Official by default:")):
            self.official = True
        if self.test_name == "Sensor IV" and self.official:
            link = re.fullmatch(r"/construction/test/(\d+)\?modal=true", attrs.get("data-url") or "")
            if link:
                self.official_sensor_iv_ids.add(link[1])
        if attrs.get("id") == "downloadRawDataBtn":
            self.raw = attrs.get("data-raw-data")

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)

    def handle_endtag(self, tag):
        if tag == "h5" and self.heading is not None:
            self.test_name = "".join(self.heading).strip()
            self.heading = None


@lru_cache(maxsize=None)
def reference_for_sensor(sensor):
    serial = production_serial(sensor)
    component_page = IVPage(get_text(f"{ETL}/parts/component/{quote(serial, safe='')}"))
    if len(component_page.official_sensor_iv_ids) != 1:
        raise ValueError(f"{serial} has {len(component_page.official_sensor_iv_ids)} identifiable official Sensor IV tests")
    test_id = component_page.official_sensor_iv_ids.pop()
    test_page = IVPage(get_text(f"{ETL}/construction/test/{test_id}?modal=true"))
    if not test_page.raw:
        raise ValueError(f"official Sensor IV test {test_id} does not expose raw data")
    data = json.loads(test_page.raw)
    if data.get("component") != serial or data.get("name") != "Sensor IV":
        raise ValueError(f"Sensor IV payload {test_id} does not match {serial}")
    voltage, current = data.get("voltage"), data.get("current")
    if not isinstance(voltage, list) or not isinstance(current, list) or len(voltage) != len(current):
        raise ValueError(f"official Sensor IV test {test_id} has invalid voltage/current arrays")
    points = tuple(
        (abs(float(v)), abs(float(i)) * 1e6)
        for v, i in zip(voltage, current)
        if v is not None and i is not None and math.isfinite(float(v)) and math.isfinite(float(i))
    )
    if not points:
        raise ValueError(f"official Sensor IV test {test_id} has no usable points")
    return SensorIV(sensor, serial, test_id, str(data.get("measurement_date") or "date unknown"), points)


def official_lgad_iv(chip):
    sensors = bbq_pairings().get(chip, set())
    if len(sensors) != 1:
        raise ValueError(f"{chip} has {len(sensors)} BBQC LGAD pairings")
    return reference_for_sensor(next(iter(sensors)))
