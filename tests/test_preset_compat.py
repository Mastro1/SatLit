"""Preset/history backward compatibility with the pixel-grid feature (todo 9).

Old share payloads (main@0f9ae52 era) never carried crs/transform: presets
store ``config["satellite"]`` as an ID string that is re-resolved from
``config/satellites.json`` at load. These tests prove that such payloads
still load cleanly and that the grid toggle predicate degrades to False
(toggle hidden entirely) for datasets without grid metadata — with no
exception anywhere.
"""
import copy
import json

import pytest

from src.infrastructure.persistence.PresetSerializer import (
    PresetValidationError,
    config_from_history_or_session,
    from_share_payload,
    pack_bands,
    to_share_payload,
    unpack_bands,
)
from src.interface.main_panel import (
    _snap_tolerance,
    active_satellite_supports_grid,
    load_satellites,
)

OLD_SHARE_PAYLOAD = {
    "schema_version": 1,
    "type": "gee_extraction_preset",
    "name": "Old",
    "config": {
        "satellite": "CHIRPS_DAILY",
        "bands": ["precipitation"],
        "geometry_source": "GADM",
        "dates": {"start_year": 2000, "end_year": 2001},
        "export_method": "Drive",
    },
}


def resolve_satellite(sat_id):
    """Resolve a preset's satellite ID via the real catalog; None if unknown."""
    return next((s for s in load_satellites() if s["id"] == sat_id), None)


def test_old_chirps_preset_loads_and_grid_available():
    draft = from_share_payload(copy.deepcopy(OLD_SHARE_PAYLOAD))

    assert draft["config"]["satellite"] == "CHIRPS_DAILY"
    sat = resolve_satellite(draft["config"]["satellite"])
    assert sat is not None
    assert active_satellite_supports_grid(sat) is True


def test_unsupported_datasets_load_but_grid_hidden():
    # MODIS lacks crs/transform in the catalog: the preset still
    # loads, but the toggle predicate is False so the checkbox never renders.
    # (SMAP originally shared this test — todo 13 gave it verified grid
    # metadata, so it now asserts True in its own test below.)
    for sat_id in ("MODIS_MOD13Q1_061",):
        payload = copy.deepcopy(OLD_SHARE_PAYLOAD)
        payload["config"]["satellite"] = sat_id

        draft = from_share_payload(payload)

        assert draft["config"]["satellite"] == sat_id
        assert active_satellite_supports_grid(resolve_satellite(sat_id)) is False


def test_old_smap_preset_loads_and_grid_available():
    # Old-era SMAP payload (pre-todo-13: no crs/transform in the catalog)
    # still loads cleanly, and the verified SMAP grid metadata added in
    # todo 13 (EPSG:4326, ~0.095 deg cells, pixelSize 11000 >= 1000) makes
    # the toggle predicate True.
    payload = copy.deepcopy(OLD_SHARE_PAYLOAD)
    payload["config"]["satellite"] = "NASA_SMAP_SPL4SMGP_008"

    draft = from_share_payload(payload)

    assert draft["config"]["satellite"] == "NASA_SMAP_SPL4SMGP_008"
    sat = resolve_satellite(draft["config"]["satellite"])
    assert sat is not None
    assert sat["crs"] == "EPSG:4326"
    assert len(sat["transform"]) == 6
    assert active_satellite_supports_grid(sat) is True


def test_worldcereal_is_a_mask_not_a_satellite():
    # ESA_WORLDCEREAL_V100 lives under `masks`, not `satellites`, so it can
    # never be selected as a dataset and can never activate the toggle.
    assert resolve_satellite("ESA_WORLDCEREAL_V100") is None
    assert active_satellite_supports_grid(None) is False


def test_unknown_satellite_no_exception_grid_hidden():
    payload = copy.deepcopy(OLD_SHARE_PAYLOAD)
    payload["config"]["satellite"] = "DOES_NOT_EXIST"

    draft = from_share_payload(payload)  # must not raise

    assert draft["config"]["satellite"] == "DOES_NOT_EXIST"
    assert resolve_satellite("DOES_NOT_EXIST") is None
    assert active_satellite_supports_grid(None) is False


def test_satellite_snapshot_without_grid_metadata_pred_false():
    # A full satellite snapshot (as history entries sometimes embedded) that
    # predates crs/transform: predicate False both on the raw snapshot and
    # after round-tripping through a share payload.
    sat = resolve_satellite("MODIS_MOD13Q1_061")
    snapshot = {k: v for k, v in sat.items() if k not in ("crs", "transform")}

    assert active_satellite_supports_grid(snapshot) is False

    payload = copy.deepcopy(OLD_SHARE_PAYLOAD)
    payload["config"]["satellite"] = snapshot
    draft = from_share_payload(payload)  # must not raise

    assert resolve_satellite(draft["config"]["satellite"]) is None
    assert active_satellite_supports_grid(draft["config"]["satellite"]) is False


def test_history_style_entry_converted_with_warning():
    history_entry = {
        "satellite": "CHIRPS_DAILY",
        "bands": ["precipitation"],
        "dates": {"start_year": 2000, "end_year": 2001},
    }

    draft = from_share_payload(copy.deepcopy(history_entry))

    assert any("Converted a history-style entry" in w for w in draft["warnings"])
    assert draft["config"]["satellite"] == "CHIRPS_DAILY"
    assert active_satellite_supports_grid(resolve_satellite("CHIRPS_DAILY")) is True


