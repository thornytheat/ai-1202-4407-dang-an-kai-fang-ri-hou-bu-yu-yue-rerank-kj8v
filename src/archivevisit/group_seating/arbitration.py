"""纯内存裁决引擎：容量核算、有界改场计划搜索与候补排序。

这里不接触数据库与时钟，所有函数都在 :class:`Board` 上原地演进，便于单元测试
与对拍。持久化层在一个 ``BEGIN IMMEDIATE`` 事务里载入 Board、调用本模块、
再把结果写回，因此并发申请由 SQLite 写事务串行化，不会超卖最后一组座位。

挪位裁定原则（对应值班诉求“想多接待一团，又怕一张新单带动一串改场”）：

1. 先按团体偏好场次顺序找直接空位，能直接留位就绝不改场；
2. 没有直接空位时，只在偏好目标场里搜索**有界、闭合**的改场计划：
   被移动的只能是 ``held``（尚未通知）团体，``notified`` 团体永不参与；
   每个被移动团体的落点必须在其可去场次内且当时容量足够；
   计划步数受 ``ArbitrationPolicy.max_moves`` 限制，搜索状态数受
   ``state_cap`` 限制；
3. 找不到安全计划就裁定不挪位，新团体进入其全部可去场次的候补排序，
   回执写明每个场次的排队位置；
4. 撤单后的候补递补只做目标场的直接 FIFO 递补，不再发起第二轮改场，
   避免一张撤单反向带动一串改场。
"""

from dataclasses import dataclass, field

from .contracts import (
    ASSIGN_APPLY,
    ASSIGN_MOVE,
    ASSIGN_PROMOTE,
    HELD,
    NOTIFIED,
    OCCUPYING_STATUSES,
    REASON_BOUNDED_REARRANGEMENT,
    REASON_CHAIN_TOO_LONG,
    REASON_DIRECT_CAPACITY,
    REASON_LOCKED_BLOCKER,
    REASON_NO_SAFE_PLAN,
    REASON_PARTY_TOO_LARGE,
    RULING_DIRECT,
    RULING_REJECTED,
    RULING_RELOCATED,
    RULING_WAITLISTED,
    WAITING,
    ArbitrationPolicy,
    Assignment,
    Decision,
    Group,
    Move,
    Session,
    Application,
)


@dataclass
class Board:
    """一次裁决事务内的完整座位板。"""

    sessions: dict[str, Session]
    groups: dict[str, Group] = field(default_factory=dict)
    waitlist: dict[str, list[str]] = field(default_factory=dict)
    seq_counter: int = 0

    @classmethod
    def empty(cls, sessions):
        return cls(sessions={session.session_id: session for session in sessions})

    def ordered_session_ids(self, choices):
        """团体有效偏好：显式 choices 优先；空 choices 取板上按 order 排序的全部场次。"""
        if choices:
            return tuple(choices)
        return tuple(sid for sid in sorted(self.sessions,
                                           key=lambda sid: (self.sessions[sid].order, sid)))

    def take_seq(self):
        self.seq_counter += 1
        return self.seq_counter

    def occupancy(self, session_id, loc=None):
        """当前已占座位数。``loc`` 描述搜索过程中被移动团体的临时落点。"""
        total = 0
        for group in self.groups.values():
            if group.status not in OCCUPYING_STATUSES:
                continue
            current = loc.get(group.request_id, group.session_id) if loc else group.session_id
            if current == session_id:
                total += group.party_size
        return total

    def remaining(self, session_id, loc=None):
        session = self.sessions.get(session_id)
        if session is None:
            return 0
        return session.capacity - self.occupancy(session_id, loc)

    def queue_for(self, session_id):
        queue = self.waitlist.setdefault(session_id, [])
        queue.sort(key=lambda rid: self.groups[rid].sort_key())
        return queue

    def enqueue(self, request_id, choices):
        for sid in self.ordered_session_ids(choices):
            queue = self.waitlist.setdefault(sid, [])
            if request_id not in queue:
                queue.append(request_id)
        for sid in self.waitlist:
            self.queue_for(sid)

    def remove_from_waitlist(self, request_id):
        for sid, queue in list(self.waitlist.items()):
            if request_id in queue:
                queue.remove(request_id)
            if not queue:
                self.waitlist.pop(sid, None)


def _move_edge_key(board, group, destination):
    session = board.sessions[group.session_id]
    target = board.sessions[destination]
    return (session.order, group.sort_key(), target.order, destination, group.request_id)


