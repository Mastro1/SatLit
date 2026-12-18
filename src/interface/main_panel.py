"""
Main Panel module for SatLit.
Contains the primary extraction pipeline UI with 4 sections:
1. Data Source (WHAT) - Satellite and variable selection
2. Region of Interest (WHERE) - Point/Shapefile/GADM selection
3. Time Definition (WHEN) - Year and DOY selection
4. Execution (HOW) - Run extraction
"""
import streamlit as st
import json
from pathlib import Path
import os
import threading
from datetime import datetime, date, timedelta

from src.infrastructure.configuration.SettingsService import SettingsService
from src.application.services import GeeService
from src.application.services.GeometryService import GeometryService
from src.infrastructure.persistence.HistoryManager import HistoryManager
from src.infrastructure.notifications.TaskWatcher import TaskWatcher
from src.interface.map_utils import (
    create_base_map, add_geojson_overlay, add_markers, render_map,
    render_map_display, gdf_to_geojson, extract_gadm_display_columns,
    fetch_gadm_boundaries, gadm_data_level, gadm_match_summary,
    gadm_region_labels, resolve_gadm_regions, create_points_feature_group,
    add_pixel_grid_overlay,
)
from src.infrastructure.utils.grid_utils import generate_pixel_grid_geojson
from src.infrastructure.utils.maps_url_parser import (
    parse_google_maps_url, is_google_maps_url,
)


# Single source of truth for reducers: dropdown options come from here
# and extraction resolves each name to ee.Reducer.<name> (ee is imported lazily).
_REDUCERS = ('mean', 'sum', 'max', 'min', 'median', 'first')


def _doy_label(doy: int) -> str:
    """DOY -> '15 Aug' on a non-leap reference year (2001)."""
    # ponytail: fixed non-leap mapping, so in leap years days after Feb land
    # 1 day earlier (15 Aug -> 14 Aug). Store month/day + per-year filterDate
    # ranges if exact calendar days ever matter.
    return (date(2001, 1, 1) + timedelta(days=doy - 1)).strftime("%d %b")


def _doy_ranges(start_doy: int, end_doy: int) -> list:
    """DOY window -> inclusive dayOfYear ranges. End 365 (31 Dec) also
    takes DOY 366 so leap-year 31 Dec is not dropped."""
    def _hi(d):
        return 366 if d == 365 else d
    if start_doy <= end_doy:
        return [(start_doy, _hi(end_doy))]
    return [(start_doy, 366), (1, end_doy)]  # cross-year season


_DOYS = list(range(1, 366))


def load_satellites():
    """Load satellite configurations from JSON."""
    # Try config folder first, then root
    config_path = Path("config/satellites.json")
    if not config_path.exists():
        config_path = Path("satellites.json")
    
    if config_path.exists():
        with open(config_path, 'r') as f:
            data = json.load(f)
            return data.get('satellites', [])
    return []


@st.cache_resource
def get_task_watcher() -> TaskWatcher:
    """One watcher per server process: survives reruns, shared by all tabs.
    Re-watches recent history tasks so a restart still reports running ones."""
    settings = SettingsService()
    watcher = TaskWatcher(fetch=GeeService.get_operation)
    watcher.configure(
        settings.get_setting("notifications", "enabled", True),
        settings.get_setting("notifications", "poll_interval_seconds", 60),
    )
    project_id = settings.get_setting("gee", "project_id")
    cutoff = datetime.now() - timedelta(days=7)
    for entry in HistoryManager().get_history():
        ts = HistoryManager._parse_timestamp(entry.get('timestamp'))
        if entry.get('task_id') and project_id and ts and ts >= cutoff:
            watcher.watch(
                f"projects/{project_id}/operations/{entry['task_id']}",
                entry.get('custom_filename', ''),
                announce=False,
            )
    return watcher


def active_satellite_supports_grid(satellite=None):
    """True iff the active dataset has a native crs+transform and pixelSize>=1000m."""
    if satellite is None:
        satellite = st.session_state.get('selected_satellite')
    if not satellite:
        return False
    transform = satellite.get('transform')
    return bool(
        satellite.get('crs')
        and transform and len(transform) == 6
        and satellite.get('pixelSize', 0) >= 1000
    )


def _maybe_add_pixel_grid(m, gdf):
    """Viz-only pixel-grid overlay on a preview map. Silent skip on None,
    toast on too_many_pixels; never breaks the ROI preview."""
    try:
        sat = st.session_state.selected_satellite
        grid = generate_pixel_grid_geojson(gdf.geometry.unary_union, sat['crs'], sat['transform'])
        if grid is None:
            pass
        elif grid.get("properties", {}).get("error") == "too_many_pixels":
            st.toast(grid["properties"]["message"])
        else:
            add_pixel_grid_overlay(m, grid)
    except Exception as grid_err:
        st.toast(f"Pixel grid unavailable: {str(grid_err)[:100]}")


# Log-ish steps: the useful tolerance range spans orders of magnitude.
SIMPLIFY_STEPS = [0.0, 0.0001, 0.0002, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1]
SIMPLIFY_DEFAULT_GADM = 0.01
SIMPLIFY_DEFAULT_IMPORT = 0.0


def _simplify_label(tol):
    if tol == 0:
        return "Off"
    meters = tol * 111_000
    approx = f"~{meters / 1000:g} km" if meters >= 1000 else f"~{meters:.0f} m"
    return f"{tol:g}° ({approx})"


def _snap_tolerance(tol):
    """Nearest SIMPLIFY_STEPS entry (hand-edited/odd preset values must not crash the slider)."""
    try:
        tol = float(tol)
    except (TypeError, ValueError):
        return 0.0
    return min(SIMPLIFY_STEPS, key=lambda s: abs(s - tol))


def _simplify_slider(key, default):
    """Shape simplification tolerance (degrees), shared by map preview and GEE extraction.

    ``key`` is a durable session key (read by extraction/snapshots); the widget
    uses ``_w_<key>``, because Streamlit drops widget keys whenever the widget
    isn't rendered (tab switch, preview closed)."""
    wkey = f"_w_{key}"
    if wkey not in st.session_state:
        st.session_state[wkey] = _snap_tolerance(st.session_state.get(key, default))
    tol = st.select_slider(
        "Shape simplification",
        options=SIMPLIFY_STEPS,
        key=wkey,
        format_func=_simplify_label,
        help="Maximum distance (in degrees) a simplified vertex may deviate from the original shape. "
             "The same value is used for this preview and for the extraction in GEE.\n\n"
             "**Higher** → fewer vertices: faster map and a smaller GEE request (avoids payload "
             "limits on large or very detailed regions), but coarser edges — small shapes can "
             "collapse into triangles or lose area, which changes which pixels are aggregated.\n\n"
             "**Off** → exact geometry, slower for complex shapes.\n\n"
             "[Learn more](https://geopandas.org/en/stable/docs/reference/api/geopandas.GeoSeries.simplify.html)",
    )
    st.session_state[key] = tol
    return tol


def _restore_tolerance(key, value, default):
    """Apply a loaded tolerance (missing → default) and force the slider to re-seed."""
    st.session_state[key] = _snap_tolerance(default if value is None else value)
    st.session_state.pop(f"_w_{key}", None)


def _map_controls(grid_key, simplify_key, simplify_default):
    """Pixel-grid checkbox and simplify slider side by side above a shape preview map.
    Returns (show_grid, simplify_tolerance)."""
    if not active_satellite_supports_grid():
        return False, _simplify_slider(simplify_key, simplify_default)
    col_grid, col_simplify = st.columns([1, 2], gap="large")
    with col_grid:
        show_grid = st.checkbox(
            "Show pixel grid", value=False, key=grid_key,
            help="Display-only preview of this dataset's native pixels — no download or selection.",
        )
    with col_simplify:
        tol = _simplify_slider(simplify_key, simplify_default)
    return show_grid, tol


@st.cache_data(show_spinner=False, max_entries=4)
def _read_import(path, mtime):
    """Raw (unsimplified) imported file; mtime in key invalidates on file edit."""
    return GeometryService().load_file(path)


@st.cache_data(show_spinner=False, max_entries=16)
def _import_preview(path, mtime, tol):
    gdf = GeometryService.simplify_shapes(_read_import(path, mtime), tol)
    return gdf, gdf_to_geojson(gdf)


@st.cache_data(show_spinner=False, max_entries=16)
def _gadm_preview(country, level, regions, tol):
    """Simplified GADM gdf + geojson, keyed on primitives (no gdf hashing)."""
    import geopandas as gpd
    gdf = fetch_gadm_boundaries(country, level)
    if regions:
        gdf = gdf[gdf[f"GID_{gadm_data_level(gdf)}"].isin(regions)]
    # Vanilla cast sidesteps the pygadm subclass bug
    gdf = GeometryService.simplify_shapes(gpd.GeoDataFrame(gdf, geometry='geometry'), tol)
    return gdf, gdf_to_geojson(gdf)


