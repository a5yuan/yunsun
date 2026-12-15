"""离线验证工作台正文、旧标记和写入失败；不启动应用。"""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.storage.workspace_store import WorkspaceStore
from src.workbench_service import WorkbenchService, WorkbenchError


class LocalDraftTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BOSS_DATA_DIR=str(root),
                                     BOSS_APPDATA_DIR=str(root / 'app')))
        self.assertEqual(WorkspaceStore().prepare()['state'], 'ready')
        self.db = sqlite3.connect(root / 'workspace.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            INSERT INTO jobs(id,platform,source_id,title,updated_at) VALUES
              ('legacy','boss','a',' 开发 ',1), ('empty','boss','b','  ',1),
              ('bad','boss','c','设计',1), ('fresh','boss','d','测试',1);
            INSERT INTO job_occurrences(file_key,row_no,job_id,fields_json)
              VALUES ('fake',0,'legacy','{"skills":["Python","SQL"]}');
            INSERT INTO job_reviews(job_id,drafted,submitted,review_json,updated_at) VALUES
              ('legacy',1,0,'{"note":"保留","tags":[1,2]}',1),
              ('bad',0,0,'broken',1);
        ''')

    def test_repair_and_read_back(self):
        service = WorkbenchService()
        ids = ['legacy', 'empty', 'bad', 'fresh']
        service.submit_batch('first', ids, 'prepare')
        batch = WorkbenchService().get_batch('first')
        items = {i['job_id']: i for i in batch['items']}
        self.assertEqual(items['empty']['reason'], 'DRAFT_EMPTY')
        self.assertEqual(items['bad']['result'], 'done')
        self.assertEqual(items['legacy']['reason'], 'DRAFTED')
        text = items['legacy']['draft_text']
        self.assertEqual(text, '您好，想了解一下「开发」岗位的工作内容和招聘流程，方便进一步沟通吗？')
        self.assertIn('测试', items['fresh']['draft_text'])
        rows = {key: (flag, data) for key, flag, data in self.db.execute(
            'SELECT job_id,drafted,review_json FROM job_reviews')}
        self.assertNotIn('empty', rows)
        self.assertEqual(rows['bad'][0], 1)
        self.assertEqual(json.loads(rows['bad'][1])['legacy_review_json'], 'broken')
        self.assertEqual(rows['fresh'][0], 1)
        self.assertEqual(json.loads(rows['legacy'][1]), {
            'note': '保留', 'tags': [1, 2], 'workbench_draft': text})
        service.submit_batch('second', ['legacy'], 'prepare')
        again = service.get_batch('second')['items'][0]
        self.assertEqual((again['reason'], again['draft_text']), ('ALREADY_DRAFTED', text))

    def test_missing_body_on_replay_can_be_repaired(self):
        service = WorkbenchService()
        service.submit_batch('original', ['fresh'], 'prepare')
        with self.db:
            self.db.execute("UPDATE job_reviews SET review_json = ? WHERE job_id = 'fresh'",
                            (json.dumps({'workbench_draft': '  '}),))
        batch = service.get_batch('original')
        item = batch['items'][0]
        self.assertEqual((item['result'], item['reason']), ('failed', 'DRAFT_MISSING'))
        self.assertNotIn('draft_text', item)
        self.assertEqual(batch['counts'], {'total': 1, 'done': 0, 'skipped': 0, 'failed': 1})
        self.assertEqual(batch['state'], 'failed')
        replay = service.submit_batch('original', ['fresh'], 'prepare')
        self.assertEqual(replay, {'replayed': True, 'batch': batch})
        self.assertEqual(self.db.execute('SELECT result, reason FROM workbench_items').fetchall(),
                         [('done', 'DRAFTED')])
        service.submit_batch('repair', ['fresh'], 'prepare')
        self.assertIn('测试', service.get_batch('repair')['items'][0]['draft_text'])

    def test_missing_already_drafted_body_makes_batch_partial(self):
        service = WorkbenchService()
        service.submit_batch('seed', ['fresh'], 'prepare')
        service.submit_batch('mixed', ['fresh', 'legacy'], 'prepare')
        with self.db:
            self.db.execute("DELETE FROM job_reviews WHERE job_id = 'fresh'")
        batch = service.get_batch('mixed')
        self.assertEqual(batch['counts'], {'total': 2, 'done': 1, 'skipped': 0, 'failed': 1})
        self.assertEqual(batch['state'], 'partial')
        self.assertEqual({i['job_id']: (i['result'], i['reason']) for i in batch['items']},
                         {'fresh': ('failed', 'DRAFT_MISSING'), 'legacy': ('done', 'DRAFTED')})

    def test_failed_write_rolls_back_batch(self):
        self.db.executescript('''
            CREATE TRIGGER reject_review BEFORE UPDATE ON job_reviews
            BEGIN SELECT RAISE(ABORT, 'fake failure'); END;
        ''')
        with self.assertRaises((sqlite3.Error, WorkbenchError)):
            WorkbenchService().submit_batch('rollback', ['fresh', 'legacy'], 'prepare')
        self.assertIsNone(self.db.execute("SELECT * FROM job_reviews WHERE job_id='fresh'").fetchone())
        self.assertEqual(self.db.execute('SELECT count(*) FROM workbench_batches').fetchone()[0], 0)
