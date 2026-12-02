from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from forest.products import export_products, scheduled_shards
from forest.merge_batches import merge


def event(key='00000001', **extra):
    return {'id': key, 'status': 'queued', 'active': True,
            'feature': {'geometry': {'type': 'Polygon', 'coordinates': [[[0,0],[1,0],[1,1],[0,0]]]},
                        'properties': {'burn_date': '2026-01-01'}}, **extra}


class ProductTests(unittest.TestCase):
    def test_empty_valid_observation_is_success_with_two_empty_downloads(self):
        with tempfile.TemporaryDirectory() as d:
            report = export_products({}, d, {'status': 'no_polygons'})
            self.assertEqual(report['status'], 'no_areas')
            for name in ('perimeters.geojson', 'severity.geojson'):
                self.assertEqual(json.loads((Path(d)/name).read_text())['features'], [])
            self.assertEqual(scheduled_shards({}, date(2026,12,2), 'v1', 8), [])

    def test_missing_source_is_not_reported_as_no_areas(self):
        with tempfile.TemporaryDirectory() as d:
            report = export_products({}, d, {'status': 'no_source_images'})
            self.assertEqual(report['status'], 'source_unavailable')

    def test_pending_geometry_is_downloadable_without_invented_severity(self):
        with tempfile.TemporaryDirectory() as d:
            events = {'a': event(), 'b': event('00000002', status='partial',
                      classes=[{'name':'Alta', 'area_ha':1}], valid_fraction=.6)}
            report = export_products(events, d, {'status':'processed'})
            self.assertEqual(report['perimeters']['count'], 2)
            self.assertEqual(report['severity']['count'], 1)
            self.assertEqual(report['severity']['pending'], 1)
            rows = json.loads((Path(d)/'severity.geojson').read_text())['features']
            self.assertEqual(rows[0]['properties']['valid_fraction'], .6)
            self.assertEqual(rows[0]['properties']['severity_status'], 'partial')

    def test_finalized_and_superseded_events_do_not_launch_batches(self):
        events = {'old': event(status='processed', method='v1'),
                  'inactive': event('00000002', active=False),
                  'new': event('00000007')}
        self.assertEqual(scheduled_shards(events, date(2026,12,2), 'v1', 8), [7])

    def test_empty_plan_does_not_require_eight_missing_batches(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); base = root/'in/forest-base';base.mkdir(parents=True)
            (base/'events.json').write_text('{}')
            (base/'forest-status.json').write_text(json.dumps({'status':'processed',
                'scheduled_shards':[], 'discovery':{'status':'no_polygons'}}))
            merge(root/'in',root/'out')
            report=json.loads((root/'out/forest-status.json').read_text())
            self.assertEqual(report['status'],'processed')
            self.assertEqual(report['services']['status'],'no_areas')
            self.assertEqual(report['errors'],[])

    def test_real_authentication_failure_cannot_become_success(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);base=root/'in/forest-base';base.mkdir(parents=True)
            (base/'events.json').write_text('{}')
            (base/'forest-status.json').write_text(json.dumps({
                'status':'authentication_failed','scheduled_shards':[]}))
            merge(root/'in',root/'out')
            report=json.loads((root/'out/forest-status.json').read_text())
            self.assertEqual(report['status'],'partial_failure')
            self.assertIn('base:authentication_failed',report['errors'])
