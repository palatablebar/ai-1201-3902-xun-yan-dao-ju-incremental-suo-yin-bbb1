import json
import os
import subprocess
import sys
import threading
from urllib.error import HTTPError
from urllib.request import Request as Call, urlopen

from propreturn.citation_review import locate_passage
from propreturn.flow import Desk
from propreturn.http_api import Server
from propreturn.model import Conflict, ContractError, Missing
from tests.fixture import Base, DATA, REGISTRY, SAMPLE

CITATION_FILE = json.loads((DATA / 'citation.json').read_text())
SENTENCE = '月台只有完成箱号和铰链复验才能接单。'
SPAN_START = SAMPLE['body'].find(SENTENCE)
SPAN_END = SPAN_START + len(SENTENCE)


def citation_payload(**overrides):
    payload = {'at': 12000, 'version': 1, 'document': 'first',
               'revision': 1, 'start': SPAN_START, 'end': SPAN_END}
    payload.update(overrides)
    return payload


def revised_first(**changes):
    attributes = dict(SAMPLE['attributes'])
    attributes.setdefault('clearance_revision', SAMPLE['revision'])
    attributes.update(changes.pop('attributes', {}))
    row = dict(SAMPLE)
    row.update(changes)
    row['attributes'] = attributes
    return row


class TestCitationAdjudication(Base):
    def setUp(self):
        super().setUp()
        self.publish()

    def test_current_issued_revision_span_returns_current_text(self):
        result = self.desk.citation(citation_payload(request_id='cue-span'))
        self.assertEqual(result['document'], 'first')
        self.assertEqual(result['revision'], 1)
        self.assertEqual(result['version'], 1)
        self.assertEqual(result['epoch'], 1)
        self.assertEqual(result['quote'], SENTENCE)
        self.assertEqual((result['start'], result['end']), (SPAN_START, SPAN_END))
        self.assertEqual(result['basis'], 'SPAN')
        self.assertTrue(result['status'] == 'confirmed' and not result['carried'])
        self.assertEqual(result['run'], 'cue-span')
        stored = self.desk.receipts.recall_decision(1, 'cue-span')
        self.assertEqual(stored['response']['quote'], SENTENCE)
        self.assertEqual([item['run'] for item in self.desk.receipts.timeline(1, 0, 20)],
                         ['cue-span'])

    def test_quote_fact_is_verified_against_body(self):
        result = self.desk.citation(citation_payload(
            request_id='cue-quote', start=None, end=None, quote=SENTENCE))
        self.assertEqual(result['quote'], SENTENCE)
        self.assertEqual(result['basis'], 'EXACT')
        self.assertEqual((result['start'], result['end']), (SPAN_START, SPAN_END))

    def test_missing_fact_is_contract_error(self):
        with self.assertRaisesRegex(ContractError, 'CITATION_FACT_REQUIRED'):
            self.desk.citation(citation_payload(request_id='cue-nofact',
                                                start=None, end=None))

    def test_version_pin_mismatch_expires_generation(self):
        with self.assertRaisesRegex(Conflict, 'CITATION_GENERATION_EXPIRED'):
            self.desk.citation(citation_payload(request_id='cue-stale-version', version=99))

    def test_stale_revision_carried_when_sentence_survives_layout_shift(self):
        # 改版：开头口径改写并在摘句前插入换行，旧排版坐标整体位移。
        new_body = '折叠月台入库三米（晚班修订口径）。\n' + SENTENCE
        publish = self.desk.catalog.promote({
            'expected_epoch': 1,
            'records': [revised_first(revision=2, body=new_body,
                                     attributes={'clearance_revision': 2})],
        })
        self.assertEqual((publish['epoch'], publish['version']), (2, 2))
        # 旧版正文仍留在旧代际，但只能作为摘句出处。
        self.assertEqual(self.desk.catalog.card_revision('first', 1)['body'],
                         SAMPLE['body'])
        # 提示单仍标注旧修订与旧坐标，版本钉更新到当前版。
        sheet = citation_payload(request_id='cue-carry', version=publish['version'], revision=1)
        result = self.desk.citation(sheet)
        self.assertTrue(result['carried'])
        self.assertEqual(result['status'], 'carried')
        self.assertEqual(result['revision'], 2)
        self.assertEqual(result['claimed_revision'], 1)
        self.assertEqual(result['version'], 2)
        self.assertEqual(result['quote'], SENTENCE)
        self.assertIn(result['quote'], self.desk.catalog.read().rows['first']['body'])
        self.assertNotEqual(result['start'], SPAN_START)
        self.assertNotIn('晚班修订口径', result['quote'])
        # 同一摘录重试回放同一张回执，不新增记录。
        self.assertEqual(self.desk.citation(dict(sheet)), result)
        self.assertEqual(self.desk.receipts.summary(2)['requests'], 1)

    def test_stale_quote_with_layout_whitespace_is_relocated(self):
        layout_sentence = '月台只有完成箱号\n和铰链复验才能接单。'
        new_body = '折叠月台入库三米。' + layout_sentence
        publish = self.desk.catalog.promote({
            'expected_epoch': 1,
            'records': [revised_first(revision=2, body=new_body,
                                     attributes={'clearance_revision': 2})],
        })
        result = self.desk.citation(citation_payload(
            request_id='cue-layout', version=publish['version'], revision=1,
            start=None, end=None, quote=SENTENCE))
        self.assertEqual(result['status'], 'carried')
        self.assertEqual(result['basis'], 'LAYOUT')
        self.assertIn('\n', result['quote'])
        compact = ''.join(ch for ch in result['quote'] if not ch.isspace())
        self.assertEqual(compact, SENTENCE)
        self.assertEqual(result['revision'], 2)

    def test_changed_wording_refuses_signature(self):
        changed_sentence = '月台须凭箱号与铰链复验双签后方可接单。'
        new_body = '折叠月台入库三米。' + changed_sentence
        publish = self.desk.catalog.promote({
            'expected_epoch': 1,
            'records': [revised_first(revision=2, body=new_body,
                                     attributes={'clearance_revision': 2})],
        })
        with self.assertRaisesRegex(Conflict, 'CITATION_NOT_CARRIABLE'):
            self.desk.citation(citation_payload(
                request_id='cue-reject-span', version=publish['version'], revision=1))
        with self.assertRaisesRegex(Conflict, 'CITATION_NOT_CARRIABLE'):
            self.desk.citation(citation_payload(
                request_id='cue-reject-quote', version=publish['version'], revision=1,
                start=None, end=None, quote=SENTENCE))
        # 拒签不产生成功回执。
        self.assertEqual(self.desk.receipts.summary(2)['requests'], 0)

    def test_locate_passage_helper_facts(self):
        body = '开头。' + SENTENCE + '结尾。'
        match = locate_passage(body, SENTENCE)
        self.assertEqual((match.start, match.end), (3, 3 + len(SENTENCE)))
        self.assertIsNone(locate_passage(body, '一句根本不存在的话。'))
        layout = locate_passage('前缀\n月台只有完成箱号 和铰链复验才能接单。', SENTENCE)
        self.assertEqual(layout.basis, 'LAYOUT')
        self.assertEqual(''.join(layout.quote.split()), SENTENCE)


