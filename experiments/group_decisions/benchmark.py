#!/usr/bin/env python3
"""Evaluate synthetic group decisions without importing Mila or its configuration."""
import argparse
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ACTIONS = ('ignore', 'look', 'reply')
INSTRUCTIONS = ('Вы выбираете действие Милы для последнего сообщения синтетической группы. '
 'Обращение, ответ или продолжение разговора с Милой требует reply; открытое приглашение '
 'связанное с известным опытом Милы тоже reply. Связанные, но не требующие ответа '
 'или неоднозначные сообщения — look. В группе близких друзей или при разговоре с близкими друзьями Мила может активно вступить в интересную общую беседу без приглашения. Дружба сама по себе не требует ответа: учитывайте приватность, явное нежелание обсуждать, закрытую тему и неинтересные сообщения. Посторонние сообщения и разговоры других — ignore. '
 'Упоминание имени в цитате или названии не является обращением. reply включает look. '
 'Используйте только предоставленные сведения, не предполагайте будущие сообщения.')
CRITERIA = {'ignore':'Не смотреть и не отвечать', 'look':'Посмотреть, но не отвечать', 'reply':'Посмотреть и ответить'}


def load_cases(path=HERE / 'cases.json'):
    data = json.loads(path.read_text(encoding='utf-8'))
    seen = set()
    for c in data:
        if c['id'] in seen or c['label'] not in ACTIONS or c['suite'] not in ('challenge', 'sequence'):
            raise ValueError('Invalid or duplicate case')
        seen.add(c['id'])
    return data


def state_for(case, variant):
    state = {'identity': 'Мила', 'relationships': case['relationships'], 'event': case['event']}
    if variant == 'history':
        state['history'] = case['history'][-4:]
    return state


def payload(case, variant, model):
    return {'model':model, 'state':state_for(case,variant), 'questions':{'action':{
        'type':'choice','instructions':INSTRUCTIONS,'criteria':CRITERIA}}}


def parse_response(data):
    answer = data['answers']['action']
    if answer.get('type') != 'choice' or answer.get('choice') not in ACTIONS:
        raise ValueError('Invalid decision response')
    return answer['choice']


def rules(case):
    event=case['event']; text=event['text'].lower()
    if event['reply_to'] == 'Мила' or 'Мила' in event['mentions']:
        return 'reply'
    if event['reply_to']:
        return 'ignore'
    if case['history'] and ('?' not in text):
        return 'look'
    return 'ignore'


def score(cases, results):
    matrix={a:{b:0 for b in ACTIONS} for a in ACTIONS}
    wrong=[]; missed=[]; false=[]; latencies=[]; usage=[]
    for c in cases:
        r=results.get(c['id']); pred=r.get('prediction') if r else None
        if pred not in ACTIONS: continue
        actual=c['label']; matrix[actual][pred]+=1
        if actual != pred: wrong.append(c['id'])
        if c['direct_request'] and pred!='reply': missed.append(c['id'])
        if actual!='reply' and pred=='reply': false.append(c['id'])
        if r.get('latency_seconds') is not None: latencies.append(r['latency_seconds'])
        if r.get('usage') is not None: usage.append(r['usage'])
    n=sum(sum(row.values()) for row in matrix.values())
    def metric(positives):
        tp=sum(matrix[a][p] for a in positives for p in positives)
        fp=sum(matrix[a][p] for a in ACTIONS if a not in positives for p in positives)
        fn=sum(matrix[a][p] for a in positives for p in ACTIONS if p not in positives)
        return {'precision':tp/(tp+fp) if tp+fp else None,'recall':tp/(tp+fn) if tp+fn else None,'tp':tp,'fp':fp,'fn':fn}
    return {'total':len(cases),'scored':n,'coverage':n/len(cases) if cases else None,
            'errors_or_missing':[c['id'] for c in cases if results.get(c['id'],{}).get('prediction') not in ACTIONS],
            'confusion_actual_rows':matrix,'per_action':{a:metric({a}) for a in ACTIONS},
            'watch':metric({'look','reply'}),'reply':metric({'reply'}),
            'predicted_watch_including_reply':sum(matrix[a][p] for a in ACTIONS for p in ('look','reply')),
            'wrong_ids':wrong,'missed_direct_request_ids':missed,'false_reply_ids':false,
            'mean_latency_seconds':sum(latencies)/len(latencies) if latencies else None,'usage_records':usage}


