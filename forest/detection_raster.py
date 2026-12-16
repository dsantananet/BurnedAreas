"""Bounded opt-in GEE raster product. Existing daily vectors remain unchanged."""
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

import numpy as np
import rasterio
from rasterio.features import shapes, geometry_mask, rasterize
from rasterio.io import MemoryFile
from rasterio.transform import Affine
from rasterio.warp import transform_geom

CRS = "EPSG:3763"
PIXEL = 20
MAX_SIDE = 1536  # Max 18 MiB payload for two float32 bands, below GEE's 48 MB.
FLOAT_NODATA = -9999.0
MASK_NODATA = 255
THRESHOLD = 0.27


def pixel_grid(bounds):
    if (not isinstance(bounds, list) or len(bounds) != 4
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in bounds)):
        raise ValueError("Expected finite [xmin,ymin,xmax,ymax] in EPSG:3763 metres")
    x0, y0, x1, y1 = [int(v) for v in bounds]
    if any(v != int(v) or int(v) % PIXEL for v in bounds):
        raise ValueError("Grid bounds must align to the 20 m origin lattice")
    if not (-200000 <= x0 < x1 <= 200000 and -350000 <= y0 < y1 <= 310000):
        raise ValueError("Bounds outside the pilot mainland coordinate envelope")
    w, h = (x1-x0)//PIXEL, (y1-y0)//PIXEL
    if not (1 <= w <= MAX_SIDE and 1 <= h <= MAX_SIDE):
        raise ValueError("Export exceeds one bounded 1536 x 1536 grid; no partial export")
    return {"dimensions": {"width": w, "height": h}, "affineTransform": {
        "scaleX": PIXEL, "shearX": 0, "translateX": x0,
        "shearY": 0, "scaleY": -PIXEL, "translateY": y1}, "crsCode": CRS}


def frame(grid):
    d, a = grid["dimensions"], grid["affineTransform"]
    return d["height"], d["width"], Affine(a["scaleX"], 0, a["translateX"], 0, a["scaleY"], a["translateY"])


def request_raster(ee, dnbr, roi, grid):
    # Derive mask from the same Float32 dNBR and use identical Grid for both bands.
    dnbr = dnbr.clip(roi).toFloat().rename("dnbr")
    mask = dnbr.gt(ee.Image.constant(THRESHOLD).toFloat()).toFloat().rename("burn_mask")
    image = dnbr.addBands(mask).unmask(FLOAT_NODATA, False)
    return ee.data.computePixels({"expression": image, "fileFormat": "GEO_TIFF",
                                  "bandIds": ["dnbr", "burn_mask"], "grid": grid})


def decode(tiff, grid):
    h, w, tr = frame(grid)
    with MemoryFile(tiff) as mem, mem.open() as ds:
        if ((ds.height, ds.width, ds.count) != (h, w, 2)
                or ds.crs is None or ds.crs.to_epsg() != 3763 or ds.transform != tr):
            raise ValueError("Returned GEE image does not match the requested grid")
        if any(name is not None for name in ds.descriptions) and tuple(ds.descriptions) != ("dnbr", "burn_mask"):
            raise ValueError("Unexpected band descriptions")
        raw, mask = ds.read()
    good = np.isfinite(raw) & (raw != FLOAT_NODATA)
    if np.any(~np.isfinite(raw)) or np.any((raw[good] < -2.0) | (raw[good] > 2.0)):
        raise ValueError("Invalid dNBR value/code")
    if not np.all(np.isin(mask, [0, 1, FLOAT_NODATA])) or not np.array_equal(good, mask != FLOAT_NODATA):
        raise ValueError("Unexpected or asymmetric NoData")
    if not np.array_equal(mask[good] == 1, raw[good] > np.float32(THRESHOLD)):
        raise ValueError("Inconsistent detection threshold in GeoTIFF bands")
    return raw.astype("float32"), np.where(good, mask, MASK_NODATA).astype("uint8")


def write_tiff(path, array, tr, nodata, name, tags):
    with rasterio.open(path, "w", driver="GTiff", width=array.shape[1], height=array.shape[0],
                       count=1, dtype=array.dtype, crs=CRS, transform=tr,
                       compress="deflate", nodata=nodata) as ds:
        ds.write(array, 1)
        ds.set_band_description(1, name)
        ds.update_tags(**tags)


def class_areas(vals, classes):
    rows = []
    for (name, lo, hi, color) in classes:
        match = np.ones(vals.size, dtype=bool)
        if lo is not None:
            match &= vals >= np.float32(lo)
        if hi is not None:
            match &= vals < np.float32(hi)
        rows.append({"name": name, "min_inclusive": lo, "max_exclusive": hi,
                     "pixels": int(match.sum()), "area_ha": float(match.sum()) * PIXEL**2/10000,
                     "color": color})
    return rows