class TestCitationVisibilityGates(Base):
    def setUp(self):
        super().setUp()
        self.publish()

    def test_recall_notice_blocks_even_though_old_edition_holds_body(self):
        self.desk.catalog.promote({'expected_epoch': 1, 'policy': {
            'guard': {'recalls': [{'key': 'first', 'through': 2,
                                   'window': [11000, 13000]}]}}})
        self.assertIsNotNone(self.desk.catalog.card_revision('first', 1))
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(citation_payload(request_id='cue-recall', version=2))

    def test_live_hold_blocks_current_citation(self):
        self.hold(1)
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(citation_payload(request_id='cue-hold'))

    def test_removed_prop_blocks_citation(self):
        self.desk.catalog.promote({'expected_epoch': 1,
                                   'remove': [{'key': 'first', 'revision': 2}]})
        self.assertIsNotNone(self.desk.catalog.card_revision('first', 1))
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(citation_payload(request_id='cue-removed', version=2))

    def test_discontinued_disposition_blocks_citation(self):
        self.desk.catalog.promote({
            'expected_epoch': 1,
            'records': [revised_first(revision=2,
                                      attributes={'clearance_revision': 2,
                                                   'disposition': 'discontinued'})]})
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(citation_payload(request_id='cue-stop', version=2,
                                                revision=2))

    def test_quarantine_disposition_blocks_citation(self):
        self.desk.catalog.promote({
            'expected_epoch': 1,
            'records': [revised_first(revision=2,
                                      attributes={'clearance_revision': 1,
                                                   'disposition': 'quarantine'})]})
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(citation_payload(request_id='cue-quarantine', version=2,
                                                revision=2))

    def test_incomplete_scan_chain_blocks_citation(self):
        scans = [scan for scan in SAMPLE['attributes']['custody_scans']
                 if scan['event'] != 'inspect']
        self.desk.catalog.promote({
            'expected_epoch': 1,
            'records': [revised_first(revision=2,
                                      attributes={'clearance_revision': 2,
                                                  'custody_scans': scans})]})
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(citation_payload(request_id='cue-scans', version=2,
                                                revision=2))

    def test_wrong_depot_operator_check_blocks_citation(self):
        payload = citation_payload(request_id='cue-depot',
                                  facets={'depot': 'dock-b'})
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(payload)


