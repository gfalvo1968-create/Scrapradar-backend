"""Offline completed-report recovery check.

Run from Scrapradar-backend with Board_Sense checked out at
fdb26f97cab90ab3b3bffd041b2e8df3ef9ac5b2:
    PYTHONPATH=/path/to/Board_Sense python tools/paid_completed_recovery_check.py

Uses a temporary SQLite database, mocked customer/payment verification and an
in-process HTTP bridge. No image analysis, external requests or live payments.
"""

import io, os, socket, unittest
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.error import HTTPError
from unittest.mock import patch
from uuid import uuid4
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import test_paid_report_recovery as report_fixture
from test_paid_case_lifecycle import SECRET
from routes import paid_case_lifecycle as board_lifecycle
from routes import paid_report_recovery as board_report
import paypal_checkout

class LocalIntegration(unittest.TestCase):
    def test_completed_report_exact_recovery(self):
        fixture = report_fixture.ReportTests('test_atomic_finish_and_recovery')
        fixture.setUp()
        try:
            intent, _ = fixture.paid()
            calls = []
            class LocalBridge:
                def open(self, req, timeout=None):
                    path = urlsplit(req.full_url).path
                    calls.append(path.rsplit('/', 1)[-1])
                    result = fixture.client.post(path, content=req.data, headers=dict(req.header_items()))
                    if result.status_code >= 400:
                        raise HTTPError(req.full_url, result.status_code, 'Denied', {}, io.BytesIO(result.content))
                    return io.BytesIO(result.content)
            env = {'BOARD_SENSE_ENV':'staging','RAILWAY_ENVIRONMENT_NAME':'staging',
                'BOARD_SENSE_PAID_REVIEW':'1','BOARD_SENSE_PAID_LIFECYCLE_PILOT':'1',
                'BOARD_SENSE_PAID_RECOVERY_PILOT':'1','BOARD_SENSE_PAID_BRIDGE_SECRET':SECRET,
                'BOARD_SENSE_REPORT_RECOVERY_KEY':'ab'*32,
                'SCRAPRADAR_PILOT_ORIGIN':'https://market.example.test','PAYPAL_ENVIRONMENT':'sandbox'}
            request = SimpleNamespace(headers={'authorization':'Bearer ' + 'x'*30})
            case = str(uuid4())
            payload = {'status':'success','mode':'same_board_multi_photo','photo_count':2,
                'views':[{'view_number':1,'grade':'MEDIUM'},{'view_number':2,'grade':'MEDIUM'}],
                'combined':{'view_number':1,'same_board_verification':{'block_reconciliation':False}}}
            with patch.dict(os.environ, env), patch.object(socket.socket,'connect',side_effect=RuntimeError('Network disabled')), \
                 patch.object(board_lifecycle,'build_opener',return_value=LocalBridge()), \
                 patch.object(board_report,'build_opener',return_value=LocalBridge()):
                session = board_report.PaidReportSession(request,intent,case,'a'*64,'c'*64)
                with board_lifecycle.PaidCaseReview(request,intent,'a'*64,new_case_id=case) as hold:
                    original = hold.complete_with_recovery(session,payload)
                first, second = session.recover(), session.recover()
                self.assertEqual(original,first)
                self.assertEqual(first,second)
                self.assertTrue(first['allowance_consumed'])
                self.assertEqual(calls,['reserve','finish','recover','recover','recover'])
                bad = board_report.PaidReportSession(request,intent,case,'a'*64,'d'*64)
                with self.assertRaises(board_lifecycle.PaidCaseDenied):
                    bad.recover()
                with paypal_checkout.connect() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM pilot_paid_reports').fetchone()[0],1)
                    self.assertEqual(db.execute("SELECT state FROM pilot_case_lifecycle WHERE case_id=?",(case,)).fetchone()[0],'completed')
        finally:
            fixture.tearDown()

if __name__ == '__main__':
    with patch.object(socket.socket, 'connect', side_effect=RuntimeError('Network disabled')):
        unittest.main(verbosity=2)
