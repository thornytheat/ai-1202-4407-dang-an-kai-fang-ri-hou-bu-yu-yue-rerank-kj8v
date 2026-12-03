"""团体留位领域的不可变契约、文档校验与回执视图。

字段命名与仓库其余模块保持一致：机器字段使用 snake_case 英文，中文文案放在
``status_label`` / ``reason_text`` 中，供值班回执直接阅读。
"""

from dataclasses import dataclass, field
from hashlib import sha256
import json

from ..storage import Problem, as_object, encoded, key, many, whole

# --- 团体生命周期状态 -------------------------------------------------------

WAITING = 'waiting'      # 候补排序中，尚无留位
HELD = 'held'            # 已留位，尚未通知入场，仍可被有界仲裁改场
NOTIFIED = 'notified'    # 已通知入场，归属锁定，禁止任何改场
CANCELLED = 'cancelled'  # 已撤单，席位释放
REJECTED = 'rejected'    # 团体规模超过所有场次容量，无法安排

GROUP_STATUSES = (WAITING, HELD, NOTIFIED, CANCELLED, REJECTED)
MOVABLE_STATUSES = (HELD,)
OCCUPYING_STATUSES = (HELD, NOTIFIED)

STATUS_LABELS = {
    WAITING: '候补排队中',
    HELD: '已留位（待通知入场）',
    NOTIFIED: '已通知入场（场次锁定）',
    CANCELLED: '已撤单',
    REJECTED: '无法安排（超过场次容量）',
}

# --- 仲裁裁定与原因码 -------------------------------------------------------

RULING_DIRECT = 'direct'                  # 目标场次直接有空位，无需挪位
RULING_RELOCATED = 'relocated'            # 执行了有界改场计划后留成
RULING_WAITLISTED = 'waitlisted'          # 本次不挪位，进入候补
RULING_REJECTED = 'rejected'              # 团体过大

RULING_CODES = (RULING_DIRECT, RULING_RELOCATED, RULING_WAITLISTED, RULING_REJECTED)

REASON_DIRECT_CAPACITY = 'direct_capacity'
REASON_BOUNDED_REARRANGEMENT = 'bounded_rearrangement'
REASON_ALL_CHOICES_FULL = 'all_choices_full'
REASON_NO_SAFE_PLAN = 'no_safe_relocation_plan'
REASON_CHAIN_TOO_LONG = 'rearrangement_chain_too_long'
REASON_LOCKED_BLOCKER = 'locked_or_rooted_blocker'
REASON_PARTY_TOO_LARGE = 'party_exceeds_session_capacity'

REASON_CODES = (
    REASON_DIRECT_CAPACITY,
    REASON_BOUNDED_REARRANGEMENT,
    REASON_ALL_CHOICES_FULL,
    REASON_NO_SAFE_PLAN,
    REASON_CHAIN_TOO_LONG,
    REASON_LOCKED_BLOCKER,
    REASON_PARTY_TOO_LARGE,
)

REASON_TEXT = {
    REASON_DIRECT_CAPACITY: '所选场次尚有足够座位，直接留位，未触发改场。',
    REASON_BOUNDED_REARRANGEMENT: '原场次满员，系统按有界闭合计划调整未通知团体的场次后留位。',
    REASON_ALL_CHOICES_FULL: '所有可去场次均满员，本次未挪动任何团体，新团体进入候补排序。',
    REASON_NO_SAFE_PLAN: '找不到全部由未通知团体组成、且各落点有空位的闭合改场计划，裁定不挪位。',
    REASON_CHAIN_TOO_LONG: '所需改场链条超过值班允许的最大搬迁步数，为避免一串改场，裁定不挪位。',
    REASON_LOCKED_BLOCKER: '目标场次的剩余缺口被已通知团体或无替代场次的团体占住，不能安全挪位。',
    REASON_PARTY_TOO_LARGE: '团体人数超过任一场次容量，任何挪位都无法安排。',
}

