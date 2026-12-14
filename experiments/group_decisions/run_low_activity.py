#!/usr/bin/env python3
"""Run the frozen low-activity sequence with five preceding messages."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
from dotenv import dotenv_values
import benchmark as b
import run_full

parser=argparse.ArgumentParser(); parser.add_argument('--use-env-file',action='store_true'); args=parser.parse_args()
if not args.use_env_file: parser.error('explicit --use-env-file is required')
original_state_for=b.state_for
def state_with_five(case,variant):
    result=original_state_for(case,variant)
    if variant=='history': result['history']=case['history'][-5:]
    return result
b.state_for=state_with_five
cases=json.loads((b.HERE/'low_activity.json').read_text())
env=dotenv_values('.env',interpolate=False); key=env.get('DECISION_API_KEY') or ''; configured=env.get('DECISION_MODEL') or ''
if not key or not configured: raise SystemExit('Decision key or model missing')
models=list(dict.fromkeys([configured,'perplexity/pplx-decider-v1.2','liquid/d1.2','typesafe/jev-1.14']))
signature=hashlib.sha256(json.dumps({'cases':cases,'models':models,'instructions':b.INSTRUCTIONS,'criteria':b.CRITERIA,'history_length':5},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
path=b.HERE/'low_activity_results.json'; results={}
if path.exists():
 saved=json.loads(path.read_text());
 if saved['signature']!=signature: raise SystemExit('Resume fingerprint mismatch')
 results=saved['results']
jobs=[(m,c) for m in models for c in cases if results.get(f'{m}|{c["id"]}',{}).get('prediction') not in b.ACTIONS]
print(f'models={models} cases={len(cases)} total={len(models)*len(cases)} remaining={len(jobs)}',flush=True)
with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
 futures={pool.submit(run_full.run,c,'history',m,key):(m,c['id']) for m,c in jobs}
 for future in concurrent.futures.as_completed(futures):
  m,id=futures[future];results[f'{m}|{id}']=future.result()
  tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps({'signature':signature,'models':models,'results':results},ensure_ascii=False,indent=2)+'\n');tmp.replace(path)
  if len(results)%20==0:print(f'completed={len(results)} errors={sum(x["prediction"] is None for x in results.values())}',flush=True)
print('complete',flush=True)
