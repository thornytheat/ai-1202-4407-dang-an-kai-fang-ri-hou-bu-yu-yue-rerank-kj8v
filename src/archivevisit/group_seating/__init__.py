"""团体开放日留位与改场仲裁。

业务背景：开放日候补原先只产出“推荐场次”（见 :mod:`archivevisit.session_finder`
与 :mod:`archivevisit.waitlist_packet`），候补名单不锁定任何席位。值班台现在需要
一条真正的留位链路：

* 团体从原查询入口提交申请，系统在场次容量内实际留位并签发可回读的回执；
* 回执随时可查“这个团体现在排到哪一场”，改场后回执反映当前归属与 Assignment 世代；
* 同一组最后座位被多团同时争抢时，串行化裁决，最多一团留成；
* 改场之后迟到的撤单记录若指向旧 Assignment 世代，只登记、不释放新场留位；
* 已通知入场的团体状态锁定，任何仲裁都不得改场；
* 新单触发的挪位必须是有界、可闭合的计划；超出搬迁预算或会触及锁定团体时，
  系统裁定不挪位，新团体进入候补排序并保留其它可去场次。

核心裁决 :func:`archivevisit.group_seating.arbitration.arbitrate` 是纯内存函数，
持久化与并发由 :mod:`archivevisit.group_seating.store` 负责，对外门面是
:class:`archivevisit.group_seating.service.GroupSeatDesk`。
"""

from .contracts import (
    ASSIGN_KINDS,
    CANCEL_OUTCOME_APPLIED,
    CANCEL_OUTCOME_ALREADY_CANCELLED,
    CANCEL_OUTCOME_IGNORED_STALE,
    GROUP_STATUSES,
    NOTIFY_OUTCOME_ALREADY,
    NOTIFY_OUTCOME_NOTIFIED,
    REASON_CODES,
    RULING_CODES,
    STATUS_LABELS,
    ApplicationDoc,
    Assignment,
    Decision,
    Group,
    Move,
    SeedGroupDoc,
    Session,
    SetupDoc,
    CancelDoc,
    NotifyDoc,
    ArbitrationPolicy,
    decision_view,
    receipt_view,
    board_view,
)
from .arbitration import Board, arbitrate, find_plan
from .service import GroupSeatDesk
from .store import GroupSeatStore
from .narrative import run_scenario, load_scenario as load_group_scenario, receipt_from_transcript

__all__ = [
    'GroupSeatDesk',
    'GroupSeatStore',
    'run_scenario',
    'load_group_scenario',
    'receipt_from_transcript',
    'Board',
    'arbitrate',
    'find_plan',
    'ArbitrationPolicy',
    'Session',
    'Group',
    'Assignment',
    'Move',
    'Decision',
    'ApplicationDoc',
    'SeedGroupDoc',
    'SetupDoc',
    'CancelDoc',
    'NotifyDoc',
    'decision_view',
    'receipt_view',
    'board_view',
    'GROUP_STATUSES',
    'STATUS_LABELS',
    'RULING_CODES',
    'REASON_CODES',
    'ASSIGN_KINDS',
    'CANCEL_OUTCOME_APPLIED',
    'CANCEL_OUTCOME_ALREADY_CANCELLED',
    'CANCEL_OUTCOME_IGNORED_STALE',
    'NOTIFY_OUTCOME_NOTIFIED',
    'NOTIFY_OUTCOME_ALREADY',
]
