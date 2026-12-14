import json
import unittest
from unittest.mock import patch
import benchmark as b

class BenchmarkTests(unittest.TestCase):
    def test_dataset_and_pairs(self):
        cases=b.load_cases(); self.assertGreaterEqual(len(cases),60)
        pairs=[c for c in cases if c['category'].startswith('matched_')]
        self.assertEqual(len(pairs),12)
        history_pairs=[c for c in cases if c['category']=='history_only_pair']
        self.assertGreaterEqual(len(history_pairs),10)
        for first,second in zip(history_pairs[::2],history_pairs[1::2]):
            self.assertEqual(first['event'],second['event'])
            self.assertEqual(first['relationships'],second['relationships'])
            self.assertNotEqual(first['history'],second['history'])
            self.assertNotEqual(first['label'],second['label'])
        for first,second in zip(pairs[::2],pairs[1::2]):
            self.assertEqual(first['event']['text'],second['event']['text'])
            self.assertNotEqual(first['label'],second['label'])

    def test_no_labels_in_payload_and_history_condition(self):
        case=b.load_cases()[0]
        for variant in ('event','history'):
            request=b.payload(case,variant,'example/model')
            self.assertNotIn('label',json.dumps(request))
            self.assertNotIn('category',json.dumps(request))
            self.assertNotIn('id',request['state'])
            self.assertEqual('history' in request['state'],variant=='history')

    def test_parse_fails_closed(self):
        self.assertEqual(b.parse_response({'answers':{'action':{'type':'choice','choice':'reply'}}}),'reply')
        for response in ({},{'answers':{'action':{'type':'choice','choice':'unknown'}}}, {'answers':{'action':{'type':'noul','choice':'reply'}}}):
            with self.assertRaises((ValueError,KeyError)): b.parse_response(response)

    def test_scoring_missing_and_watch(self):
        cases=b.load_cases()[:3]
        cases[0]['label']='look'; cases[1]['label']='reply'; cases[2]['label']='ignore'
        result=b.score(cases,{cases[0]['id']:{'prediction':'reply'},cases[1]['id']:{'prediction':'ignore'},cases[2]['id']:{'prediction':None}})
        self.assertEqual(result['scored'],2); self.assertEqual(result['coverage'],2/3)
        self.assertEqual(result['watch']['tp'],1); self.assertEqual(result['watch']['fn'],1)
        self.assertEqual(result['predicted_watch_including_reply'],1)
        self.assertEqual(result['errors_or_missing'],[cases[2]['id']])
        self.assertEqual(result['false_reply_ids'],[cases[0]['id']])

    def test_supplement_has_identical_events_and_history(self):
        cases=json.loads((b.HERE / "friend_supplement.json").read_text())
        self.assertEqual(len(cases),32)
        for start in range(0,32,4):
            group=cases[start:start+4]
            self.assertTrue(all(c["event"]==group[0]["event"] and c["history"]==group[0]["history"] for c in group))
            self.assertEqual(len({json.dumps(c["relationships"],sort_keys=True) for c in group}),4)
            self.assertNotIn("category", b.state_for(group[0],"history"))

    def test_low_activity_history_and_labels(self):
        cases=json.loads((b.HERE / "low_activity.json").read_text())
        self.assertEqual(len(cases),60)
        self.assertEqual(sum(c["label"]=="reply" for c in cases),4)
        for c in cases[5:]: self.assertEqual(len(c["history"]),5)
        self.assertTrue(all(c["relationships"]["group"]=="обычная" for c in cases))

    def test_mock_api(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self): return b'{"answers":{"action":{"type":"choice","choice":"look"}},"usage":{"total_tokens":10}}'
        with patch.object(b.urllib.request,'urlopen',return_value=Response()):
            self.assertEqual(b.request_decision(b.payload(b.load_cases()[0],'event','x'),'dummy',3),('look',{'total_tokens':10},None))

if __name__=='__main__': unittest.main()
