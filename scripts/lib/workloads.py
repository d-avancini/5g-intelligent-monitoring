#!/usr/bin/env python3
"""Pause/resume the free5GC group: namespaces ran, nwdaf, free5gc, observability. Never removes PVCs or namespaces.

Called by scripts/stop.sh (stop) and scripts/start.sh (resume). The replica counts are saved in
.state/stopped-workloads.json (git-ignored), renamed to .state/last-resumed-workloads.json after a resume."""
import json,subprocess,sys,time
from pathlib import Path
R=Path(__file__).resolve().parents[2];K=str(R/'scripts/kubectl.sh');STATE=R/'.state/stopped-workloads.json'
NS=['ran','nwdaf','free5gc','observability']
def k(*a):return subprocess.check_output([K,*a],text=True)
def scale(item,n):k('scale',item['kind']+'/'+item['name'],'-n',item['ns'],'--replicas='+str(n))
def patch(item,value):k('patch',item['kind']+'/'+item['name'],'-n',item['ns'],'--type=merge','-p',json.dumps(value))
mode=sys.argv[1];dry='--plan' in sys.argv
if mode=='stop':
 if STATE.exists():raise SystemExit('Already paused; resume before another stop')
 items=[]
 for ns in NS:
  for d in json.loads(k('get','deployments,statefulsets,daemonsets,prometheuses.monitoring.coreos.com','-n',ns,'-o','json'))['items']:
   item={'ns':ns,'kind':d['kind'],'name':d['metadata']['name'],'replicas':d['spec'].get('replicas',1),'nodeSelector':d['spec'].get('template',{}).get('spec',{}).get('nodeSelector',{})};items.append(item)
 if dry:
  for i in items:print('pause',i['ns'],i['kind'],i['name'])
  raise SystemExit(0)
 STATE.parent.mkdir(parents=True,exist_ok=True)
 STATE.write_text(json.dumps(items,indent=2))
 # Pause Prometheus through its owning custom resource before stopping operator.
 for i in items:
  if i['kind']=='Prometheus':patch(i,{'spec':{'replicas':0}})
 for ns in NS:
  for kind in ['Deployment','DaemonSet','StatefulSet']:
   for i in items:
    if i['ns']!=ns or i['kind']!=kind:continue
    if kind=='DaemonSet':patch(i,{'spec':{'template':{'spec':{'nodeSelector':{'free5gc-lab-paused':'true'}}}}})
    else:scale(i,0)
 print('Paused. PVCs, cluster and Docker preserved.')
elif mode=='resume':
 items=json.loads(STATE.read_text())
 if dry:
  for i in items:print('resume',i['ns'],i['kind'],i['name'])
  raise SystemExit(0)
 def restore(i):
  if i['kind']=='DaemonSet':
   k('patch','daemonset/'+i['name'],'-n',i['ns'],'--type=json','-p',json.dumps([{'op':'replace','path':'/spec/template/spec/nodeSelector','value':i['nodeSelector']}]))
  elif i['kind']=='Prometheus':patch(i,{'spec':{'replicas':i['replicas']}})
  else:scale(i,i['replicas'])
 def wait(i):
  if i['replicas']>0:k('rollout','status',i['kind']+'/'+i['name'],'-n',i['ns'],'--timeout=180s')
 # Mongo must be ready before NRF starts (NRF blocks on wait-mongo init container),
 # and NRF must be available before NFs register. kubectl's item order across mixed
 # kinds is not reliable, so pick mongodb and nrf out explicitly in that fixed order.
 by_name={(i['ns'],i['name']):i for i in items}
 first=[by_name[k] for k in [('free5gc','mongodb'),('free5gc','free5gc-free5gc-nrf-nrf')] if k in by_name]
 for i in first:restore(i);wait(i)
 # UPFs one at a time (each gtp5g device needs contiguous kernel memory) and before the SMF, which resolves their pod IPs
 # at start-up (traffic steering, steering/README.md)
 upfs=sorted([i for i in items if i['ns']=='free5gc' and i['kind']=='Deployment' and 'upf' in i['name'] and i not in first],key=lambda i:i['name'])
 for i in upfs:restore(i);wait(i)
 first+=upfs
 for ns in ['free5gc','ran','nwdaf','observability']:
  group=[i for i in items if i['ns']==ns and i not in first]
  for i in group:restore(i)
  for i in group:
   if i['kind'] in ['Deployment','StatefulSet']:wait(i)
 # Pod Ready != registered with NRF. Confirm via NRF's own Mongo-backed registry
 # (same mongo exec path already used for the Mongo health check) and, for any NF
 # missing, restart it once and recheck before giving up.
 NF_DEPLOY={'AMF':'free5gc-free5gc-amf-amf','SMF':'free5gc-free5gc-smf-smf','AUSF':'free5gc-free5gc-ausf-ausf',
  'UDM':'free5gc-free5gc-udm-udm','UDR':'free5gc-free5gc-udr-udr','PCF':'free5gc-free5gc-pcf-pcf','NSSF':'free5gc-free5gc-nssf-nssf'}
 def registered(nftype):
  out=k('exec','-n','free5gc','mongodb-0','--','mongo','--quiet','free5gc','--eval','db.NfProfile.countDocuments({nfType:"'+nftype+'"})')
  return int(out.strip().splitlines()[-1].strip())>0
 for nftype,dep in NF_DEPLOY.items():
  if any(i['ns']=='free5gc' and i['name']==dep and i['replicas']==0 for i in items):continue
  if registered(nftype):continue
  print(nftype+' Ready but not registered with NRF; restarting '+dep+' (single retry)')
  k('rollout','restart','deployment/'+dep,'-n','free5gc')
  k('rollout','status','deployment/'+dep,'-n','free5gc','--timeout=120s')
  time.sleep(10)
  if not registered(nftype):raise SystemExit(nftype+' still not registered with NRF after one restart - FAIL')
  print(nftype+' registered with NRF after restart')
 STATE.rename(STATE.with_name('last-resumed-workloads.json'))
 print('Resumed (free5GC group). Run scripts/smoke-test.sh to check the platform.')
else:raise SystemExit('Expected stop or resume')