def request_decision(body, key, timeout):
    req=urllib.request.Request('https://openrouter.ai/api/alpha/decisions',
        data=json.dumps(body,ensure_ascii=False).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=timeout) as response:
        data=json.load(response)
    return parse_response(data), data.get('usage'), data['answers']['action'].get('probabilities')


def main():
    p=argparse.ArgumentParser(); p.add_argument('--mode',choices=('rules','model'),default='rules')
    p.add_argument('--model'); p.add_argument('--variant',choices=('event','history'),default='event')
    p.add_argument('--suite',choices=('all','challenge','sequence'),default='all')
    p.add_argument('--limit',type=int,default=10); p.add_argument('--retries',type=int,default=1)
    p.add_argument('--timeout',type=float,default=30); p.add_argument('--interval',type=float,default=3.1); p.add_argument('--output',type=Path)
    args=p.parse_args()
    if not 1<=args.limit<=200 or not 0<=args.retries<=2 or not 1<=args.timeout<=120 or not 3.1<=args.interval<=120: p.error('invalid safe limits')
    if args.mode=='model' and (not args.model or not args.output): p.error('model mode requires --model and --output')
    key=os.environ.get('OPENROUTER_API_KEY','') if args.mode=='model' else ''
    if args.mode=='model' and not key: p.error('OPENROUTER_API_KEY must be set in process environment')
    cases=load_cases(); cases=[c for c in cases if args.suite=='all' or c['suite']==args.suite]
    signature=hashlib.sha256(json.dumps({'cases':cases,'variant':args.variant,'model':args.model,'instructions':INSTRUCTIONS,'criteria':CRITERIA},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    results={}
    if args.output and args.output.exists():
        saved=json.loads(args.output.read_text(encoding='utf-8'))
        if saved['signature']!=signature: p.error('resume data does not match dataset or settings')
        results=saved['results']
    attempted=0; last_request=None; rate_limited=False
    for c in cases:
        if results.get(c['id'],{}).get('prediction') in ACTIONS: continue
        if attempted>=args.limit: break
        attempted+=1
        if args.mode=='rules': results[c['id']]={'prediction':rules(c)}
        else:
            started=time.monotonic(); result={'prediction':None,'error':'request failed'}
            for attempt in range(args.retries+1):
                try:
                    if last_request is not None:
                        time.sleep(max(0,args.interval-(time.monotonic()-last_request)))
                    last_request=time.monotonic()
                    prediction,usage,probabilities=request_decision(payload(c,args.variant,args.model),key,args.timeout)
                    result={'prediction':prediction,'usage':usage,'probabilities':probabilities}; break
                except urllib.error.HTTPError as exc:
                    result={'prediction':None,'error':f'HTTP {exc.code}'}
                    if exc.code == 429:
                        rate_limited=True; break
                    if attempt<args.retries: time.sleep(1)
                except (urllib.error.URLError,TimeoutError,ValueError,KeyError,TypeError,AttributeError) as exc:
                    result={'prediction':None,'error':type(exc).__name__}
                    if attempt<args.retries: time.sleep(1)
            result['latency_seconds']=round(time.monotonic()-started,4); results[c['id']]=result
        if args.output:
            args.output.parent.mkdir(parents=True,exist_ok=True)
            args.output.write_text(json.dumps({'signature':signature,'results':results},ensure_ascii=False,indent=2)+'\n')
        if rate_limited: break
    print(json.dumps(score(cases,results),ensure_ascii=False,indent=2))

if __name__=='__main__': main()