class TestCitationReceipts(Base):
    def setUp(self):
        super().setUp()
        self.publish()

    def test_retry_same_excerpt_replays_one_receipt(self):
        payload = citation_payload(request_id='cue-idem')
        first = self.desk.citation(payload)
        second = self.desk.citation(dict(payload))
        self.assertEqual(first, second)
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)
        self.assertEqual(len(self.desk.receipts.timeline(1, 0, 20)), 1)

    def test_retry_without_request_id_derives_stable_run(self):
        payload = citation_payload()
        first = self.desk.citation(payload)
        second = self.desk.citation(dict(payload))
        self.assertEqual(first, second)
        self.assertTrue(first['run'].startswith('citation-'))
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)

    def test_same_request_id_different_body_is_reused_conflict(self):
        self.desk.citation(citation_payload(request_id='cue-shared', quote=SENTENCE,
                                            start=None, end=None))
        other = citation_payload(request_id='cue-shared', quote='另一句摘句。',
                                 start=None, end=None)
        with self.assertRaisesRegex(Conflict, 'REUSED_REQUEST_ID'):
            self.desk.citation(other)

    def test_epoch_change_archives_old_receipt_and_reevaluates(self):
        payload = citation_payload(request_id='cue-epoch')
        first = self.desk.citation(payload)
        self.assertEqual(first['epoch'], 1)
        # 无关新卡发布也会让激活代际前进；first 仍可见、文字未变。
        self.desk.catalog.promote({'expected_epoch': 1, 'records': [{
            'key': 'extra', 'revision': 1, 'title': '备用灯架可借',
            'body': '备用灯架正文。', 'region': 'central', 'roles': [],
            'starts': 11000, 'ends': 16000,
            'attributes': {'disposition': 'released', 'clearance_revision': 1}}]})
        # 旧版本钉的同一摘录先得到代际过期信号，需按当前版重取。
        with self.assertRaisesRegex(Conflict, 'CITATION_GENERATION_EXPIRED'):
            self.desk.citation(dict(payload))
        refreshed = dict(payload, version=2)
        second = self.desk.citation(refreshed)
        self.assertEqual(second['epoch'], 2)
        self.assertEqual(second['version'], 2)
        self.assertEqual(second['quote'], first['quote'])
        self.assertEqual(second['run'], 'cue-epoch')
        # 旧回执仍在旧代际，新代际另存一张回执，重试新条件不新增。
        self.assertEqual(self.desk.receipts.recall_decision(1, 'cue-epoch')['response']['epoch'], 1)
        self.assertEqual(self.desk.receipts.recall_decision(2, 'cue-epoch')['response']['epoch'], 2)
        self.assertEqual(len(self.desk.receipts.timeline(1, 0, 20)), 1)
        self.assertEqual(len(self.desk.receipts.timeline(2, 0, 20)), 1)
        self.assertEqual(self.desk.citation(dict(refreshed)), second)
        self.assertEqual(self.desk.receipts.summary(2)['requests'], 1)

    def test_retry_survives_process_restart(self):
        payload = citation_payload(request_id='cue-restart')
        expected = self.desk.citation(payload)
        renewed = Desk(self.home)
        self.assertEqual(renewed.citation(dict(payload)), expected)
        self.assertEqual(renewed.receipts.summary(1)['requests'], 1)

    def test_hold_advances_epoch_and_old_receipt_stops_serving(self):
        payload = citation_payload(request_id='cue-hold-epoch')
        first = self.desk.citation(payload)
        self.assertEqual(first['epoch'], 1)
        # 实时冻结只前进 epoch、不换内容版本，版本钉仍然有效。
        self.hold(1)
        self.assertEqual(self.desk.catalog.read().version, 1)
        self.assertEqual(self.desk.catalog.read().epoch, 2)
        # 同一摘录重试不得回放 epoch 1 的旧回执，必须按新状态重裁并拒放。
        with self.assertRaisesRegex(Missing, 'NO_CURRENT_CITATION'):
            self.desk.citation(dict(payload))
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)
        self.assertEqual(self.desk.receipts.summary(2)['requests'], 0)
        self.assertEqual(
            self.desk.receipts.recall_decision(1, 'cue-hold-epoch')['response']['quote'],
            SENTENCE)


