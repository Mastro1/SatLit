"""Time-series extraction with Earth Engine: no Streamlit here.

The connection is GeeService's job; callers run GeeService.ensure_connected
first. `import ee` stays inside each function so loading this module never
pulls ee in (startup speed).
"""

# Single source of truth for reducers: the UI dropdown lists these and
# build_table resolves each name to ee.Reducer.<name>.
REDUCERS = ('mean', 'sum', 'max', 'min', 'median', 'first')


def points_collection(points):
    """points: [(point_id, lat, lon)] -> (geometry, FeatureCollection)."""
    import ee
    fc = ee.FeatureCollection([
        ee.Feature(ee.Geometry.Point([lon, lat]),
                   {'point_id': pid, 'latitude': lat, 'longitude': lon})
        for pid, lat, lon in points
    ])
    return fc.geometry(), fc


def shapes_collection(shapes):
    """shapes: [(geojson_geometry, properties)] -> (geometry, FeatureCollection)."""
    import ee
    fc = ee.FeatureCollection([ee.Feature(ee.Geometry(g), props) for g, props in shapes])
    return fc.geometry(), fc


def doy_ranges(start_doy: int, end_doy: int) -> list:
    """DOY window -> inclusive dayOfYear ranges. End 365 (31 Dec) also
    takes DOY 366 so leap-year 31 Dec is not dropped."""
    def _hi(d):
        return 366 if d == 365 else d
    if start_doy <= end_doy:
        return [(start_doy, _hi(end_doy))]
    return [(start_doy, 366), (1, end_doy)]  # cross-year season


def build_table(satellite, bands, reducer_name, dates, geometry, features):
    """One row per (image, feature): date columns, the feature's properties
    and the reduced value of each band. Returns an ee FeatureCollection."""
    import ee
    collection = ee.ImageCollection(satellite['ee_collection_name'])

    # filterDate end is exclusive: 1 Jan of the next year keeps 31 Dec of the End Year.
    collection = collection.filterDate(f"{dates['start_year']}-01-01",
                                       f"{int(dates['end_year']) + 1}-01-01")

    if dates.get('start_doy', 1) != 1 or dates.get('end_doy', 365) != 365:
        filters = [ee.Filter.dayOfYear(lo, hi)
                   for lo, hi in doy_ranges(dates['start_doy'], dates['end_doy'])]
        collection = collection.filter(filters[0] if len(filters) == 1 else ee.Filter.Or(*filters))

    collection = collection.filterBounds(geometry).select(bands)

    # Unknown names fall back to mean.
    reducer = getattr(ee.Reducer, reducer_name if reducer_name in REDUCERS else 'mean')()
    is_hourly = satellite.get('isHourly', False)
    scale = satellite.get('pixelSize', 1000)

    def extract_values(image):
        """Uses per-feature reduceRegion instead of reduceRegions.

        Why: ECMWF/ERA5_LAND/HOURLY assets switched longitude origin from
        -180.05 to -360.05 during 2024-01-11 (stable from 2024-01-12).
        With the -360.05 grid, Image.reduceRegions / sampleRegions on
        point geometries can silently return nulls, while
        Image.reduceRegion still samples correctly. Mapping reduceRegion
        over features is the standard per-feature equivalent and works
        for all datasets/geometries we use (not an ERA5-only branch).
        """
        date = ee.Date(image.get('system:time_start'))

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
                'system_time': image.get('system:time_start'),
            }
            if is_hourly:
                # Time part only (HH:mm) so sub-daily slots (e.g. 00:00 vs
                # 00:30 for IMERG 30-min) are distinguishable.
                props['time'] = date.format('HH:mm')
            # reduceRegion keys outputs by band name for simple reducers
            # (mean/sum/min/max/median/first), single- or multi-band.
            for band in bands:
                props[band] = stats.get(band)
            return feature.set(props)

        return features.map(reduce_feature)

    return collection.map(extract_values).flatten()


def column_order(is_hourly, spatial_cols, bands):
    """Logical CSV column order: index, time, location, bands."""
    time_cols = ['date'] + (['time'] if is_hourly else []) + ['year', 'month', 'day', 'doy']
    return ['system:index'] + time_cols + spatial_cols + list(bands) + ['system_time']


def export_to_drive(table, name, folder, columns):
    """Start a CSV export to Google Drive; returns the started ee task."""
    import ee
    task = ee.batch.Export.table.toDrive(
        collection=table,
        description=name,
        folder=folder,
        fileNamePrefix=name,
        fileFormat='CSV',
        selectors=columns,
    )
    task.start()  # sets task.id / task.name: no extra status() round trip
    return task


def fetch_table(table, columns):
    """Download the table now (getInfo: fine for small results, fails for
    very large ones). Returns a DataFrame in `columns` order, extra columns
    last; None if nothing came back."""
    import pandas as pd
    data = table.getInfo()
    if not data or 'features' not in data:
        return None
    df = pd.DataFrame([f.get('properties', {}) for f in data['features']])
    extra = [c for c in df.columns if c not in columns]
    return df[[c for c in list(columns) + extra if c in df.columns]]
