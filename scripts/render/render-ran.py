#!/usr/bin/env python3
import json
from pathlib import Path
import yaml
R=Path(__file__).resolve().parents[2];docs=[]
# UERANSIM v3.3.0 (GPL-3.0, core/ueransim/README.md), pinned by digest: the build published as free5gc/ueransim:latest
# in September 2026
UERANSIM_IMAGE='free5gc/ueransim@sha256:9590ceca5410934093028dbae23bee6f21a34d1e0e729f2d6903f020747605df'
# Traffic steering (steering/README.md, "Measurements and criterion"): an RTT probe sidecar per UE simulator of the catalog, bound to the
# PDU session whose address is in the slice-1 pool (UE -> 10.10.10.10, ICMP through the PDU session). On demand: it sends only
# while the steering controller holds its lease (token from the Secret steering-probe-demand, scripts/create-secrets.sh)
CAT=yaml.safe_load((R/'steering/catalog.yaml').read_text())
PROBED={u['ue_ref']:u for u in CAT['ue_simulators']}
def probe_container():
 return {'name':'probe','image':CAT['images']['probe'],'imagePullPolicy':'IfNotPresent','command':['python','ue_probe.py'],
  'env':[{'name':'PROBE_TARGET','value':CAT['applications']['lab-server']['server_ipv4']},{'name':'PROBE_UE_POOL','value':CAT['scopes']['slice-1']['ue_pool']},
         {'name':'PROBE_ON_DEMAND','value':'1'},{'name':'PROBE_DEMAND_TOKEN_FILE','value':'/app/demand/token'}],
  'volumeMounts':[{'name':'demand','mountPath':'/app/demand','readOnly':True}],
  'ports':[{'containerPort':9110,'name':'api'}],'readinessProbe':{'httpGet':{'path':'/health','port':9110},'periodSeconds':5},
  'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL'],'add':['NET_RAW']}},
  'resources':{'requests':{'cpu':'10m','memory':'32Mi'},'limits':{'cpu':'200m','memory':'128Mi'}}}
for name in ['gnb','ue001','ue002','ue003']:
 text=(R/'core/ueransim/free5gc'/('gnbcfg.yaml' if name=='gnb' else name+'.yaml')).read_text()
 if name=='gnb':text=text.replace('gnb.free5gc.org','POD_IP_ADDR').replace('amf.free5gc.org','free5gc-free5gc-amf-amf-n2.free5gc.svc.cluster.local')
 else:text=text.replace('gnb.free5gc.org','gnb.ran.svc.cluster.local')
 docs.append({'apiVersion':'v1','kind':'Secret','metadata':{'name':name+'-config','namespace':'ran'},'stringData':{'config.yaml':text}})
 command='sed "s/POD_IP_ADDR/$POD_IP/g" /config/config.yaml > /tmp/config.yaml; '
 if name!='gnb':command+='mkdir -p /dev/net; test -e /dev/net/tun || mknod /dev/net/tun c 10 200; '
 command+='exec ./nr-'+('gnb' if name=='gnb' else 'ue')+' -c /tmp/config.yaml'
 c={'name':name,'image':UERANSIM_IMAGE,'imagePullPolicy':'IfNotPresent','command':['/bin/sh','-ec'],'args':[command],'env':[{'name':'POD_IP','valueFrom':{'fieldRef':{'fieldPath':'status.podIP'}}}],'volumeMounts':[{'name':'config','mountPath':'/config','readOnly':True}],'resources':{'requests':{'cpu':'50m','memory':'64Mi'}}}
 if name!='gnb':c['securityContext']={'capabilities':{'add':['NET_ADMIN']}}
 containers=[c]+([probe_container()] if name in PROBED else [])
 docs.append({'apiVersion':'apps/v1','kind':'Deployment','metadata':{'name':name,'namespace':'ran'},'spec':{'replicas':1,'strategy':{'type':'Recreate'},'selector':{'matchLabels':{'app':name}},'template':{'metadata':{'labels':{'app':name}},'spec':{'containers':containers,'volumes':[{'name':'config','secret':{'secretName':name+'-config'}}]+([{'name':'demand','secret':{'secretName':'steering-probe-demand','optional':True,'items':[{'key':'token','path':'token'}],'defaultMode':0o440}}] if name in PROBED else [])}}}})
 if name in PROBED:docs.append({'apiVersion':'v1','kind':'Service','metadata':{'name':name+'-probe','namespace':'ran'},'spec':{'clusterIP':'None','selector':{'app':name},'ports':[{'name':'api','port':9110}]}})
docs.append({'apiVersion':'v1','kind':'Service','metadata':{'name':'gnb','namespace':'ran'},'spec':{'clusterIP':'None','selector':{'app':'gnb'},'ports':[{'name':'radio','port':4997,'protocol':'UDP'}]}})
out=R/'manifests/ran.json';out.write_text(json.dumps({'apiVersion':'v1','kind':'List','items':docs},indent=2));out.chmod(0o600)
