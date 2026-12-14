#!/usr/bin/env python3
"""Summarize synthetic benchmark results and the offline watch-routing simulation."""
import json
from collections import Counter
from pathlib import Path
import benchmark as b

cases=b.load_cases(); raw=json.loads((b.HERE/'results.json').read_text()); results=raw['results']
for model in raw['models']:
 print('\nMODEL',model)
 for arm in ('event','history'):
  indexed={c['id']:results.get(f'{model}|{arm}|{c["id"]}',{}) for c in cases}
  report=b.score(cases,indexed)
  print(arm,'coverage',report['scored'],'matrix',report['confusion_actual_rows'],'watch',report['watch'],'reply',report['reply'],'missed_direct',len(report['missed_direct_request_ids']),'false_reply',len(report['false_reply_ids']))
  if arm=='history':
   counts=Counter(); misses=[]
   for c in cases:
    r=indexed[c['id']]; pred=r.get('prediction')
    if pred not in b.ACTIONS: continue
    watch=pred in ('look','reply') or c['event']['reply_to']=='Мила' or 'Мила' in c['event']['mentions']
    counts['watched']+=watch
    counts['ignore_label_watched']+=watch and c['label']=='ignore'
    if c['label']=='reply':
     counts['expected_reply_'+pred]+=1
     if not watch: misses.append(c['id'])
   print('watch routing',dict(counts),'missed_expected_reply',misses)
   for category in ('history_only_pair','friend_interest_pair','friend_no_invitation','sequence'):
    group=[c for c in cases if c['category']==category]; s=b.score(group,indexed)
    print(category,s['scored'],'/',len(group),'matrix',s['confusion_actual_rows'],'wrong',s['wrong_ids'])
  print('mean latency',report['mean_latency_seconds'],'cost',sum(x.get('cost',0) or 0 for x in report['usage_records']))
 if (b.HERE/'friend_results.json').exists():
  friendcases=json.loads((b.HERE/'friend_supplement.json').read_text()); fr=json.loads((b.HERE/'friend_results.json').read_text())['results']
  for condition in ('neutral','close_group','both_close','sender_close'):
   data=[c for c in friendcases if c['condition']==condition]
   preds=[fr.get(f'{model}|{c["id"]}',{}).get('prediction') for c in data]
   print('supplement',condition,'open',preds[:5],'controls',preds[5:])
