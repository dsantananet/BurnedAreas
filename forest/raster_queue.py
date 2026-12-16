"""Plan tile products from one immutable daily artifact; replay one bounded page."""
import argparse
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
import sys

from rasterio.warp import transform_bounds
from forest import detection_raster as raster
from forest.daily_detection_inputs import ROI, dnbr, source_collection

TILE = 256*raster.PIXEL
PAGE = 4
HARD_BYTES = 100*1024**2
MAX_SOURCE = 128*1024**2
MAX_QUEUE = 4096
WINDOWS = ("pre_start","pre_end_exclusive","post_start","post_end_exclusive")
COUNTS = ("pre_image_count","post_image_count")
FILES = {"detections.geojson","detections.tif","severity_dnbr.tif"}


def load(path, max_size=MAX_SOURCE):
    if path.is_symlink() or not path.is_file() or path.stat().st_size>max_size:
        raise ValueError("Artifact missing, indirect or too large")
    buf=path.read_bytes()
    return json.loads(buf), hashlib.sha256(buf).hexdigest()


def write(path, value):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+"\n", encoding="utf-8")
    tmp.replace(path)


def component_boxes(geometry):
    coordinates=geometry.get("coordinates")
    kind=geometry.get("type")
    if kind not in {"Polygon","MultiPolygon"} or not isinstance(coordinates,list) or not coordinates:
        raise ValueError("Invalid candidate geometry")
    polygons=[coordinates] if kind=="Polygon" else coordinates
    count=0
    for polygon in polygons:
        if not polygon:
            raise ValueError("Empty candidate polygon")
        xmin=ymin=float("inf")
        xmax=ymax=-float("inf")
        for ring in polygon:
            if len(ring)<4 or ring[0]!=ring[-1]:
                raise ValueError("Invalid candidate ring")
            for point in ring:
                x,y=point
                if any(type(v) not in (int,float) or not math.isfinite(v) for v in (x,y)):
                    raise ValueError("Non-finite candidate point")
                if not (ROI[0]-.01 <= x <= ROI[2]+.01 and ROI[1]-.01 <= y <= ROI[3]+.01):
                    raise ValueError("Point outside legacy domain")
                xmin,xmax=min(xmin,x),max(xmax,x)
                ymin,ymax=min(ymin,y),max(ymax,y)
                count+=1
                if count>2_000_000:
                    raise ValueError("Geometry too large; no partial plan")
        if xmin>=xmax or ymin>=ymax:
            raise ValueError("Degenerate candidate")
        yield transform_bounds("EPSG:4326",raster.CRS,xmin,ymin,xmax,ymax,densify_pts=21)


def plan(input_dir, run_id):
    root=Path(input_dir)
    if not re.fullmatch(r"[1-9]\d{0,19}",str(run_id)):
        raise ValueError("Invalid source workflow ID")
    report,rsha=load(root/"run_status.json",256*1024)
    status=report["status"]
    if status not in {"processed","no_polygons","no_pre_images","no_post_images"}:
        raise ValueError("Incomplete legacy workflow")
    dates={k:report[k] for k in WINDOWS}
    if not all(re.fullmatch(r"\d{4}-\d\d-\d\d",v) for v in dates.values()):
        raise ValueError("Invalid date format")
    a,b,c,d=map(date.fromisoformat, dates.values())
    if not (a<b==c<d and (b-a).days==10 and (d-c).days in {1,5}):
        raise ValueError("Replay windows must match legacy date policy")
    if report["threshold_dnbr"]!=raster.THRESHOLD or report["scale_m"]!=raster.PIXEL:
        raise ValueError("Legacy source threshold or scale changed")
    name="Perimetros_Ardidos_"+d.strftime("%Y_%m_%d")+".geojson"
    if report["geojson"]!=name:
        raise ValueError("Unexpected filename")
    data,gsha=load(root/name)
    fs=data["features"]
    if (data["type"]!="FeatureCollection" or not isinstance(fs,list) or
        len(fs)!=report["feature_count"] or (status=="processed")!=bool(fs)):
        raise ValueError("Invalid source feature inventory")
    counts={k:report[k] for k in COUNTS}
    if any(type(v) is not int or v<0 for v in counts.values()) or (fs and not all(counts.values())):
        raise ValueError("Invalid source scene counts")
    ids=set()
    for f in fs:
        props=f["properties"]
        if (f["type"]!="Feature" or props["candidate_perimeter"] is not True or
                any(props.get(k)!=v for k,v in dates.items())):
            raise ValueError("Unexpected candidate provenance")
        for a,b,c,d in component_boxes(f["geometry"]):
            pad=raster.PIXEL
            ids.update((x,y) for x in range(math.floor((a-pad)/TILE),math.ceil((c+pad)/TILE))
                       for y in range(math.floor((b-pad)/TILE),math.ceil((d+pad)/TILE)))
        if len(ids)>MAX_QUEUE:
            raise ValueError("Too many tiles; refusing to emit an incomplete plan")
    tiles=[]
    for x,y in sorted(ids):
        box=[x*TILE,y*TILE,(x+1)*TILE,(y+1)*TILE]
        raster.pixel_grid(box)
        tiles.append({"tile_id":f"x{x:+03d}_y{y:+03d}","extent_epsg3763":box})
    work={"schema":1,"source_run_id":str(run_id),"source_algorithm":"Sentinel-2 SR QA60 / dNBR",
          "source_status":status,"source_geojson_sha256":gsha,"source_report_sha256":rsha,
          "source_feature_count":len(fs),"source_coverage_assessed":False,
          "selection":"union of outward-rounded multipart feature bounds (+20m), not national coverage",
          "source_scene_identity":"replay of same collection/windows; legacy scenes not individually pinned",
          "dates":dates,"counts":counts,"max_tiles_per_page":PAGE,"tiles":tiles}
    work["plan_sha256"]=hashlib.sha256(json.dumps(work,sort_keys=True,allow_nan=False).encode()).hexdigest()
    return work


