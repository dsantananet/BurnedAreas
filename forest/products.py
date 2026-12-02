"""Downloadable products from the validated ledger, without repeating GEE work."""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path


def needs_severity(event, as_of, method):
    if event.get('active') is False:
        return False
    burn = date.fromisoformat(event['feature']['properties']['burn_date'])
    age = 46 if event.get('status') == 'processed' else 90
    return not (event.get('status') in ('processed', 'partial')
                and event.get('method') == method
                and as_of >= burn + timedelta(days=age))


def scheduled_shards(events, as_of, method, shards):
    if shards < 1:
        raise ValueError('shards must be positive')
    return sorted({int(e['id'][:8], 16) % shards for e in events.values()
                   if needs_severity(e, as_of, method)})


def export_products(events, output, discovery=None):
    """Keep pending geometries in perimeters, never invent a severity for them."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    active = sorted((e for e in events.values() if e.get('active') is not False),
                    key=lambda e: e['id'])
    perimeters, severity = [], []
    for event in active:
        feature = event['feature']
        props = {**feature.get('properties', {}), 'event_id': event['id'],
                 'source': event.get('source'), 'severity_status': event.get('status')}
        base = {'type': 'Feature', 'id': event['id'],
                'geometry': feature['geometry'], 'properties': props}
        perimeters.append(base)
        if event.get('status') in ('processed', 'partial') and event.get('classes'):
            metrics = {k: event[k] for k in ('method', 'area_ha', 'valid_ha',
                'valid_fraction', 'missing_ha', 'classes', 'dnbr_stats', 'windows',
                'scale_m', 'map', 'chart', 'description') if k in event}
            severity.append({**base, 'properties': {**props, **metrics}})
    source_state = (discovery or {}).get('status')
    empty_state = 'no_areas' if source_state in ('processed', 'no_polygons') else 'source_unavailable'
    state = 'available' if perimeters else empty_state
    message = (f'{len(perimeters)} perímetros; {len(severity)} análises de severidade disponíveis.'
               if perimeters else 'Não foram detetadas áreas ardidas na consulta válida à fonte.'
               if state == 'no_areas' else
               'Não existem observações suficientes para confirmar presença ou ausência de áreas ardidas.')
    result = {'status': state, 'message': message,
              'perimeters': {'file': 'perimeters.geojson', 'count': len(perimeters)},
              'severity': {'file': 'severity.geojson', 'count': len(severity),
                           'pending': len(perimeters) - len(severity)},
              'source': discovery or {},
              'interpretation': 'Perímetros espectrais, não oficiais; severidade dNBR exploratória, sem validação de campo.'}
    for name, features in [('perimeters.geojson', perimeters), ('severity.geojson', severity)]:
        content = {'type': 'FeatureCollection', 'features': features,
                   'generated_at': datetime.now(timezone.utc).isoformat(),
                   'status': state if name == 'perimeters.geojson' else
                             'available' if features else 'awaiting_severity' if perimeters else state,
                   'message': message}
        tmp = output / (name + '.tmp')
        tmp.write_text(json.dumps(content, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        tmp.replace(output / name)
    tmp = output / 'services.json.tmp'
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    tmp.replace(output / 'services.json')
    return result
