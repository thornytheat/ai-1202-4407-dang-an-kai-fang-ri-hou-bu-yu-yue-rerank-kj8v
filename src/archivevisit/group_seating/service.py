"""团体留位门面：文档校验 → 单事务读板/裁决/落账 → 回执视图。

:class:`GroupSeatDesk` 可以独立使用（``GroupSeatDesk('state/group.sqlite3')``），
也由 :class:`archivevisit.desk.VisitDesk` 持有并挂到同一 HTTP 服务与 CLI。
"""

import json
from time import time

from ..storage import Problem, as_object, many
from .arbitration import Board, arbitrate, promote_waitlist
from .contracts import (
    ASSIGN_SEED,
    CANCEL_ALREADY_CANCELLED,
    CANCEL_APPLIED,
    CANCEL_IGNORED_STALE,
    HELD,
    NOTIFIED,
    NOTIFY_ALREADY,
    NOTIFY_NOTIFIED,
    OCCUPYING_STATUSES,
    WAITING,
    ArbitrationPolicy,
    Application,
    ApplicationDoc,
    Assignment,
    CancelDoc,
    Group,
    NotifyDoc,
    SetupDoc,
    board_view,
    receipt_view,
)
from .store import GroupSeatStore

CANCEL_OUTCOME_LABELS = {
    CANCEL_APPLIED: '撤单已生效，席位释放并按候补顺序递补',
    CANCEL_IGNORED_STALE: '迟到的旧归属撤单与当前场次不符，已忽略，新场留位保持有效',
    CANCEL_ALREADY_CANCELLED: '该团体此前已撤单',
}

NOTIFY_OUTCOME_LABELS = {
    NOTIFY_NOTIFIED: '已通知入场，团体场次归属锁定',
    NOTIFY_ALREADY: '该团体已处于通知入场状态',
}


def group_digest(group):
    return ApplicationDoc.digest(Application(
        request_id=group.request_id, group_id=group.group_id, party_size=group.party_size,
        choices=group.choices, submitted_at=group.submitted_at))


