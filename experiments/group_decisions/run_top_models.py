#!/usr/bin/env python3
"""Evaluate two selected decision models on frozen synthetic datasets."""
import argparse
import concurrent.futures
import hashlib
import json
from io import StringIO
from pathlib import Path
from dotenv import dotenv_values
import benchmark as b
import run_full

MODELS=('liquid/d1.3-ultra','baseten/bison-1')
SETS={'main':b.load_cases(), 'friends':json.loads((b.HERE/'friend_supplement.json').read_text()), 'low':json.loads((b.HERE/'low_activity.json').read_text())}
original=b.state_for
def state_with_length(case,variant):
    state=original(case,variant)
    if variant=='history': state['history']=case['history'][-5:] if case['category']=='low_activity' else case['history'][-4:]
    return state
b.state_for=state_with_length

def main():
    p=argparse.ArgumentParser();p.add_argument('--use-env-file',action='store_true');p.add_argument('--output',type=Path,required=True);p.add_argument('--workers',type=int,default=3);a=p.parse_args()
    if not a.use_env_file: p.error('explicit --use-env-file required')
    if not 1<=a.workers<=3: p.error('workers must be between 1 and 3')
    key=''
    with open('.env',encoding='utf-8') as f:
        for line in f:
            if line.lstrip().startswith('DECISION_API_KEY='):
                key=dotenv_values(stream=StringIO(line),interpolate=False).get('DECISION_API_KEY') or ''
    if not key: p.error('decision API key unavailable')
    signature=hashlib.sha256(json.dumps({'sets':SETS,'models':MODELS,'instructions':b.INSTRUCTIONS,'criteria':b.CRITERIA,'history_length_main':4,'history_length_low':5},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    results={}
    if a.output.exists():
        saved=json.loads(a.output.read_text())
        if saved['signature']!=signature: p.error('resume fingerprint mismatch')
        results=saved['results']
    jobs=[(m,ds,arm,c) for m in MODELS for ds,cases in SETS.items() for arm in (('event','history') if ds=='main' else ('history',)) for c in cases]
    pending=[(m,ds,arm,c) for m,ds,arm,c in jobs if results.get(f'{m}|{ds}|{arm}|{c["id"]}',{}).get('prediction') not in b.ACTIONS]
    print(f'total={len(jobs)} remaining={len(pending)} workers={a.workers}',flush=True)
    a.output.parent.mkdir(parents=True,exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        futures={pool.submit(run_full.run,c,arm,m,key):(m,ds,arm,c['id']) for m,ds,arm,c in pending}
        for future in concurrent.futures.as_completed(futures):
            m,ds,arm,id=futures[future];results[f'{m}|{ds}|{arm}|{id}']=future.result()
            tmp=a.output.with_suffix('.tmp');tmp.write_text(json.dumps({'signature':signature,'models':MODELS,'results':results},ensure_ascii=False,indent=2)+'\n');tmp.replace(a.output)
            if len(results)%20==0 or len(results)==len(jobs): print(f'completed={len(results)}/{len(jobs)} errors={sum(x["prediction"] is None for x in results.values())}',flush=True)
if __name__=='__main__': main()
