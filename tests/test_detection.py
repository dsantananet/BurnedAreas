"""Regression checks for missing imagery and non-overlapping date windows."""
from datetime import datetime, timezone
from contextlib import redirect_stdout
from io import StringIO
from copy import deepcopy
import hashlib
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
    def __init__(self, counts, features=None, *, fail_at=None, counted=None):
        self.counts = iter(counts)
        self.dates = []
        self.features = features or []
        self.fail_at = fail_at
        self.counted = counted
        self.offset = 0

    def limit(self, size, key, ascending):
        assert key == 'system:index' and ascending is True
        def retrieve():
            if self.offset == self.fail_at:
                raise RuntimeError('simulated page failure')
            return {'type': 'FeatureCollection', 'features': deepcopy(self.features[self.offset:self.offset + size])}
        return types.SimpleNamespace(getInfo=retrieve)

    def filter(self, comparison):
        key, last = comparison
        assert key == 'system:index'
        self.offset = next((i for i, f in enumerate(self.features) if f['id'] > last), len(self.features))
        return self

    def filterDate(self, start, end):
        self.dates.append((start, end))
        return self

    def size(self):
        count = next(self.counts, self.counted if self.counted is not None else len(self.features))
        return types.SimpleNamespace(getInfo=lambda: count)

    def getInfo(self):
        return {'type': 'FeatureCollection', 'features': self.features}

    def __getattr__(self, name):
        return lambda *args, **kwargs: self


class DetectionTests(unittest.TestCase):
    def run_case(self, counts, features=None, *, fail_at=None, expected_error=None, counted=None):
        fake = FakeEE(counts, features, fail_at=fail_at, counted=counted)
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2025, 8, 23, 3, 0, 0, tzinfo=timezone.utc)
        module = types.SimpleNamespace(
            ServiceAccountCredentials=lambda *a, **kw: None,
            Initialize=lambda *a: None,
            Filter=types.SimpleNamespace(gt=lambda key, last: (key, last)),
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
                ), patch('datetime.datetime', FrozenDatetime), redirect_stdout(StringIO()):
                    if expected_error:
                        output = Path('outputs')
                        output.mkdir()
                        files = ['Perimetros_Ardidos_2025_08_23.geojson', 'Severidade_Ardidos_2025_08_23.geojson',
                                 'run_status.json']
                        for marker in files:
                            (output / marker).write_bytes(b'previous-validated-release')
                        with self.assertRaisesRegex(RuntimeError, expected_error):
                            runpy.run_path(str(SCRIPT))
                        self.assertEqual(sorted(p.name for p in output.iterdir()), sorted(files))
                        self.assertTrue(all((output / name).read_bytes() == b'previous-validated-release'
                                            for name in files))
                        return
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
                for source, boundary, detail in zip(features or [], geojson['features'], severity['features']):
                    identity = {'geometry': source['geometry'], 'post_start': report['post_start'],
                                'post_end_exclusive': '2025-08-23'}
                    legacy = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
                    self.assertEqual(legacy, boundary['id'])
                    self.assertEqual(legacy, detail['id'])
                    self.assertEqual(source['geometry'], boundary['geometry'])
                    self.assertEqual(source['geometry'], detail['geometry'])
                    for src, dst in (('mean', 'dnbr_mean'), ('min', 'dnbr_min'), ('max', 'dnbr_max'),
                                     ('area_ha', 'area_ha'), ('valid_ha', 'valid_ha')):
                        self.assertEqual(source['properties'][src], detail['properties'][dst])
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
        self.assertEqual(report['feature_count'], 0)
        self.assertEqual(report['severity_feature_count'], 0)
        self.assertEqual(dates[2][1], dates[1][0])
        self.assertEqual(report['pre_end_exclusive'], report['post_start'])

    def test_detected_perimeter_and_severity_are_linked(self):
        report, _ = self.run_case([1, 2], [{'type': 'Feature', 'id': '000001',
            'geometry': {'type': 'Polygon', 'coordinates': [[[0,0],[1,0],[1,1],[0,0]]]},
            'properties': {'burned': 1, 'mean': .51, 'min': .4, 'max': .6,
                           'area_ha': 2, 'valid_ha': 2, 'class_4_ha': 2}}])
        self.assertEqual(report['status'], 'processed')
        self.assertEqual(report['severity_feature_count'], 1)


    @staticmethod
    def rows(count):
        return [{'type': 'Feature', 'id': f'{i:06}',
                 'geometry': {'type': 'Polygon',
                              'coordinates': [[[i / 10000, 0], [1, 0], [1, 1], [i / 10000, 0]]],
                              'geodesic': True},
                 'properties': {'burned': 1, 'mean': .51, 'min': .4, 'max': .6, 'area_ha': 2,
                                'valid_ha': 2, 'class_4_ha': 2}} for i in range(count)]

    def test_full_entrypoint_over_5000_keeps_legacy_outputs(self):
        report, _ = self.run_case([1, 2], self.rows(5001))
        self.assertEqual(report['feature_count'], 5001)

    def test_exact_page_size_has_no_extra_or_missing_rows(self):
        for count in (400, 800):
            with self.subTest(count=count):
                report, _ = self.run_case([1, 2], self.rows(count))
                self.assertEqual(report['feature_count'], count)

    def test_later_page_exception_retains_existing_release(self):
        self.run_case([1, 2], self.rows(801), fail_at=400, expected_error='simulated page failure')

    def test_missing_duplicate_unordered_and_skipped_ids_fail_closed(self):
        for invalid in (None, '000000', '000002'):
            with self.subTest(invalid=invalid):
                rows = self.rows(403)
                rows[1]['id'] = invalid
                self.run_case([1, 2], rows, expected_error='Missing, duplicate or out-of-order')
        self.run_case([1, 2], self.rows(405), counted=406, expected_error='does not match')


if __name__ == '__main__':
    unittest.main()
