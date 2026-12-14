#!/usr/bin/env python3
"""Run exact free variants on a fixed, paired, resumable synthetic schedule."""
import argparse
import hashlib
import json
import time
import urllib.error
import urllib.request
from io import StringIO
from pathlib import Path
from dotenv import dotenv_values
import benchmark as b

MODELS=('perplexity/pplx-decider-v1.3:free','perplexity/pplx-decider-flash-v1.3:free')
SETS={'main':b.load_cases(),'friends':json.loads((b.HERE/'friend_supplement.json').read_text()),'low':json.loads((b.HERE/'low_activity.json').read_text())}
PILOT=[('main','history',x) for x in ('g001','g010','g021','g042','g049','g061','g062','g073','g090','g091','g092','g093')]+[('friends','history',x) for x in ('s01-neutral','s01-close_group','s01-both_close','s01-sender_close','s06-neutral','s06-both_close')]+[('low','history',x) for x in ('l013','l033')]

def schedule():
    ordered=PILOT+[(ds,arm,c['id']) for ds in ('low','main','friends','main') for arm in (('event',) if ds=='main' and False else ('history',)) for c in SETS[ds]]
    ordered += [('main','event',c['id']) for c in SETS['main']]
    seen=set(); result=[]
    for ds,arm,id in ordered:
        k=(ds,arm,id)
        if k not in seen: seen.add(k);result.append(k)
    return [(m,ds,arm,id) for ds,arm,id in result for m in MODELS]

def make_payload(case,arm,model,ds):
    body=b.payload(case,arm,model)
    if arm=='history': body['state']['history']=case['history'][-5:] if ds=='low' else case['history'][-4:]
    body['provider']={'allow_fallbacks':False,'max_price':{'prompt':0,'completion':0}}
    return body

def main():
    p=argparse.ArgumentParser();p.add_argument('--use-env-file',action='store_true');p.add_argument('--output',type=Path,required=True);p.add_argument('--interval',type=float,default=3.3);a=p.parse_args()
    if not a.use_env_file or a.interval<3.3:p.error('explicit --use-env-file and interval >=3.3 required')
    key=''
    with open('.env',encoding='utf-8') as f:
        for line in f:
            if line.lstrip().startswith('DECISION_API_KEY='): key=dotenv_values(stream=StringIO(line),interpolate=False).get('DECISION_API_KEY') or ''
    if not key:p.error('decision API key unavailable')
    jobs=schedule(); signature=hashlib.sha256(json.dumps({'sets':SETS,'models':MODELS,'pilot':PILOT,'instructions':b.INSTRUCTIONS,'criteria':b.CRITERIA,'schema':1},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    results={}
    if a.output.exists():
        saved=json.loads(a.output.read_text())
        if saved['signature']!=signature:p.error('resume fingerprint mismatch')
        results=saved['results']
    print(f'total={len(jobs)} completed={sum(r.get("prediction") in b.ACTIONS for r in results.values())} pilot={len(PILOT)*2}',flush=True)
    a.output.parent.mkdir(parents=True,exist_ok=True);last=0
    for model,ds,arm,id in jobs:
        rid=f'{model}|{ds}|{arm}|{id}'
        if results.get(rid,{}).get('prediction') in b.ACTIONS:continue
        case=next(c for c in SETS[ds] if c['id']==id)
        body=make_payload(case,arm,model,ds)
        for attempt in range(2):
            time.sleep(max(0,a.interval-(time.monotonic()-last)));last=time.monotonic();start=last
            req=urllib.request.Request('https://openrouter.ai/api/alpha/decisions',data=json.dumps(body,ensure_ascii=False).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
            try:
                with urllib.request.urlopen(req,timeout=45) as response:data=json.load(response)
                pred=b.parse_response(data);usage=data.get('usage')
                if usage and (usage.get('cost') or 0)>0: raise ValueError('Nonzero usage cost')
                result={'prediction':pred,'probabilities':data['answers']['action'].get('probabilities'),'usage':usage,'latency_seconds':round(time.monotonic()-start,3)};break
            except urllib.error.HTTPError as e:
                result={'prediction':None,'error':f'HTTP {e.code}'}
                if e.code==429 and attempt==0:
                    try: source=json.load(e).get('error',{}).get('metadata',{}).get('limit_source','')
                    except (ValueError,TypeError,AttributeError): source=''
                    if source=='openrouter_free_tier_per_minute':
                        print('Minute rate limit; waiting 65 seconds once',flush=True);time.sleep(65);continue
                break
            except (urllib.error.URLError,TimeoutError,ValueError,KeyError,TypeError,AttributeError) as e:
                result={'prediction':None,'error':type(e).__name__};break
        results[rid]=result
        tmp=a.output.with_suffix('.tmp');tmp.write_text(json.dumps({'signature':signature,'models':MODELS,'results':results},ensure_ascii=False,indent=2)+'\n');tmp.replace(a.output)
        completed=sum(r.get('prediction') in b.ACTIONS for r in results.values())
        if completed%20==0 or completed==len(jobs):print(f'completed={completed}/{len(jobs)}',flush=True)
        if result['prediction'] is None:print('Stopped on error:',result['error'],flush=True);return
if __name__=='__main__':main()
