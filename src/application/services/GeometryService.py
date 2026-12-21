# geopandas is imported inside the methods: this module loads on every page
# view, geopandas only matters once a file is processed. No Earth Engine here:
# GeeService turns the plain lists below into ee objects.
from __future__ import annotations


class GeometryService:
    def parse_file(self, file_path: str) -> dict:
        """
        Quick-scan a geometry file and return lightweight metadata (no GeoDataFrame).
        
        Returns:
            dict: {'type': 'points'|'shapes', 'n_features': int, 'geom_types': list[str]}
        """
        import geopandas as gpd
        try:
            gdf = gpd.read_file(file_path)
            
            if gdf.empty:
                raise ValueError("The file contains no geometries.")
            
            # Detect geometry types
            geom_types = list(gdf.geom_type.unique())
            point_types = {'Point', 'MultiPoint'}
            detected_type = 'points' if set(geom_types).issubset(point_types) else 'shapes'
            
            # Collect non-geometry column names for Feature ID selection
            columns = [c for c in gdf.columns if c != 'geometry']
            
            return {
                'type': detected_type,
                'n_features': len(gdf),
                'geom_types': geom_types,
                'columns': columns
            }
            
        except Exception as e:
            raise ValueError(f"Error reading geometry file: {e}")

    def load_file(self, file_path: str, simplify_tolerance: float = 0.0) -> gpd.GeoDataFrame:
        """
        Read a geometry file on-demand and return a processed GeoDataFrame.
        Called only when data is actually needed (map preview or extraction).
        
        Args:
            file_path: Path to the file
            simplify_tolerance: If > 0, simplify shape geometries (degrees). 
                                Use ~0.01 for GEE export to avoid payload limits.
        """
        import geopandas as gpd
        from shapely import force_2d
        gdf = gpd.read_file(file_path)
        
        if gdf.empty:
            raise ValueError("The file contains no geometries.")
        
        # Reproject to WGS84 if needed
        if gdf.crs and gdf.crs != "EPSG:4326":
            gdf = gdf.to_crs("EPSG:4326")
        elif gdf.crs is None:
            gdf = gdf.set_crs("EPSG:4326")
        
        # Drop Z coordinates (common in KML files)
        gdf['geometry'] = gdf['geometry'].apply(force_2d)
        
        return self.simplify_shapes(gdf, simplify_tolerance)

    @staticmethod
    def simplify_shapes(gdf: gpd.GeoDataFrame, tolerance: float) -> gpd.GeoDataFrame:
        """Return a copy with shape geometries simplified (degrees).
        No-op (same object) for tolerance <= 0 or point-only data."""
        if tolerance <= 0 or set(gdf.geom_type.unique()).issubset({'Point', 'MultiPoint'}):
            return gdf
        gdf = gdf.copy()
        gdf['geometry'] = gdf.geometry.simplify(tolerance=tolerance)
        return gdf

    # The three functions below turn a GeoDataFrame into plain Python lists that
    # GeeService turns into Earth Engine objects.

    @staticmethod
    def point_rows(gdf: gpd.GeoDataFrame, id_col: str | None = None) -> list:
        """[(point_id, lat, lon)] for every point; MultiPoints are split.
        Without id_col the ids are 1, 2, 3... over all points."""
        rows = []
        for _, row in gdf.iterrows():
            geom = row.geometry
            for pt in (geom.geoms if geom.geom_type == 'MultiPoint' else [geom]):
                rows.append((_plain(row[id_col]) if id_col else len(rows) + 1, pt.y, pt.x))
        return rows

    @staticmethod
    def shape_rows(gdf: gpd.GeoDataFrame, id_col: str | None = None) -> list:
        """[(geojson_geometry, properties)], one per row of an imported file."""
        return [(geom.__geo_interface__, {'feature_id': fid, 'source': 'shapefile'})
                for geom, fid in zip(gdf.geometry, GeometryService.feature_ids(gdf, id_col))]

    @staticmethod
    def feature_ids(gdf: gpd.GeoDataFrame, id_col: str | None = None) -> list:
        """One JSON-safe id per row: the id_col values (empty cells -> None),
        or 1, 2, 3... without id_col. Shared by the export and the map preview."""
        return [_plain(v) for v in gdf[id_col]] if id_col else list(range(1, len(gdf) + 1))

    @staticmethod
    def gadm_rows(gdf: gpd.GeoDataFrame, tolerance: float, name: str, admin_level: int) -> list:
        """[(geojson_geometry, properties)] for GADM regions, keeping only the
        GID_* and NAME_* columns. Rows are read with iloc one at a time: pygadm's
        frames break on __geo_interface__ / subsetting (pandas compatibility bug)."""
        geoms = gdf.geometry.simplify(tolerance=tolerance) if tolerance > 0 else gdf.geometry
        rows = []
        for i in range(len(gdf)):
            props = {k: _plain(v) for k, v in gdf.iloc[i].drop('geometry').to_dict().items()
                     if k.startswith(('GID_', 'NAME_'))}
            props.update({'source': 'gadm', 'feature_id': i + 1,
                          'country': name, 'admin_level': admin_level})
            rows.append((geoms.iloc[i].__geo_interface__, props))
        return rows


def _plain(value):
    """numpy/pandas scalar -> plain Python value (JSON-safe for Earth Engine).
    Empty cells (NaN, NaT) -> None: Earth Engine rejects NaN in a request."""
    if value is None or value != value:  # only NaN / NaT differ from themselves
        return None
    if isinstance(value, (int, float, str, bool)):
        return value
    if hasattr(value, 'item'):
        return value.item()
    return str(value)