# --- Assignment（一次归属）与事件结果码 ------------------------------------

ASSIGN_APPLY = 'apply'        # 新申请直接留位
ASSIGN_PROMOTE = 'promote'    # 撤单释放后候补递补
ASSIGN_MOVE = 'move'          # 仲裁改场
ASSIGN_SEED = 'seed'          # 场景初始化带入

ASSIGN_KINDS = (ASSIGN_APPLY, ASSIGN_PROMOTE, ASSIGN_MOVE, ASSIGN_SEED)

CANCEL_APPLIED = 'applied'
CANCEL_IGNORED_STALE = 'ignored_stale_assignment'
CANCEL_ALREADY_CANCELLED = 'already_cancelled'

CANCEL_OUTCOME_APPLIED = CANCEL_APPLIED
CANCEL_OUTCOME_IGNORED_STALE = CANCEL_IGNORED_STALE
CANCEL_OUTCOME_ALREADY_CANCELLED = CANCEL_ALREADY_CANCELLED

NOTIFY_NOTIFIED = 'notified'
NOTIFY_ALREADY = 'already_notified'
NOTIFY_OUTCOME_NOTIFIED = NOTIFY_NOTIFIED
NOTIFY_OUTCOME_ALREADY = NOTIFY_ALREADY

DEFAULT_MAX_MOVES = 3
DEFAULT_STATE_CAP = 4096
MAX_PARTY_SIZE = 100_000


@dataclass(frozen=True)
class ArbitrationPolicy:
    """仲裁预算。``max_moves`` 限制一张新单最多带动多少次改场，防止连锁。"""

    max_moves: int = DEFAULT_MAX_MOVES
    state_cap: int = DEFAULT_STATE_CAP
    promote_on_cancel: bool = True

    @classmethod
    def from_settings(cls, settings):
        cfg = (settings or {}).get('group_arbitration', {}) or {}
        max_moves = whole(cfg.get('max_relocation_moves', DEFAULT_MAX_MOVES),
                          'max_relocation_moves', 0, 12)
        state_cap = whole(cfg.get('search_state_cap', DEFAULT_STATE_CAP),
                          'search_state_cap', 64, 200_000)
        promote = cfg.get('promote_on_cancel', True)
        if not isinstance(promote, bool):
            raise Problem('invalid_policy', 'promote_on_cancel must be a boolean')
        return cls(max_moves=max_moves, state_cap=state_cap, promote_on_cancel=promote)


@dataclass(frozen=True)
class Session:
    session_id: str
    title: str
    capacity: int
    order: int = 0
    start_at: int | None = None

    @classmethod
    def read(cls, raw):
        row = as_object(raw, 'session')
        session_id = key(row.get('session_id', row.get('identifier')), 'session_id', 64)
        title = key(row.get('title', session_id), 'title', 120)
        capacity = whole(row.get('capacity'), 'capacity', 1, 1_000_000)
        order = whole(row.get('order', 0), 'order', 0, 10_000)
        start_at = row.get('start_at')
        if start_at is not None:
            start_at = whole(start_at, 'start_at', 0, 9_007_199_254_740_991)
        return cls(session_id=session_id, title=title, capacity=capacity, order=order, start_at=start_at)

    def to_view(self, occupied=0):
        return {'session_id': self.session_id, 'title': self.title, 'capacity': self.capacity,
                'occupied': occupied, 'remaining': self.capacity - occupied, 'order': self.order,
                'start_at': self.start_at}


@dataclass(frozen=True)
class Assignment:
    """团体在某一 epoch 上的场次归属。每次留位/递补/改场追加一条。"""

    epoch: int
    session_id: str
    kind: str
    reason: str
    at: int
    from_session: str | None = None

    def to_dict(self):
        return {'epoch': self.epoch, 'session_id': self.session_id, 'kind': self.kind,
                'reason': self.reason, 'from_session': self.from_session, 'at': self.at}


