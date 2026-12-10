"""The authorised catalog (steering/catalog.yaml, ConfigMap traffic-steering-catalog): loading, validation and
the ONLY constructor of NEF payloads. A request can only name catalog entries (scope alias, application, requestable path);
every concrete value sent to the NEF (S-NSSAI, DNN, afAppId, DNAI) comes from here, the UE identity from the census.
"""
import ipaddress
import re

import yaml

CORE = 'free5gc'
ALIAS_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')


class CatalogError(Exception):
    pass


def load(path):
    with open(path) as fh:
        cat = yaml.safe_load(fh)
    validate(cat)
    return cat


def validate(cat):
    if not isinstance(cat, dict) or cat.get('core') != CORE or int(cat.get('catalog_version', 0)) < 3:
        raise CatalogError('invalid traffic-steering catalog (core free5gc, version >= 3)')
    for alias, s in cat['scopes'].items():
        if not ALIAS_RE.match(alias):
            raise CatalogError('invalid scope alias')
        if not s.get('snssai') or 'sd' not in s['snssai'] or 'sst' not in s['snssai'] or not s.get('dnn'):
            raise CatalogError('scope %s needs a full S-NSSAI (SST and SD) and a DNN' % alias)
        ipaddress.ip_network(s['ue_pool'])
    defaults = [p for p, e in cat['paths'].items() if e['dnai'] is None]
    if len(defaults) != 1:
        raise CatalogError('exactly one default path (no DNAI) is required')
    ctl = cat['control']
    for p in ctl['requestable_paths']:
        if p not in cat['paths'] or cat['paths'][p]['dnai'] is None:
            raise CatalogError('a requestable path must be a catalogued DNAI')
    lo, hi = ctl['latency_threshold_ms']['min'], ctl['latency_threshold_ms']['max']
    if not 0 < lo <= hi:
        raise CatalogError('invalid latency threshold range')


def scope(cat, alias):
    s = cat['scopes'].get(alias)
    if s is None:
        raise CatalogError('unknown scope alias')
    return {'alias': alias, 'snssai': {'sst': int(s['snssai']['sst']), 'sd': str(s['snssai']['sd']).lower()}, 'dnn': s['dnn'],
            'ue_pool': s['ue_pool'], 'membership': s.get('membership', 'dynamic')}


def default_path(cat):
    return next(p for p, e in cat['paths'].items() if e['dnai'] is None)


def steerable_servers(cat):
    return [name for name, a in cat['applications'].items() if a.get('steerable', True) and a.get('af_app_id')]


def server_by_ipv4(cat, ipv4):
    for name in steerable_servers(cat):
        if cat['applications'][name]['server_ipv4'] == ipv4:
            return name
    return None


def check_request(cat, alias, server, primary, fallback, threshold_ms):
    """The parameters of a start request, validated against the catalog; returns the normalised parameters."""
    scope(cat, alias)
    if server not in steerable_servers(cat):
        raise CatalogError('the server is not a steerable catalogued application')
    paths = cat['control']['requestable_paths']
    if primary not in paths or fallback not in paths or primary == fallback:
        raise CatalogError('primary and fallback must be two different requestable paths (%s)' % ', '.join(paths))
    rng = cat['control']['latency_threshold_ms']
    try:
        threshold = float(threshold_ms)
    except (TypeError, ValueError):
        raise CatalogError('invalid latency threshold') from None
    if not rng['min'] <= threshold <= rng['max']:
        raise CatalogError('latency threshold outside %s-%s ms' % (rng['min'], rng['max']))
    return {'scope': alias, 'server': server, 'primary': primary, 'fallback': fallback, 'threshold_ms': threshold}


def ti_subscription(cat, alias, gpsi, ue_ipv4, path, server, af_trans_id, callback_url):
    """NefTrafficInfluSub for ONE UE session (GPSI + PDU address) and ONE application, routed to ONE catalogued DNAI."""
    s = scope(cat, alias)
    if path not in cat['paths'] or cat['paths'][path]['dnai'] is None:
        raise CatalogError('target path is not a catalogued DNAI')
    if server not in steerable_servers(cat):
        raise CatalogError('server is not a steerable catalogued application')
    if not gpsi or not re.match(r'^msisdn-[0-9]{5,15}$', gpsi):
        raise CatalogError('invalid GPSI')
    if ipaddress.ip_address(ue_ipv4) not in ipaddress.ip_network(s['ue_pool']):
        raise CatalogError('PDU address outside the scope pool')
    app = cat['applications'][server]
    return {
        'afServiceId': 'steering-controller',
        'afAppId': app['af_app_id'],
        'afTransId': af_trans_id,
        'dnn': s['dnn'],
        'snssai': {'sst': s['snssai']['sst'], 'sd': s['snssai']['sd']},
        'gpsi': gpsi,
        'ipv4Addr': ue_ipv4,
        'trafficRoutes': [{'dnai': cat['paths'][path]['dnai']}],
        'dnaiChgType': 'LATE',
        'notificationDestination': callback_url,
        'suppFeat': '1',
    }