def update_default_filename():
    """Update the custom filename in session state based on current selections."""
    # Get current satellite ID
    # Note: satellite_selector key in session state holds the name
    sat_name = st.session_state.get('satellite_selector')
    satellites = load_satellites()
    selected_satellite = next((s for s in satellites if s['name'] == sat_name), None)
    sat_id = selected_satellite['id'] if selected_satellite else "GEE"
    
    # Get current years (prefer form values if in middle of submission, else session state)
    start = st.session_state.get('form_start_year') or st.session_state.get('start_year', 2020)
    end = st.session_state.get('form_end_year') or st.session_state.get('end_year', datetime.now().year)
    
    st.session_state.custom_filename = f"{sat_id}_{start}_{end}_timeseries"




def active_geometry_source() -> str:
    """Map the active roi_method radio tab to a geometry source name.

    Single authority for which ROI tab owns extraction, snapshots, and
    history: 'Points' (default when unset), 'Shapefile', or 'GADM'.
    """
    roi_method = str(st.session_state.get("roi_method", ""))
    if "Point" in roi_method:
        return "Points"
    if "File" in roi_method:
        return "Shapefile"
    if "GADM" in roi_method:
        return "GADM"
    return "Points"


def snapshot_config_from_session() -> dict:
    """Build a portable extraction config from the current form session state."""
    satellites = load_satellites()
    sat_name = st.session_state.get("satellite_selector")
    selected_satellite = next((s for s in satellites if s["name"] == sat_name), None)
    sat_id = selected_satellite["id"] if selected_satellite else None

    geometry_source = active_geometry_source()

    export_method_ui = st.session_state.get("export_method", "")
    if "Drive" in str(export_method_ui):
        export_method = "Drive"
    elif "Local" in str(export_method_ui) or "Download" in str(export_method_ui):
        export_method = "Local"
    else:
        export_method = "Drive"

    gadm_selection = st.session_state.get("gadm_selection") or {}
    if isinstance(gadm_selection, dict):
        gadm_selection = {k: v for k, v in gadm_selection.items() if k != "gdf"}
    else:
        gadm_selection = {}

    dates = st.session_state.get("date_config") or {
        "start_year": st.session_state.get("form_start_year") or st.session_state.get("start_year"),
        "end_year": st.session_state.get("form_end_year") or st.session_state.get("end_year"),
        "start_doy": st.session_state.get("form_start_doy") or st.session_state.get("start_doy", 1),
        "end_doy": st.session_state.get("form_end_doy") or st.session_state.get("end_doy", 365),
        "use_season": st.session_state.get("use_season_interactive", st.session_state.get("use_season", False)),
    }

    bands = st.session_state.get("selected_bands") or st.session_state.get("band_multiselect") or []
    # Reducers are scoped to the currently selected bands only, so reducers
    # remembered from a previously viewed dataset never leak into presets.
    reducers = {
        band: reducer
        for band, reducer in (st.session_state.get("band_selections") or {}).items()
        if band in bands
    }

    # Only the active ROI source's data enters the snapshot; data parked in
    # inactive tabs stays in session state but is ignored here.
    extra = {}
    if geometry_source == "Points":
        snap_points = st.session_state.get("selected_points") or []
        snap_gadm, snap_regions, snap_shapefile = {}, None, None
    elif geometry_source == "GADM":
        snap_points = []
        snap_gadm = gadm_selection
        snap_regions = st.session_state.get("gadm_regions")
        snap_shapefile = None
        extra["simplify_tolerance"] = st.session_state.get("simplify_tol_gadm", SIMPLIFY_DEFAULT_GADM)
    else:  # Shapefile
        snap_points = []
        snap_gadm, snap_regions = {}, None
        snap_shapefile = st.session_state.get("uploaded_shapefile")
        extra["simplify_tolerance"] = st.session_state.get("simplify_tol_import", SIMPLIFY_DEFAULT_IMPORT)
        id_col = st.session_state.get("feature_id_column")
        if id_col and id_col != "(auto index)":
            extra["feature_id_column"] = id_col

    return {
        **extra,
        "satellite": sat_id,
        "bands": bands,
        "reducers": reducers,
        "geometry_source": geometry_source,
        "num_points": len(snap_points),
        "selected_points": snap_points,
        "gadm_selection": snap_gadm,
        "gadm_regions": snap_regions,
        "uploaded_shapefile": snap_shapefile,
        "dates": dates,
        "export_method": export_method,
        "output_format": "CSV",
        "custom_filename": st.session_state.get("custom_filename"),
    }


def apply_loaded_settings():
    """Applies settings from history or a preset to session state."""
    loaded = st.session_state.get('loaded_settings')
    if not loaded:
        return

    satellites = load_satellites()

    # 1. Restore Satellite — unknown id blocks apply (presets / stale catalogs)
    sat_id = loaded.get('satellite')
    sat_name = None
    selected_sat = None
    if sat_id:
        selected_sat = next((s for s in satellites if s['id'] == sat_id), None)
        if selected_sat:
            sat_name = selected_sat['name']
            st.session_state.satellite_selector = sat_name
        else:
            st.error(
                f'We don\'t recognize satellite "{sat_id}" in this app version. '
                "Update the catalog or pick another dataset."
            )
            st.session_state.loaded_settings = {}
            return

    # 2. Restore Bands (skip names missing from the current catalog)
    bands_to_apply = list(loaded.get('bands') or [])
    if selected_sat and bands_to_apply:
        available = {b['name'] for b in selected_sat.get('bands', [])}
        missing = [b for b in bands_to_apply if b not in available]
        bands_to_apply = [b for b in bands_to_apply if b in available]
        if missing:
            st.warning(
                "Some bands are not in this catalog and were skipped: "
                + ", ".join(missing)
            )
    if bands_to_apply:
        st.session_state.band_multiselect = bands_to_apply

    # 3. Restore Reducers (Band Selections)
    if loaded.get('reducers'):
        reducers = dict(loaded['reducers'])
        if bands_to_apply:
            reducers = {k: v for k, v in reducers.items() if k in bands_to_apply}
        st.session_state.band_selections = reducers
        for band, reducer in reducers.items():
            st.session_state[f"reducer_{band}"] = reducer

    # 4. Restore ROI (Points, Shapefile, GADM)
    geo_source = loaded.get('geometry_source')
    shapefile_required = bool(loaded.get('shapefile_required')) or geo_source == 'Shapefile'
    if geo_source == 'Points':
        st.session_state.roi_method = "📍 Point Coordinates"
    elif geo_source == 'Shapefile' or shapefile_required:
        st.session_state.roi_method = "📁 File Import"
    elif geo_source == 'GADM':
        st.session_state.roi_method = "🗺️ GADM Admin"

    if loaded.get('selected_points') is not None:
        st.session_state.selected_points = loaded.get('selected_points') or []

    shapefile_path = loaded.get('uploaded_shapefile')
    if shapefile_required and not shapefile_path:
        st.session_state.uploaded_shapefile = None
        st.session_state.import_file_path = ""
        st.warning(
            "This preset uses a shapefile. Paths aren't shared, so please choose your local file under File Import."
        )
    elif shapefile_path:
        st.session_state.import_file_path = shapefile_path
        st.session_state.imported_geodata = None
        st.session_state.import_preview_ready = False
        if os.path.exists(shapefile_path):
            try:
                # Same metadata the "Load File" button produces, so the success
                # box, ID selector, preview map and per-feature extraction all work.
                st.session_state.imported_geodata = GeometryService().parse_file(shapefile_path)
                st.session_state.uploaded_shapefile = shapefile_path
                st.session_state.feature_id_column = loaded.get('feature_id_column') or '(auto index)'
                st.session_state.import_preview_ready = True
                st.toast(f"✅ Restored shapefile: {os.path.basename(shapefile_path)}")
            except ValueError as e:
                st.session_state.uploaded_shapefile = None
                st.warning(f"⚠️ Could not read restored file {shapefile_path}: {e}")
        else:
            st.session_state.uploaded_shapefile = None
            st.warning(f"⚠️ File path restored but not found on disk: {shapefile_path}")

    if shapefile_required:
        _restore_tolerance('simplify_tol_import', loaded.get('simplify_tolerance'), SIMPLIFY_DEFAULT_IMPORT)

    if loaded.get('gadm_selection'):
        st.session_state.gadm_selection = loaded['gadm_selection']
        gadm = loaded['gadm_selection']

        st.session_state.gadm_country = gadm.get('name', '')
        st.session_state.gadm_level = gadm.get('admin_level', 0)

        st.session_state.gadm_country_loaded = None
        st.session_state.gadm_level_loaded = None
        st.session_state.gadm_gdf = None
        st.session_state.pop('gadm_map_visible', None)

        # Regions always come from the loaded config (stale ones would leak otherwise)
        st.session_state.gadm_regions = list(loaded.get('gadm_regions') or [])
        _restore_tolerance('simplify_tol_gadm', loaded.get('simplify_tolerance'), SIMPLIFY_DEFAULT_GADM)
        # render_gadm_input loads boundaries + map in this same run
        st.session_state._gadm_autoload = True

    # 5. Restore Time/Dates
    if loaded.get('dates'):
        dates = loaded['dates']
        st.session_state.date_config = dates
        st.session_state.form_start_year = dates.get('start_year')
        st.session_state.form_end_year = dates.get('end_year')
        st.session_state.form_start_doy = dates.get('start_doy', 1)
        st.session_state.form_end_doy = dates.get('end_doy', 365)
        st.session_state.use_season_interactive = dates.get('use_season', False)
        st.session_state.start_year = dates.get('start_year')
        st.session_state.end_year = dates.get('end_year')
        st.session_state.start_doy = dates.get('start_doy', 1)
        st.session_state.end_doy = dates.get('end_doy', 365)
        st.session_state.use_season = dates.get('use_season', False)

    # 6. Restore Execution Settings
    if loaded.get('export_method'):
        saved_method = loaded['export_method']
        if 'Drive' in saved_method:
            st.session_state.export_method = "☁️ Save to Google Drive (Batch)"
        elif 'Local' in saved_method or 'Download' in saved_method:
            st.session_state.export_method = "💾 Download Locally (Interactive)"

    if loaded.get('custom_filename'):
        st.session_state.custom_filename = loaded['custom_filename']

    st.session_state.loaded_settings = {}
    st.toast("✅ Settings restored successfully!")



