"""Golden-file tests for the live Earth Engine extraction path.

Each case drives today's `main_panel.run_extraction` (local download path)
through Streamlit's AppTest with a fixed session state, and compares the
resulting table to `tests/golden/<case>.csv`. A separate check reads the
CHIRPS v3 pixel under the case-1 point from a local GeoTIFF and asserts the app
returns the same rainfall, so the golden values are known to be right, not
just unchanged.

Run: `python -m pytest -m gee` (plain `pytest` skips these; see pytest.ini).
Needs GEE credentials and a project id, from env EARTHENGINE_PROJECT or
`config/settings.toml` ([gee] project_id). Regenerate the golden CSVs on
purpose with env GEE_GOLDEN_UPDATE=1, then review the diff before committing.
The tif check skips unless `tests/chirps_v3_rnl_daily_nacala_2019.tif` (gitignored,
CHIRPS v3 DAILY_RNL 2019, one band per day) is present.
"""

import functools
import io
import json
import os
import tomllib
import zlib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytestmark = pytest.mark.gee

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = Path(__file__).parent / "golden"
TIF = Path(__file__).parent / "chirps_v3_rnl_daily_nacala_2019.tif"
UPDATE = os.environ.get("GEE_GOLDEN_UPDATE") == "1"

# Nacala pixel centre (40.675E, -14.525S), 2019-01-06..10: rainy days.
CHIRPS_PT = {"lat": -14.525, "lon": 40.675}

# A ~0.3 deg square in the Po valley: ~9 ERA5-Land pixels.
SQUARE = {"type": "FeatureCollection", "features": [{
    "type": "Feature", "properties": {},
    "geometry": {"type": "Polygon", "coordinates": [[
        [10.0, 45.0], [10.3, 45.0], [10.3, 45.3], [10.0, 45.3], [10.0, 45.0]]]},
}]}

CASES = {
    "chirps_v3_point": dict(sat="CHIRPS_V3_DAILY_RNL", band="precipitation",
                            year=2019, doy=(6, 10), points=[CHIRPS_PT]),
    "era5_land_daily_polygon": dict(sat="ERA5_LAND_DAILY_AGGR", band="temperature_2m",
                                    year=2023, doy=(152, 156), polygon=SQUARE),
    "era5_land_daily_gadm": dict(sat="ERA5_LAND_DAILY_AGGR", band="total_precipitation_sum",
                                 year=2021, doy=(194, 196), gadm=("Luxembourg", 1)),  # July 2021 floods
    # Old one-off .development/test_era5_hourly_reduceregion_fix.py: 120 rows.
    "era5_land_hourly_2024_point": dict(sat="ERA5_LAND_HOURLY", band="total_precipitation",
                                        year=2024, doy=(104, 108),
                                        points=[{"lat": 24.85, "lon": 55.15}]),
    "smap_point": dict(sat="NASA_SMAP_SPL4SMGP_008", band="sm_surface",
                       year=2022, doy=(100, 100), points=[{"lat": 45.15, "lon": 10.15}]),
}


def _project():
    if os.environ.get("EARTHENGINE_PROJECT"):
        return os.environ["EARTHENGINE_PROJECT"]
    try:
        with open(ROOT / "config" / "settings.toml", "rb") as f:
            return tomllib.load(f)["gee"]["project_id"]
    except (OSError, KeyError):
        pytest.skip("no GEE project: set EARTHENGINE_PROJECT or config/settings.toml")


def _app(project):
    # Runs as the AppTest script: one call of the real extraction function.
    from src.interface.main_panel import run_extraction

    class Settings:
        def get_setting(self, *_):
            return project

    run_extraction(Settings(), "Local download")


@functools.cache
def _extract(name, tmp_dir):
    return _run(CASES[name], tmp_dir)