def vectors(mask, dnbr, tr, dates, classes):
    h, w = mask.shape
    projected = []
    for poly, _ in shapes(mask, mask=mask == 1, connectivity=4, transform=tr):
        if len(projected) >= 5000:
            raise ValueError("More than 5000 candidate shapes; narrow the pilot grid")
        projected.append((poly, 1))
    rt = rasterize(projected, out_shape=mask.shape, transform=tr, fill=0, dtype="uint8") if projected else np.zeros(mask.shape, dtype="uint8")
    if not np.array_equal(rt == 1, mask == 1):
        raise ValueError("Raster/vector round trip differs")
    output = {"type": "FeatureCollection", "features": []}
    counted = 0
    for polygon, _ in projected:
        # Rasterize polygon and sample inside its own small grid window.
        coords = [xy for ring in polygon["coordinates"] for xy in ring]
        px = [(~tr) @ tuple(xy) for xy in coords]
        c0, r0 = max(0, math.floor(min(x[0] for x in px))), max(0, math.floor(min(x[1] for x in px)))
        c1, r1 = min(w, math.ceil(max(x[0] for x in px))), min(h, math.ceil(max(x[1] for x in px)))
        geom_mask = geometry_mask([polygon], (r1-r0, c1-c0), tr @ Affine.translation(c0, r0), invert=True)
        if not np.all(mask[r0:r1, c0:c1][geom_mask] == 1):
            raise ValueError("Polygon contains a NoData or non-detection pixel")
        vals = dnbr[r0:r1, c0:c1][geom_mask]
        if not vals.size:
            raise ValueError("Vector has no source cells")
        counted += vals.size
        by_class = class_areas(vals, classes)
        if sum(item["pixels"] for item in by_class) != vals.size:
            raise ValueError("Severity class accounting differs from source pixels")
        ident = hashlib.sha256(json.dumps([dates, polygon], sort_keys=True).encode()).hexdigest()[:24]
        output["features"].append({"type": "Feature", "id": ident,
           "geometry": transform_geom(CRS, "EPSG:4326", polygon),
           "properties": {"event_id": ident, "candidate_perimeter": True, **dates,
             "pixels": int(vals.size), "area_ha": float(vals.size) * PIXEL**2/10000,
             "dnbr_mean": float(vals.mean(dtype="float64")), "dnbr_min": float(vals.min()),
             "dnbr_max": float(vals.max()), "classes": by_class,
             "scope": "spectral candidates intersecting the requested pilot grid; may be clipped"}})
    if counted != int((mask == 1).sum()):
        raise ValueError("Detected areas do not reconcile")
    return output


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def export_pilot(output, bounds, dates, counts, compute, *, classes):
    output = Path(output)
    if output.exists():
        raise FileExistsError("Use a new per-run pilot directory; will not overwrite")
    grid = pixel_grid(bounds)
    h, w, tr = frame(grid)
    status = "no_post_images" if not counts["post_image_count"] else "no_pre_images" if not counts["pre_image_count"] else None
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".raster-pilot-", dir=output.parent) as temp:
        stage = Path(temp)/"bundle"
        stage.mkdir()
        if status:
            dnbr, mask = np.full((h, w), FLOAT_NODATA, dtype="float32"), np.full((h, w), MASK_NODATA, dtype="uint8")
        else:
            dnbr, mask = decode(compute(grid), grid)
        n_total = int(mask.size)
        n_valid = int((mask != MASK_NODATA).sum())
        detected = int((mask == 1).sum())
        if not status:
            status = ("insufficient_clear_pixels" if not n_valid else
                      "detected_full_coverage" if detected and n_valid == n_total else
                      "detected_partial_coverage" if detected else
                      "no_detection_full_coverage" if n_valid == n_total else
                      "no_detection_partial_coverage")
        # Extremely fragmented scenes are not silently partially vectorized.
        if detected > 100_000:
            raise ValueError("Detection pixel safety limit exceeded; choose a smaller pilot grid")
        vector = vectors(mask, dnbr, tr, dates, classes)
        tags = {**dates, "source": "COPERNICUS/S2_SR_HARMONIZED", "threshold_dnbr": str(THRESHOLD)}
        write_tiff(stage/"detections.tif", mask, tr, MASK_NODATA, "burn_mask", tags)
        write_tiff(stage/"severity_dnbr.tif", dnbr, tr, FLOAT_NODATA, "dNBR", tags)
        dump(stage/"detections.geojson", vector)
        manifest = {"status": status, **dates, **counts, "scope":"pilot grid only",
          "source":"COPERNICUS/S2_SR_HARMONIZED", "grid": grid, "extent_epsg3763": bounds,
          "threshold_dnbr_strict_gt": THRESHOLD, "connectivity": 4,
          "mask_codes":{"0":"observed, below or equal threshold","1":"observed, above threshold","255":"no data"},
          "dnbr_nodata": FLOAT_NODATA, "pixels":{"total": n_total,"valid": n_valid,"detected": detected,
               "nodata": n_total-n_valid}, "valid_fraction": n_valid/n_total,
          "candidate_polygon_count": len(vector["features"]),
          "severity_method":"NBR_pre minus NBR_post; exploratory spectral severity without field validation",
          "products": {f.name: {"bytes": f.stat().st_size,"sha256":hashlib.sha256(f.read_bytes()).hexdigest()}
                       for f in sorted(stage.iterdir())}}
        dump(stage/"manifest.json", manifest)
        os.rename(stage, output)
    return manifest
