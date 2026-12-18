"""The one place that talks to Google Earth Engine.

Plain functions, not a class: ee keeps one connection for the whole server
process, so the connected project is module state too. `import ee` stays
inside each function so loading this module never pulls ee in (startup speed).
"""

_connected_project = None  # survives page refreshes: it lives in the process


def connect(project_id):
    """Connect to `project_id`, signing in first if needed. Raises on failure.
    Slow (network); the sidebar runs it in a background thread."""
    global _connected_project
    _connected_project = None  # ee's state is about to point elsewhere
    import ee
    try:
        ee.Initialize(project=project_id)
    except ee.EEException:
        ee.Authenticate()
        ee.Initialize(project=project_id)
    # Re-initializing an already-initialized ee accepts any project without a
    # server call; one tiny request makes a wrong/missing project fail here.
    ee.Number(1).getInfo()
    _connected_project = project_id


def ensure_connected(project_id):
    """connect() unless already connected to `project_id`."""
    if not is_connected(project_id):
        connect(project_id)


def is_connected(project_id):
    return _connected_project == project_id


def reset():
    """Forget the connection: the next connect() starts from scratch."""
    global _connected_project
    _connected_project = None


def sign_in():
    """Sign in only if there are no valid credentials yet."""
    import ee
    ee.Authenticate()


def switch_account():
    """Force a new Google sign-in in the browser. The old credentials stay
    until it succeeds, so a cancelled sign-in keeps the current account."""
    import ee
    ee.Authenticate(force=True)
    reset()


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


def recent_tasks(limit=5):
    import ee
    return ee.data.getTaskList()[:limit]


def get_operation(name):
    import ee
    return ee.data.getOperation(name)
