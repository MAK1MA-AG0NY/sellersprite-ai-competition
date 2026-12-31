import base64
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'aftercare' / 'scripts'))
import claim_agent as agent

ORDER = '111-1234567-1234567'


class ClaimAgentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.case = agent.create(self.state, dict(order=ORDER, kind='atoz', reference='CLAIM-01', notes='Verify delivery.'))
        self.chat = Mock()
        self.api = SimpleNamespace(_chat=self.chat)
        self.mail = self.enterContext(patch('claim_agent_mail.context', return_value=dict(emails=[], raw={}, warnings=[])))

    def run_action(self, action, **payload):
        self.case = agent.run(self.api, {}, {'state':self.state}, self.case['id'], action, payload)

    def response(self, **payload):
        self.chat.return_value = (True,json.dumps(payload))

    def test_versions_are_independent_and_invalidate_after_evidence_change(self):
        from PIL import Image
        other = agent.create(self.state, dict(order=ORDER, kind='atoz', reference='CLAIM-02'))
        self.assertNotEqual(self.case['id'], other['id'])
        buffer = BytesIO()
        Image.new('RGB',(20,20)).save(buffer, format='PNG')
        raw = buffer.getvalue()
        self.run_action('material', name='source.png', caption='Check carrier date', data=base64.b64encode(raw).decode())
        self.assertEqual(self.case['status'],'verify')
        self.chat.assert_not_called()
        material = self.case['materials'][0]
        path, name = agent.file_for(self.state, self.case['id'], material['id']+'.png')
        self.assertEqual((name,path.read_bytes()),('source.png',raw))
        self.run_action('verify', material_id=material['id'], status='verified', note='Date visible on the original.')
        self.response(summary='Review date',strategy='Report verified date',timeline=['Date visible'],facts=[],conflicts=[],
                      needs=[dict(title='Carrier screenshot',purpose='Date',importance='high',how='Check original',status='available',material_id=material['id'])])
        self.run_action('analyze')
        self.assertEqual(self.case['status'],'ready')
        self.response(reply='See Exhibit 1.',limitations=[],manifest=[dict(material_id=material['id'],title='Carrier',caption='Date visible')])
        with patch.object(agent.E,'render_pdf',side_effect=lambda pages,dest: dest.write_bytes(b'%PDF-test')):
            self.run_action('generate')
        self.assertEqual(self.case['versions'][0]['manifest'][0]['ref'],'Exhibit 1')
        self.run_action('notes',notes='Updated statement')
        self.assertTrue(self.case['versions'][0]['stale'])
        self.assertIsNone(self.case['analysis'])
        self.assertEqual(agent.get(self.state,other['id'])['materials'],[])

    def test_incomplete_gate_and_manifest_validation(self):
        self.response(summary='No transport proof yet',strategy='Obtain carrier record',timeline=[],facts=[],conflicts=[],
                      needs=[dict(title='POD',purpose='Delivery',importance='high',how='Ask carrier',status='missing',material_id='')])
        self.run_action('analyze')
        self.assertEqual(self.case['status'],'waiting')
        with self.assertRaises(ValueError):
            self.run_action('generate')
        self.response(reply='See Exhibit 1.',limitations=[],manifest=[dict(material_id='invented',title='POD',caption='')])
        with self.assertRaises(RuntimeError):
            self.run_action('generate',allow_incomplete=True)
        self.assertEqual(agent.get(self.state,self.case['id'])['versions'],[])

    def test_context_change_invalidates_and_preserves_original(self):
        self.mail.return_value = dict(emails=[dict(raw_key='claim-1', text='Example', date='2026-12-01')],
                                      raw={'claim-1':b'exact raw'},warnings=[])
        self.run_action('context')
        path = self.state/'claim-agent'/self.case['id']/'mail'/'claim-1.eml'
        self.assertEqual(path.read_bytes(),b'exact raw')
        self.mail.return_value = dict(emails=[],raw={},warnings=['Mail offline'])
        self.run_action('context')
        self.assertEqual(len(self.case['emails']),1)
