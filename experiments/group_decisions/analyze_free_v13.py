#!/usr/bin/env python3
"""Compare only exactly paired synthetic cases across free and earlier models."""
import json
from collections import Counter
from statistics import median
import benchmark as b
import run_free_v13 as r

new=json.loads((b.HERE/'free_v13_results.json').read_text())['results']
prior=json.loads((b.HERE/'top_models_results.json').read_text())['results']
old={k:json.loads((b.HERE/f).read_text())['results'] for k,f in [('main','results.json'),('friends','friend_results.json'),('low','low_activity_results.json')]}
for section,jobs in [('pilot',r.PILOT),('low',[("low","history",c['id']) for c in r.SETS['low']]),('main history',[("main","history",c['id']) for c in r.SETS['main']]),('friends',[("friends","history",c['id']) for c in r.SETS['friends']]),('main event',[("main","event",c['id']) for c in r.SETS['main']])]:
 paired=[(ds,arm,id) for ds,arm,id in jobs if all(new.get(f'{m}|{ds}|{arm}|{id}',{}).get('prediction') in b.ACTIONS for m in r.MODELS)]
 print('\nSECTION',section,'paired',len(paired),'/',len(jobs))
 if not paired:continue
 for model in (*r.MODELS,'liquid/d1.3-ultra','baseten/bison-1','liquid/d1.2','perplexity/pplx-decider-v1.2'):
  indexed={};cases=[];lat=[];cost=0
  for ds,arm,id in paired:
   case=next(c for c in r.SETS[ds] if c['id']==id); cases.append(case)
   if model in r.MODELS:record=new[f'{model}|{ds}|{arm}|{id}']
   elif model in ('liquid/d1.3-ultra','baseten/bison-1'):record=prior.get(f'{model}|{ds}|{arm}|{id}',{})
   else:record=old[ds].get(f'{model}|'+(f'{arm}|' if ds=='main' else '')+id,{})
   indexed[id]=record
   if record.get('latency_seconds') is not None:lat.append(record['latency_seconds'])
   cost+=(record.get('usage') or {}).get('cost',0) or 0
  s=b.score(cases,indexed);watch=sum(indexed[c['id']].get('prediction') in ('look','reply') or c['event']['reply_to']=='Мила' or 'Мила' in c['event']['mentions'] for c in cases)
  print(model,'scored',s['scored'],'matrix',s['confusion_actual_rows'],'watch',watch,'false_reply',len(s['false_reply_ids']),'missed_direct',s['missed_direct_request_ids'],'wrong',s['wrong_ids'],'median',round(median(lat),3) if lat else None,'cost',cost)
