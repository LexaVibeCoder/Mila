"""Offline checks for the additional frozen-model comparison."""
import unittest
import benchmark as b
import run_top_models as top

class TopModelTests(unittest.TestCase):
    def test_exact_frozen_schedule(self):
        self.assertEqual(len(top.SETS['main']),120)
        self.assertEqual(len(top.SETS['friends']),32)
        self.assertEqual(len(top.SETS['low']),60)
        self.assertEqual(len(top.MODELS)*(2*120+32+60),664)

    def test_payload_and_history_lengths(self):
        for name, length in (('main',4),('friends',4),('low',5)):
            for case in top.SETS[name]:
                state=b.payload(case,'history',top.MODELS[0])['state']
                self.assertEqual(state['history'],case['history'][-length:])
                for private in ('id','label','suite','category','direct_request','strict','condition'):
                    self.assertNotIn(private,state)

if __name__=='__main__': unittest.main()
