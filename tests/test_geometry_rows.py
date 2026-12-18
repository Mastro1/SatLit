"""GeoDataFrame -> plain rows that GeeService turns into ee features (offline)."""
import geopandas as gpd
from shapely.geometry import MultiPoint, Point, box

from src.application.services.GeometryService import GeometryService


def test_point_rows_split_multipoints_and_number_all_points():
    gdf = gpd.GeoDataFrame({"name": ["a", "b"]},
                           geometry=[MultiPoint([(1, 10), (2, 20)]), Point(3, 30)])
    assert GeometryService.point_rows(gdf) == [(1, 10, 1), (2, 20, 2), (3, 30, 3)]
    assert [r[0] for r in GeometryService.point_rows(gdf, "name")] == ["a", "a", "b"]


def test_shape_rows_ids_from_column_or_index():
    gdf = gpd.GeoDataFrame({"code": [7, 9]}, geometry=[box(0, 0, 1, 1), box(1, 1, 2, 2)])
    rows = GeometryService.shape_rows(gdf)
    assert [p for _, p in rows] == [{"feature_id": 1, "source": "shapefile"},
                                     {"feature_id": 2, "source": "shapefile"}]
    assert rows[0][0]["type"] == "Polygon"
    assert [p["feature_id"] for _, p in GeometryService.shape_rows(gdf, "code")] == [7, 9]
    assert type(GeometryService.shape_rows(gdf, "code")[0][1]["feature_id"]) is int
