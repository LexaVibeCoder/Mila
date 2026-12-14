#!/usr/bin/env python3
"""Run the frozen synthetic benchmark with bounded concurrency and resumable output."""
import argparse
import concurrent.futures
import hashlib
import json
import os
import threading
import time
import urllib.error
from pathlib import Path
import benchmark as b

lock=threading.Lock()
next_start=0.0

def run(case, arm, model, key):
    global next_start
    started=time.monotonic()
    for attempt in range(3):
        with lock:
            now=time.monotonic(); delay=max(0,next_start-now); next_start=max(now,next_start)+0.4
        time.sleep(delay)
        try:
            choice,usage,probabilities=b.request_decision(b.payload(case,arm,model),key,45)
            return {'prediction':choice,'usage':usage,'probabilities':probabilities,'latency_seconds':round(time.monotonic()-started,3),'attempts':attempt+1}
        except urllib.error.HTTPError as e:
            error=f'HTTP {e.code}'
            if e.code not in (429,500,502,503,504): break
        except (urllib.error.URLError,TimeoutError,ValueError,KeyError,TypeError,AttributeError) as e:
            error=type(e).__name__
            if isinstance(e,(ValueError,KeyError,TypeError,AttributeError)): break
        if attempt<2: time.sleep(3*(attempt+1))
    return {'prediction':None,'error':error,'latency_seconds':round(time.monotonic()-started,3),'attempts':attempt+1}


def main():
    p=argparse.ArgumentParser(); p.add_argument('--use-env-file',action='store_true'); p.add_argument('--output',type=Path,required=True); p.add_argument('--workers',type=int,default=3); p.add_argument('--smoke',action='store_true'); args=p.parse_args()
    if not 1<=args.workers<=3: p.error('workers must be between 1 and 3')
    if args.use_env_file:
        from dotenv import dotenv_values
        env=dotenv_values('.env',interpolate=False); key=env.get('DECISION_API_KEY') or ''; configured=env.get('DECISION_MODEL') or ''
    else:
        key=os.environ.get('DECISION_API_KEY',''); configured=os.environ.get('DECISION_MODEL','')
    if not key or not configured: p.error('decision key and configured model required')
    models=list(dict.fromkeys([configured,'perplexity/pplx-decider-v1.2','liquid/d1.2','typesafe/jev-1.14']))
    cases=b.load_cases(); cases=cases[:1] if args.smoke else cases
    frozen={'cases':cases,'models':models,'instructions':b.INSTRUCTIONS,'criteria':b.CRITERIA,'schema':1}
    signature=hashlib.sha256(json.dumps(frozen,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    results={}
    if args.output.exists():
        saved=json.loads(args.output.read_text());
        if saved['signature']!=signature: p.error('resume fingerprint mismatch')
        results=saved['results']
    jobs=[(m,a,c) for m in models for a in ('event','history') for c in cases]
    pending=[(m,a,c) for m,a,c in jobs if results.get(f'{m}|{a}|{c["id"]}',{}).get('prediction') not in b.ACTIONS]
    print(f'models={models} cases={len(cases)} total={len(jobs)} remaining={len(pending)} workers={args.workers}',flush=True)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(run,c,a,m,key):(m,a,c['id']) for m,a,c in pending}
        for future in concurrent.futures.as_completed(futures):
            m,a,cid=futures[future]; results[f'{m}|{a}|{cid}']=future.result()
            tmp=args.output.with_suffix('.tmp'); tmp.write_text(json.dumps({'signature':signature,'models':models,'results':results},ensure_ascii=False,indent=2)+'\n'); tmp.replace(args.output)
            done=len(results); errors=sum(r['prediction'] is None for r in results.values())
            if done%20==0 or done==len(jobs): print(f'completed={done}/{len(jobs)} errors={errors}',flush=True)
    for m in models:
        for arm in ('event','history'):
            subset={c['id']:results.get(f'{m}|{arm}|{c["id"]}',{}) for c in cases}
            report=b.score(cases,subset)
            print(json.dumps({'model':m,'arm':arm,**report},ensure_ascii=False),flush=True)

if __name__=='__main__': main()