def render(settings_service: SettingsService):
    """Renders the main panel with extraction pipeline."""
    st.title("🛰️ SatLit")
    
    # Apply loaded settings if any
    apply_loaded_settings()
    
    # Load satellites configuration
    satellites = load_satellites()
    
    # Check for loaded settings from history
    # We still use this dict for initial values in widgets before they are keyed to session state
    # But apply_loaded_settings handles the complex state
    loaded_settings = {} # Cleared by apply_loaded_settings, but we might want to keep a copy? 
    # Actually, apply_loaded_settings applies to SESSION STATE.
    # The widgets below read from loaded_settings OR session state.
    # To avoid double-handling, we should rely on session_state where possible.
    # However, some widgets (like satellite selector) trigger reruns on change.
    # Let's keep loaded_settings as empty since we applied it.

    
    # Initialize session state for points if not exists
    if 'selected_points' not in st.session_state:
        st.session_state.selected_points = []
    
    # Section 1: Data Source (WHAT)
    render_data_source_section(satellites, loaded_settings)
    
    st.divider()
    
    # Section 2: Region of Interest (WHERE)
    render_roi_section(loaded_settings)
    
    st.divider()
    
    # Section 3: Time Definition (WHEN)
    render_time_section(loaded_settings)
    
    st.divider()
    
    # Section 4: Execution (HOW)
    render_execution_section(settings_service, satellites)


def render_data_source_section(satellites: list, loaded_settings: dict):
    """Section 1: Data Source - Satellite and variable selection."""
    st.header("1️⃣ Data Source")
    
    if not satellites:
        st.error("No satellite configurations found. Please check satellites.json")
        return
    
    # Build satellite options
    satellite_options = {sat['name']: sat for sat in satellites}
    satellite_names = list(satellite_options.keys())
    
    # Default selection from loaded settings or settings
    default_idx = 0
    if loaded_settings.get('satellite'):
        for i, name in enumerate(satellite_names):
            if satellite_options[name]['id'] == loaded_settings.get('satellite'):
                default_idx = i
                break
    
    # Satellite selector. When session state already holds a (loaded or
    # user-picked) value it drives the widget, so index must be omitted —
    # passing both triggers a Streamlit warning and the default is ignored.
    if st.session_state.get("satellite_selector") not in satellite_names:
        st.session_state.pop("satellite_selector", None)
    selected_sat_name = st.selectbox(
        "Select Satellite/Dataset",
        options=satellite_names,
        **({} if "satellite_selector" in st.session_state else {"index": default_idx}),
        key="satellite_selector",
        on_change=update_default_filename
    )
    
    selected_satellite = satellite_options[selected_sat_name]
    
    # Display satellite info in expander
    with st.expander("ℹ️ Dataset Information", expanded=False):
        col1, col2 = st.columns(2)
        with col1:
            st.markdown(f"**ID:** `{selected_satellite['id']}`")
            st.markdown(f"**GEE Collection:** `{selected_satellite['ee_collection_name']}`")
            st.markdown(f"**Start Date:** {selected_satellite.get('startDate', 'N/A')}")
        with col2:
            st.markdown(f"**Pixel Size:** {selected_satellite.get('pixelSize', 'N/A')}m")
            if selected_satellite.get('website'):
                st.markdown(f"[📖 Documentation]({selected_satellite['website']})")
        st.markdown(f"**Description:** {selected_satellite.get('description', 'No description available')}")
    
    # Variable/Band selection
    bands = selected_satellite.get('bands', [])
    if bands:
        st.subheader("Select Variables/Bands")
        
        # Store band selections with reducers
        if 'band_selections' not in st.session_state:
            st.session_state.band_selections = {}
        
        band_names = [b['name'] for b in bands]
        
        # Unset or stale (another dataset's) bands reset to loaded settings,
        # else the first band. Assign, don't pop/default=: the widget's
        # identity is its key, so only an assignment reaches the frontend.
        _ms_session = st.session_state.get("band_multiselect")
        if _ms_session is None or not all(b in band_names for b in _ms_session):
            default_bands = loaded_settings.get('bands', [])
            st.session_state.band_multiselect = [b for b in band_names if b in default_bands] or band_names[:1]
        selected_bands = st.multiselect(
            "Select bands to extract",
            options=band_names,
            key="band_multiselect"
        )
        
        # For each selected band, show reducer option
        if selected_bands:
            st.markdown(
                "**Reducer per Variable:** ", help="When extracting data over a shape or buffer, multiple pixels may fall within it. "
                "The reducer defines how those pixel values are aggregated — e.g. &quot;mean&quot; averages all "
                "pixel values within the shape, &quot;max&quot; takes the highest value, etc."
            )
            reducers = list(_REDUCERS)
            
            for band_name in selected_bands:
                col1, col2 = st.columns([2, 1])
                with col1:
                    # Find band info
                    band_info = next((b for b in bands if b['name'] == band_name), {})
                    units = band_info.get('units', '')
                    desc = band_info.get('description', '')
                    st.caption(f"**{band_name}** ({units}) - {desc[:50]}...")
                with col2:
                    _red_key = f"reducer_{band_name}"
                    reducer = st.selectbox(
                        f"Reducer",
                        options=reducers,
                        **({} if _red_key in st.session_state else {"index": 0}),
                        key=_red_key,
                        label_visibility="collapsed"
                    )
                    st.session_state.band_selections[band_name] = reducer
        
        st.session_state.selected_satellite = selected_satellite
        st.session_state.selected_bands = selected_bands
    else:
        st.warning("No bands available for this dataset")


def render_roi_section(loaded_settings: dict):
    """Section 2: Region of Interest - Geometry selection."""
    st.header("2️⃣ Region of Interest")
    
    # Input method selector
    roi_method = st.radio(
        "Select input method",
        options=["📍 Point Coordinates", "📁 File Import", "🗺️ GADM Admin"],
        horizontal=True,
        key="roi_method"
    )
    
    if "📍 Point" in roi_method:
        render_point_input(loaded_settings)
    elif "📁 File" in roi_method:
        render_shapefile_input()
    elif "🗺️ GADM" in roi_method:
        render_gadm_input()
    
    # Display map for verification
    render_verification_map()


def _csv_points(df):
    """(points, skipped_rows) from a points CSV, or None if no lat/lon columns.

    Empty / non-numeric / out-of-range rows are skipped: NaN would otherwise
    become a point and slip past dedup (nan != nan).
    """
    import pandas as pd

    lat_cols = [c for c in df.columns if c.lower() in ['lat', 'latitude', 'y', 'lat_dec']]
    lon_cols = [c for c in df.columns if c.lower() in ['lon', 'longitude', 'x', 'lon_dec', 'lng']]
    if not lat_cols or not lon_cols:
        return None
    coords = df[[lat_cols[0], lon_cols[0]]].apply(pd.to_numeric, errors='coerce').dropna()
    coords = coords[coords.iloc[:, 0].between(-90, 90) & coords.iloc[:, 1].between(-180, 180)]
    points = [{'lat': round(float(la), 6), 'lon': round(float(lo), 6)}
              for la, lo in coords.itertuples(index=False)]
    return points, len(df) - len(coords)


