"""Read Earth Engine features without changing the existing geometry serializer."""

PAGE_SIZE = 400


def fetch_feature_collection(collection, greater_than, *, page_size=PAGE_SIZE):
    """Fetch all features by their existing Earth Engine system:index.

    Earth Engine's table computeFeatures reprojects to planar EPSG:4326;
    changing serialization would change our geometry-derived public IDs.
    Read only limited FeatureCollections through the original getInfo API.
    """
    if not 1 <= page_size <= 500:
        raise ValueError('page_size must be between 1 and 500')
    key = 'system:index'
    result = None
    total = None
    features = []
    last_id = None
    while True:
        remaining = collection if last_id is None else collection.filter(greater_than(key, last_id))
        page = remaining.limit(page_size, key, True).getInfo()
        if not isinstance(page, dict) or page.get('type') != 'FeatureCollection':
            raise RuntimeError('Invalid Earth Engine FeatureCollection page')
        rows = page.get('features')
        if not isinstance(rows, list) or len(rows) > page_size:
            raise RuntimeError('Invalid Earth Engine feature page size')
        for feature in rows:
            identifier = feature.get('id') if isinstance(feature, dict) else None
            if (not isinstance(identifier, str) or not identifier
                    or (last_id is not None and identifier <= last_id)):
                raise RuntimeError('Missing, duplicate or out-of-order Earth Engine system:index')
            last_id = identifier
        if result is None:
            result = dict(page)
        features.extend(rows)
        if len(rows) < page_size:
            break
        if total is None:
            total = collection.size().getInfo()
            if isinstance(total, bool) or not isinstance(total, int) or total < len(features):
                raise RuntimeError('Invalid Earth Engine feature count')
        if len(features) >= total:
            break
    if total is not None and len(features) != total:
        raise RuntimeError('Earth Engine feature count does not match all fetched pages')
    result['features'] = features
    return result
