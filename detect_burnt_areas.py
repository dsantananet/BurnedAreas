import os
import json
import hashlib
from datetime import datetime, timedelta, timezone
import ee
from forest.pipeline import CLASSES

# ---------------------------------------------------------------------------
# AUTENTICAÇÃO NO GOOGLE EARTH ENGINE
# ---------------------------------------------------------------------------
service_account_key = os.environ.get("GEE_SERVICE_ACCOUNT_KEY")
if not service_account_key:
    raise ValueError("A variável de ambiente GEE_SERVICE_ACCOUNT_KEY não está configurada.")

key_dict = json.loads(service_account_key)
credentials = ee.ServiceAccountCredentials(
    key_dict['client_email'],
    key_data=service_account_key
)
ee.Initialize(credentials)

print("Autenticação no Google Earth Engine realizada com sucesso.")

# ---------------------------------------------------------------------------
# PROCESSAMENTO DAS ÁREAS ARDIDAS (Sentinel-2 dNBR)
# ---------------------------------------------------------------------------
today = datetime.now(timezone.utc)
historical_config = os.environ.get("BURNED_RASTER_PILOT_AS_OF")
historical_triplet = None
if historical_config:
    if os.environ.get("BURNED_RASTER_PILOT_ONLY") != "1" or not os.environ.get("BURNED_RASTER_PILOT_CONFIG"):
        raise ValueError("Historical dates are isolated to configured pilot-only runs")
    # JSON object with explicit clean pre and post periods. Date windows end exclusively.
    with open(historical_config, encoding="utf-8") as f:
        historical = json.load(f)
    if set(historical) != {"pre_start", "pre_end_exclusive", "post_start", "as_of"}:
        raise ValueError("Expected historical pre_start, pre_end_exclusive, post_start and as_of")
    historical_triplet = tuple(datetime.strptime(historical[key], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                               for key in ("pre_start", "pre_end_exclusive", "post_start", "as_of"))
    hpre, hend, hpost, today = historical_triplet
    if not (timedelta(days=1) <= hend-hpre <= timedelta(days=45) and hend <= hpost and
            timedelta(days=1) <= today-hpost <= timedelta(days=15)
            and today.date() <= datetime.now(timezone.utc).date()):
        raise ValueError("Invalid date order, duration or future as_of date")
yesterday = today - timedelta(days=1)
pos_start = historical_triplet[2] if historical_triplet else yesterday

roi = ee.Geometry.Rectangle([-9.5, 36.9, -6.1, 42.1])

def mask_s2_clouds(image):
    qa = image.select('QA60')
    cloud_bit_mask = 1 << 10
    cirrus_bit_mask = 1 << 11
    mask = qa.bitwiseAnd(cloud_bit_mask).eq(0).And(qa.bitwiseAnd(cirrus_bit_mask).eq(0))
    return image.updateMask(mask).divide(10000)

s2_base = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED') \
    .filterBounds(roi)

s2_pos_col = s2_base.filterDate(pos_start.strftime('%Y-%m-%d'), today.strftime('%Y-%m-%d'))
pos_count = s2_pos_col.size().getInfo()

if pos_count == 0 and not historical_triplet:
    print("Aviso: Nenhuma imagem Sentinel-2 encontrada para as últimas 24h. Expandindo para os últimos 5 dias...")
    pos_start = today - timedelta(days=5)
    s2_pos_col = s2_base.filterDate(pos_start.strftime('%Y-%m-%d'), today.strftime('%Y-%m-%d'))
    pos_count = s2_pos_col.size().getInfo()

pre_start = historical_triplet[0] if historical_triplet else pos_start - timedelta(days=10)
pre_end = historical_triplet[1] if historical_triplet else pos_start
s2_pre_col = s2_base.filterDate(pre_start.strftime('%Y-%m-%d'), pre_end.strftime('%Y-%m-%d'))
pre_count = s2_pre_col.size().getInfo() if pos_count else 0
status = 'no_post_images' if pos_count == 0 else 'no_pre_images' if pre_count == 0 else 'processed'


# Opt-in pilot; pilot-only mode reuses daily Sentinel inputs without the expensive
# national vector aggregation and never touches the standard output files.
pilot_config = os.environ.get("BURNED_RASTER_PILOT_CONFIG")
pilot_only = os.environ.get("BURNED_RASTER_PILOT_ONLY") == "1"
if pilot_only and not pilot_config:
    raise ValueError("BURNED_RASTER_PILOT_ONLY needs BURNED_RASTER_PILOT_CONFIG")


def run_raster_pilot(dnbr_image=None):
    if not pilot_config:
        return
    from forest.detection_raster import export_pilot, request_raster
    with open(pilot_config, encoding="utf-8") as f:
        grid_bounds = json.load(f)
    dates = {"pre_start": pre_start.strftime("%Y-%m-%d"),
             "pre_end_exclusive": pre_end.strftime("%Y-%m-%d"),
             "post_start": pos_start.strftime("%Y-%m-%d"),
             "post_end_exclusive": today.strftime("%Y-%m-%d")}
    counts = {"post_image_count": pos_count, "pre_image_count": pre_count}
    pilot_dir = os.path.join("raster_pilot", today.strftime("%Y_%m_%d"))
    manifest = export_pilot(pilot_dir, grid_bounds, dates, counts,
                            lambda grid: request_raster(ee, dnbr_image, roi, grid), classes=CLASSES)
    print("Piloto raster: " + manifest["status"] + " -> " + pilot_dir)


if pos_count == 0 or pre_count == 0:
    if pilot_only:
        run_raster_pilot()
        raise SystemExit(0)
    print(f"Aviso: Dados insuficientes ({status}). GeoJSON vazio não significa ausência de áreas ardidas.")
    geojson_data = {
        "type": "FeatureCollection",
        "features": []
    }
else:
    img_pos = s2_pos_col.map(mask_s2_clouds).median()
    img_pre = s2_pre_col.map(mask_s2_clouds).median()

    nbr_pre = img_pre.normalizedDifference(['B8', 'B12'])
    nbr_pos = img_pos.normalizedDifference(['B8', 'B12'])

    dnbr = nbr_pre.subtract(nbr_pos)
    if pilot_only:
        run_raster_pilot(dnbr)
        raise SystemExit(0)
    burned_mask = dnbr.gt(0.27)

    burned_vectors = burned_mask.selfMask().reduceToVectors(
        geometry=roi,
        crs='EPSG:4326',
        scale=20,
        geometryType='polygon',
        eightConnected=False,
        labelProperty='burned',
        maxPixels=1e9
    )

    # One vectorisation graph supplies both products. Statistics remain in GEE;
    # no Sentinel rasters or scientific arrays are downloaded onto the NAS.
    statistics = dnbr.reduceRegions(
        collection=burned_vectors,
        reducer=ee.Reducer.mean().combine(ee.Reducer.minMax(), sharedInputs=True),
        scale=20, crs='EPSG:4326', tileScale=4, maxPixelsPerRegion=1e9)
    area = ee.Image.pixelArea().divide(10000)
    layers = area.rename('area_ha').addBands(area.updateMask(dnbr.mask()).rename('valid_ha'))
    for index, (_, lo, hi, _) in enumerate(CLASSES):
        mask = dnbr.mask()
        if lo is not None:
            mask = mask.And(dnbr.gte(lo))
        if hi is not None:
            mask = mask.And(dnbr.lt(hi))
        layers = layers.addBands(area.updateMask(mask).rename(f'class_{index}_ha'))
    geojson_data = layers.reduceRegions(
        collection=statistics, reducer=ee.Reducer.sum(), scale=20,
        crs='EPSG:4326', tileScale=4, maxPixelsPerRegion=1e9).getInfo()
    if len(geojson_data.get('features', [])) == 0:
        status = 'no_polygons'
        print("Processamento concluído: não foram detetados polígonos de área ardida.")
    else:
        print(f"Processamento concluído: {len(geojson_data['features'])} polígonos detetados.")

# ---------------------------------------------------------------------------
# GUARDAR FICHEIRO LOCALMENTE PARA O RCLONE ENVIAR
# ---------------------------------------------------------------------------
output_dir = os.path.join(os.getcwd(), 'outputs')
os.makedirs(output_dir, exist_ok=True)

filename = f"Perimetros_Ardidos_{today.strftime('%Y_%m_%d')}.geojson"
file_path = os.path.join(output_dir, filename)

severity_features = []
for feature in geojson_data['features']:
    raw = feature.get('properties', {})
    identity = {'geometry': feature['geometry'], 'post_start': pos_start.strftime('%Y-%m-%d'),
                'post_end_exclusive': today.strftime('%Y-%m-%d')}
    event_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
    base = {'event_id': event_id, 'burned': raw.get('burned'),
            'source': 'COPERNICUS/S2_SR_HARMONIZED', 'candidate_perimeter': True,
            'pre_start': pre_start.strftime('%Y-%m-%d'),
            'pre_end_exclusive': pos_start.strftime('%Y-%m-%d'),
            'post_start': pos_start.strftime('%Y-%m-%d'),
            'post_end_exclusive': today.strftime('%Y-%m-%d')}
    valid, total = raw.get('valid_ha') or 0, raw.get('area_ha') or 0
    severity_features.append({'type': 'Feature', 'id': event_id, 'geometry': feature['geometry'],
        'properties': {**base, 'status': 'processed' if valid > 0 else 'awaiting_clear_pixels',
            'dnbr_mean': raw.get('mean'), 'dnbr_min': raw.get('min'), 'dnbr_max': raw.get('max'),
            'area_ha': total, 'valid_ha': valid, 'valid_fraction': valid / total if total else None,
            'classes': [{'name': label, 'min_inclusive': lo, 'max_exclusive': hi,
                         'area_ha': raw.get(f'class_{i}_ha') or 0, 'color': color}
                        for i, (label, lo, hi, color) in enumerate(CLASSES)]}})
    feature['id'], feature['properties'] = event_id, base

severity_filename = f"Severidade_Ardidos_{today.strftime('%Y_%m_%d')}.geojson"
with open(os.path.join(output_dir, severity_filename), 'w', encoding='utf-8') as f:
    json.dump({'type': 'FeatureCollection', 'features': severity_features}, f, ensure_ascii=False, allow_nan=False)

with open(file_path, 'w', encoding='utf-8') as f:
    json.dump(geojson_data, f, allow_nan=False)

report = {
    'generated_at': today.isoformat(),
    'status': status,
    'post_start': pos_start.strftime('%Y-%m-%d'),
    'post_end_exclusive': today.strftime('%Y-%m-%d'),
    'pre_start': pre_start.strftime('%Y-%m-%d'),
    'pre_end_exclusive': pos_start.strftime('%Y-%m-%d'),
    'post_image_count': pos_count,
    'pre_image_count': pre_count,
    'feature_count': len(geojson_data['features']),
    'threshold_dnbr': 0.27,
    'scale_m': 20,
    'geojson': filename,
    'severity_geojson': severity_filename,
    'severity_feature_count': len(severity_features),
    'message': ('Não foram detetados perímetros nas observações disponíveis.' if status == 'no_polygons'
                else 'Imagens insuficientes; não é possível confirmar presença ou ausência de áreas ardidas.'
                if status in ('no_post_images', 'no_pre_images') else
                f"{len(severity_features)} perímetros com análise de severidade espectral."),
    'severity_method': 'dNBR pré menos pós; classes exploratórias, sem validação de campo.',
    'severity_scope': 'Apenas os candidatos selecionados por dNBR > 0.27; não representa toda a área de um incêndio.',
    'coverage_assessed': False,
}
with open(os.path.join(output_dir, 'run_status.json'), 'w', encoding='utf-8') as f:
    json.dump(report, f, ensure_ascii=False, indent=2)

print(f"Sucesso! GeoJSON gerado com êxito em: {file_path}")

if pilot_config:
    run_raster_pilot(dnbr if pos_count and pre_count else None)
