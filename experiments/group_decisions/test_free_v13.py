"""Check free-only scheduling and synthetic request boundaries offline."""
import unittest
import run_free_v13 as r

class FreeTests(unittest.TestCase):
    def test_schedule(self):
        jobs=r.schedule();self.assertEqual(len(jobs),664);self.assertEqual(len(set(jobs)),664)
        self.assertEqual(len(r.PILOT),20)
        for first,second in zip(jobs[::2],jobs[1::2]):
            self.assertEqual(first[1:],second[1:]);self.assertEqual((first[0],second[0]),r.MODELS)

    def test_free_only_and_hidden_labels(self):
        for model,ds,arm,id in r.schedule()[:40]:
            case=next(x for x in r.SETS[ds] if x['id']==id)
            payload=r.make_payload(case,arm,model,ds)
            self.assertTrue(payload['model'].endswith(':free'))
            self.assertFalse(payload['provider']['allow_fallbacks'])
            self.assertEqual(payload['provider']['max_price'],{'prompt':0,'completion':0})
            for k in ('label','id','category','suite','condition','strict'): self.assertNotIn(k,payload['state'])
            self.assertEqual(payload['state']['history'],case['history'][-(5 if ds=='low' else 4):])

if __name__=='__main__':unittest.main()
