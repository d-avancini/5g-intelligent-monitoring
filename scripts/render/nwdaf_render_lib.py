"""Shared renderer for an OAI NWDAF stack (mongo/engine/engine-ads/nbi-*/sbi/
gateway) from the same upstream docker-compose source, parametrized by
namespace and target core AMF/SMF URLs. Extracted from the original
render-nwdaf.py (which still owns the free5GC-facing "nwdaf" namespace,
adapter and exporter) so a second, isolated instance ("nwdaf-oai")
can reuse it instead of duplicating the whole rendering logic.
Sources: nwdaf/oai-nwdaf/docker-compose-nwdaf-free5gc.yaml and nwdaf/oai-nwdaf/kong.yml.
"""
import yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / 'nwdaf/oai-nwdaf'
# Images named in the compose file -> images deployed. The six OAI-NWDAF images are built by
# nwdaf/oai-nwdaf/build.sh (OAI-NWDAF 48ffc68 + local patch) into the local registry; Kong 3.9.3 is pinned by digest
# (the build published as kong:latest in September 2026); mongo:7.0 is pinned to its patch release.
NWDAF_REV = '48ffc68'
IMAGES = {'oai-nwdaf-%s:latest' % c: 'ghcr.io/d-avancini/5g-intelligent-monitoring/oai-nwdaf-%s:%s' % (c, NWDAF_REV)
          for c in ('sbi', 'engine', 'engine-ads', 'nbi-analytics', 'nbi-events', 'nbi-ml')}
IMAGES.update({'kong:latest': 'kong@sha256:2a8cf3b110cdaba1cb00adc665b8635ed1fc75c907f7a4298613c68e4976de0a',
               'mongo:7.0': 'mongo:7.0.40'})


def render_nwdaf_core(namespace, amf_url, smf_url, extra_replace=None):
    """Returns the list of k8s objects for the OAI NWDAF core components
    (database, engine, engine-ads, nbi-analytics, nbi-events, nbi-gateway,
    nbi-ml, sbi) in the given namespace, with AMF/SMF endpoints pointed at
    amf_url/smf_url. Does not include nwdaf-adapter or nwdaf-exporter.
    """
    cfg = yaml.safe_load((SRC / 'docker-compose-nwdaf-free5gc.yaml').read_text())
    docs = []
    replace = {v['networks']['nwdaf_net']['ipv4_address']: n for n, v in cfg['services'].items()}
    replace.update({'amf.free5gc.org': amf_url, 'smf.free5gc.org': smf_url})
    if extra_replace:
        replace.update(extra_replace)

    def change(s):
        for a, b in replace.items():
            s = s.replace(a, b)
        return s

    def pvc(name, size='1Gi'):
        return {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': name, 'namespace': namespace}, 'spec': {'accessModes': ['ReadWriteOnce'], 'resources': {'requests': {'storage': size}}}}

    def workload(name, image, env, ports, state=False):
        c = {'name': name, 'image': IMAGES[image], 'imagePullPolicy': 'IfNotPresent', 'env': [{'name': k, 'value': str(v)} for k, v in env.items()], 'ports': [{'containerPort': p} for p in ports], 'readinessProbe': {'tcpSocket': {'port': (ports[0] if ports else 1)}, 'initialDelaySeconds': 5, 'periodSeconds': 5}, 'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}}}
        spec = {'containers': [c]}
        if state:
            docs.append(pvc(name + '-state', '4Gi' if 'database' in name else '1Gi'))
            spec['volumes'] = [{'name': 'data', 'persistentVolumeClaim': {'claimName': name + '-state'}}]
            c['volumeMounts'] = [{'name': 'data', 'mountPath': '/data/db' if 'database' in name else '/data'}]
        kind = 'StatefulSet' if 'database' in name else 'Deployment'
        d = {'apiVersion': 'apps/v1', 'kind': kind, 'metadata': {'name': name, 'namespace': namespace}, 'spec': {'replicas': 1, 'selector': {'matchLabels': {'app': name}}, 'template': {'metadata': {'labels': {'app': name}}, 'spec': spec}}}
        if kind == 'StatefulSet':
            d['spec']['serviceName'] = name
        else:
            d['spec']['strategy'] = {'type': 'Recreate'}
        docs.append(d)
        docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': name, 'namespace': namespace}, 'spec': {'selector': {'app': name}, 'ports': [{'name': 'port-' + str(p), 'port': p, 'targetPort': p} for p in ports]}})
        return spec, c

    for name, v in cfg['services'].items():
        env = v.get('environment', {})
        env = dict(e.split('=', 1) for e in env) if isinstance(env, list) else env
        env = {k: change(str(value)) for k, value in env.items()}
        spec, c = workload(name, v['image'], env, [27017 if 'database' in name else 8000 if 'gateway' in name else 8080], 'database' in name)
        if 'gateway' in name:
            docs.append({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'kong-config', 'namespace': namespace}, 'data': {'kong.yml': change((SRC / 'kong.yml').read_text())}})
            spec['volumes'] = [{'name': 'config', 'configMap': {'name': 'kong-config'}}]
            c['volumeMounts'] = [{'name': 'config', 'mountPath': '/kong/declarative'}]

    docs = [d for d in docs if not (d['kind'] == 'Service' and not d['spec']['ports'])]
    return docs


def render_exporter(namespace, name, image, env, ports, state=False):
    """A single Deployment+Service (+PVC if state) for an nwdaf-exporter-shaped
    workload in the given namespace. Namespace-parametrized twin of
    render-nwdaf.py's own local workload()/pvc() helpers (kept separate and
    unchanged there, so the free5GC pipeline's already-verified rendering is
    never touched by this refactor) -- introduced so the OAI-facing exporter
    Deployment doesn't duplicate this boilerplate.
    """
    docs = []
    c = {
        'name': name, 'image': image, 'imagePullPolicy': 'IfNotPresent',
        'env': [{'name': k, 'value': str(v)} for k, v in env.items()],
        'ports': [{'containerPort': p} for p in ports],
        'readinessProbe': {'tcpSocket': {'port': (ports[0] if ports else 1)}, 'initialDelaySeconds': 5, 'periodSeconds': 5},
        'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}},
    }
    spec = {'containers': [c]}
    if state:
        docs.append({'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': name + '-state', 'namespace': namespace}, 'spec': {'accessModes': ['ReadWriteOnce'], 'resources': {'requests': {'storage': '1Gi'}}}})
        spec['volumes'] = [{'name': 'data', 'persistentVolumeClaim': {'claimName': name + '-state'}}]
        c['volumeMounts'] = [{'name': 'data', 'mountPath': '/data'}]
    d = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': name, 'namespace': namespace}, 'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': name}}, 'template': {'metadata': {'labels': {'app': name}}, 'spec': spec}}}
    docs.append(d)
    # A Service's own labels (not its spec.selector, which only targets Pods)
    # are what a ServiceMonitor's selector.matchLabels actually matches --
    # the live free5GC nwdaf-exporter Service carries app=nwdaf-exporter for
    # exactly this reason, so this Service needs the same label set
    # explicitly to be discovered by its ServiceMonitor.
    docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': name, 'namespace': namespace, 'labels': {'app': name}}, 'spec': {'selector': {'app': name}, 'ports': [{'name': 'port-' + str(p), 'port': p, 'targetPort': p} for p in ports]}})
    return docs
