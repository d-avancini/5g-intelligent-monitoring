#!/usr/bin/env python3
"""Helm post-renderer of the free5GC release: adapts the chart objects to the configuration in core/free5gc/config/
(the chart itself is used unmodified). Reads the traffic-steering topology from steering/catalog.yaml."""
import sys,re,yaml
from pathlib import Path
HERE=Path(__file__).resolve().parent;ROOT=HERE.parents[1]
docs=[d for d in yaml.safe_load_all(sys.stdin.read()) if d]
hosts={n+'.free5gc.org':f'free5gc-free5gc-{n}-service' for n in ['amf','ausf','chf','nssf','pcf','smf','udm','udr']}
hosts.update({'nrf.free5gc.org':'nrf-nnrf','upf.free5gc.org':'UPF_POD_IP','mongodb://db:':'mongodb://mongodb:','10.60.':'10.62.','10.61.':'10.63.'})
# Traffic steering on the core (steering/README.md): steering UPFs, DN and N6 links come from the catalog
TOPO=yaml.safe_load((ROOT/'steering/catalog.yaml').read_text())['topology']
def fqdn(name):return '%s.%s.svc.cluster.local'%(name,TOPO['namespace'])
# SMF: the node ID of every UPF resolved at start-up (after a UPF pod is recreated the SMF must be restarted)
UPF_PH=[('UPF_POD_IP',TOPO['central_upf']['service'])]+[(u['placeholder'],fqdn(u['name'])) for u in TOPO['upfs'].values()]
SMF_WRAPPER='\n'.join(['#!/bin/sh','set -eu',"POD_IP=$(hostname -i | awk '{print $1}')",
 'resolve() { for i in $(seq 1 60); do ip=$(getent ahostsv4 "$1" | awk \'NR==1{print $1}\'); [ -n "$ip" ] && { echo "$ip"; return 0; }; sleep 2; done; echo "unresolved $1" >&2; return 1; }']
 +['%s=$(resolve %s)'%(ph,host) for ph,host in UPF_PH]
 +['echo "[wrapper] UPF node IDs: %s"'%' '.join('%s=$%s'%(ph,ph) for ph,_ in UPF_PH),
   # longest placeholder first: UPF_POD_IP is a substring of IUPF_POD_IP
   'sed "s/POD_IP_ADDR/$POD_IP/g;%s" /free5gc/config/smfcfg.yaml > /tmp/smfcfg.yaml'%';'.join('s/%s/${%s}/g'%(ph,ph) for ph,_ in sorted(UPF_PH,key=lambda x:-len(x[0]))),
   'exec ./smf -c /tmp/smfcfg.yaml -u /free5gc/config/uerouting.yaml',''])
# central UPF (PSA of slice 1/010203 without DNAI): point-to-point IP-in-IP N6 link to the DN test server, remote re-resolved
# every 5 s; only the DN route uses it (no NAT on n6), internet traffic keeps the NAT on eth0
_link=TOPO['n6_links']['central']
UPF_N6='\n'.join(['# N6 of the central PSA of slice 1/010203 towards the DN test server (docs/traffic-steering.md)',
 'n6_loop() {','  CUR=""','  while true; do',
 "    PEER=$(getent ahostsv4 %s | awk 'NR==1{print $1}')"%fqdn(TOPO['dn']['name']),
 '    if [ -n "$PEER" ] && [ "$PEER" != "$CUR" ]; then',
 '      if ip link show n6 >/dev/null 2>&1; then ip link set n6 type ipip local "$POD_IP" remote "$PEER";',
 '      else ip link add n6 type ipip local "$POD_IP" remote "$PEER"; fi',
 '      ip addr replace %s dev n6 && ip link set n6 up && ip route replace %s dev n6'%(_link['psa_addr'],TOPO['dn']['route']),
 '      echo "[wrapper] n6 -> DN $PEER"; CUR="$PEER"','    fi','    sleep 5','  done','}','n6_loop &',''])
