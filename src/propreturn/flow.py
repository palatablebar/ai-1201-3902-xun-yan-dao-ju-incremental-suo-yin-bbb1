from dataclasses import asdict, replace
from pathlib import Path

from .model import Candidate, Conflict, ContractError, Missing, Request, fingerprint, identifier, integer, mapping, text
from .citation_review import QuoteMatch, locate_passage, span_slice
from .prop_generations.service import Catalog
from .stock_postings.service import compile_index, inspect_query
from .transfer_clock.service import distribution, epoch_horizon, validate as check_signal
from .recall_notices.service import available, validate as check_rules
from .shelf_order.service import choose_with_metrics, validate as check_ranking
from .circulation_log.contracts import RunKey, rolling_funnel
from .circulation_log.service import Receipts
from .transfer_verification.service import assess, validate as check_operation


def optional_integer(value, label, minimum=0, maximum=2**53 - 1):
    if value is None:
        return None
    return integer(value, label, minimum, maximum)


def prepare(records, options, before, changes):
    for verify in (check_rules,check_signal,check_ranking,check_operation):
        verify(options)
    return compile_index(records,options,before,changes)


def evaluate(envelope, query, recorder):
    admitted, restrictions = available(envelope,query)
    visibility = replace(envelope,rows=admitted)
    matches, retrieval = inspect_query(visibility,query)
    window = epoch_horizon(envelope,query.at)
    telemetry = recorder.observations(envelope.epoch,window['first_observation'],window['before'])
    cohort, hits, bands = distribution(envelope,query,matches,telemetry)
    candidates, warnings = assess(visibility,query,hits,cohort)
    combined = restrictions | {code:warnings[code]+restrictions.get(code,0) for code in warnings}
    response = choose_with_metrics(envelope,query,cohort,candidates)
    return response | {'filtered':combined,'signals':asdict(bands),'recalled':retrieval['methods'] and len(matches) or 0,
                       'observation_window':window,'search':retrieval,'route':cohort.lane,'experiment':cohort.experiment,'bucket':cohort.bucket,
                       'digest':envelope.digest,'at':query.at,'route_reason':cohort.reason}


def health(snapshot):
    return dict(status='ok',epoch=snapshot.epoch,version=snapshot.version,digest=snapshot.digest)