@dataclass
class Group:
    request_id: str
    group_id: str
    party_size: int
    choices: tuple[str, ...]
    submitted_at: int
    seq: int
    status: str = WAITING
    session_id: str | None = None
    epoch: int = 0
    created_at: int = 0
    updated_at: int = 0
    assignments: tuple[Assignment, ...] = field(default_factory=tuple)
    decision: dict | None = None

    def sort_key(self):
        return (self.submitted_at, self.seq, self.request_id)

    def current_assignment(self):
        if self.assignments:
            return self.assignments[-1]
        return None


@dataclass(frozen=True)
class Move:
    request_id: str
    group_id: str
    party_size: int
    from_session: str
    to_session: str
    epoch: int
    reason: str

    def to_dict(self):
        return {'request_id': self.request_id, 'group_id': self.group_id,
                'party_size': self.party_size, 'from_session': self.from_session,
                'to_session': self.to_session, 'epoch': self.epoch, 'reason': self.reason}


@dataclass(frozen=True)
class Decision:
    """一次申请的仲裁结果。``moves`` 是本次实际执行的改场计划（可能为空）。"""

    ruling: str
    reason: str
    session_id: str | None
    moves: tuple[Move, ...]
    queue_positions: dict[str, int]
    details: dict

    def to_dict(self):
        return {'ruling': self.ruling, 'reason': self.reason, 'reason_text': REASON_TEXT.get(self.reason, ''),
                'session_id': self.session_id,
                'moves': [move.to_dict() for move in self.moves],
                'queue_positions': dict(self.queue_positions),
                'details': self.details}


def read_choices(raw, sessions):
    supplied = raw.get('choices', raw.get('prefer_sessions', ()))
    choices = tuple(key(item, 'choices[]', 64) for item in many(supplied, 'choices', 32))
    known = {session.session_id for session in sessions}
    unknown = [choice for choice in choices if choice not in known]
    if unknown:
        raise Problem('unknown_session', 'unknown session: ' + ', '.join(unknown), 422)
    if len(set(choices)) != len(choices):
        raise Problem('duplicate_choice', 'choices must not repeat a session', 422)
    return choices


def read_party(raw):
    party_size = whole(raw.get('party_size', raw.get('amount')), 'party_size', 1, MAX_PARTY_SIZE)
    return party_size


