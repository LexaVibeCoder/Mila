#!/usr/bin/env python3
"""Summarize new and prior offline predictions on the same frozen cases."""
import json
from statistics import median
from pathlib import Path
import benchmark as b

p=b.HERE
sets={'main':b.load_cases(),'friends':json.loads((p/'friend_supplement.json').read_text()),'low':json.loads((p/'low_activity.json').read_text())}
new=json.loads((p/'top_models_results.json').read_text())
old={k:json.loads((p/f).read_text())['results'] for k,f in [('main','results.json'),('friends','friend_results.json'),('low','low_activity_results.json')]}
models=new['models']+['liquid/d1.2','perplexity/pplx-decider-v1.2','perplexity/pplx-decider-flash-v1.2','typesafe/jev-1.14']
for model in models:
 print('\nMODEL',model)
 for ds in ('main','friends','low'):
  for arm in (('event','history') if ds=='main' else ('history',)):
   data={}
   for c in sets[ds]:
    if model in new['models']: key=f'{model}|{ds}|{arm}|{c["id"]}'; src=new['results']
    else: key=f'{model}|'+(f'{arm}|' if ds=='main' else '')+c['id']; src=old[ds]
    data[c['id']]=src.get(key,{})
   s=b.score(sets[ds],data)
   watches=[]
   for c in sets[ds]:
    pred=data[c['id']].get('prediction')
    if pred not in b.ACTIONS: continue
    if pred in ('look','reply') or c['event']['reply_to']=='Мила' or 'Мила' in c['event']['mentions']: watches.append(c)
   print(ds,arm,'scored',s['scored'],'matrix',s['confusion_actual_rows'],'watch',len(watches),'ignored_watch',sum(x['label']=='ignore' for x in watches),'reply_precision',s['reply']['precision'],'false_replies',len(s['false_reply_ids']),'missed_direct',s['missed_direct_request_ids'])
   if ds=='main' and arm=='history':
    cp=[x for x in sets[ds] if x['category']=='history_only_pair']; print('history pairs both correct',sum(data[cp[i]['id']].get('prediction')==cp[i]['label'] and data[cp[i+1]['id']].get('prediction')==cp[i+1]['label'] for i in range(0,len(cp),2)))
   if ds=='friends':
    for condition in ('neutral','close_group','both_close','sender_close'):
     cases=[x for x in sets[ds] if x['condition']==condition]
     print(condition,'open',[data[x['id']].get('prediction') for x in cases[:5]],'controls',[data[x['id']].get('prediction') for x in cases[5:]])
   if ds=='low': print('false_reply_ids',s['false_reply_ids'])
 if model in new['models']:
  rs=[x for k,x in new['results'].items() if k.startswith(model+'|')]; lat=sorted(x['latency_seconds'] for x in rs); cost=sum((x.get('usage') or {}).get('cost',0) or 0 for x in rs)
  print('usage_count',sum(x.get('usage') is not None for x in rs),'cost',cost,'median_seconds',median(lat) if lat else None,'p95_seconds',lat[max(0,(95*len(lat)+99)//100-1)] if lat else None)