class GroupSeatDesk:
    def __init__(self, path, settings=None, clock=None):
        self.store = GroupSeatStore(path)
        self.policy = ArbitrationPolicy.from_settings(settings)
        self.clock = clock or (lambda: int(time()))

    def _now(self):
        return self.clock()

    # --- 板装载与落账 -----------------------------------------------------

    def _load_board(self, tx):
        sessions = tx.sessions()
        board = Board.empty(sessions)
        board.seq_counter = tx.max_seq()
        for row in tx.groups():
            group = Group(
                request_id=row['request_id'], group_id=row['group_id'], party_size=row['party_size'],
                choices=tuple(json.loads(row['choices'])), submitted_at=row['submitted_at'], seq=row['seq'],
                status=row['status'], session_id=row['session_id'], epoch=row['epoch'],
                created_at=row['created_at'], updated_at=row['updated_at'],
                assignments=tx.assignments(row['request_id']),
                decision=json.loads(row['decision']) if row['decision'] else None)
            board.groups[group.request_id] = group
        board.waitlist = tx.waitlist_rows()
        for sid in list(board.waitlist):
            board.queue_for(sid)
        return board

    def _persist_board(self, tx, board):
        for session in board.sessions.values():
            tx.put_session(session)
        for group in board.groups.values():
            tx.put_group(group, group_digest(group))
            for assignment in group.assignments:
                tx.put_assignment(group.request_id, assignment)
        tx.replace_waitlist(board.waitlist)

    def _receipt(self, tx, board, request_id, duplicate=False):
        return receipt_view(board, request_id, tx.events_for(request_id), duplicate=duplicate)

    # --- 场景初始化 -------------------------------------------------------

    def setup(self, raw):
        document = SetupDoc.read(raw)
        now = self._now()
        with self.store.transaction(writing=True) as tx:
            if tx.session_count() > 0:
                raise Problem('group_book_initialized',
                              '团体座位板已初始化；请使用空数据库或新的 --db 路径', 409)
            board = Board.empty(document.sessions)
            for seed in document.groups:
                seq = board.take_seq()
                stamped = seed.notified_at or seed.submitted_at or now
                group = Group(
                    request_id=seed.request_id, group_id=seed.group_id, party_size=seed.party_size,
                    choices=seed.choices, submitted_at=seed.submitted_at, seq=seq, status=seed.status,
                    session_id=seed.session_id, epoch=seed.epoch, created_at=stamped, updated_at=stamped)
                if seed.status in (HELD, NOTIFIED) and seed.session_id:
                    group.assignments = (Assignment(
                        epoch=seed.epoch, session_id=seed.session_id, kind=ASSIGN_SEED,
                        reason='scenario_seed', at=stamped),)
                board.groups[group.request_id] = group
                if seed.status == WAITING:
                    board.enqueue(seed.request_id, seed.choices)
                if seed.status == NOTIFIED and seed.notice_id:
                    tx.save_event(seed.notice_id, 'notify', seed.request_id, NOTIFY_NOTIFIED,
                                  seed.notified_at or now,
                                  {'notice_id': seed.notice_id, 'request_id': seed.request_id,
                                   'notified_at': seed.notified_at})
            self._persist_board(tx, board)
            return {'setup': {'sessions': len(document.sessions), 'groups': len(document.groups)},
                    'board': board_view(board, now)}

    # --- 申请与回执 -------------------------------------------------------

    def apply(self, raw):
        now = self._now()
        with self.store.transaction(writing=True) as tx:
            board = self._load_board(tx)
            doc = ApplicationDoc.read(raw, board.sessions.values())
            digest = ApplicationDoc.digest(doc)
            existing = tx.group_row(doc.request_id)
            if existing is not None:
                if existing['payload_digest'] != digest:
                    raise Problem('request_conflict',
                                  f'request_id {doc.request_id} 已用于不同的团体申请', 409)
                return self._receipt(tx, board, doc.request_id, duplicate=True)
            arbitrate(board, doc, self.policy, now)
            self._persist_board(tx, board)
            return self._receipt(tx, board, doc.request_id)

    def apply_batch(self, raw):
        """一批同时到达的申请在同一事务内裁决。

        裁决顺序按到达键 ``(submitted_at, 批内位置)`` 稳定排序：同一时刻提交的
        两团由批内顺序分出先后，最后一组座位最多一团留成。所有申请裁决完后再
        统一组装回执，使批内候补位置反映整批排序后的最终队列。
        """
        row = as_object(raw, 'group application batch')
        raw_applications = many(row.get('applications'), 'applications', 200)
        if not raw_applications:
            raise Problem('empty_batch', 'applications must contain at least one request', 422)
        now = self._now()
        with self.store.transaction(writing=True) as tx:
            board = self._load_board(tx)
            documents = [ApplicationDoc.read(item, board.sessions.values())
                         for item in raw_applications]
            duplicates = set()
            # 先做幂等/冲突检查，再按到达顺序裁决，保证整批要么全部可见要么回滚。
            for doc in documents:
                existing = tx.group_row(doc.request_id)
                if existing is not None:
                    if existing['payload_digest'] != ApplicationDoc.digest(doc):
                        raise Problem('request_conflict',
                                      f'request_id {doc.request_id} 已用于不同的团体申请', 409)
                    duplicates.add(doc.request_id)
            order = sorted(range(len(documents)),
                          key=lambda index: (documents[index].submitted_at, index))
            for index in order:
                doc = documents[index]
                if doc.request_id in duplicates:
                    continue
                arbitrate(board, doc, self.policy, now)
            self._persist_board(tx, board)
            results = [self._receipt(tx, board, doc.request_id,
                                     duplicate=doc.request_id in duplicates)
                       for doc in documents]
        return {'count': len(results), 'results': results}

    def receipt(self, request_id):
        with self.store.transaction() as tx:
            board = self._load_board(tx)
            return self._receipt(tx, board, request_id)

    def board(self):
        with self.store.transaction() as tx:
            board = self._load_board(tx)
            return board_view(board, self._now())

    # --- 撤单：旧世代迟到记录不得释放新场留位 ------------------------------

    def cancel(self, raw):
        doc = CancelDoc.read(raw)
        received_at = self._now()
        with self.store.transaction(writing=True) as tx:
            prior = tx.event(doc.event_id)
            if prior is not None:
                board = self._load_board(tx)
                return {'event_id': doc.event_id, 'kind': 'cancel', 'outcome': prior['outcome'],
                        'duplicate': True, 'applied': prior['outcome'] == CANCEL_APPLIED,
                        'receipt': self._receipt(tx, board, doc.request_id)}
            board = self._load_board(tx)
            group = board.groups.get(doc.request_id)
            if group is None:
                raise Problem('group_not_found', f'unknown group: {doc.request_id}', 404)

            outcome, promoted = self._handle_cancel(board, doc, group, received_at)
            tx.save_event(doc.event_id, 'cancel', doc.request_id, outcome, received_at,
                          {'cancel_id': doc.event_id, 'request_id': doc.request_id,
                           'epoch': doc.epoch, 'session_id': doc.session_id,
                           'occurred_at': doc.occurred_at, 'note': doc.note})
            self._persist_board(tx, board)
            return {'event_id': doc.event_id, 'kind': 'cancel', 'outcome': outcome,
                    'outcome_label': CANCEL_OUTCOME_LABELS[outcome],
                    'duplicate': False, 'applied': outcome == CANCEL_APPLIED,
                    'promoted': [{'request_id': item.request_id, 'group_id': item.group_id,
                                  'session_id': item.session_id, 'epoch': item.epoch}
                                 for item in promoted],
                    'receipt': self._receipt(tx, board, doc.request_id)}

    def _handle_cancel(self, board, doc, group, now):
        if group.status == WAITING:
            board.remove_from_waitlist(group.request_id)
            group.status = 'cancelled'
            group.updated_at = now
            return CANCEL_APPLIED, []
        if group.status == 'cancelled':
            return CANCEL_ALREADY_CANCELLED, []

        targets_current = self._cancel_target_matches(group, doc)
        if not targets_current:
            # 改场后晚到的旧场撤单：只登记，绝不释放当前新场的留位。
            return CANCEL_IGNORED_STALE, []

        freed_session = group.session_id
        group.status = 'cancelled'
        group.updated_at = now
        promoted = promote_waitlist(board, freed_session, now, self.policy) if freed_session else []
        return CANCEL_APPLIED, promoted

    @staticmethod
    def _cancel_target_matches(group, doc):
        """撤单记录所指的归属是否就是团体当前世代/场次。"""
        if doc.epoch is None and doc.session_id is None:
            return True
        if group.status not in OCCUPYING_STATUSES:
            return False
        if doc.epoch is not None and doc.epoch != group.epoch:
            return False
        if doc.session_id is not None and doc.session_id != group.session_id:
            return False
        return True

    # --- 通知入场：锁定归属，仲裁不得改场 ----------------------------------

    def notify(self, raw):
        doc = NotifyDoc.read(raw)
        with self.store.transaction(writing=True) as tx:
            prior = tx.event(doc.event_id)
            if prior is not None:
                board = self._load_board(tx)
                return {'event_id': doc.event_id, 'kind': 'notify', 'outcome': prior['outcome'],
                        'duplicate': True,
                        'receipt': self._receipt(tx, board, doc.request_id)}
            board = self._load_board(tx)
            group = board.groups.get(doc.request_id)
            if group is None:
                raise Problem('group_not_found', f'unknown group: {doc.request_id}', 404)
            event_time = doc.notified_at or self._now()
            if group.status == NOTIFIED:
                outcome = NOTIFY_ALREADY
            elif group.status == HELD:
                group.status = NOTIFIED
                group.updated_at = event_time
                outcome = NOTIFY_NOTIFIED
            else:
                raise Problem('notify_requires_hold',
                              f'only held groups can be notified to enter; current status: {group.status}',
                              409)
            tx.save_event(doc.event_id, 'notify', doc.request_id, outcome, event_time,
                          {'notice_id': doc.event_id, 'request_id': doc.request_id,
                           'notified_at': doc.notified_at})
            self._persist_board(tx, board)
            return {'event_id': doc.event_id, 'kind': 'notify', 'outcome': outcome,
                    'outcome_label': NOTIFY_OUTCOME_LABELS[outcome], 'duplicate': False,
                    'receipt': self._receipt(tx, board, doc.request_id)}
