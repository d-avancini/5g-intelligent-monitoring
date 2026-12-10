#!/usr/bin/env python3
"""Provisions the free5GC subscribers of the UEs in core/ueransim/free5gc/ through the authenticated API of the
free5GC WebConsole (Service webui-service); idempotent."""
import json,os,copy,urllib.request,yaml
from pathlib import Path
HERE=Path(__file__).resolve().parent;ROOT=HERE.parents[1]
BASE=os.environ.get('K8S_WEBUI_URL','http://127.0.0.1:15000')+'/api'
token=None
def call(method,path,body=None):
 headers={'Content-Type':'application/json'}
 if token:headers['Token']=token
 req=urllib.request.Request(BASE+path,data=json.dumps(body).encode() if body is not None else None,headers=headers,method=method)
 with urllib.request.urlopen(req,timeout=15) as r:
  data=r.read();return json.loads(data) if data else None
if __name__=='__main__':
 token=call('POST','/login',{'username':os.getenv('WEBUI_USER','admin'),'password':os.getenv('WEBUI_PASSWORD','free5gc')})['access_token']
 template=json.loads((HERE/'subscriber-template.json').read_text())
 for name in ['ue001','ue002','ue003']:
  config=yaml.safe_load((ROOT/'core/ueransim/free5gc'/f'{name}.yaml').read_text());supi=config['supi']
  existing=call('GET','/subscriber')
  if not any(s['ueId']==supi for s in existing):
   p=copy.deepcopy(template);p['ueId']=supi;p['plmnID']='20893';p['AuthenticationSubscription'].update(sequenceNumber='000000000000',authenticationManagementField=config['amf'])
   p['AuthenticationSubscription']['permanentKey']['permanentKeyValue']=config['key'];p['AuthenticationSubscription']['opc']['opcValue']=config['op']
   p['AccessAndMobilitySubscriptionData']['gpsis']=['msisdn-'+supi[5:]]
   p['ChargingDatas']=[]
   call('POST',f'/subscriber/{supi}/20893',p)
  p=call('GET',f'/subscriber/{supi}/20893')
  assert p['AuthenticationSubscription']['permanentKey']['permanentKeyValue'].lower()==config['key'].lower()
  assert p['AuthenticationSubscription']['opc']['opcValue'].lower()==config['op'].lower()
  assert {s['singleNssai']['sd'] for s in p['SessionManagementSubscriptionData']}=={'010203','112233'}
  print(supi+': provisioned/reused, auth and two slices verified')