def render_point_input(loaded_settings: dict):
    """Point coordinate input with multiple points support."""
    st.subheader("Point Selection")

    # Pending recenter for off-screen adds only (imperative setView once)
    if "pending_recenter" not in st.session_state:
        st.session_state.pending_recenter = None

    def _request_point_map_recenter(center, zoom=None):
        # type: (list, object) -> None
        z = zoom if zoom is not None else 5
        try:
            if int(z) <= 3:
                z = 5
        except Exception:
            z = 5
        st.session_state.pending_recenter = {
            "center": [float(center[0]), float(center[1])],
            "zoom": int(z),
        }
    
    # Manual entry
    st.markdown("**Add point manually:**")
    col1, col2, col3 = st.columns([2, 2, 1])
    with col1:
        lat = st.number_input("Latitude", value=0.0, min_value=-90.0, max_value=90.0, step=0.01, key="lat_input")
    with col2:
        lon = st.number_input("Longitude", value=0.0, min_value=-180.0, max_value=180.0, step=0.01, key="lon_input")
    with col3:
        st.write("")  # Spacer
        st.write("")
        if st.button("➕ Add", key="add_point_btn"):
            if lat != 0.0 or lon != 0.0:
                point = {'lat': lat, 'lon': lon}
                if point not in st.session_state.selected_points:
                    st.session_state.selected_points.append(point)
                    _request_point_map_recenter([lat, lon])
                    st.success(f"Added point ({lat}, {lon})")
                    st.rerun()

    # Google Maps Link
    with st.expander("🌐 Add from Google Maps Link"):
        st.caption(
            "Paste a Google Maps link to extract its coordinates. "
            "Works with both full URLs and short share links."
        )
        gmaps_url = st.text_input(
            "Google Maps URL",
            key="gmaps_url_input",
            placeholder="https://maps.app.goo.gl/... or https://www.google.com/maps/...",
            label_visibility="collapsed",
        )
        if st.button("🔗 Add Point", key="add_gmaps_point_btn", use_container_width=True):
            if not gmaps_url or not gmaps_url.strip():
                st.warning("Please paste a Google Maps link first.")
            elif not is_google_maps_url(gmaps_url):
                st.error("❌ This doesn't appear to be a Google Maps link.")
            else:
                with st.spinner("Resolving link..."):
                    coords = parse_google_maps_url(gmaps_url)
                if coords:
                    lat, lon = round(coords[0], 6), round(coords[1], 6)
                    point = {'lat': lat, 'lon': lon}
                    if point not in st.session_state.selected_points:
                        st.session_state.selected_points.append(point)
                        _request_point_map_recenter([lat, lon])
                        st.success(f"✅ Added point ({lat}, {lon})")
                        st.rerun()
                    else:
                        st.info("This point already exists in your selection.")
                else:
                    st.error(
                        "❌ Could not extract coordinates from this link. "
                        "Try copying the full URL from your browser's address bar."
                    )
        st.caption(
            "💡 **Tip:** Right-click a location on Google Maps → **Share** → copy the link. "
            "Or simply copy the URL from your browser."
        )

    # CSV Upload — one-shot import: points are copied into selected_points and
    # the uploader is reset (fresh key), so later reruns never re-add them.
    with st.expander("📂 Upload points from CSV"):
        # Messages from the previous run (st.rerun below would wipe them)
        for kind, msg in st.session_state.pop("csv_import_msgs", []):
            getattr(st, kind)(msg)

        gen = st.session_state.get("csv_uploader_gen", 0)
        csv_files = st.file_uploader(
            "Upload CSV file(s)",
            type=['csv'],
            accept_multiple_files=True,
            key=f"point_csv_uploader_{gen}",
            help="CSV must contain 'lat' and 'lon' columns (or 'latitude'/'longitude')"
        )
        if csv_files:
            import pandas as pd
            msgs = []
            new_points = []
            for csv_file in csv_files:
                try:
                    df = pd.read_csv(csv_file)
                except Exception as e:
                    msgs.append(("error", f"❌ {csv_file.name}: error reading CSV: {e}"))
                    continue

                parsed = _csv_points(df)
                if parsed is None:
                    msgs.append(("error", f"❌ {csv_file.name}: could not find latitude/longitude columns. "
                                          "Please ensure they are named 'lat' and 'lon'."))
                    continue
                points, skipped = parsed

                added = 0
                for p in points:
                    if p not in st.session_state.selected_points and p not in new_points:
                        new_points.append(p)
                        added += 1

                msg = (f"✅ {csv_file.name}: added {added} point(s)" if added
                       else f"{csv_file.name}: no new unique points")
                if skipped:
                    msg += f" ({skipped} row(s) skipped: missing or invalid coordinates)"
                msgs.append(("success" if added else "info", msg))

            if new_points:
                st.session_state.selected_points.extend(new_points)
                # Recenter once to new points (avg center so all are near)
                _avg_lat = sum(p['lat'] for p in new_points) / len(new_points)
                _avg_lon = sum(p['lon'] for p in new_points) / len(new_points)
                _request_point_map_recenter([_avg_lat, _avg_lon])

            st.session_state.csv_uploader_gen = gen + 1
            st.session_state.csv_import_msgs = msgs
            st.rerun()

    
    # Interactive map for clicking
    st.markdown("**Or click on map to add points:**")

    # Stable base map — structurally identical every rerun so the
    # st_folium component never remounts (view+tile stay client-side).
    m = create_base_map(center=[0, 0], zoom=3)

    # Markers via feature_group_to_add so updates apply client-side
    fg = create_points_feature_group(
        st.session_state.selected_points, color='red'
    )

    # Pending recenter from off-screen adds only (manual/GMaps/CSV);
    # click-adds never set it. Passed as imperative setView once then cleared.
    pending = st.session_state.get("pending_recenter")
    if pending and isinstance(pending, dict) and pending.get("center"):
        _center = pending.get("center")
        _zoom = pending.get("zoom")
        map_data = render_map(
            m,
            key="point_map",
            add_layer_control=True,
            returned_objects=["last_clicked"],
            feature_group_to_add=fg,
            center=_center,
            zoom=_zoom,
        )
        st.session_state.pending_recenter = None
    else:
        map_data = render_map(
            m,
            key="point_map",
            add_layer_control=True,
            returned_objects=["last_clicked"],
            feature_group_to_add=fg,
        )
    
    # Handle map click - must NOT recenter (keep current viewport, user already looks at click)
    if isinstance(map_data, dict) and map_data.get('last_clicked'):
        clicked = map_data['last_clicked']
        # st_folium uses lng for longitude
        _clat = clicked.get('lat', clicked.get('y'))
        _clng = clicked.get('lng', clicked.get('lon', clicked.get('x')))
        if _clat is not None and _clng is not None:
            new_point = {'lat': round(float(_clat), 6), 'lon': round(float(_clng), 6)}
            # st_folium re-sends the last click on every rerun: handle each click once,
            # otherwise a deleted click-added point comes back
            if new_point != st.session_state.get('_last_handled_click'):
                st.session_state._last_handled_click = new_point
                if new_point not in st.session_state.selected_points:
                    st.session_state.selected_points.append(new_point)
                    st.rerun()
    
    # Display selected points with delete option
    if st.session_state.selected_points:
        st.markdown("**Selected Points:**")
        for i, pt in enumerate(st.session_state.selected_points):
            col1, col2 = st.columns([4, 1])
            with col1:
                st.text(f"Point {i+1}: ({pt['lat']}, {pt['lon']})")
            with col2:
                if st.button("🗑️", key=f"del_pt_{i}"):
                    st.session_state.selected_points.pop(i)
                    st.rerun()
        
        if st.button("Clear All Points"):
            st.session_state.selected_points = []
            st.rerun()


def _open_file_dialog():
    """Open a native file dialog in a separate thread (tkinter requires this from Streamlit)."""
    import tkinter as tk
    from tkinter import filedialog
    
    result = [None]
    
    def run_dialog():
        root = tk.Tk()
        root.withdraw()  # Hide the main window
        root.attributes('-topmost', True)  # Bring dialog to front
        file_path = filedialog.askopenfilename(
            title="Select a geometry file",
            filetypes=[
                ("All supported", "*.shp *.geojson *.json *.kml *.zip"),
                ("Shapefile", "*.shp"),
                ("GeoJSON", "*.geojson *.json"),
                ("KML", "*.kml"),
                ("Zipped Shapefile", "*.zip"),
                ("All files", "*.*")
            ]
        )
        root.destroy()
        result[0] = file_path
    
    # Run in a thread to avoid Streamlit/tkinter event loop conflicts
    thread = threading.Thread(target=run_dialog)
    thread.start()
    thread.join()
    return result[0]


