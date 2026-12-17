"""Retired Application incidents (2026-11-28): gone from lists, counts and waiting people; still readable by id.

합성 identity·격리 tmp SQLite만 사용한다. 모델·실행기·클러스터 호출 없음.
"""
import time
import unittest

from test_core_support import Harness, HUMAN, PREFIX


class ApplicationVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def seed(self):
        from app.application.storage import HiddenIncident, Incident
        with self.h.app.state.store.transaction() as session:
            for n, state in enumerate(('handoff', 'awaiting_user_test', 'analyzing', 'awaiting_user_test')):
                session.add(Incident(id=f'inc{n}', state=state, created_at=1000.0 + n, document={
                    'environment': 'dev', 'service': 'order', 'system': 'samsung-trade', 'reason': f'r{n}',
                    'stages': [], 'error': None, 'data': {}}))
            for iid in ('inc0', 'inc1', 'inc2'):
                session.add(HiddenIncident(incident_id=iid, batch='d1-test', hidden_at=time.time(), reason='retired'))

    def get(self, query=''):
        response = self.h.client.get(PREFIX + '/incidents' + query, headers=HUMAN)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_hidden_incidents_leave_lists_and_counts(self):
        self.seed()
        listed = self.get('?limit=50')
        self.assertEqual([i['id'] for i in listed['incidents']], ['inc3'])
        self.assertEqual(listed['total'], 1)
        self.assertEqual(listed['by_group']['handoff'], 0)
        control = self.h.app.state.control
        live = control.list_live_incidents(limit=50, offset=0, as_of=None)
        self.assertEqual([i['id'] for i in live['incidents']], ['inc3'])
        self.assertEqual(control.waiting_people(), {'awaiting_user_test': 1, 'awaiting_prd_approval': 0})
        self.assertEqual(self.h.client.get(PREFIX + '/incidents/inc0', headers=HUMAN).status_code, 200)


if __name__ == '__main__':
    unittest.main()