class ApplicationDoc:
    """单个团体留位申请，也是回执主键。"""

    @staticmethod
    def read(raw, sessions=()):
        row = as_object(raw, 'group application')
        request_id = key(row.get('request_id', row.get('receipt_id')), 'request_id', 120)
        group_id = key(row.get('group_id', row.get('group_name', request_id)), 'group_id', 120)
        party_size = read_party(row)
        submitted_at = whole(row.get('submitted_at', row.get('at', 0)), 'submitted_at', 0,
                             9_007_199_254_740_991)
        choices = read_choices(row, sessions) if sessions else tuple(
            key(item, 'choices[]', 64) for item in many(row.get('choices', ()), 'choices', 32))
        return Application(request_id=request_id, group_id=group_id, party_size=party_size,
                           choices=choices, submitted_at=submitted_at)

    @staticmethod
    def digest(doc):
        return sha256(encoded({
            'request_id': doc.request_id, 'group_id': doc.group_id, 'party_size': doc.party_size,
            'choices': list(doc.choices), 'submitted_at': doc.submitted_at,
        }).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Application:
    request_id: str
    group_id: str
    party_size: int
    choices: tuple[str, ...]
    submitted_at: int


class SeedGroupDoc:
    """场景初始化时带入的既有团体（可带已锁定状态与归属世代）。"""

    @staticmethod
    def read(raw, sessions):
        row = as_object(raw, 'seed group')
        request_id = key(row.get('request_id'), 'request_id', 120)
        group_id = key(row.get('group_id', request_id), 'group_id', 120)
        party_size = read_party(row)
        submitted_at = whole(row.get('submitted_at', 0), 'submitted_at', 0, 9_007_199_254_740_991)
        choices = read_choices(row, sessions)
        status = key(row.get('status', WAITING), 'status', 24)
        if status not in GROUP_STATUSES:
            raise Problem('invalid_status', f'unknown group status: {status}', 422)
        session_id = row.get('session_id')
        if session_id is not None:
            session_id = key(session_id, 'session_id', 64)
            if session_id not in {s.session_id for s in sessions}:
                raise Problem('unknown_session', f'unknown seed session: {session_id}', 422)
        epoch = whole(row.get('epoch', 1 if status in (HELD, NOTIFIED) else 0), 'epoch', 0, 100_000)
        if status in (HELD, NOTIFIED) and session_id is None:
            raise Problem('seed_requires_session', f'{status} group must carry session_id', 422)
        if status == WAITING and session_id is not None:
            raise Problem('seed_waiting_with_session', 'waiting group must not carry a session', 422)
        notice_id = row.get('notice_id')
        if notice_id is not None:
            notice_id = key(notice_id, 'notice_id', 120)
        notified_at = row.get('notified_at')
        if notified_at is not None:
            notified_at = whole(notified_at, 'notified_at', 0, 9_007_199_254_740_991)
        return SeedGroup(request_id=request_id, group_id=group_id, party_size=party_size,
                         choices=choices, submitted_at=submitted_at, status=status,
                         session_id=session_id, epoch=epoch, notice_id=notice_id,
                         notified_at=notified_at)


@dataclass(frozen=True)
class SeedGroup:
    request_id: str
    group_id: str
    party_size: int
    choices: tuple[str, ...]
    submitted_at: int
    status: str
    session_id: str | None
    epoch: int
    notice_id: str | None
    notified_at: int | None


class SetupDoc:
    @staticmethod
    def read(raw):
        row = as_object(raw, 'group board setup')
        sessions = tuple(Session.read(item) for item in many(row.get('sessions'), 'sessions', 200))
        if not sessions:
            raise Problem('empty_board', 'setup requires at least one session', 422)
        ids = [session.session_id for session in sessions]
        if len(set(ids)) != len(ids):
            raise Problem('duplicate_session', 'session ids must be unique', 422)
        groups = tuple(SeedGroupDoc.read(item, sessions) for item in many(row.get('groups', ()), 'groups', 500))
        request_ids = [group.request_id for group in groups]
        if len(set(request_ids)) != len(request_ids):
            raise Problem('duplicate_group', 'group request_ids must be unique', 422)
        return Setup(sessions=sessions, groups=groups)


@dataclass(frozen=True)
class Setup:
    sessions: tuple[Session, ...]
    groups: tuple[SeedGroup, ...]


class CancelDoc:
    """撤单记录。``epoch``/``session_id`` 标识该撤单针对的归属世代；

    改场后旧世代的迟到撤单与当前世代不符，必须被忽略。
    """

    @staticmethod
    def read(raw):
        row = as_object(raw, 'cancel event')
        event_id = key(row.get('cancel_id', row.get('event_id')), 'cancel_id', 120)
        request_id = key(row.get('request_id'), 'request_id', 120)
        epoch = row.get('epoch')
        if epoch is not None:
            epoch = whole(epoch, 'epoch', 1, 100_000)
        session_id = row.get('session_id')
        if session_id is not None:
            session_id = key(session_id, 'session_id', 64)
        occurred_at = whole(row.get('occurred_at', row.get('at', 0)), 'occurred_at', 0,
                            9_007_199_254_740_991)
        note = row.get('note')
        if note is not None:
            note = key(note, 'note', 1000)
        return Cancel(event_id=event_id, request_id=request_id, epoch=epoch,
                      session_id=session_id, occurred_at=occurred_at, note=note)


@dataclass(frozen=True)
class Cancel:
    event_id: str
    request_id: str
    epoch: int | None
    session_id: str | None
    occurred_at: int
    note: str | None


class NotifyDoc:
    @staticmethod
    def read(raw):
        row = as_object(raw, 'notify event')
        event_id = key(row.get('notice_id', row.get('event_id')), 'notice_id', 120)
        request_id = key(row.get('request_id'), 'request_id', 120)
        notified_at = whole(row.get('notified_at', row.get('at', 0)), 'notified_at', 0,
                            9_007_199_254_740_991)
        return Notify(event_id=event_id, request_id=request_id, notified_at=notified_at)


@dataclass(frozen=True)
class Notify:
    event_id: str
    request_id: str
    notified_at: int


def decision_view(decision):
    if decision is None:
        return None
    if isinstance(decision, Decision):
        return decision.to_dict()
    return decision


def _event_views(events):
    return [{'event_id': event['event_id'], 'kind': event['kind'], 'outcome': event['outcome'],
             'received_at': event['received_at'],
             'payload': json.loads(event['payload']) if isinstance(event['payload'], str) else event['payload']}
            for event in events]


def receipt_view(board, request_id, events=(), *, duplicate=False):
    """组装团体回执：核心是“现在排到哪一场”的当前归属。"""
    group = board.groups.get(request_id)
    if group is None:
        raise Problem('group_not_found', f'unknown group receipt: {request_id}', 404)
    session = board.sessions.get(group.session_id) if group.session_id else None
    positions = {}
    queue_lengths = {}
    for sid, queue in board.waitlist.items():
        queue_lengths[sid] = len(queue)
        if group.status == WAITING and request_id in queue:
            positions[sid] = queue.index(request_id) + 1
    relocations = [assignment.to_dict() for assignment in group.assignments if assignment.kind == ASSIGN_MOVE]
    return {
        'receipt_type': 'group_seat_receipt',
        'request_id': group.request_id,
        'group_id': group.group_id,
        'party_size': group.party_size,
        'submitted_at': group.submitted_at,
        'status': group.status,
        'status_label': STATUS_LABELS[group.status],
        'seats_reserved': group.party_size if group.status in OCCUPYING_STATUSES else 0,
        'current_session': ({'session_id': session.session_id, 'title': session.title,
                             'epoch': group.epoch} if session else None),
        'waitlist_positions': positions,
        'waitlist_lengths': queue_lengths,
        'choices': list(group.choices),
        'assignment_history': [item.to_dict() for item in group.assignments],
        'relocations': relocations,
        'decision': decision_view(group.decision),
        'events': _event_views(events),
        'duplicate': duplicate,
        'updated_at': group.updated_at,
    }


def board_view(board, now=0):
    sessions = []
    for session in board.sessions.values():
        occupying = [group for group in board.groups.values()
                     if group.status in OCCUPYING_STATUSES and group.session_id == session.session_id]
        view = session.to_view(sum(group.party_size for group in occupying))
        view['groups'] = [{'request_id': group.request_id, 'group_id': group.group_id,
                           'party_size': group.party_size, 'status': group.status,
                           'epoch': group.epoch, 'seq': group.seq}
                          for group in sorted(occupying, key=lambda item: item.sort_key())]
        sessions.append(view)
    waitlist = []
    for sid in sorted(board.waitlist, key=lambda value: (board.sessions[value].order, value)):
        for position, rid in enumerate(board.waitlist[sid], start=1):
            group = board.groups[rid]
            waitlist.append({'session_id': sid, 'position': position, 'request_id': rid,
                            'group_id': group.group_id, 'party_size': group.party_size,
                            'submitted_at': group.submitted_at, 'seq': group.seq})
    return {'generated_at': now, 'sessions': sessions, 'waitlist': waitlist,
            'group_counts': {status: sum(1 for group in board.groups.values() if group.status == status)
                            for status in GROUP_STATUSES}}
