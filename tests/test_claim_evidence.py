import base64
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'aftercare/scripts'))
import claim_evidence as evidence


class ClaimEvidenceTests(unittest.TestCase):
    order = '111-0000000-0000000'
    options = {'stage': 'appeal', 'scenario': 'delivery'}

    def test_local_checklist_does_not_contact_model(self):
        model = Mock()
        result = evidence.plan(self.order, self.options, {}, model)
        self.assertTrue(result['ok'])
        self.assertIn('pod', [item['kind'] for item in result['checklist']])
        model.assert_not_called()

    def test_bad_attachment_rejected(self):
        for data in ('!', base64.b64encode(b'<svg/>').decode()):
            with self.assertRaises(ValueError):
                evidence.decode_files([{'kind': 'chat', 'data': data}])

    def test_export_numbers_evidence_and_escapes_svg(self):
        data = base64.b64encode(b'\x89PNG\r\n\x1a\nsynthetic').decode()
        attachment = {'kind': 'tracking', 'data': data, 'caption': '<script>never</script>'}
        model = Mock(return_value=(True, '{"reply":"Draft cites E01.","review":["Check dates"]}'))
        args = dict(self.options, facts='The carrier recorded a delivery status.', chat='Example conversation',
                    use_ai=True, files=[attachment])
        with tempfile.TemporaryDirectory() as directory, patch.object(evidence, 'pictures', return_value=iter([(100, 100, 'AA==')])), patch.object(evidence, 'render_pdf') as render:
            root = Path(directory)
            result = evidence.export(self.order, args, {}, model, root)
            file = root / 'claim-evidence' / result['svg_url'].split('/')[-2] / 'evidence.svg'
            ElementTree.parse(file)
            self.assertIn('&lt;script&gt;', file.read_text(encoding='utf-8'))
            self.assertIn('E01', result['reply'])
            self.assertEqual(len(render.call_args.args[0]), 2)
            self.assertNotIn(data, model.call_args.args[1][1]['content'])
