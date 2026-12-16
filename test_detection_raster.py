import hashlib
import json
import tempfile
import unittest
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import rasterio
from rasterio.io import MemoryFile
from rasterio.transform import Affine
from forest import detection_raster as p

TEST_CLASSES = [
    ('Aumento de verdura', None, -0.1, '#259b80'),
    ('Sem alteração / não ardido', -0.1, 0.1, '#c9d5c7'),
    ('Baixa', 0.1, 0.27, '#eddc80'),
    ('Moderada-baixa', 0.27, 0.44, '#e6aa58'),
    ('Moderada-alta', 0.44, 0.66, '#d96e39'),
    ('Alta', 0.66, None, '#9f3544'),
]



def export(*args):
    return p.export_pilot(*args, classes=TEST_CLASSES)

BOUNDS = [0, 0, 100, 100]
DATES = {"pre_start": "2022-07-26", "pre_end_exclusive": "2022-08-05",
         "post_start": "2022-08-05", "post_end_exclusive": "2022-08-06"}
COUNTS = {"pre_image_count": 9, "post_image_count": 3}


def fixture(grid, mode="normal"):
    h, w, tr = p.frame(grid)
    a = np.zeros((h, w), dtype="float32")
    if mode in ("normal", "badmask", "badnodata"):
        a[0, 0], a[1, 1], a[2, 1], a[3, 0], a[4, 4], a[0, 4] = .66, .5, .4, .27, p.FLOAT_NODATA, -.10
    if mode == "noclear":
        a[:] = p.FLOAT_NODATA
    if mode == "partialnone":
        a[4, 4] = p.FLOAT_NODATA
    b = np.where(a != p.FLOAT_NODATA, a > np.float32(p.THRESHOLD), p.FLOAT_NODATA).astype("float32")
    if mode == "badmask":
        b[0, 0] = 0
    if mode == "badnodata":
        b[4, 4] = 0
    if mode == "badgrid":
        tr = tr @ Affine.translation(1, 0)
    with MemoryFile() as f:
        with f.open(driver="GTiff", width=w, height=h, count=2,
                    dtype="float32", crs=p.CRS, transform=tr) as ds:
            ds.write(a, 1)
            ds.write(b, 2)
            ds.set_band_description(1, "dnbr")
            ds.set_band_description(2, "burn_mask")
        return f.read()


class PilotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.out = Path(self.temp.name) / "pilot"
        self.addCleanup(self.temp.cleanup)

    def test_roundtrip(self):
        m = export(self.out, BOUNDS, DATES, COUNTS, fixture)
        self.assertEqual(m["status"], "detected_partial_coverage")
        self.assertEqual(m["pixels"], {"total": 25, "valid": 24, "detected": 3, "nodata": 1})
        self.assertEqual(m["candidate_polygon_count"], 2)  # diagonal cells not connected
        with rasterio.open(self.out/"detections.tif") as d, rasterio.open(self.out/"severity_dnbr.tif") as s:
            self.assertEqual(d.crs.to_epsg(), 3763)
            self.assertEqual(d.transform, s.transform)
            self.assertEqual(d.nodata, 255)
            self.assertEqual(s.nodata, -9999)
            self.assertEqual(d.read(1)[3, 0], 0)  # strict 0.27 cutoff
            self.assertEqual(d.read(1)[4, 4], 255)
        v = json.loads((self.out/"detections.geojson").read_text())
        self.assertEqual(len(v["features"]), 2)
        self.assertAlmostEqual(sum(f["properties"]["area_ha"] for f in v["features"]), .12)
        self.assertEqual(sum(sum(i["pixels"] for i in f["properties"]["classes"]) for f in v["features"]), 3)
        for name, info in m["products"].items():
            b = (self.out/name).read_bytes()
            self.assertEqual(info, {"sha256":hashlib.sha256(b).hexdigest(),"bytes":len(b)})
        self.assertEqual(json.loads((self.out/"manifest.json").read_text()), m)

    def test_coverage_states(self):
        for mode, status in [("noclear","insufficient_clear_pixels"),("partialnone","no_detection_partial_coverage"),("zeros","no_detection_full_coverage")]:
            with self.subTest(mode=mode):
                m = export(self.out.with_name(mode), BOUNDS, DATES, COUNTS, lambda g: fixture(g, mode))
                self.assertEqual(m["status"], status)
                self.assertEqual(m["candidate_polygon_count"], 0)

    def test_no_images_no_remote_request(self):
        for counts, status in [({"pre_image_count": 0, "post_image_count": 0},"no_post_images"),
                               ({"pre_image_count": 0, "post_image_count": 1},"no_pre_images")]:
            compute = Mock(side_effect=RuntimeError("should not run"))
            m = export(self.out.with_name(status), BOUNDS, DATES, counts, compute)
            compute.assert_not_called()
            self.assertEqual(m["status"], status)
            self.assertEqual(m["valid_fraction"], 0.0)

    def test_fail_closed_and_preserve_existing(self):
        for mode in ("badgrid", "badmask", "badnodata"):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    export(self.out, BOUNDS, DATES, COUNTS, lambda g: fixture(g, mode))
                self.assertFalse(self.out.exists())
        with self.assertRaises(RuntimeError):
            export(self.out, BOUNDS, DATES, COUNTS, Mock(side_effect=RuntimeError()))
        self.assertFalse(self.out.exists())
        m = export(self.out, BOUNDS, DATES, COUNTS, fixture)
        with self.assertRaises(FileExistsError):
            export(self.out, BOUNDS, DATES, COUNTS, fixture)
        self.assertEqual(json.loads((self.out/"manifest.json").read_text()), m)

    def test_validate_grid_and_budget(self):
        for bounds in ([0,0,31,40],[0,0,0,20],[0,0,30740,20],[0,0,20,30740],
                       [-200020,0,20,20],[0,0,True,40],[0,0,20,float("nan")]):
            with self.subTest(bounds=bounds):
                with self.assertRaises(ValueError):
                    p.pixel_grid(bounds)
        self.assertEqual(p.pixel_grid([0,0,30720,30720])["dimensions"], {"height":1536,"width":1536})

    def test_request_pins_rest_format(self):
        grid = p.pixel_grid(BOUNDS)
        image = Mock()
        ee = SimpleNamespace(Image=SimpleNamespace(constant=Mock()), data=SimpleNamespace(computePixels=Mock(return_value=b"TIFF")))
        self.assertEqual(p.request_raster(ee, image, Mock(), grid), b"TIFF")
        req = ee.data.computePixels.call_args.args[0]
        self.assertEqual(req["fileFormat"], "GEO_TIFF")
        self.assertEqual(req["grid"], grid)
        self.assertEqual(req["bandIds"], ["dnbr", "burn_mask"])

    def test_pilot_only_entrypoint_does_not_write_legacy_outputs(self):
        script = Path(__file__).with_name("detect_burnt_areas.py")
        root = Path(self.temp.name)
        cfg = root/"grid.json"
        cfg.write_text(json.dumps(BOUNDS))
        env = {"BURNED_RASTER_PILOT_ONLY":"1", "BURNED_RASTER_PILOT_CONFIG":str(cfg),
               "GEE_SERVICE_ACCOUNT_KEY":'{"client_email":"synthetic@example.invalid"}'}
        col = Mock()
        col.filterBounds.return_value = col
        col.map.return_value = col
        col.filterDate.return_value = col
        col.size.return_value.getInfo.return_value = 0
        fake = SimpleNamespace(Geometry=Mock(), ServiceAccountCredentials=Mock(), Initialize=Mock(),
                               ImageCollection=Mock(return_value=col))
        cwd = Path.cwd()
        try:
            os.chdir(root)
            with patch.dict(os.environ, env), patch.dict(sys.modules, {"ee": fake,
                    "forest.pipeline":SimpleNamespace(CLASSES=TEST_CLASSES)}):
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(result.exception.code, 0)
        finally:
            os.chdir(cwd)
        manifest, = (root/"raster_pilot").glob("*/manifest.json")
        self.assertEqual(json.loads(manifest.read_text())["status"], "no_post_images")
        self.assertFalse((root/"outputs").exists())


if __name__ == "__main__":
    unittest.main()