def check_bundle(folder,row,work):
    m,_=load(folder/"manifest.json",256*1024)
    if (set(m["products"])!=FILES or m["extent_epsg3763"]!=row["extent_epsg3763"] or
            any(m[k]!=v for k,v in {**work["dates"],**work["counts"]}.items())):
        raise ValueError("Bundle does not match planned tile")
    for name,r in m["products"].items():
        p=folder/name
        if p.is_symlink() or p.stat().st_size!=r["bytes"] or p.stat().st_size>HARD_BYTES:
            raise ValueError("Raster size mismatch")
        if hashlib.sha256(p.read_bytes()).hexdigest()!=r["sha256"]:
            raise ValueError("Raster checksum mismatch")
    return m


def out_size(root):
    return sum(i.stat().st_size for i in root.rglob("*") if i.is_file())


def run_page(work,output,index,make):
    if type(index) is not int or not 0<=index<max(1,(len(work["tiles"])+PAGE-1)//PAGE):
        raise ValueError("Invalid requested page")
    root=Path(output)
    root.mkdir(exist_ok=True,parents=True)
    old=root/"plan.json"
    if old.exists() and load(old)[0]["plan_sha256"]!=work["plan_sha256"]:
        raise ValueError("Do not reuse an output folder across source plans")
    write(old,work)
    b=index*PAGE
    all_tiles=work["tiles"]
    wave=all_tiles[b:b+PAGE]
    results=[]
    compute=classes=None
    preflight_error=None
    for row in wave:
        name=row["tile_id"]
        path=root/name
        try:
            if path.exists():
                m=check_bundle(path,row,work)
                state="verified_existing"
            else:
                if out_size(root)>=HARD_BYTES:
                    raise ValueError("Storage cap reached")
                if preflight_error:
                    results.append({"tile_id":name,"state":"preflight_failed","error":preflight_error})
                    continue
                if compute is None:
                    try:
                        compute,classes=make(work)
                    except Exception as e:
                        preflight_error=type(e).__name__
                        results.append({"tile_id":name,"state":"preflight_failed","error":preflight_error})
                        continue
                raster.export_pilot(path,row["extent_epsg3763"],work["dates"],work["counts"],compute,classes=classes)
                m=check_bundle(path,row,work)
                state="complete"
            results.append({"tile_id":name,"state":state,"coverage_status":m["status"]})
        except Exception as e:
            results.append({"tile_id":name,"state":"retry_or_review","error":type(e).__name__})
    pages=(len(all_tiles)+PAGE-1)//PAGE
    ok=all(r["state"] in {"complete","verified_existing"} for r in results) and out_size(root)<=HARD_BYTES
    report={"state": ("empty_source_candidate_queue_coverage_unknown" if not all_tiles else
                      "retry_same_batch" if not ok else "one_batch_complete" if pages>1 else
                      "all_planned_tiles_complete"),
            "source_run_id":work["source_run_id"],"plan_sha256":work["plan_sha256"],"batch_index":index,
            "page_count":pages,"total_planned_tiles":len(all_tiles),"selected_tile_count":len(wave),
            "unselected_tile_count":len(all_tiles)-len(wave),
            "other_batch_indices":[i for i in range(pages) if i!=index],"results":results,
            "authorizes_storage":ok,"estimated_output_bytes":out_size(root),"storage_budget_bytes":HARD_BYTES}
    write(root/"batch.json",report)
    return report


def earth_engine(work):
    from forest.pipeline import CLASSES, authenticate
    ee=authenticate()
    roi=ee.Geometry.Rectangle(ROI)
    base=source_collection(ee,roi)
    w=work["dates"]
    pre=base.filterDate(w["pre_start"],w["pre_end_exclusive"])
    post=base.filterDate(w["post_start"],w["post_end_exclusive"])
    counts=ee.Dictionary({"pre_image_count":pre.size(),"post_image_count":post.size()}).getInfo()
    if counts!=work["counts"]:
        raise SourceCountsChanged("Replayed scene counts differ from source artifact")
    image=dnbr(pre,post)
    return lambda grid: raster.request_raster(ee,image,roi,grid),CLASSES


class SourceCountsChanged(ValueError):
    pass


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-run-id",required=True)
    parser.add_argument("--daily-artifact",required=True)
    parser.add_argument("--output",required=True)
    parser.add_argument("--batch-index",type=int,default=0)
    parser.add_argument("--plan-only",action="store_true")
    args=parser.parse_args()
    try:
        p=plan(args.daily_artifact,args.source_run_id)
        if args.plan_only:
            out=Path(args.output)
            out.mkdir(exist_ok=True,parents=True)
            write(out/"plan.json",p)
            return 0
        r=run_page(p,args.output,args.batch_index,earth_engine)
        print(f"Raster queue: {r['state']}; selected={r['selected_tile_count']} of {r['total_planned_tiles']}")
        return 0 if r["authorizes_storage"] else 2
    except Exception as e:
        print(f"Stage stopped: {type(e).__name__}",file=sys.stderr)
        return 2


if __name__=="__main__":
    sys.exit(main())