def render_shapefile_input():
    """File import: Shapefile, GeoJSON, KML with path selector and button-triggered map preview."""
    st.subheader("File Import")
    
    geometry_service = GeometryService()
    
    # --- Apply pending state changes BEFORE widget creation ---
    # (Streamlit allows setting widget keys before the widget is instantiated)
    if st.session_state.get('_pending_file_path') is not None:
        st.session_state.import_file_path = st.session_state._pending_file_path
        del st.session_state._pending_file_path
    
    # --- File path input with Browse button ---
    st.markdown("**Select a geometry file** (`.shp`, `.geojson`, `.kml`, `.zip`):")
    col1, col2 = st.columns([4, 1], vertical_alignment="bottom")
    with col1:
        file_path = st.text_input(
            "File path",
            key="import_file_path",
            label_visibility="collapsed",
            placeholder="C:\\path\\to\\your\\file.shp"
        )
    with col2:
        if st.button("📂 Browse", key="browse_file_btn", use_container_width=True):
            selected = _open_file_dialog()
            if selected:
                # Queue the path for next rerun (can't set widget key after instantiation)
                st.session_state._pending_file_path = selected
                st.session_state.imported_geodata = None
                st.session_state.import_preview_ready = False
                st.rerun()
    
    # Use the widget value (handles both manual typing and browse)
    file_path = file_path.strip() if file_path else ''
    
    # --- Load file button ---
    if file_path:
        col_load, col_clear = st.columns([1, 1])
        with col_load:
            load_clicked = st.button("📥 Load File", use_container_width=True, type="primary")
        with col_clear:
            if st.button("🗑️ Clear", key="clear_import", use_container_width=True):
                st.session_state._pending_file_path = ''
                st.session_state.imported_geodata = None
                st.session_state.uploaded_shapefile = None
                st.session_state.import_preview_ready = False
                st.session_state.feature_id_column = '(auto index)'
                st.rerun()
        
        if load_clicked:
            if not os.path.exists(file_path):
                st.error(f"❌ File not found: {file_path}")
            else:
                with st.spinner("Loading geometry file..."):
                    try:
                        result = geometry_service.parse_file(file_path)
                        st.session_state.imported_geodata = result
                        st.session_state.uploaded_shapefile = file_path
                        st.session_state.import_preview_ready = False  # Reset preview
                        st.session_state.feature_id_column = '(auto index)'  # Reset on new file
                        st.rerun()
                    except ValueError as e:
                        st.error(f"❌ {e}")
                        st.session_state.imported_geodata = None
    
    # --- Display results if we have imported metadata ---
    imported = st.session_state.get('imported_geodata')
    if imported:
        geo_type = imported['type']
        n_features = imported['n_features']
        
        if geo_type == 'points':
            st.success(f"✅ Detected: **{n_features} Point(s)**")
        else:
            st.success(f"✅ Detected: **{n_features} Shape(s)** ({', '.join(imported['geom_types'])})")
        
        # --- Feature ID Column selector ---
        file_columns = imported.get('columns', [])
        id_options = ['(auto index)'] + file_columns
        # Ensure the stored (possibly restored) selection is valid for the current file
        if st.session_state.get('feature_id_column') not in id_options:
            st.session_state.feature_id_column = '(auto index)'
        selected_id_col = st.selectbox(
            "Feature ID Column",
            options=id_options,
            key="feature_id_column",
            help="Choose which column to use as the feature identifier in the output CSV. "
                 "'(auto index)' uses a numeric 1, 2, 3… index."
        )
        
        # --- Button-triggered map preview (reads file on-demand) ---
        if st.button("🔍 Preview on Map", key="preview_import_map", use_container_width=True):
            st.session_state.import_preview_ready = True
        
        if st.session_state.get('import_preview_ready'):
            st.markdown("**Import Preview:**")
            if geo_type != 'points':
                show_grid_import, simplify_tol = _map_controls(
                    "show_grid_import", "simplify_tol_import", SIMPLIFY_DEFAULT_IMPORT
                )
            else:
                show_grid_import = False
            import_path = st.session_state.get('uploaded_shapefile', '')
            if import_path and os.path.exists(import_path):
                try:
                    # Cached read + per-tolerance simplify/geojson: slider moves stay fast
                    mtime = os.path.getmtime(import_path)
                    raw_gdf = _read_import(import_path, mtime)
                    if geo_type == 'points':
                        gdf = raw_gdf
                    else:
                        gdf, geojson_data = _import_preview(import_path, mtime, simplify_tol)

                    # Raw bounds: stable across slider moves (keeps persisted view), and
                    # cheaper than a unary_union centroid; fit_bounds sets the view anyway.
                    bounds = raw_gdf.total_bounds
                    center = [(bounds[1] + bounds[3]) / 2, (bounds[0] + bounds[2]) / 2]
                    m = create_base_map(center=center, zoom=5)

                    if geo_type == 'points':
                        # Flatten MultiPoint geometries into individual points
                        flat_points = []
                        for _, row in gdf.iterrows():
                            pt = row.geometry
                            if pt.geom_type == 'MultiPoint':
                                flat_points.extend(pt.geoms)
                            else:
                                flat_points.append(pt)
                        add_markers(m, flat_points, color='blue')
                    else:
                        add_geojson_overlay(m, geojson_data)

                    if show_grid_import:
                        _maybe_add_pixel_grid(m, gdf)

                    render_map_display(m, key="import_preview_map", fit_bounds=bounds)
                except Exception as map_err:
                    st.warning(f"Map preview unavailable: {str(map_err)[:100]}")


def render_gadm_input():
    """GADM administrative boundary selection with map visualization."""
    st.subheader("GADM Administrative Boundaries")
    
    # Check pygadm availability
    try:
        import pygadm  # noqa: F401 — availability check only
    except ImportError:
        st.error("pygadm is not installed. Run: pip install pygadm")
        return
    
    # Area selection: pygadm matches a name at any admin level
    country = st.text_input(
        "Area Name (country, state, province…)",
        placeholder="e.g., Italy, Kansas, Paris",
        key="gadm_country",
        help="Any GADM area name works, not only countries.\n\n"
             "Example: **Kansas** + Level 2 loads all Kansas counties.\n\n"
             "If a name exists at several levels, GADM picks the highest one "
             "(e.g. **Georgia** is the country, not the US state).\n\n"
             "If the chosen level is not below the area's own level "
             "(e.g. **Kansas** + Level 0 or 1), you get the area itself as a single shape."
    )
    
    # Admin level for content
    admin_level = st.selectbox(
        "Administrative Level",
        options=[0, 1, 2],
        format_func=lambda x: f"Level {x} ({'Country' if x == 0 else 'State/Province' if x == 1 else 'District'})",
        key="gadm_level"
    )
    
    # Load / Clear buttons
    if country:
        col1, col2 = st.columns([1, 1])
        with col1:
            load_clicked = st.button("🔍 Load Boundary", use_container_width=True)
        with col2:
            clear_clicked = st.button("🗑️ Clear", use_container_width=True)
        
        if clear_clicked:
            # Reset all GADM state so the map disappears
            for key in ['gadm_gdf', 'gadm_country_loaded', 'gadm_level_loaded',
                        'gadm_selection', 'gadm_map_visible']:
                st.session_state.pop(key, None)
            return
        
        # --- Data loading phase: only runs on explicit user action ---
        country_changed = st.session_state.get('gadm_country_loaded') != country
        level_changed = st.session_state.get('gadm_level_loaded') != admin_level
        
        # Explicit click, or a just-loaded preset/history entry (one-shot flag)
        if load_clicked or st.session_state.pop('_gadm_autoload', False):
            try:
                with st.spinner(f"Loading {country} boundaries..."):
                    gdf = fetch_gadm_boundaries(country, admin_level)
                
                # Store in session state
                st.session_state.gadm_gdf = gdf
                st.session_state.gadm_country_loaded = country
                st.session_state.gadm_level_loaded = admin_level
                st.session_state.gadm_map_visible = True
                
            except ValueError as e:
                st.error(f"❌ Could not find '{country}'. Check spelling.")
                st.caption(f"Error: {str(e)[:200]}")
                return
            except Exception as e:
                st.error(f"❌ Error loading boundary: {str(e)}")
                return
        
        elif country_changed or level_changed:
            # Inputs changed but user didn't click Load — clear stale data and prompt
            if st.session_state.get('gadm_gdf') is not None:
                st.info("Area or admin level changed. Click **🔍 Load Boundary** to reload.")
                for key in ['gadm_gdf', 'gadm_country_loaded', 'gadm_level_loaded',
                            'gadm_selection', 'gadm_map_visible']:
                    st.session_state.pop(key, None)
                return
        
        # --- Rendering phase: only when data is loaded and map is visible ---
        gdf = st.session_state.get('gadm_gdf')
        if gdf is not None and st.session_state.get('gadm_map_visible'):
            try:
                # Show info
                loaded_country = st.session_state.get('gadm_country_loaded', country)
                st.success(f"✅ {gadm_match_summary(gdf)}")

                # If we have subdivisions, let user select specific ones
                loaded_level = st.session_state.get('gadm_level_loaded', 0)
                regions = ()
                data_level = gadm_data_level(gdf)
                if data_level > 0 and len(gdf) > 1:
                    gid_col = f"GID_{data_level}"
                    labels = gadm_region_labels(gdf, data_level)
                    # Old presets/history stored names; unknown values would raise
                    if "gadm_regions" in st.session_state:
                        resolved, ambiguous = resolve_gadm_regions(
                            st.session_state.gadm_regions, gdf, data_level
                        )
                        st.session_state.gadm_regions = resolved
                        for name, count in ambiguous:
                            st.warning(f"'{name}' matched {count} units, check the selection.")

                    selected_regions = st.multiselect(
                        f"Select specific regions (optional)",
                        options=list(labels),
                        format_func=labels.get,
                        key="gadm_regions",
                        help="Leave empty to use the entire area"
                    )

                    if selected_regions:
                        gdf = gdf[gdf[gid_col].isin(selected_regions)]
                        regions = tuple(selected_regions)
                        st.info(f"Selected {len(gdf)} region(s)")
                
                # Display map
                st.markdown("**Boundary Preview:**")
                show_grid_gadm, simplify_tol = _map_controls(
                    "show_grid_gadm", "simplify_tol_gadm", SIMPLIFY_DEFAULT_GADM
                )

                try:
                    # Raw bounds: stable across slider moves (keeps persisted view), and
                    # cheaper than a unary_union centroid; fit_bounds sets the view anyway.
                    bounds = gdf.total_bounds
                    center = [(bounds[1] + bounds[3]) / 2, (bounds[0] + bounds[2]) / 2]

                    # Create folium map with satellite base
                    m = create_base_map(center=center, zoom=5)

                    # Cached per tolerance: slider moves stay fast
                    simple_gdf, geojson_data = _gadm_preview(
                        loaded_country, loaded_level, regions, simplify_tol
                    )
                    display_cols = extract_gadm_display_columns(geojson_data)
                    
                    # Build tooltip: use the most specific NAME column
                    tooltip_fields = None
                    tooltip_aliases = None
                    name_cols = [c for c in display_cols if "NAME" in c]
                    if name_cols:
                        tooltip_fields = [name_cols[-1]]
                        tooltip_aliases = ["Region:"]
                    
                    # Build popup: show all NAME/GID columns
                    popup_fields = display_cols if display_cols else None
                    
                    # Add GeoJson layer with interactivity
                    add_geojson_overlay(
                        m, geojson_data,
                        tooltip_fields=tooltip_fields,
                        tooltip_aliases=tooltip_aliases,
                        popup_fields=popup_fields,
                    )

                    if show_grid_gadm:
                        _maybe_add_pixel_grid(m, simple_gdf)

                    # Render map
                    render_map_display(m, key="gadm_map", fit_bounds=bounds)
                    
                except Exception as map_error:
                    st.warning(f"Map preview unavailable: {str(map_error)[:100]}")
                
                # Store selection in session state for export pipeline
                st.session_state.gadm_selection = {
                    'name': loaded_country,
                    'admin_level': loaded_level,
                    'gdf': gdf
                }
                
            except Exception as e:
                st.error(f"❌ Error displaying boundary: {str(e)}")
    else:
        st.caption("Enter a country name above to load its boundaries")


