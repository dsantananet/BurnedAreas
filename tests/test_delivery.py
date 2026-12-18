import json,tempfile,unittest
from pathlib import Path
from forest.delivery import validate

class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.status={'status':'processed','feature_count':1,'severity_feature_count':1,'geojson':'perimeters.geojson','severity_geojson':'severity.geojson','generated_at':'2026-12-18T09:00:00Z','pre_start':'2026-12-07','pre_end_exclusive':'2026-12-17','post_start':'2026-12-17','post_end_exclusive':'2026-12-18'}
        self.feature={'type':'Feature','id':'event-a','properties':{'event_id':'event-a'},'geometry':{'type':'Polygon','coordinates':[[[0,0],[1,0],[1,1],[0,0]]]}}
        self.write(self.status,[self.feature],[self.feature])
    def tearDown(self):self.tmp.cleanup()
    def write(self,status,a,b):
        (self.root/'run_status.json').write_text(json.dumps(status))
        for name,features in [('perimeters.geojson',a),('severity.geojson',b)]:
            (self.root/name).write_text(json.dumps({'type':'FeatureCollection','features':features}))
    def test_paired_results_have_verified_transport_without_drive(self):
        result=validate(self.root,'123');self.assertEqual(len(result['products']),3);self.assertFalse(result['drive_delivery_required'])
    def test_partial_or_mismatched_results_rejected(self):
        self.write(self.status,[self.feature],[])
        with self.assertRaises(ValueError):validate(self.root)
    def test_missing_images_stay_distinct_from_no_polygons(self):
        status={**self.status,'status':'no_post_images','feature_count':0,'severity_feature_count':0};self.write(status,[],[])
        self.assertEqual(validate(self.root)['scientific_status'],'no_post_images')
    def test_duplicate_ids_rejected(self):
        status={**self.status,'feature_count':2,'severity_feature_count':2};self.write(status,[self.feature]*2,[self.feature]*2)
        with self.assertRaises(ValueError):validate(self.root)
    def test_equal_counts_do_not_hide_different_event_sets(self):
        other={**self.feature,'id':'event-b','properties':{'event_id':'event-b'}}
        self.write(self.status,[self.feature],[other])
        with self.assertRaises(ValueError):validate(self.root)
    def test_invalid_coordinate_rejected_before_delivery(self):
        feature={**self.feature,'geometry':{'type':'Polygon','coordinates':[[[0,0],[181,0],[1,1],[0,0]]]}}
        self.write(self.status,[feature],[feature])
        with self.assertRaises(ValueError):validate(self.root)