for d in docs:
 if not d:continue
 if d['kind']=='ConfigMap':
  for key in list(d.get('data',{})):
   source=HERE/'config'/key
   if not source.exists():continue
   text=source.read_text()
   for old,new in hosts.items():text=text.replace(old,new)
   text=re.sub(r'(bindingIPv4:\s*)\S+',r'\g<1>0.0.0.0',text)
   if key=='amfcfg.yaml':text=text.replace('- free5gc-free5gc-amf-service','- 0.0.0.0')
   if key=='smfcfg.yaml':
    for field in ['nodeID','listenAddr','externalAddr']:
     text=text.replace(field+': free5gc-free5gc-smf-service',field+': POD_IP_ADDR')
   if key=='upfcfg.yaml':text=text.replace('UPF_POD_IP','POD_IP_ADDR')
   if key in ('webuicfg.yaml','chfcfg.yaml'):
    text=text.replace('hostIPv4: free5gc-free5gc-chf-service','hostIPv4: 0.0.0.0').replace('hostIPv4: webui','hostIPv4: webui-service')
   d['data'][key]=text
  if 'smfcfg.yaml' in d.get('data',{}):
   d['data']['wrapper.sh']=SMF_WRAPPER
  if d['metadata']['name']=='free5gc-free5gc-upf-upf-configmap':
   marker='echo "[wrapper] Starting UPF with dynamic config"'
   w=d['data']['wrapper.sh']
   assert marker in w and 'n6_loop' not in w, 'unexpected chart UPF wrapper'
   d['data']['wrapper.sh']=w.replace(marker,UPF_N6+marker)
 if d['kind']=='Deployment':
  ps=d['spec']['template']['spec']
  d['spec']['strategy']={'type':'Recreate'}
  for c in ps['containers']:
   # -steerN: OTel image + traffic-steering patches (steering/patches/), still an OTel-instrumented NF
   m=re.match(r'^(ghcr\.io/d-avancini/5g-intelligent-monitoring/free5gc-|free5gc/)(\w+):.*?(-otel\d+)?(?:-steer\d+)?$',c['image'])
   if m:
    # images of GHCR (ghcr.io/d-avancini/5g-intelligent-monitoring) or of Docker Hub, pulled when missing
    c['imagePullPolicy']='IfNotPresent'
    if m.group(3):
     # OpenTelemetry-instrumented NF (see observability/README.md)
     # core=free5gc: honoured by otelbootstrap from image tag -otel2 on (resource.WithFromEnv)
     otel={'OTEL_SERVICE_NAME':'free5gc-'+m.group(2),'OTEL_RESOURCE_ATTRIBUTES':'core=free5gc',
           'OTEL_EXPORTER_OTLP_ENDPOINT':'http://alloy-traces.observability.svc.cluster.local:4318',
           'OTEL_EXPORTER_OTLP_PROTOCOL':'http/protobuf','OTEL_TRACES_EXPORTER':'otlp','OTEL_TRACES_SAMPLER':'always_on'}
     env=c.setdefault('env',[])
     if not any(e.get('name')=='GIN_MODE' for e in env): env.append({'name':'GIN_MODE','value':'release'})
     for k,v in otel.items():
      if not any(e.get('name')==k for e in env): env.append({'name':k,'value':v})
    if c['name'] not in ('upf','webui'):
     for probe in ('readinessProbe','livenessProbe'):
      if probe in c:
       c[probe].pop('exec',None);c[probe].pop('httpGet',None)
       c[probe]['tcpSocket']={'port':8000}
    # Metrics are enabled in copied baseline, expose port for Service discovery.
    if c['name']!='upf':
     c.setdefault('ports',[])
     if not any(p.get('containerPort')==9091 for p in c['ports']): c['ports'].append({'name':'metrics','containerPort':9091})
 if d['kind']=='Service' and d['spec'].get('type','ClusterIP')=='ClusterIP':
  for port in d['spec']['ports']: port.pop('nodePort',None)
 if d['kind']=='Service' and d['metadata']['name'].startswith('free5gc-free5gc-') and d['metadata']['name'].endswith('-service') and 'upf' not in d['metadata']['name']:
  if not any(p['port']==9091 for p in d['spec']['ports']):d['spec']['ports'].append({'name':'metrics','port':9091,'targetPort':9091})
print(yaml.safe_dump_all(docs,sort_keys=False))