def render_verification_map():
    """Passive verification map showing selected geometries."""
    # This is shown in the point input for now
    pass


@st.fragment
def render_time_section(loaded_settings: dict):
    """Section 3: Time Definition. A fragment: date widgets rerun only this
    section (no map/sidebar rebuild), so they apply live without a button."""
    st.header("3️⃣ Time Definition")

    # Derive minimum selectable year from the selected satellite's start date
    selected_satellite = st.session_state.get('selected_satellite')
    if selected_satellite and selected_satellite.get('startDate'):
        sat_min_year = int(selected_satellite['startDate'][:4])
    else:
        sat_min_year = 1980

    # Seasonality filter - OUTSIDE form to allow instant UI update.
    # Session state drives when present; value only seeds a fresh widget.
    _use_season_default = st.session_state.get('use_season', loaded_settings.get('dates', {}).get('use_season', False))
    use_season = st.checkbox("🌾 Filter by Season (Day of Year)",
                             **({} if "use_season_interactive" in st.session_state else {"value": _use_season_default}),
                             key="use_season_interactive")
    
    # Sync use_season to session state immediately
    st.session_state.use_season = use_season

    with st.container():
        col1, col2 = st.columns(2)

        # Year/DOY widgets: session state drives when present (e.g. after
        # loading history), so value is only passed on first creation.
        # Out-of-range parked values (e.g. older than a newly selected
        # satellite) are dropped so the default below applies.
        _start_default = max(loaded_settings.get('dates', {}).get('start_year', 2020), sat_min_year)
        _end_default = max(loaded_settings.get('dates', {}).get('end_year', datetime.now().year), sat_min_year)
        for _k, _lo, _hi in (("form_start_year", sat_min_year, datetime.now().year),
                             ("form_end_year", sat_min_year, datetime.now().year),
                             ("form_start_doy", 1, 365),
                             ("form_end_doy", 1, 365)):
            _v = st.session_state.get(_k)
            if _v is not None and not (_lo <= _v <= _hi):
                st.session_state.pop(_k, None)

        with col1:
            start_year = st.number_input(
                "Start Year",
                min_value=sat_min_year,
                max_value=datetime.now().year,
                **({} if "form_start_year" in st.session_state else {"value": _start_default}),
                key="form_start_year"
            )

        with col2:
            end_year = st.number_input(
                "End Year",
                min_value=sat_min_year,
                max_value=datetime.now().year,
                **({} if "form_end_year" in st.session_state else {"value": _end_default}),
                key="form_end_year"
            )
        
        start_doy = 1
        end_doy = 365
        
        if use_season:
            # Day-month labels ("15 Aug"); values stay DOY ints, so presets,
            # history and the extraction filter are unchanged.
            col1, col2 = st.columns(2)
            with col1:
                start_doy = st.select_slider(
                    "Start Day",
                    options=_DOYS,
                    format_func=_doy_label,
                    **({} if "form_start_doy" in st.session_state else {"value": st.session_state.get('start_doy', loaded_settings.get('dates', {}).get('start_doy', 1))}),
                    key="form_start_doy"
                )
            with col2:
                end_doy = st.select_slider(
                    "End Day",
                    options=_DOYS,
                    format_func=_doy_label,
                    **({} if "form_end_doy" in st.session_state else {"value": st.session_state.get('end_doy', loaded_settings.get('dates', {}).get('end_doy', 365))}),
                    key="form_end_doy"
                )
            
            if start_doy > end_doy:
                st.info("💡 **Cross-Year Season**: This period will handle date ranges spanning across consecutive years.")

    if end_year < start_year:
        st.error(f"⚠️ **Invalid Date Range**: End Year ({end_year}) is before Start Year ({start_year}).")

    # Live sync: what's on screen is what extraction/snapshots/history use
    prev = st.session_state.get('date_config') or {}
    st.session_state.start_year = start_year
    st.session_state.end_year = end_year
    st.session_state.start_doy = start_doy
    st.session_state.end_doy = end_doy
    st.session_state.date_config = {
        'start_year': start_year,
        'end_year': end_year,
        'start_doy': start_doy,
        'end_doy': end_doy,
        'use_season': use_season
    }

    # The auto filename (Execution section, outside this fragment) depends on
    # the years only: refresh the whole app just for year edits, never for
    # DOY slider moves.
    if prev and (prev.get('start_year'), prev.get('end_year')) != (start_year, end_year):
        update_default_filename()
        st.rerun(scope="app")


def render_execution_section(settings_service: SettingsService, satellites: list):
    """Section 4: Execution - Run extraction."""
    st.header("4️⃣ Execution")
    
    # Export method
    export_method = st.radio(
        "Export Method",
        options=["☁️ Save to Google Drive (Batch)", "💾 Download Locally (Interactive)"],
        horizontal=True,
        key="export_method"
    )
    
    # Drive folder configuration (session drives when present, else settings default)
    if "Drive" in export_method:
        drive_folder = settings_service.get_setting("gee", "drive_folder", "GEE_Exports")
        drive_folder = st.text_input("Drive Folder Name",
                                     **({} if "drive_folder" in st.session_state else {"value": drive_folder}),
                                     key="drive_folder")
    
    # Filename / Task Name
    selected_satellite = st.session_state.get('selected_satellite')
    date_config = st.session_state.get('date_config', {})
    
    # Generate default suggestion
    sat_id = selected_satellite['id'] if selected_satellite else "GEE"
    year_str = f"{date_config.get('start_year', '')}_{date_config.get('end_year', '')}" if date_config else "extraction"
    default_filename = f"{sat_id}_{year_str}_timeseries"
    
    custom_filename = st.text_input(
        "File Name / Task Name",
        **({} if "custom_filename" in st.session_state else {"value": default_filename}),
        help="The name used for the GEE task and the output file",
        key="custom_filename"
    )
    
    st.divider()
    
    # Run button
    if st.button("🚀 RUN EXTRACTION", type="primary", use_container_width=True):
        run_extraction(settings_service, export_method)

    render_local_result()


def _series_frame(df, band, loc_col=None, locs=None):
    """Wide frame for st.line_chart: datetime index, one column per location.

    pivot_table (mean) tolerates duplicate timestamps per location.
    """
    import pandas as pd

    ts = df['date'] + (' ' + df['time'] if 'time' in df.columns else '')
    data = df.assign(_ts=pd.to_datetime(ts))
    if loc_col is None:
        return data.groupby('_ts')[[band]].mean()
    if locs is not None:
        data = data[data[loc_col].isin(locs)]
    return data.pivot_table(index='_ts', columns=loc_col, values=band)


