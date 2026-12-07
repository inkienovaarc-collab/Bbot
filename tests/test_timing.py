"""Timing records are best-effort, scoped and do not alter automation state."""
import asyncio
import re
import sqlite3
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, timing


class TimingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.old=db.DB_PATH
        db.DB_PATH=Path(self.tmp.name)/'test.sqlite3'; db.init_db()
        with db.connect() as conn:
            conn.execute("INSERT INTO campaigns(id,name,product,target_count,company,inquiry_message,state,stage,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", ('c','C','bike',1,'Buyer','private message','RUNNING','Original stage',db.now(),db.now()))
            conn.execute("INSERT INTO suppliers(campaign_id,name,profile_url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)", ('c','Vendor','https://vendor.example','FAILED',db.now(),db.now()))
            self.sid=conn.execute('SELECT id FROM suppliers').fetchone()[0]

    async def asyncTearDown(self):
        db.DB_PATH=self.old; self.tmp.cleanup()

    def events(self):
        with db.connect() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM events WHERE stage=? ORDER BY id',('TIMING',))]

    async def test_nested_spans_have_supplier_scope_and_preserve_stage(self):
        @timing.timed('Page readiness')
        async def page(): return True
        with timing.measure('Supplier work','c',self.sid) as outer:
            await page(); outer.supplier_status()
        rows=self.events()
        self.assertEqual(len(rows),2)
        self.assertTrue(all(r['supplier_id']==self.sid for r in rows))
        self.assertIn('status FAILED',rows[-1]['message'])
        self.assertEqual(db.campaign('c')['stage'],'Original stage')
        self.assertNotIn('private message',str(rows))
        self.assertNotIn('vendor.example',str(rows))

    async def test_pause_is_separate_for_all_nested_spans(self):
        with timing.measure('outer','c',self.sid):
            with timing.measure('inner'):
                await asyncio.sleep(.02)
                with timing.checkpoint_pause():
                    await asyncio.sleep(.08)
        for row in self.events():
            match=re.search(r'active ([0-9.]+) s \| checkpoint pause ([0-9.]+) s',row['message'])
            self.assertIsNotNone(match)
            self.assertGreaterEqual(float(match.group(2)),.06)
            self.assertGreaterEqual(float(match.group(1)),.01)

    async def test_errors_and_cancellation_are_recorded_without_exception_text(self):
        with self.assertRaisesRegex(ValueError,'secret value'):
            with timing.measure('failed','c',self.sid): raise ValueError('secret value')
        async def operation():
            with timing.measure('cancelled','c',self.sid): await asyncio.sleep(30)
        task=asyncio.create_task(operation()); await asyncio.sleep(.01); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        messages=[r['message'] for r in self.events()]
        self.assertIn(' | error',messages[0]); self.assertIn(' | cancelled',messages[1])
        self.assertNotIn('secret value',str(messages))

    async def test_logging_failure_does_not_mask_original_result_or_error(self):
        with patch('app.timing.db.log_timing',side_effect=RuntimeError('storage failed')):
            with timing.measure('ok','c'):
                result=42
            with self.assertRaisesRegex(ValueError,'original'):
                with timing.measure('bad','c'): raise ValueError('original')
        self.assertEqual(result,42)

    async def test_search_result_outcome_distinguishes_not_found(self):
        @timing.timed('Find supplier',supplier_arg=0,result_hint='found')
        async def find(supplier_id): return None
        self.assertIsNone(await find(self.sid))
        self.assertIn('status NOT_FOUND',self.events()[0]['message'])

    async def test_locked_database_drops_optional_timing_without_blocking(self):
        conn=sqlite3.connect(db.DB_PATH,timeout=0)
        try:
            conn.execute('BEGIN IMMEDIATE')
            start=time.monotonic()
            with timing.measure('locked','c',self.sid): pass
            self.assertLess(time.monotonic()-start,1)
        finally:
            conn.rollback(); conn.close()
        self.assertEqual(self.events(),[])
        self.assertEqual(db.campaign('c')['stage'],'Original stage')

    async def test_standalone_supplier_operation_gets_campaign_scope(self):
        @timing.timed('Form preparation',supplier_arg=0)
        async def work(supplier_id): return {'status':'PREPARED_FOR_REVIEW'}
        await work(supplier_id=self.sid)
        row=self.events()[0]
        self.assertEqual(row['supplier_id'],self.sid)
        self.assertIn('status PREPARED_FOR_REVIEW',row['message'])