def find_plan(board, target_id, party_size, policy):
    """BFS 搜索最少步数的闭合改场计划。

    返回 ``(moves, diagnosis)``；``moves`` 为 :class:`Move` 之外的三元组
    ``(request_id, from_session, to_session)`` 执行序列（按执行顺序）。
    BFS 按稳定键扩展，最短计划唯一确定。
    """
    target = board.sessions[target_id]
    root_loc = {}
    if board.remaining(target_id, root_loc) >= party_size:
        return (), {'plan_moves': 0, 'result': 'already_fits'}

    # 状态：(临时落点 loc, 已执行边, 已移动团体)。loc 只记录被移动团体。
    start = (dict(root_loc), (), frozenset())
    queue = [start]
    visited = {tuple(sorted(root_loc.items()))}
    states_seen = 0
    truncated = False

    def goal(loc):
        return board.remaining(target_id, loc) >= party_size

    while queue:
        loc, edges, moved = queue.pop(0)
        states_seen += 1
        if goal(loc):
            return edges, {'plan_moves': len(edges), 'result': 'plan_found', 'states': states_seen}
        if len(edges) >= policy.max_moves:
            truncated = True
            continue
        if states_seen > policy.state_cap:
            truncated = True
            continue
        candidates = []
        for group in board.groups.values():
            if group.status != HELD or group.request_id in moved:
                continue
            source = loc.get(group.request_id, group.session_id)
            if source is None or source not in board.sessions:
                continue
            destinations = board.ordered_session_ids(group.choices)
            for destination in destinations:
                if destination == source or destination == target_id:
                    continue
                if board.remaining(destination, loc) < group.party_size:
                    continue
                candidates.append((_move_edge_key(board, group, destination),
                                   group.request_id, source, destination))
        candidates.sort(key=lambda item: item[0])
        for _, rid, source, destination in candidates:
            next_loc = dict(loc)
            next_loc[rid] = destination
            key = tuple(sorted(next_loc.items()))
            if key in visited:
                continue
            visited.add(key)
            queue.append((next_loc, edges + ((rid, source, destination),),
                         moved | {rid}))
    diagnosis = _failure_diagnosis(board, target_id, party_size, policy, states_seen, truncated)
    diagnosis['states'] = states_seen
    return None, diagnosis


def _failure_diagnosis(board, target_id, party_size, policy, states_seen, truncated):
    remaining = board.remaining(target_id)
    deficit = max(0, party_size - remaining)
    in_target = [g for g in board.groups.values()
                if g.status in OCCUPYING_STATUSES and g.session_id == target_id]
    movable = [g for g in in_target if g.status == HELD]
    locked = [g for g in in_target if g.status == NOTIFIED]

    def has_alternative_exit(group):
        return any(destination != target_id
                   for destination in board.ordered_session_ids(group.choices))

    root_groups = [g for g in movable if not has_alternative_exit(g)]
    relocatable = [g for g in movable if has_alternative_exit(g)]
    relocatable_size = sum(g.party_size for g in relocatable)
    # 无论搜索预算多大，已通知团体不能动、只认本场的团体无处可去；
    # 若可迁出团体的座位总量仍补不上缺口，裁定根因是锁定/扎根阻挡。
    if not relocatable or relocatable_size < deficit:
        code = REASON_LOCKED_BLOCKER
        why = 'locked_or_rooted_blocker'
    elif truncated:
        code = REASON_CHAIN_TOO_LONG
        why = 'search_budget_exhausted'
    else:
        code = REASON_NO_SAFE_PLAN
        why = 'no_closed_destination'
    return {'result': 'no_plan', 'reason_code': code, 'why': why,
            'remaining': remaining, 'deficit': deficit,
            'movable_in_target': [g.request_id for g in movable],
            'rooted_in_target': [g.request_id for g in root_groups],
            'locked_in_target': [g.request_id for g in locked],
            'max_moves': policy.max_moves, 'truncated': truncated}


def _apply_move(board, edge, now, reason):
    rid, source, destination = edge
    group = board.groups[rid]
    group.epoch += 1
    group.session_id = destination
    group.updated_at = now
    assignment = Assignment(epoch=group.epoch, session_id=destination, kind=ASSIGN_MOVE,
                            reason=reason, at=now, from_session=source)
    group.assignments = group.assignments + (assignment,)
    return Move(request_id=rid, group_id=group.group_id, party_size=group.party_size,
                from_session=source, to_session=destination, epoch=group.epoch, reason=reason)