def test_legacy_payload_without_new_roi_keys_loads():
    # Presets saved before simplify_tolerance / feature_id_column existed:
    # load cleanly, keys absent -> apply_loaded_settings falls back to defaults.
    draft = from_share_payload(copy.deepcopy(OLD_SHARE_PAYLOAD))
    assert "simplify_tolerance" not in draft["config"]
    assert "feature_id_column" not in draft["config"]


SHAPEFILE_SNAPSHOT = {
    "satellite": "CHIRPS_DAILY",
    "bands": ["precipitation"],
    "geometry_source": "Shapefile",
    "uploaded_shapefile": "C:/data/fields.shp",
    "simplify_tolerance": 0.002,
    "feature_id_column": "field_id",
    "dates": {"start_year": 2000, "end_year": 2001},
}


def test_local_preset_keeps_path_share_strips_it():
    local = config_from_history_or_session(copy.deepcopy(SHAPEFILE_SNAPSHOT), keep_path=True)
    assert local["uploaded_shapefile"] == "C:/data/fields.shp"
    assert local["shapefile_required"] is True

    shared = to_share_payload({"name": "x", "config": local})["config"]
    assert "uploaded_shapefile" not in shared
    assert shared["shapefile_required"] is True


def test_new_roi_keys_survive_share_round_trip():
    payload = to_share_payload({"name": "x", "config": copy.deepcopy(SHAPEFILE_SNAPSHOT)})
    config = from_share_payload(json.loads(json.dumps(payload)))["config"]
    assert config["simplify_tolerance"] == 0.002
    assert config["feature_id_column"] == "field_id"


def test_snap_tolerance_to_nearest_step():
    assert _snap_tolerance(0.01) == 0.01
    assert _snap_tolerance(0.0099) == 0.01
    assert _snap_tolerance(0.3) == 0.1
    assert _snap_tolerance(None) == 0.0
    assert _snap_tolerance("junk") == 0.0


def test_garbage_still_rejected():
    with pytest.raises(PresetValidationError):
        from_share_payload({"unrelated": True})


OLD_BANDS = {"bands": ["NDVI", "EVI"], "reducers": {"NDVI": "mean", "EVI": "max"}}  # up to v0.8.1
NEW_BANDS = {"bands": {"NDVI": {}, "EVI": {"reducer": "max", "unweighted": True}}}


def test_bands_leave_out_defaults_and_round_trip():
    packed = pack_bands(["NDVI", "EVI"], {"NDVI": "mean", "EVI": "max", "other": "sum"}, ["EVI"])
    assert packed == NEW_BANDS["bands"]
    assert unpack_bands({"bands": packed}) == (["NDVI", "EVI"], {"NDVI": "mean", "EVI": "max"}, ["EVI"])


def test_old_bands_are_read_and_shared_in_the_new_format():
    assert unpack_bands(OLD_BANDS) == (["NDVI", "EVI"], {"NDVI": "mean", "EVI": "max"}, [])
    payload = to_share_payload({"name": "x", "config": {"satellite": "MODIS_MOD13Q1_061", **OLD_BANDS}})
    assert payload["schema_version"] == 2  # v1 apps must refuse it, not lose the reducers
    assert payload["config"]["bands"] == {"NDVI": {}, "EVI": {"reducer": "max"}}
    assert "reducers" not in payload["config"]


def _apply():
    from src.interface.main_panel import _unweighted_bands, apply_loaded_settings
    import streamlit as st
    apply_loaded_settings()
    st.session_state["result"] = _unweighted_bands(["NDVI", "EVI"])


@pytest.mark.parametrize("saved, reducers, unweighted", [
    (OLD_BANDS, {"NDVI": "mean", "EVI": "max"}, []),
    (NEW_BANDS, {"NDVI": "mean", "EVI": "max"}, ["EVI"]),
    ({"bands": {"NDVI": {}, "EVI": {"reducer": "junk"}}}, {"NDVI": "mean", "EVI": "mean"}, []),
])
def test_loading_old_and_new_bands(saved, reducers, unweighted):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_apply, default_timeout=60)
    # On screen before loading: must not survive it.
    at.session_state["unweighted_NDVI"] = True
    at.session_state["reducer_NDVI"] = "sum"
    at.session_state["loaded_settings"] = {"satellite": "MODIS_MOD13Q1_061", **saved}
    at.run()
    assert not at.exception
    assert at.session_state["result"] == unweighted
    assert at.session_state["band_selections"] == reducers
    assert at.session_state["reducer_NDVI"] == "mean"


def _render_bands():
    from src.interface.main_panel import load_satellites, render_data_source_section
    render_data_source_section(load_satellites(), {})


def test_reducer_controls_are_blocked_for_points_only():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_function(_render_bands, default_timeout=60)
    at.session_state["satellite_selector"] = "MODIS MOD13Q1 v6.1 (16-Day)"
    at.session_state["band_multiselect"] = ["NDVI"]
    at.session_state["reducer_NDVI"] = "max"
    at.session_state["unweighted_NDVI"] = True
    for roi, imported, blocked in [
        ("GADM", None, False),
        ("Point", None, True),
        ("File", {"type": "shapes"}, False),
        ("File", {"type": "points"}, True),
        ("GADM", {"type": "points"}, False),  # parked in the inactive File tab
    ]:
        at.session_state["roi_method"] = roi
        at.session_state["imported_geodata"] = imported
        at.run()
        assert not at.exception
        reducer, unweighted = at.selectbox(key="reducer_NDVI"), at.checkbox(key="unweighted_NDVI")
        assert (reducer.disabled, unweighted.disabled) == (blocked, blocked), (roi, imported)
        # The choice survives a visit to the Points tab.
        assert (reducer.value, unweighted.value) == ("max", True)