def render_local_result():
    """Download, table preview and plot for the last local extraction."""
    result = st.session_state.get('local_result')
    if not result:
        return
    df = result['df']

    st.download_button(
        label="📥 Download CSV",
        data=df.to_csv(index=False),
        file_name=f"{result['name']}.csv",
        mime="text/csv"
    )

    st.subheader("Data Preview")
    bands = [b for b in result['bands'] if b in df.columns]
    plottable = bool(bands) and 'date' in df.columns
    run = result.get('run', 0)
    # Radio over st.tabs: tabs can snap back to the first tab when a plot
    # widget reruns the script; a keyed radio keeps the chosen view.
    view = st.radio(
        "View", ["📋 Table", "📈 Plot"] if plottable else ["📋 Table"],
        horizontal=True, label_visibility="collapsed", key=f"result_view_{run}",
    )
    if view != "📈 Plot":
        st.dataframe(df)  # all rows; default height scrolls
        return

    band = st.selectbox("Variable", bands, key=f"plot_band_{run}")
    loc_col = next((c for c in ('point_id', 'feature_id') if c in df.columns), None)
    locs = None
    if loc_col:
        all_locs = sorted(df[loc_col].dropna().unique().tolist())
        locs = st.multiselect("Locations", all_locs, default=all_locs, key=f"plot_locs_{run}")
        if not locs:
            st.info("Select at least one location to plot.")
            return

    import altair as alt

    units = result['units'].get(band, '')
    long = (_series_frame(df, band, loc_col, locs).reset_index()
            .melt(id_vars='_ts', var_name='location', value_name='value'))
    # Altair over st.line_chart: line_chart forces a zero baseline, which
    # flattens e.g. temperature in K. zero=False fits the y-axis to the data.
    chart = alt.Chart(long).mark_line().encode(
        x=alt.X('_ts:T', title='Date'),
        y=alt.Y('value:Q', title=f"{band} ({units})" if units else band,
                scale=alt.Scale(zero=False)),
        color=alt.Color('location:N', title=loc_col or ''),
        tooltip=[alt.Tooltip('_ts:T', title='Date'), 'location:N',
                 alt.Tooltip('value:Q', title=band)],
    ).interactive()
    st.altair_chart(chart, width='stretch')


def run_extraction(settings_service: SettingsService, export_method: str):
    """Execute the GEE extraction - outputs CSV with time-series data."""
    import ee
    with st.spinner("Submitting task to Google Earth Engine..."):
        try:
            # Validate inputs
            selected_satellite = st.session_state.get('selected_satellite')
            selected_bands = st.session_state.get('selected_bands', [])
            selected_points = st.session_state.get('selected_points', [])
            date_config = st.session_state.get('date_config', {})
            band_selections = st.session_state.get('band_selections', {})
            
            if not selected_satellite:
                st.error("Please select a satellite/dataset")
                return
            
            if not selected_bands:
                st.error("Please select at least one band")
                return
            
            # ROI authority: only the active roi_method tab is validated and
            # extracted; stale data parked in inactive tabs never qualifies.
            geometry_source = active_geometry_source()
            if geometry_source == 'Points':
                if not selected_points:
                    st.error("Please add at least one point under 📍 Point Coordinates before extracting.")
                    return
            elif geometry_source == 'Shapefile':
                if not st.session_state.get('uploaded_shapefile'):
                    st.error("Please import a geometry file under 📁 File Import before extracting.")
                    return
            elif not st.session_state.get('gadm_selection'):
                st.error("Please select a region under 🗺️ GADM Admin before extracting.")
                return
            
            # Initialize GEE if needed
            project_id = settings_service.get_setting("gee", "project_id")
            try:
                GeeService.ensure_connected(project_id)
            except Exception as e:
                st.error(f"Failed to connect to GEE. Please check authentication. ({e})")
                return
            
            # Build geometry and feature collection
            geometry, features = build_geometry_and_features()
            if geometry is None:
                st.error("Failed to build geometry from inputs")
                return
            
            # Build image collection
            collection_id = selected_satellite['ee_collection_name']
            collection = ee.ImageCollection(collection_id)
            
            # Apply date filters
            start_date = f"{date_config['start_year']}-01-01"
            # filterDate end is exclusive: 1 Jan of the next year keeps
            # 31 Dec of the End Year.
            end_date = f"{int(date_config['end_year']) + 1}-01-01"
            collection = collection.filterDate(start_date, end_date)
            
            # Apply DOY filter if not full year
            if date_config.get('start_doy', 1) != 1 or date_config.get('end_doy', 365) != 365:
                start_doy = date_config['start_doy']
                end_doy = date_config['end_doy']
                
                _filters = [ee.Filter.dayOfYear(lo, hi)
                            for lo, hi in _doy_ranges(start_doy, end_doy)]
                collection = collection.filter(
                    _filters[0] if len(_filters) == 1 else ee.Filter.Or(*_filters))

            # Filter by bounds
            collection = collection.filterBounds(geometry)
            
            # Select only needed bands
            collection = collection.select(selected_bands)
            
            # Build the reducer based on band selections
            # We'll use the same reducer for all bands (most common case)
            # or combine multiple reducers
            # NOTE: resolve through selected_bands in order, not raw dict order:
            # band_selections accumulates entries from previously viewed
            # datasets, so values()[0] could be a stale band's reducer.
            reducer_name = next(
                (band_selections[b] for b in selected_bands if b in band_selections),
                'mean',
            )

            # Unknown names fall back to mean (same as before).
            reducer = getattr(ee.Reducer, reducer_name if reducer_name in _REDUCERS else 'mean')()
            
            # Detect whether the selected dataset has sub-daily (hourly) cadence
            is_hourly = selected_satellite.get('isHourly', False)

            # Function to extract data for each image
            def extract_values(image):
                """Extract values at each point/region for an image.

                Uses per-feature reduceRegion instead of reduceRegions.

                Why: ECMWF/ERA5_LAND/HOURLY assets switched longitude origin from
                -180.05 to -360.05 during 2024-01-11 (stable from 2024-01-12).
                With the -360.05 grid, Image.reduceRegions / sampleRegions on
                point geometries can silently return nulls, while
                Image.reduceRegion still samples correctly. Mapping reduceRegion
                over features is the standard per-feature equivalent and works
                for all datasets/geometries we use (not an ERA5-only branch).
                """
                date = ee.Date(image.get('system:time_start'))
                scale = selected_satellite.get('pixelSize', 1000)

                def reduce_feature(feature):
                    # Keep scale fixed (no bestEffort): bestEffort can silently
                    # coarsen large polygons and change zonal statistics.
                    stats = image.reduceRegion(
                        reducer=reducer,
                        geometry=feature.geometry(),
                        scale=scale,
                        maxPixels=1e13,
                    )

                    props = {
                        'date': date.format('YYYY-MM-dd'),
                        'year': date.get('year'),
                        'month': date.get('month'),
                        'day': date.get('day'),
                        'doy': date.getRelative('day', 'year').add(1),
                        'system_time': image.get('system:time_start')
                    }
                    if is_hourly:
                        # Store only the time part (HH:mm) so sub-daily slots
                        # (e.g. 00:00 vs 00:30 for IMERG 30-min) are distinguishable
                        # without duplicating the date column.
                        props['time'] = date.format('HH:mm')

                    # reduceRegion keys outputs by band name for simple reducers
                    # (mean/sum/min/max/median/first), for both single- and
                    # multi-band images.
                    for band in selected_bands:
                        props[band] = stats.get(band)

                    return feature.set(props)

                return features.map(reduce_feature)
            
            # Map over collection to extract values
            extracted = collection.map(extract_values).flatten()

            # Build a logical column order for the output CSV -------------
            _time_cols = ['date']
            if is_hourly:
                _time_cols.append('time')
            _time_cols += ['year', 'month', 'day', 'doy']

            # Column order follows the active ROI source only, so stale data
            # from inactive tabs cannot change the output CSV schema.
            if geometry_source == 'Points':
                _spatial_cols = ['point_id', 'latitude', 'longitude']
            elif geometry_source == 'GADM':
                _gadm_sel = st.session_state.get('gadm_selection') or {}
                if 'gdf' in _gadm_sel:
                    _gadm_gdf = _gadm_sel['gdf']
                    _gadm_name_gid = [c for c in _gadm_gdf.columns
                                       if c.startswith(('GID_', 'NAME_'))]
                    _spatial_cols = ['feature_id', 'country', 'admin_level', 'source'] + _gadm_name_gid
                else:
                    _spatial_cols = ['source']
            else:  # Shapefile
                _imported = st.session_state.get('imported_geodata')
                if _imported and _imported.get('type') == 'points':
                    _spatial_cols = ['point_id', 'latitude', 'longitude']
                elif _imported and _imported.get('type') == 'shapes':
                    _spatial_cols = ['feature_id', 'source']
                else:
                    _spatial_cols = ['source']

            ordered_columns = (
                ['system:index'] + _time_cols + _spatial_cols
                + selected_bands + ['system_time']
            )
            # ---------------------------------------------------------------

            # Export task name (use custom filename if provided)
            task_name = st.session_state.get('custom_filename', f"{selected_satellite['id']}_{date_config['start_year']}_{date_config['end_year']}_timeseries")
            
            if "Drive" in export_method:
                drive_folder = st.session_state.get('drive_folder', 'GEE_Exports')
                
                # Export as CSV to Drive
                task = ee.batch.Export.table.toDrive(
                    collection=extracted,
                    description=task_name,
                    folder=drive_folder,
                    fileNamePrefix=task_name,
                    fileFormat='CSV',
                    selectors=ordered_columns
                )
                task.start()

                # start() already sets id/name: no extra status() round trip
                task_id = task.id
                get_task_watcher().watch(task.name, task_name)

                st.success(f"✅ Task submitted successfully!")
                st.info(f"**Task ID:** `{task_id}`")
                st.info(f"**Output:** CSV file in Google Drive folder `{drive_folder}`")
                st.markdown(f"📊 [View in GEE Console](https://code.earthengine.google.com/tasks)")
                
                # Save to history — same shape as presets (snapshot covers only
                # the active ROI source, incl. tolerance / feature ID column);
                # run-time values override so the entry matches what was submitted.
                history_entry = {
                    **snapshot_config_from_session(),
                    'satellite': selected_satellite['id'],
                    'bands': selected_bands,
                    'reducers': {b: r for b, r in band_selections.items() if b in selected_bands},
                    'dates': date_config,
                    'export_method': 'Drive',
                    'task_id': task_id,
                    'custom_filename': task_name,
                }
                HistoryManager().add_entry(history_entry)
                
            else:
                # Local download - get as CSV directly
                # Note: This may fail for very large datasets
                st.info("Fetching data... This may take a moment for large datasets.")
                st.session_state.pop('local_result', None)
                
                try:
                    # Get the data directly (limited to ~5000 features)
                    data = extracted.getInfo()
                    
                    if data and 'features' in data:
                        # Convert to pandas dataframe
                        import pandas as pd
                        
                        rows = []
                        for feature in data['features']:
                            props = feature.get('properties', {})
                            rows.append(props)
                        
                        df = pd.DataFrame(rows)

                        # Reorder columns into a logical order;
                        # preserve any unexpected extra columns at the end.
                        _extra = [c for c in df.columns
                                  if c not in ordered_columns]
                        _final_cols = [c for c in ordered_columns + _extra
                                       if c in df.columns]
                        df = df[_final_cols]

                        # Kept in session state so plot widgets can rerun
                        # without losing the result (rendered by
                        # render_local_result, outside the button branch).
                        st.session_state['local_result'] = {
                            'df': df,
                            'name': task_name,
                            'bands': selected_bands,
                            'units': {b['name']: b.get('units', '')
                                      for b in selected_satellite.get('bands', [])},
                            # Fresh plot-widget keys per result, so each run
                            # starts with all locations selected.
                            'run': datetime.now().timestamp(),
                        }
                        st.success("✅ Data extracted successfully!")
                    else:
                        st.warning("No data returned. Try adjusting filters or using Drive export for large datasets.")
                        
                except Exception as fetch_error:
                    st.error(f"Local fetch failed (dataset may be too large): {fetch_error}")
                    st.info("💡 Tip: Use 'Save to Google Drive' for larger datasets")
        
        except Exception as e:
            st.error(f"❌ Extraction failed: {str(e)}")
            import traceback
            st.code(traceback.format_exc())