def _run(case, tmp_dir):
    """case["reducers"] ({band: reducer}) replaces "band" (which means mean)."""
    from streamlit.testing.v1 import AppTest

    reducers = case.get("reducers") or {case["band"]: "mean"}
    sats = json.loads((ROOT / "config" / "satellites.json").read_text())["satellites"]
    state = {
        "selected_satellite": next(s for s in sats if s["id"] == case["sat"]),
        "selected_bands": list(reducers),
        "band_selections": reducers,
        **{f"unweighted_{b}": True for b in case.get("unweighted", ())},
        "date_config": {"start_year": case["year"], "end_year": case["year"],
                        "start_doy": case["doy"][0], "end_doy": case["doy"][1]},
    }
    if "points" in case:
        state |= {"roi_method": "Point", "selected_points": case["points"]}
    elif "polygon" in case:
        path = Path(tmp_dir) / "shape.geojson"
        path.write_text(json.dumps(case["polygon"]))
        state |= {"roi_method": "File", "uploaded_shapefile": str(path),
                  "imported_geodata": {"type": "shapes"}}
    else:
        import pygadm
        country, level = case["gadm"]
        gdf = pygadm.Items(name=country, content_level=level)
        state |= {"roi_method": "GADM",
                  "gadm_selection": {"name": country, "admin_level": level, "gdf": gdf}}

    at = AppTest.from_function(_app, args=(_project(),), default_timeout=600)
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception and not at.error, [e.value for e in (*at.exception, *at.error)]
    df = at.session_state["local_result"]["df"]
    # CSV round trip: compare what the user downloads, with CSV dtypes.
    return pd.read_csv(io.StringIO(df.to_csv(index=False)))


@pytest.mark.parametrize("name", CASES)
def test_matches_golden(name, tmp_path_factory):
    df = _extract(name, tmp_path_factory.getbasetemp())
    path = GOLDEN / f"{name}.csv"
    if UPDATE:
        GOLDEN.mkdir(exist_ok=True)
        df.to_csv(path, index=False)
        pytest.skip(f"wrote {path.name}")
    pd.testing.assert_frame_equal(df, pd.read_csv(path), rtol=1e-6, atol=1e-9)