class TestCitationEntryPoints(Base):
    def test_http_route_verifies_and_idempotently_replays(self):
        self.publish()
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def request(path, payload=None):
                    body = json.dumps(payload).encode() if payload is not None else None
                    req = Call(base + path, data=body, headers={'Content-Type': 'application/json'})
                    with urlopen(req, timeout=3) as res:
                        self.assertEqual(res.status, 200)
                        return json.load(res)

                routes = request('/routes')
                self.assertIn('/citation', routes['POST'])
                first = request('/citation', CITATION_FILE)
                self.assertEqual(first['revision'], 1)
                self.assertEqual(first['quote'], SENTENCE)
                self.assertEqual(request('/citation', CITATION_FILE), first)

                changed = revised_first(revision=2, body='完全不同的口径文字。',
                                         attributes={'clearance_revision': 2})
                self.desk.catalog.promote({'expected_epoch': 1, 'records': [changed]})
                reject_payload = citation_payload(version=2, revision=1,
                                                  request_id='cue-http-reject')
                req = Call(base + '/citation', data=json.dumps(reject_payload).encode(),
                           headers={'Content-Type': 'application/json'})
                with self.assertRaises(HTTPError) as error:
                    urlopen(req, timeout=3)
                self.assertEqual(error.exception.code, 409)
                self.assertIn('CITATION_NOT_CARRIABLE', error.exception.read().decode())
                error.exception.close()
            finally:
                server.shutdown()
                runner.join(timeout=3)

    def test_cli_citation_command_writes_one_receipt(self):
        self.publish()
        env = os.environ.copy()
        completed = subprocess.run(
            [sys.executable, '-m', 'propreturn', '--state', str(self.home),
             'citation', str(DATA / 'citation.json')],
            capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result['quote'], SENTENCE)
        self.assertEqual(result['run'], 'cue-first-hinge')
        again = subprocess.run(
            [sys.executable, '-m', 'propreturn', '--state', str(self.home),
             'citation', str(DATA / 'citation.json')],
            capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), result)
        self.assertEqual(self.desk.receipts.summary(1)['requests'], 1)