def build_geometry_and_features():
    """Build ee.Geometry and ee.FeatureCollection from session state inputs."""
    import ee
    geometry_service = GeometryService()

    # ROI authority: build ONLY from the active roi_method tab. Data parked
    # in inactive tabs stays in session state but is ignored here.
    source = active_geometry_source()

    if source == 'Points':
        # Manual points from the Point Coordinates tab only
        points = st.session_state.get('selected_points', [])
        if not points:
            return None, None

        # Create features with point IDs
        features = []
        for i, p in enumerate(points):
            point = ee.Geometry.Point([p['lon'], p['lat']])
            feature = ee.Feature(point, {
                'point_id': i + 1,
                'latitude': p['lat'],
                'longitude': p['lon']
            })
            features.append(feature)
        
        feature_collection = ee.FeatureCollection(features)
        
        if len(points) == 1:
            geometry = ee.Geometry.Point([points[0]['lon'], points[0]['lat']])
        else:
            coords = [[p['lon'], p['lat']] for p in points]
            geometry = ee.Geometry.MultiPoint(coords)
        
        return geometry, feature_collection

    if source == 'Shapefile':
        # Imported file only (lazy: reads file on-demand, not from session state)
        imported = st.session_state.get('imported_geodata')
        import_path = st.session_state.get('uploaded_shapefile')
        if imported and import_path:
            geo_type = imported['type']

            # Same tolerance as the map preview slider (shapes only)
            simplify = st.session_state.get('simplify_tol_import', SIMPLIFY_DEFAULT_IMPORT) if geo_type == 'shapes' else 0.0
            gdf = geometry_service.load_file(import_path, simplify_tolerance=simplify)

            # Determine which column to use as feature identifier
            id_col = st.session_state.get('feature_id_column', '(auto index)')
            use_column = id_col != '(auto index)' and id_col in gdf.columns

            if geo_type == 'points':
                # Treat as individual points (like manual point entry)
                features = []
                point_id = 1
                for _, row in gdf.iterrows():
                    geom = row.geometry
                    if geom.geom_type == 'MultiPoint':
                        for sub_pt in geom.geoms:
                            props = {
                                'point_id': row[id_col] if use_column else point_id,
                                'latitude': sub_pt.y,
                                'longitude': sub_pt.x
                            }
                            feature = ee.Feature(
                                ee.Geometry.Point([sub_pt.x, sub_pt.y]), props
                            )
                            features.append(feature)
                            point_id += 1
                    else:
                        props = {
                            'point_id': row[id_col] if use_column else point_id,
                            'latitude': geom.y,
                            'longitude': geom.x
                        }
                        feature = ee.Feature(
                            ee.Geometry.Point([geom.x, geom.y]), props
                        )
                        features.append(feature)
                        point_id += 1

                feature_collection = ee.FeatureCollection(features)
                geometry = feature_collection.geometry()
                return geometry, feature_collection

            else:
                # Treat as shapes (polygons / lines) — already simplified
                features = []
                for idx, row in enumerate(gdf.itertuples()):
                    geom_dict = row.geometry.__geo_interface__
                    ee_geom = ee.Geometry(geom_dict)
                    # Use selected column value or numeric index as feature_id
                    if use_column:
                        fid = getattr(row, id_col, idx + 1)
                    else:
                        fid = idx + 1
                    feature = ee.Feature(ee_geom, {
                        'feature_id': fid,
                        'source': 'shapefile'
                    })
                    features.append(feature)

                feature_collection = ee.FeatureCollection(features)
                geometry = feature_collection.geometry()
                return geometry, feature_collection

        # Legacy fallback: shapefile path without parsed geodata
        shapefile_path = st.session_state.get('uploaded_shapefile')
        if shapefile_path and not imported:
            geometry = geometry_service.parse_geometry(shapefile_path, 'shapefile')
            feature_collection = ee.FeatureCollection([ee.Feature(geometry, {'source': 'shapefile'})])
            return geometry, feature_collection

        return None, None

    # GADM tab only
    gadm_selection = st.session_state.get('gadm_selection')
    if gadm_selection and 'gdf' in gadm_selection:
        # Use the cached GeoDataFrame
        gdf = gadm_selection['gdf']
        
        # WORKAROUND for pygadm pandas compatibility bug:
        # Cannot use gdf.__geo_interface__ or subset the gdf
        # Instead, access geometry series directly and build EE features manually
        
        # Same tolerance as the map preview slider (avoids GEE payload limits)
        tol = st.session_state.get('simplify_tol_gadm', SIMPLIFY_DEFAULT_GADM)
        simplified_geoms = gdf.geometry.simplify(tolerance=tol) if tol > 0 else gdf.geometry
        
        # Build EE features from each geometry
        ee_features = []
        
        # Helper to convert numpy/pandas types to standard python types for JSON serialization
        def convert_types(obj):
            if isinstance(obj, (int, float, str, bool, type(None))):
                return obj
            if hasattr(obj, 'item'): 
                return obj.item()
            return str(obj)

        for i in range(len(gdf)):
            # Get geometry
            geom = simplified_geoms.iloc[i]
            
            # Get properties for this feature
            # We use the original gdf to get properties
            props = gdf.iloc[i].drop('geometry').to_dict()
            
            # Filter and sanitise properties
            # User request: Keep only GID_* and NAME_* columns from GADM
            clean_props = {}
            for k, v in props.items():
                # Check if column starts with GID_ or NAME_
                if k.startswith(('GID_', 'NAME_')):
                    clean_props[k] = convert_types(v)
            
            # Add basic metadata
            clean_props.update({
                'source': 'gadm',
                'feature_id': i + 1,
                'country': gadm_selection.get('name', ''),
                'admin_level': gadm_selection.get('admin_level', 0)
            })

            # Convert shapely geometry to GeoJSON dict
            geom_dict = geom.__geo_interface__
            
            # Create EE geometry from GeoJSON
            ee_geom = ee.Geometry(geom_dict)
            
            # Create feature with all properties
            ee_feature = ee.Feature(ee_geom, clean_props)
            ee_features.append(ee_feature)
        
        # Create FeatureCollection
        feature_collection = ee.FeatureCollection(ee_features)
        
        # Get geometry as union of all features
        geometry = feature_collection.geometry()
        
        return geometry, feature_collection
    elif gadm_selection:
        # Fallback to GeometryService if no gdf in selection
        geometry = geometry_service.parse_geometry(gadm_selection, 'gadm')
        feature_collection = ee.FeatureCollection([ee.Feature(geometry, {
            'source': 'gadm',
            'country': gadm_selection.get('name', ''),
            'admin_level': gadm_selection.get('admin_level', 0)
        })])
        return geometry, feature_collection
    
    return None, None

