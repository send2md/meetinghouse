"""The map: Members as rough ~5 km squares, from postal codes."""

from __future__ import annotations

import io
import os
import zipfile

import geo
from testkit import Join

POSTAL = "\n".join(
    [
        "US\t14850\tIthaca\tNew York\tNY\tTompkins\t109\t\t\t42.4422\t-76.4949\t4",
        "US\t14886\tTrumansburg\tNew York\tNY\tTompkins\t109\t\t\t42.5423\t-76.6661\t4",
        "GB\tSW1A\tLondon\tEngland\tENG\t\t\t\t\t51.5010\t-0.1416\t4",
        "CA\tK1A\tOttawa\tOntario\tON\t\t\t\t\t45.4215\t-75.6972\t4",
    ]
)
COUNTRIES = "#ISO\tISO3\tnum\tfips\tCountry\n" + "\n".join(
    ["US\tUSA\t840\tUS\tUnited States", "GB\tGBR\t826\tUK\tUnited Kingdom", "CA\tCAN\t124\tCA\tCanada",
     "NG\tNGA\t566\tNI\tNigeria", "BR\tBRA\t076\tBR\tBrazil"]
)
# GeoNames' towns file: id, name, plain name, other names, lat, lon, class, code, country, ..., population (column 15).
TOWNS = "\n".join(
    "\t".join([str(n), name, plain, "", lat, lon, "P", "PPL", country, "", "", "", "", "", people, "", "", "", ""])
    for n, (name, plain, lat, lon, country, people) in enumerate([
        ("Lagos", "Lagos", "6.4550", "3.3941", "NG", "9000000"),
        ("São Paulo", "Sao Paulo", "-23.5475", "-46.6361", "BR", "12000000"),
        ("Springfield", "Springfield", "39.8017", "-89.6437", "US", "116000"),
        ("Springfield", "Springfield", "37.2153", "-93.2982", "US", "169000"),
        ("Ithaca", "Ithaca", "1.0", "1.0", "US", "30000"),
    ])
)


def _Towns():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("cities1000.txt", TOWNS + "\n")
    return buffer.getvalue()


def _Zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("allCountries.txt", POSTAL + "\n")
        archive.writestr("readme.txt", "test")
    return buffer.getvalue()


def test_locator_finds_codes_countries_and_towns(tmp_path):
    path = geo.Build(str(tmp_path), _Zip(), COUNTRIES, _Towns())
    locator = geo.Locator(path)
    assert locator.Locate("United States", "14850") == (42.442, -76.495)
    assert locator.Locate("USA", "14850-1234") == (42.442, -76.495)  # ZIP+4 falls back to the 5 digits
    assert locator.Locate("UK", "SW1A 1AA") == (51.501, -0.142)  # only the first part is listed
    assert locator.Locate("Canada", "K1A 0B1") == (45.422, -75.697)
    assert locator.Locate("United States", "99999", "Trumansburg") == (42.542, -76.666)
    assert locator.Locate("Atlantis", "12345") is None
    # Countries with no postal codes in the list: placed by their town.
    assert locator.Locate("Nigeria", "100001", "Lagos") == (6.455, 3.394)
    assert locator.Locate("Brazil", "01001-000", "São Paulo") == (-23.547, -46.636)
    assert locator.Locate("Brazil", "", "sao paulo") == (-23.547, -46.636)
    assert locator.Locate("United States", "", "Springfield") == (37.215, -93.298)  # the bigger of the two
    assert locator.Locate("United States", "99999", "Ithaca") == (42.442, -76.495)  # the postal list's spot wins
    assert geo.Version(path) == geo.VERSION


def test_an_old_list_is_rebuilt_once(tmp_path, monkeypatch):
    import sqlite3

    old = tmp_path / "postal.db"
    db = sqlite3.connect(old)
    db.execute("CREATE TABLE postal (country TEXT)")
    db.commit()
    db.close()
    assert geo.Version(str(old)) == 0
    built = []
    monkeypatch.setattr(geo, "Build", lambda folder: built.append(folder) or str(old))
    assert geo.RebuildIfOld(str(old), now=1_000_000) is True and built == [str(tmp_path)]
    assert geo.RebuildIfOld(str(old), now=1_000_000 + 3600) is False  # tried within the day: not again
    assert geo.RebuildIfOld(str(tmp_path / "missing.db")) is False


def test_rough_spot_hides_the_exact_place():
    a = geo.RoughSpot(42.4422, -76.4949)
    b = geo.RoughSpot(42.4430, -76.4960)  # a few streets away
    assert a == b
    assert abs(a[0] - 42.4422) < 0.045 and abs(a[1] - -76.4949) < 0.07


def test_map_page_shows_towns_and_counts_but_no_names(client):
    test_client, app_module = client
    page = test_client.get("/map").data.decode()
    assert "can't be placed yet" in page and 'id="member-map"' in page  # an empty map of the world
    assert "map.setView([20, 0], 2)" in page
    geo.Build(os.path.dirname(app_module.GEO_PATH), _Zip(), COUNTRIES, _Towns())
    Join(test_client, app_module, "janedoe", "Jane Doe")  # testkit registers Jane in Ithaca, 14850
    test_client.get("/logout")
    page = test_client.get("/map").data.decode()
    assert "Ithaca" in page and "1 Member" in page
    assert "Jane Doe" not in page
