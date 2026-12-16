import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
from forest import raster_queue as q
from forest import daily_detection_inputs as inputs
from test_detection_raster import DATES, TEST_CLASSES, fixture


def feature(x,y):
    ring=[[x,y],[x+.005,y],[x+.005,y+.005],[x,y+.005],[x,y]]
    return {"type":"Feature","geometry":{"type":"Polygon","coordinates":[ring]},
            "properties":{"candidate_perimeter":True,**DATES}}


def daily(root, rows, status=None):
    status=status or ("processed" if rows else "no_polygons")
    name="Perimetros_Ardidos_2022_08_06.geojson"
    (root/name).write_text(json.dumps({"type":"FeatureCollection","features": rows}))
    (root/"run_status.json").write_text(json.dumps({**DATES, "status":status,"threshold_dnbr":.27,
        "scale_m":20,"geojson":name,"feature_count":len(rows),"pre_image_count":3,
        "post_image_count":0 if status=="no_post_images" else 2}))


class TestQueue(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.src=self.root/"source"
        self.src.mkdir()

    def test_planner_stability_and_dedup(self):
        f=feature(-7.835,40.23)
        daily(self.src,[f,f])
        a=q.plan(self.src,"123")
        self.assertEqual(a,q.plan(self.src,"123"))
        self.assertEqual(a["source_feature_count"],2)
        self.assertGreater(len(a["tiles"]),0)
        self.assertEqual(len(a["tiles"]),len({r["tile_id"] for r in a["tiles"]}))
        for t in a["tiles"]:
            g=q.raster.pixel_grid(t["extent_epsg3763"])
            self.assertEqual(g["dimensions"],{"width":256,"height":256})

    def test_empty_preserves_unknown_coverage(self):
        for st in ("no_polygons","no_post_images"):
            daily(self.src,[],st)
            p=q.plan(self.src,"123")
            self.assertEqual(p["source_status"],st)
            m=Mock(side_effect=RuntimeError("should not authenticate"))
            r=q.run_page(p,self.root/st,0,m)
            self.assertEqual(r["state"],"empty_source_candidate_queue_coverage_unknown")
            m.assert_not_called()

    def test_bad_provenance(self):
        f=feature(-7.835,40.23)
        f["properties"]["post_start"]="2022-08-03"
        daily(self.src,[f])
        with self.assertRaises(ValueError):
            q.plan(self.src,"123")

    def test_oversized_plan_is_entirely_rejected(self):
        daily(self.src,[feature(-7.84,40.23)])
        with patch.object(q,"MAX_QUEUE",0),self.assertRaises(ValueError):
            q.plan(self.src,"123")

    def test_retry_uses_verified_existing_and_wrong_plan_fails_closed(self):
        daily(self.src,[feature(-7.835,40.23)])
        p=q.plan(self.src,"123")
        target=self.root/"out"
        auth=Mock(return_value=(fixture,TEST_CLASSES))
        r=q.run_page(p,target,0,auth)
        self.assertTrue(r["authorizes_storage"])
        self.assertIn("complete",[j["state"] for j in r["results"]])
        auth=Mock(side_effect=RuntimeError("no second call"))
        r=q.run_page(p,target,0,auth)
        auth.assert_not_called()
        self.assertTrue(all(j["state"]=="verified_existing" for j in r["results"]))
        path=target/p["tiles"][0]["tile_id"]/"detections.tif"
        path.write_bytes(b"corrupt")
        r=q.run_page(p,target,0,auth)
        self.assertEqual(r["state"],"retry_same_batch")
        self.assertFalse(r["authorizes_storage"])
        self.assertEqual(path.read_bytes(),b"corrupt")
        with self.assertRaises(ValueError):
            q.run_page(q.plan(self.src,"124"),target,0,auth)

    def test_unselected_and_failed_tiles_visible(self):
        rows=[feature(-8.1+i*.12,40.0) for i in range(7)]
        daily(self.src,rows)
        p=q.plan(self.src,"123")
        auth=Mock(side_effect=q.SourceCountsChanged("private diagnostic detail"))
        r=q.run_page(p,self.root/"retry",0,auth)
        self.assertGreater(r["total_planned_tiles"],4)
        self.assertEqual(r["selected_tile_count"],4)
        self.assertGreater(r["unselected_tile_count"],0)
        self.assertTrue(all(j["state"]=="preflight_failed" for j in r["results"]))
        self.assertTrue(r["other_batch_indices"])
        self.assertNotIn("private diagnostic detail",str(r))
        self.assertFalse(r["authorizes_storage"])
        auth.assert_called_once()

    def test_source_is_unmasked_before_dates_and_dnbr_uses_filtered_inputs(self):
        ee=Mock()
        raw=inputs.source_collection(ee,"ROI")
        ee.ImageCollection.return_value.filterBounds.assert_called_once_with("ROI")
        raw.map.assert_not_called()
        pre,post=Mock(),Mock()
        inputs.dnbr(pre,post)
        pre.map.assert_called_once_with(inputs.clear)
        post.map.assert_called_once_with(inputs.clear)
        image=Mock()
        inputs.clear(image)
        image.updateMask.return_value.divide.return_value.copyProperties.assert_called_once_with(image,["system:time_start"])


if __name__=="__main__":
    unittest.main()