class Desk:
    def __init__(self, residence):
        parent = Path(residence)
        self.catalog = Catalog(parent.joinpath('register.sqlite3'),prepare)
        self.receipts = Receipts(parent.joinpath('receipt_book.sqlite3'))

    def status(self):
        return health(self.catalog.read())

    def activity(self):
        loaded = self.catalog.read()
        report = self.catalog.release_info(loaded.version)
        return dict(head=health(loaded),history=self.catalog.history(),generation=report,
                    observations=self.receipts.summary(loaded.epoch),recent=self.receipts.timeline(loaded.epoch,0,20))

    def find(self, incoming):
        lookup = Request.parse(incoming)
        for attempt in range(3):
            loaded = self.catalog.read()
            nonce = RunKey.build(lookup,loaded)
            replay = self.receipts.replay(nonce)
            if replay is None:
                verdict = evaluate(loaded,lookup,self.receipts)
                if self.catalog.read().epoch != loaded.epoch:
                    continue
                replay = self.receipts.save(nonce,verdict['route'],verdict)
            if self.catalog.read().epoch == nonce.epoch:
                return replay
        raise Conflict('CATALOG_MOVED_DURING_REQUEST')

    def funnel(self, request):
        latest = self.catalog.read()
        timestamp = integer(request.get('at'),'report cutoff')
        active = integer(request.get('epoch',latest.epoch),'activation')
        return {'epoch':active,'at':timestamp,'windows':rolling_funnel(self.receipts,active,timestamp)}

    def citation(self, incoming):
        """复核提示单上的摘句，签发当前修订的摘录回执。

        同一摘录（同一请求体与同一激活代际）重试只回放已有回执，不新增
        记录；代际变化后幂等键落在新 epoch，旧回执不再返回，按新状态重新
        裁决并另存回执。
        """
        data = mapping(incoming, 'citation')
        query = Request.parse(dict(data, query=''))
        request_hash = fingerprint(data)
        run_name = query.request_id or f'citation-{request_hash[:24]}'
        for _ in range(3):
            loaded = self.catalog.read()
            key = RunKey(run_name, request_hash, loaded.epoch, loaded.version, query.at)
            replay = self.receipts.replay(key)
            if replay is None:
                verdict = self.citation_verdict(loaded, query, data)
                if self.catalog.read().epoch != loaded.epoch:
                    continue
                replay = self.receipts.save(key, 'citation', verdict)
            if self.catalog.read().epoch == key.epoch:
                return replay
        raise Conflict('CATALOG_MOVED_DURING_REQUEST')

    def citation_verdict(self, generation, query, data):
        # 版本钉指向调用方所持有的内容版本；对不上说明提示单来自旧代际，
        # 调用方应按当前版重取，而不是由服务把旧版文字冒充当前版。
        expected_version = optional_integer(data.get('version'), 'generation', 1)
        if expected_version is not None and generation.version != expected_version:
            raise Conflict('CITATION_GENERATION_EXPIRED')
        key = identifier(data.get('document', data.get('key')), 'document')
        claimed = optional_integer(data.get('revision'), 'revision', 1)

        quote_raw = data.get('quote', data.get('excerpt', data.get('sentence', data.get('text'))))
        if quote_raw is None:
            fact = None
        else:
            fact = text(quote_raw, 'quote', 8000)

        start = optional_integer(data.get('start', data.get('begin')), 'span start', 0)
        end = optional_integer(data.get('end', data.get('finish')), 'span end', 1)
        if (start is None) != (end is None):
            raise ContractError('span: START_AND_END_REQUIRED')

        # 撤回、停办/非放行处置、实时冻结、有效期、角色区域或扫描链不全的
        # 道具，即使旧索引代际里仍有正文，也一律不放行。
        eligible, _ = available(generation, query)
        source = eligible.get(key)
        if source is None:
            raise Missing('NO_CURRENT_CITATION')
        confirmed, _ = assess(generation, query, [Candidate(key, source, 1.0)], None)
        if not confirmed:
            raise Missing('NO_CURRENT_CITATION')

        current_revision = source['revision']
        current_body = source['body']
        carried = claimed is not None and claimed != current_revision

        if fact is None:
            if start is None:
                raise ContractError('CITATION_FACT_REQUIRED')
            if carried:
                # 旧修订正文只用于恢复提示单摘句这一“文字事实”，答案永远
                # 从当前签发正文里重新定位。
                historical = self.catalog.card_revision(key, claimed)
                if historical is None:
                    raise Missing('CITATION_PROVENANCE_UNAVAILABLE')
                provenance = historical.get('body', '')
            else:
                provenance = current_body
            fact = span_slice(provenance, start, end)
            if fact is None:
                raise ContractError('CITATION_SPAN_OUT_OF_BOUNDS')
            if not carried:
                match = QuoteMatch(fact, start, end, 'SPAN')
                status = 'confirmed'
            else:
                match = locate_passage(current_body, fact)
                if match is None:
                    raise Conflict('CITATION_NOT_CARRIABLE')
                status = 'carried'
        else:
            match = locate_passage(current_body, fact)
            if match is None:
                # 修订对不上且摘句在当前版正文中已不存在：不能把另一版
                # 文字当这一版返回，拒签。
                raise Conflict('CITATION_NOT_CARRIABLE')
            status = 'carried' if carried else 'confirmed'

        verdict = {
            'document': key,
            'status': status,
            'verdict': status.upper(),
            'carried': status == 'carried',
            'revision': current_revision,
            'claimed_revision': claimed if claimed is not None else current_revision,
            'version': generation.version,
            'claimed_version': expected_version if expected_version is not None else generation.version,
            'epoch': generation.epoch,
            'quote': match.quote,
            'start': match.start,
            'end': match.end,
            'basis': match.basis,
            'digest': generation.digest,
        }
        witness = next((item for item in confirmed[0].evidence
                        if item.get('type') == 'operator_check'), None)
        if witness is not None:
            verdict['operator_check'] = witness
        return verdict
