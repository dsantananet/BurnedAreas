"""Regression checks for missing imagery and non-overlapping date windows."""
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'detect_burnt_areas.py'


class FakeEE:
    def __init__(self, counts, features=None):
        self.counts = iter(counts)
        self.dates = []
        self.features = features or []

    def filterDate(self, start, end):
        self.dates.append((start, end))
        return self

    def size(self):
        count = next(self.counts)
        return types.SimpleNamespace(getInfo=lambda: count)

    def getInfo(self):
        return {'type': 'FeatureCollection', 'features': self.features}

    def __getattr__(self, name):
        return lambda *args, **kwargs: self


class DetectionTests(unittest.TestCase):
    def run_case(self, counts, features=None):
        fake = FakeEE(counts, features)
        module = types.SimpleNamespace(
            ServiceAccountCredentials=lambda *a, **kw: None,
            Initialize=lambda *a: None,
            Geometry=types.SimpleNamespace(Rectangle=lambda *a: None),
            ImageCollection=lambda *a: fake,
            Image=types.SimpleNamespace(pixelArea=lambda: fake),
            Reducer=types.SimpleNamespace(mean=lambda: fake, minMax=lambda: fake, sum=lambda: fake),
        )
        with tempfile.TemporaryDirectory() as directory:
            previous = os.getcwd()
            try:
                os.chdir(directory)
                with patch.dict(sys.modules, {'ee': module}), patch.dict(
                    os.environ, {'GEE_SERVICE_ACCOUNT_KEY': '{"client_email":"test@example.invalid"}'}
                ):
                    runpy.run_path(str(SCRIPT))
                report = json.loads(Path('outputs/run_status.json').read_text())
                geojson = json.loads((Path('outputs') / report['geojson']).read_text())
                severity = json.loads((Path('outputs') / report['severity_geojson']).read_text())
                self.assertEqual(geojson['type'], 'FeatureCollection')
                self.assertEqual(len(severity['features']), len(geojson['features']))
                if severity['features']:
                    props = severity['features'][0]['properties']
                    self.assertEqual(props['dnbr_mean'], .51)
                    self.assertEqual(props['classes'][4]['area_ha'], 2)
                    self.assertNotIn('dnbr_mean', geojson['features'][0]['properties'])
                return report, fake.dates
            finally:
                os.chdir(previous)

    def test_no_post_images_is_explicit(self):
        report, _ = self.run_case([0, 0])
        self.assertEqual(report['status'], 'no_post_images')
        self.assertEqual(report['post_image_count'], 0)

    def test_missing_pre_images_does_not_select_absent_bands(self):
        report, _ = self.run_case([1, 0])
        self.assertEqual(report['status'], 'no_pre_images')

    def test_fallback_pre_window_ends_before_post_window(self):
        report, dates = self.run_case([0, 2, 3])
        self.assertEqual(report['status'], 'no_polygons')
        self.assertEqual(dates[2][1], dates[1][0])
        self.assertEqual(report['pre_end_exclusive'], report['post_start'])

    def test_detected_perimeter_and_severity_are_linked(self):
        report, _ = self.run_case([1, 2], [{'type': 'Feature',
            'geometry': {'type': 'Polygon', 'coordinates': [[[0,0],[1,0],[1,1],[0,0]]]},
            'properties': {'burned': 1, 'mean': .51, 'min': .4, 'max': .6,
                           'area_ha': 2, 'valid_ha': 2, 'class_4_ha': 2}}])
        self.assertEqual(report['status'], 'processed')
        self.assertEqual(report['severity_feature_count'], 1)


if __name__ == '__main__':
    unittest.main()