def arbitrate(board, application, policy=None, now=0):
    """对一个新团体申请做完整裁决，并把结果演进进 ``board``。

    返回 :class:`Decision`。调用方负责把 board 的变化持久化。
    """
    policy = policy or ArbitrationPolicy()
    choices = board.ordered_session_ids(application.choices)
    largest_capacity = max((session.capacity for session in board.sessions.values()), default=0)
    if application.party_size > largest_capacity:
        group = Group(request_id=application.request_id, group_id=application.group_id,
                      party_size=application.party_size, choices=choices,
                      submitted_at=application.submitted_at, seq=board.take_seq(),
                      status=WAITING, created_at=now, updated_at=now)
        group.status = RULING_REJECTED
        board.groups[group.request_id] = group
        decision = Decision(RULING_REJECTED, REASON_PARTY_TOO_LARGE, None, (), {},
                            {'largest_capacity': largest_capacity})
        group.decision = decision.to_dict()
        return decision

    seq = board.take_seq()
    applicant = Group(request_id=application.request_id, group_id=application.group_id,
                      party_size=application.party_size, choices=choices,
                      submitted_at=application.submitted_at, seq=seq,
                      created_at=now, updated_at=now)

    # 第一步：偏好顺序上的直接留位。
    for sid in choices:
        if board.remaining(sid) >= application.party_size:
            applicant.status = HELD
            applicant.session_id = sid
            applicant.epoch = 1
            applicant.assignments = (Assignment(epoch=1, session_id=sid, kind=ASSIGN_APPLY,
                                                reason=REASON_DIRECT_CAPACITY, at=now),)
            board.groups[applicant.request_id] = applicant
            decision = Decision(RULING_DIRECT, REASON_DIRECT_CAPACITY, sid, (), {},
                                {'remaining_before': board.remaining(sid) + application.party_size})
            applicant.decision = decision.to_dict()
            return decision

    # 第二步：为每个偏好目标场寻找有界闭合改场计划。
    considered = []
    for target_id in choices:
        edges, diagnosis = find_plan(board, target_id, application.party_size, policy)
        considered.append({'session_id': target_id, **diagnosis})
        if edges is None:
            continue
        moves = tuple(_apply_move(board, edge, now, REASON_BOUNDED_REARRANGEMENT) for edge in edges)
        applicant.status = HELD
        applicant.session_id = target_id
        applicant.epoch = 1
        applicant.assignments = (Assignment(epoch=1, session_id=target_id, kind=ASSIGN_APPLY,
                                            reason=REASON_BOUNDED_REARRANGEMENT, at=now),)
        board.groups[applicant.request_id] = applicant
        decision = Decision(RULING_RELOCATED, REASON_BOUNDED_REARRANGEMENT, target_id, moves, {},
                            {'considered': considered, 'moves_planned': len(moves)})
        applicant.decision = decision.to_dict()
        return decision

    # 第三步：裁定不挪位，进入候补排序，保留所有可去场次的位置。
    applicant.status = WAITING
    board.groups[applicant.request_id] = applicant
    board.enqueue(applicant.request_id, choices)
    positions = {sid: board.queue_for(sid).index(applicant.request_id) + 1 for sid in choices}
    if considered:
        # 偏好序最前的目标场给出根因；各场诊断完整保存在 details 中。
        reason = considered[0].get('reason_code') or REASON_NO_SAFE_PLAN
    else:
        reason = REASON_ALL_CHOICES_FULL
    decision = Decision(RULING_WAITLISTED, reason, None, (), positions,
                       {'considered': considered, 'max_moves': policy.max_moves})
    applicant.decision = decision.to_dict()
    return decision


def promote_waitlist(board, session_id, now, policy=None):
    """撤单释放后按 FIFO 直接递补该场候补，不发起改场链。

    队首团体若放不下则停止（严格队列顺序，不跳号）。返回被递补的 Group 列表。
    """
    policy = policy or ArbitrationPolicy()
    promoted = []
    if not policy.promote_on_cancel:
        return promoted
    queue = board.waitlist.get(session_id, [])
    for rid in list(queue):
        group = board.groups.get(rid)
        if group is None or group.status != WAITING:
            queue.remove(rid)
            continue
        if board.remaining(session_id) < group.party_size:
            break
        queue.remove(rid)
        group.status = HELD
        group.session_id = session_id
        group.epoch = max(group.epoch, 0) + 1
        group.updated_at = now
        group.assignments = group.assignments + (Assignment(
            epoch=group.epoch, session_id=session_id, kind=ASSIGN_PROMOTE,
            reason='cancel_release_promotion', at=now),)
        board.remove_from_waitlist(rid)
        promoted.append(group)
    return promoted