def _read_tif_pixel(path, lat, lon):
    """Per-band value of one pixel of a tiled, deflate + float-predictor,
    planar float32 GeoTIFF (as GEE / GDAL write it). PIL parses the tags,
    zlib + numpy decode; no rasterio needed."""
    from PIL import TiffImagePlugin

    with open(path, "rb") as f:
        ifd = TiffImagePlugin.ImageFileDirectory_v2(f.read(8))
        f.seek(ifd.next)
        ifd.load(f)
        assert (ifd[259], ifd[317], ifd[284]) == (8, 3, 2), "expects deflate, float predictor, planar"
        tw, th = ifd[322], ifd[323]
        assert ifd[256] <= tw and ifd[257] <= th, "expects one tile per band"
        x0, y0 = ifd[33922][3:5]
        dx, dy = ifd[33550][:2]
        row, col = int((y0 - lat) // dy), int((lon - x0) // dx)
        values = []
        for off, n in zip(ifd[324], ifd[325]):
            f.seek(off)
            b = np.frombuffer(zlib.decompress(f.read(n)), np.uint8).reshape(th, tw * 4)
            b = np.cumsum(b, axis=1, dtype=np.uint8)  # undo horizontal byte differencing
            values.append(b[row].reshape(4, tw)[:, col].copy().view(">f4")[0])  # byte planes, MSB first
    return np.array(values, dtype=float)


def test_chirps_matches_local_tif(tmp_path_factory):
    if not TIF.exists():
        pytest.skip(f"{TIF.name} not present")
    df = _extract("chirps_v3_point", tmp_path_factory.getbasetemp())
    tif = _read_tif_pixel(TIF, CHIRPS_PT["lat"], CHIRPS_PT["lon"])  # band i = 2019 DOY i+1
    assert len(df) == 5
    np.testing.assert_allclose(df["precipitation"], tif[df["doy"] - 1], rtol=1e-6)


def test_each_band_uses_its_own_reducer(tmp_path):
    # Same shape and days as the golden mean of temperature_2m. The second
    # band used to be reduced with the first band's reducer.
    base = CASES["era5_land_daily_polygon"]
    mixed = _run(base | {"reducers": {"temperature_2m": "mean", "skin_temperature": "max"}}, tmp_path)
    alone = _run(base | {"reducers": {"skin_temperature": "max"}}, tmp_path)
    golden = pd.read_csv(GOLDEN / "era5_land_daily_polygon.csv")
    np.testing.assert_allclose(mixed["temperature_2m"], golden["temperature_2m"], rtol=1e-6)
    np.testing.assert_allclose(mixed["skin_temperature"], alone["skin_temperature"], rtol=1e-6)


def _box(west, south, east, north):
    return {"type": "FeatureCollection", "features": [{
        "type": "Feature", "properties": {},
        "geometry": {"type": "Polygon", "coordinates": [[
            [west, south], [east, south], [east, north], [west, north], [west, south]]]}}]}


# 2.3 x 1.8 CHIRPS pixels: 6 pixels touched, 4 centres inside.
CHIRPS_BOX = _box(40.6, -14.54, 40.715, -14.4505)
CHIRPS_EDGES = [(lat, 40.725) for lat in (-14.475, -14.525)]  # touched, centre outside
CHIRPS_CENTRES = [(lat, lon) for lat in (-14.475, -14.525) for lon in (40.625, 40.675)]


def _chirps(reducer, unweighted, tmp_path, box=CHIRPS_BOX):
    return _run(dict(sat="CHIRPS_V3_DAILY_RNL", reducers={"precipitation": reducer}, year=2019,
                     doy=(6, 10), polygon=box, unweighted=["precipitation"] if unweighted else []), tmp_path)


@pytest.mark.parametrize("reducer", ["mean", "sum", "median", "max", "min"])
def test_unweighted_uses_pixel_centres(reducer, tmp_path):
    """Unweighted equals plain numpy over the tif pixels whose centre is inside.
    Weighted differs for mean/sum/median and is identical for max/min."""
    if not TIF.exists():
        pytest.skip(f"{TIF.name} not present")
    unweighted = _chirps(reducer, True, tmp_path)
    weighted = _chirps(reducer, False, tmp_path)
    pixels = np.array([_read_tif_pixel(TIF, *c) for c in CHIRPS_CENTRES])[:, unweighted["doy"] - 1]
    assert len(unweighted) == 5
    np.testing.assert_allclose(unweighted["precipitation"], getattr(np, reducer)(pixels, axis=0), rtol=1e-6)
    same = np.allclose(weighted["precipitation"], unweighted["precipitation"], rtol=1e-6)
    assert same == (reducer in ("max", "min"))
    if reducer == "max":
        # Not a coincidence: on some day an edge pixel holds the higher value,
        # and even the weighted max ignores it.
        edges = np.array([_read_tif_pixel(TIF, *c) for c in CHIRPS_EDGES])[:, weighted["doy"] - 1]
        assert (edges.max(axis=0) > weighted["precipitation"] + 0.1).any()


def test_unweighted_is_per_band(tmp_path):
    # Same reducer on both bands, only the second one unweighted.
    base = CASES["era5_land_daily_polygon"] | {
        "reducers": {"temperature_2m": "mean", "skin_temperature": "mean"}}
    weighted = _run(base, tmp_path)
    mixed = _run(base | {"unweighted": ["skin_temperature"]}, tmp_path)
    np.testing.assert_allclose(mixed["temperature_2m"], weighted["temperature_2m"], rtol=1e-9)
    assert not np.allclose(mixed["skin_temperature"], weighted["skin_temperature"], rtol=1e-6)


def test_unweighted_shape_without_pixel_centre(tmp_path):
    # As the checkbox help says: a sum of 0 (not empty), and an empty mean,
    # where the weighted mean still returns the pixel's value.
    tiny = _box(40.605, -14.465, 40.615, -14.455)
    assert (_chirps("sum", True, tmp_path, tiny)["precipitation"] == 0).all()
    assert "precipitation" not in _chirps("mean", True, tmp_path, tiny)  # all empty: no column
    assert _chirps("mean", False, tmp_path, tiny)["precipitation"].notna().all()
