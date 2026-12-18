"""Validate daily transport independently of optional Drive delivery."""
import hashlib,json,math,os
from pathlib import Path
from datetime import datetime

def load(path):
    def reject(value):raise ValueError('Non-finite JSON value')
    return json.loads(path.read_text(encoding='utf-8'),parse_constant=reject)

def validate(root,run_id=None):
    root=Path(root);status=load(root/'run_status.json')
    datetime.fromisoformat(status['generated_at'])
    if status.get('status') not in ('processed','no_polygons','no_post_images','no_pre_images'):
        raise ValueError('Unknown scientific status')
    products=[];identities=[]
    for key,count_key in [('geojson','feature_count'),('severity_geojson','severity_feature_count')]:
        name=status[key]
        if Path(name).name!=name or not name.endswith('.geojson'):raise ValueError('Unsafe product path')
        path=root/name;data=load(path)
        if data.get('type')!='FeatureCollection' or not isinstance(data.get('features'),list):raise ValueError('Invalid feature collection')
        if type(status.get(count_key)) is not int or len(data['features'])!=status[count_key]:raise ValueError('Product count mismatch')
        ids=[]
        for feature in data['features']:
            geometry=feature.get('geometry') or {}
            if feature.get('type')!='Feature' or geometry.get('type') not in ('Polygon','MultiPolygon'):raise ValueError('Invalid perimeter geometry')
            polygons=[geometry.get('coordinates')] if geometry['type']=='Polygon' else geometry.get('coordinates')
            if not isinstance(polygons,list) or not polygons:raise ValueError('Missing polygon coordinates')
            for polygon in polygons:
                if not isinstance(polygon,list) or not polygon:raise ValueError('Missing polygon ring')
                for ring in polygon:
                    if not isinstance(ring,list) or len(ring)<4 or ring[0]!=ring[-1]:raise ValueError('Open or short polygon ring')
                    for point in ring:
                        if not isinstance(point,list) or len(point)<2 or any(type(v) not in (int,float) or not math.isfinite(v) for v in point) or abs(point[0])>180 or abs(point[1])>90:raise ValueError('Invalid WGS84 coordinate')
            identity=feature.get('id');properties=feature.get('properties')
            if not isinstance(identity,str) or not identity or not isinstance(properties,dict) or properties.get('event_id')!=identity:raise ValueError('Invalid event identity')
            ids.append(identity)
        if len(set(ids))!=len(ids):raise ValueError('Duplicate event identity')
        identities.append(set(ids));products.append({'name':name,'bytes':path.stat().st_size,'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'count':len(ids)})
    if identities[0]!=identities[1]:raise ValueError('Vector and severity identities differ')
    if (status['status']=='processed') != bool(identities[0]):raise ValueError('Scientific status and counts disagree')
    dates=[datetime.fromisoformat(status[k]) for k in ('pre_start','pre_end_exclusive','post_start','post_end_exclusive')]
    if not dates[0]<dates[1]==dates[2]<dates[3]:raise ValueError('Invalid acquisition windows')
    source=root/'run_status.json';products.append({'name':source.name,'bytes':source.stat().st_size,'sha256':hashlib.sha256(source.read_bytes()).hexdigest()})
    report={'schema':'ignispyro-daily-delivery/1','source_run_id':run_id,'generated_at':status['generated_at'],'scientific_status':status['status'],'products':products,'drive_delivery_required':False}
    (root/'delivery_manifest.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
    return report

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('directory',type=Path);args=parser.parse_args()
    result=validate(args.directory,os.environ.get('GITHUB_RUN_ID'))
    print(json.dumps({'status':result['scientific_status'],'validated_products':len(result['products'])}))
