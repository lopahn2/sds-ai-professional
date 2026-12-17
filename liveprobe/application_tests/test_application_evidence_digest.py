"""Application 근거 수집 situation summary (2026-11-28): cited lines only, once per collection, shown in the stage view.

합성 identity·격리 tmp SQLite만 사용한다. 실제 모델·실행기·클러스터 호출 없음.
"""
import unittest

from test_core_support import Harness, HUMAN, PREFIX


class FakeProvider:
    def __init__(self, lines):
        self.lines, self.calls = lines, 0

    def complete(self, **kwargs):
        from types import SimpleNamespace
        self.calls += 1
        assert '"ALLOWED_REFS"' in kwargs['prompt'] and kwargs['effort'] == 'low'
        return SimpleNamespace(data={'lines': self.lines})


class EvidenceDigestTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def seed(self, state='analyzing'):
        from app.application.storage import Incident
        with self.h.app.state.store.transaction() as session:
            session.add(Incident(id='inc1', state=state, created_at=1000.0, document={
                'environment': 'dev', 'service': 'inventory', 'system': 'samsung-trade', 'reason': '재고 예약 실패',
                'stages': [], 'error': None, 'data': {
                    'collection': {'evidence': [
                        {'id': 'E1-inventory', 'source': 'pod_log', 'service': 'inventory', 'environment': 'dev', 'text': 'ArithmeticException'},
                        {'id': 'E2-inventory', 'source': 'deployment', 'service': 'inventory', 'environment': 'dev', 'text': '1/1 ready'}]},
                    'analysis_routing': {'observed_exception_frames': [['java.lang.ArithmeticException', 'AppFault.reserve']]}}}))

    def test_mixed_citations_are_dropped_and_the_digest_attempt_is_stored_once(self):
        from app.application.display_readings import digest_once
        self.seed()
        control = self.h.app.state.control
        good = [{'text_ko': '재고 예약 요청이 0으로 나누기 예외로 실패합니다.', 'refs': ['E1-inventory']},
                {'text_ko': 'Pod는 준비 상태를 유지합니다.', 'refs': ['E2-inventory', 'E9-made-up']},
                {'text_ko': '같은 예외가 반복해서 기록됩니다.', 'refs': ['E1-inventory']},
                {'text_ko': '근거가 없는 줄입니다.', 'refs': ['E9-made-up']}]
        provider = FakeProvider(good)
        self.assertTrue(digest_once(control, lambda: provider))
        self.assertFalse(digest_once(control, lambda: provider))          # once per collection
        self.assertEqual(provider.calls, 1)
        view = self.h.client.get(PREFIX + '/incidents/inc1?view=stage', headers=HUMAN).json()
        digest = view['data']['evidence_digest']
        self.assertEqual(digest, {'state': 'omitted', 'lines': []})
        self.assertEqual(view['data']['exception_frames'], [{'type': 'java.lang.ArithmeticException', 'frame': 'AppFault.reserve'}])

    def test_too_few_lines_are_omitted_and_finished_incidents_are_skipped(self):
        from app.application.display_readings import digest_once
        self.seed()
        control = self.h.app.state.control
        self.assertTrue(digest_once(control, lambda: FakeProvider([{'text_ko': '한 줄뿐입니다.', 'refs': ['E1-inventory']}])))
        view = self.h.client.get(PREFIX + '/incidents/inc1?view=stage', headers=HUMAN).json()
        self.assertEqual(view['data']['evidence_digest'], {'state': 'omitted', 'lines': []})
        with self.h.app.state.store.transaction() as session:
            from app.application.storage import Incident
            row = session.get(Incident, 'inc1')
            row.state = 'completed'
            doc = dict(row.document); data = dict(doc['data']); data.pop('evidence_digest'); doc['data'] = data; row.document = doc
        self.assertFalse(digest_once(control, lambda: FakeProvider([])))


if __name__ == '__main__':
    unittest.main()
