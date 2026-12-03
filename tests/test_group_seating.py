"""团体留位与改场仲裁的规则回归测试。

覆盖任务叙事中的全部硬性约束：

* 两团同时申请争最后一组座位，原子串行化，最多一团留成；
* 改场后晚到的旧世代撤单不得释放新场留位；
* 已通知入场的团体不得被仲裁改场；
* 新单触发的挪位必须有界、闭合，越预算或触及锁定团体时裁定不挪位；
* 候补排序保留团体在其它场次的位置，撤单后按 FIFO 递补；
* 回执始终反映团体“现在”的场次与实际留位结果。
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from archivevisit.group_seating import (
    ArbitrationPolicy,
    GroupSeatDesk,
    run_scenario,
    load_group_scenario,
    receipt_from_transcript,
)
from archivevisit.storage import Problem
from archivevisit.server import Service
from archivevisit.desk import VisitDesk
from archivevisit.fixtures import load_settings


def make_desk(tmp, settings=None, clock=None, name='group.sqlite3'):
    return GroupSeatDesk(Path(tmp) / name, settings or load_settings(), clock)


def setup_board(desk, sessions, groups):
    return desk.setup({'sessions': sessions, 'groups': groups})


def session(sid, title=None, capacity=10, order=0):
    return {'session_id': sid, 'title': title or sid, 'capacity': capacity, 'order': order}


def seed(rid, party=2, choices=(), status='held', sid=None, epoch=1, submitted=1000, **extra):
    row = {'request_id': rid, 'group_id': rid, 'party_size': party, 'choices': list(choices),
           'submitted_at': submitted, 'status': status}
    if sid is not None:
        row['session_id'] = sid
        row['epoch'] = epoch
    row.update(extra)
    return row


def apply_doc(rid, party=2, choices=('A',), submitted=2000, group_id=None):
    return {'request_id': rid, 'group_id': group_id or rid, 'party_size': party,
            'choices': list(choices), 'submitted_at': submitted}


class TestDirectHoldAndReceipt(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = make_desk(self.tmp.name, clock=lambda: 5000)
        setup_board(self.desk, [session('A', capacity=6)], [])

    def test_direct_hold_writes_current_session_receipt(self):
        receipt = self.desk.apply(apply_doc('G1', party=2, choices=['A']))
        self.assertEqual(receipt['status'], 'held')
        self.assertEqual(receipt['seats_reserved'], 2)
        self.assertEqual(receipt['current_session'], {'session_id': 'A', 'title': 'A', 'epoch': 1})
        self.assertEqual(receipt['decision']['ruling'], 'direct')
        board = self.desk.board()
        self.assertEqual(board['sessions'][0]['occupied'], 2)
        self.assertEqual(board['sessions'][0]['remaining'], 4)
        # 凭回执编号随时回读，结果一致。
        again = self.desk.receipt('G1')
        self.assertEqual(again['current_session']['session_id'], 'A')
        self.assertEqual([a['kind'] for a in again['assignment_history']], ['apply'])

    def test_same_request_retry_is_idempotent_and_conflicting_payload_rejected(self):
        doc = apply_doc('G1')
        first = self.desk.apply(doc)
        retry = self.desk.apply(dict(doc))
        self.assertTrue(retry['duplicate'])
        self.assertEqual(retry['current_session'], first['current_session'])
        self.assertEqual(self.desk.board()['sessions'][0]['occupied'], 2)
        with self.assertRaises(Problem) as caught:
            self.desk.apply(apply_doc('G1', party=3))
        self.assertEqual(caught.exception.code, 'request_conflict')

    def test_unknown_session_and_bad_party_are_rejected(self):
        with self.assertRaises(Problem) as caught:
            self.desk.apply(apply_doc('G1', choices=['NOPE']))
        self.assertEqual(caught.exception.code, 'unknown_session')
        with self.assertRaises(Problem) as caught2:
            self.desk.apply({'request_id': 'G2', 'party_size': 0, 'choices': ['A']})
        self.assertEqual(caught2.exception.code, 'invalid_integer')

    def test_party_larger_than_every_session_is_rejected(self):
        receipt = self.desk.apply(apply_doc('BIG', party=99, choices=['A']))
        self.assertEqual(receipt['status'], 'rejected')
        self.assertEqual(receipt['decision']['ruling'], 'rejected')


class TestLastBlockRace(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = make_desk(self.tmp.name)
        # A 容量 6：一个已通知锁定团 + 一个只认 A 的留成团，恰好剩 2 座（一组）。
        setup_board(self.desk, [session('A', capacity=6), session('B', capacity=8)], [
            seed('G-LOCK', party=2, choices=['A'], status='notified', sid='A',
                 notice_id='N-LOCK', notified_at=900),
            seed('G-ROOT', party=2, choices=['A'], status='held', sid='A', submitted=950),
        ])

    def test_batch_simultaneous_pair_at_most_one_group_holds(self):
        result = self.desk.apply_batch({'applications': [
            apply_doc('R1', choices=['A'], submitted=1000),
            apply_doc('R2', choices=['A'], submitted=1000),
        ]})
        by_id = {r['request_id']: r for r in result['results']}
        held = [rid for rid, r in by_id.items() if r['status'] == 'held']
        waiting = [rid for rid, r in by_id.items() if r['status'] == 'waiting']
        self.assertEqual(sorted(held), ['R1'])  # 批内顺序 + 相同时间戳的稳定裁决
        self.assertEqual(waiting, ['R2'])
        self.assertEqual(by_id['R1']['current_session']['session_id'], 'A')
        self.assertEqual(by_id['R2']['waitlist_positions'], {'A': 1})
        board = self.desk.board()
        a = next(s for s in board['sessions'] if s['session_id'] == 'A')
        self.assertEqual(a['occupied'], 6)
        self.assertEqual(a['remaining'], 0)
        self.assertEqual([(w['request_id'], w['position']) for w in board['waitlist']],
                         [('R2', 1)])

    def test_concurrent_http_style_submits_never_oversell_last_block(self):
        # 四个线程同时抢 A 的最后 2 座；SQLite IMMEDIATE 串行化，最多一团留成。
        barrier = threading.Barrier(4)

        def submit(rid):
            barrier.wait()
            return self.desk.apply(apply_doc(rid, choices=['A'], submitted=1000))

        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(submit, ['T1', 'T2', 'T3', 'T4']))
        held = [r for r in receipts if r['status'] == 'held']
        self.assertEqual(len(held), 1)
        board = self.desk.board()
        a = next(s for s in board['sessions'] if s['session_id'] == 'A')
        self.assertEqual(a['occupied'], 6)
        self.assertEqual(a['remaining'], 0)
        self.assertEqual(len(board['waitlist']), 3)

    def test_batch_is_atomic_when_one_document_is_invalid(self):
        with self.assertRaises(Problem):
            self.desk.apply_batch({'applications': [
                apply_doc('OK1', choices=['A']),
                apply_doc('BAD', choices=['GHOST']),
            ]})
        # 整批回滚：OK1 也没有落账。
        with self.assertRaises(Problem) as caught:
            self.desk.receipt('OK1')
        self.assertEqual(caught.exception.code, 'group_not_found')


class TestBoundedRelocation(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def desk_with(self, settings=None):
        return make_desk(self.tmp.name, settings)

    def test_safe_single_move_lets_new_group_hold_and_receipt_lists_moves(self):
        desk = self.desk_with()
        setup_board(desk, [session('C', capacity=4, order=3), session('B', capacity=8, order=2)], [
            seed('G-MOVE', party=2, choices=['C', 'B'], status='held', sid='C', submitted=100),
            seed('G-ROOT', party=2, choices=['C'], status='held', sid='C', submitted=110),
        ])
        receipt = desk.apply(apply_doc('G-NEW', party=2, choices=['C'], submitted=2000))
        self.assertEqual(receipt['status'], 'held')
        self.assertEqual(receipt['current_session']['session_id'], 'C')
        self.assertEqual(receipt['decision']['ruling'], 'relocated')
        moves = receipt['decision']['moves']
        self.assertEqual([(m['request_id'], m['from_session'], m['to_session'], m['epoch'])
                          for m in moves], [('G-MOVE', 'C', 'B', 2)])
        moved = desk.receipt('G-MOVE')
        self.assertEqual(moved['status'], 'held')
        self.assertEqual(moved['current_session'], {'session_id': 'B', 'title': 'B', 'epoch': 2})
        self.assertEqual([a['kind'] for a in moved['assignment_history']], ['seed', 'move'])
        board = desk.board()
        occupancy = {s['session_id']: (s['occupied'], s['capacity']) for s in board['sessions']}
        self.assertEqual(occupancy['C'], (4, 4))   # G-ROOT + G-NEW
        self.assertEqual(occupancy['B'], (2, 8))   # G-MOVE 迁入

    def test_two_hop_chain_is_found_in_execution_order(self):
        desk = self.desk_with()
        setup_board(desk, [session('C', capacity=4), session('B', capacity=2), session('E', capacity=4)], [
            seed('G-C1', party=2, choices=['C', 'B'], status='held', sid='C', submitted=100),
            seed('G-C2', party=2, choices=['C'], status='held', sid='C', submitted=110),
            seed('G-B1', party=2, choices=['B', 'E'], status='held', sid='B', submitted=120),
        ])
        receipt = desk.apply(apply_doc('G-NEW', choices=['C']))
        self.assertEqual(receipt['decision']['ruling'], 'relocated')
        self.assertEqual([(m['request_id'], m['from_session'], m['to_session'])
                           for m in receipt['decision']['moves']],
                         [('G-B1', 'B', 'E'), ('G-C1', 'C', 'B')])
        board = desk.board()
        occ = {s['session_id']: s['occupied'] for s in board['sessions']}
        self.assertEqual(occ, {'C': 4, 'B': 2, 'E': 2})

    def test_chain_beyond_budget_rules_no_move_and_keeps_board_unchanged(self):
        desk = self.desk_with({'group_arbitration': {'max_relocation_moves': 1}})
        setup_board(desk, [session('C', capacity=4), session('B', capacity=2), session('E', capacity=4)], [
            seed('G-C1', party=2, choices=['C', 'B'], status='held', sid='C'),
            seed('G-C2', party=2, choices=['C'], status='held', sid='C'),
            seed('G-B1', party=2, choices=['B', 'E'], status='held', sid='B'),
        ])
        receipt = desk.apply(apply_doc('G-NEW', choices=['C']))
        self.assertEqual(receipt['status'], 'waiting')
        self.assertEqual(receipt['decision']['ruling'], 'waitlisted')
        self.assertEqual(receipt['decision']['reason'], 'rearrangement_chain_too_long')
        self.assertEqual(list(receipt['decision']['moves']), [])
        # 任何既有团体都没有被改场。
        self.assertEqual(desk.receipt('G-C1')['current_session']['session_id'], 'C')
        self.assertEqual(desk.receipt('G-B1')['current_session']['session_id'], 'B')
        self.assertEqual(desk.receipt('G-NEW')['waitlist_positions'], {'C': 1})

    def test_notified_group_is_never_moved_even_when_it_has_alternatives(self):
        desk = self.desk_with()
        setup_board(desk, [session('C', capacity=2), session('B', capacity=8)], [
            seed('G-LOCK', party=2, choices=['C', 'B'], status='notified', sid='C',
                 notice_id='N1', notified_at=10),
        ])
        receipt = desk.apply(apply_doc('G-NEW', choices=['C']))
        self.assertEqual(receipt['status'], 'waiting')
        self.assertEqual(receipt['decision']['reason'], 'locked_or_rooted_blocker')
        locked = desk.receipt('G-LOCK')
        self.assertEqual(locked['status'], 'notified')
        self.assertEqual(locked['current_session']['session_id'], 'C')
        self.assertEqual([a['kind'] for a in locked['assignment_history']], ['seed'])
        c_session = next(s for s in desk.board()['sessions'] if s['session_id'] == 'C')
        self.assertEqual(c_session['remaining'], 0)

    def test_arbitration_policy_defaults_are_bounded(self):
        policy = ArbitrationPolicy.from_settings(None)
        self.assertEqual(policy.max_moves, 3)
        with self.assertRaises(Problem):
            ArbitrationPolicy.from_settings({'group_arbitration': {'max_relocation_moves': 0.5}})


class TestCancelAndPromotion(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = make_desk(self.tmp.name)

    def test_late_stale_cancel_after_move_keeps_new_session_hold(self):
        setup_board(self.desk, [session('C', capacity=4), session('B', capacity=8)], [
            seed('G-MOVE', party=2, choices=['C', 'B'], status='held', sid='C'),
            seed('G-ROOT', party=2, choices=['C'], status='held', sid='C'),
        ])
        self.desk.apply(apply_doc('G-NEW', choices=['C']))
        # G-MOVE 已改到 B（epoch 2）。
        moved = self.desk.receipt('G-MOVE')
        self.assertEqual(moved['current_session']['epoch'], 2)

        response = self.desk.cancel({
            'cancel_id': 'C-OLD-1', 'request_id': 'G-MOVE', 'epoch': 1, 'session_id': 'C',
            'occurred_at': 3000, 'note': '改场后才送到的旧场撤单'})
        self.assertEqual(response['outcome'], 'ignored_stale_assignment')
        self.assertFalse(response['applied'])
        current = self.desk.receipt('G-MOVE')
        self.assertEqual(current['status'], 'held')
        self.assertEqual(current['current_session'], {'session_id': 'B', 'title': 'B', 'epoch': 2})
        event = next(e for e in current['events'] if e['event_id'] == 'C-OLD-1')
        self.assertEqual(event['outcome'], 'ignored_stale_assignment')
        board = self.desk.board()
        b = next(s for s in board['sessions'] if s['session_id'] == 'B')
        self.assertEqual(b['occupied'], 2)  # 新场留位没有被撤单释放

        # 同一撤单事件重试安全，不会重复处理。
        retry = self.desk.cancel({'cancel_id': 'C-OLD-1', 'request_id': 'G-MOVE',
                                  'epoch': 1, 'session_id': 'C'})
        self.assertTrue(retry['duplicate'])
        self.assertEqual(retry['outcome'], 'ignored_stale_assignment')

    def test_current_cancel_releases_seats_and_promotes_fifo(self):
        setup_board(self.desk, [session('C', capacity=4)], [
            seed('G-CUR', party=2, choices=['C'], status='held', sid='C', submitted=100),
            seed('G-OTHER', party=2, choices=['C'], status='held', sid='C', submitted=110),
            seed('G-W1', party=2, choices=['C'], status='waiting', submitted=200),
            seed('G-W2', party=2, choices=['C'], status='waiting', submitted=210),
        ])
        response = self.desk.cancel({'cancel_id': 'C1', 'request_id': 'G-CUR',
                                     'epoch': 1, 'session_id': 'C'})
        self.assertEqual(response['outcome'], 'applied')
        self.assertEqual([p['request_id'] for p in response['promoted']], ['G-W1'])
        w1 = self.desk.receipt('G-W1')
        self.assertEqual(w1['status'], 'held')
        self.assertEqual(w1['current_session']['session_id'], 'C')
        self.assertEqual(w1['current_session']['epoch'], 1)
        self.assertEqual([a['kind'] for a in w1['assignment_history']], ['promote'])
        w2 = self.desk.receipt('G-W2')
        self.assertEqual(w2['status'], 'waiting')
        self.assertEqual(w2['waitlist_positions'], {'C': 1})
        cur = self.desk.receipt('G-CUR')
        self.assertEqual(cur['status'], 'cancelled')

    def test_promotion_stops_at_head_that_does_not_fit_without_jumping(self):
        setup_board(self.desk, [session('C', capacity=6)], [
            seed('G-CUR', party=2, choices=['C'], status='held', sid='C'),
            seed('G-OTHER', party=2, choices=['C'], status='held', sid='C'),
            seed('G-BIG', party=5, choices=['C'], status='waiting', submitted=200),
            seed('G-SMALL', party=2, choices=['C'], status='waiting', submitted=210),
        ])
        response = self.desk.cancel({'cancel_id': 'C1', 'request_id': 'G-CUR'})
        # 释放 2 座后 C 余 4；队首 5 人团放不下，严格 FIFO 不跳号递补小团。
        self.assertEqual(response['promoted'], [])
        self.assertEqual(self.desk.receipt('G-BIG')['status'], 'waiting')
        self.assertEqual(self.desk.receipt('G-SMALL')['status'], 'waiting')

    def test_cancel_unknown_group_is_404(self):
        setup_board(self.desk, [session('A', capacity=4)], [])
        with self.assertRaises(Problem) as caught:
            self.desk.cancel({'cancel_id': 'X', 'request_id': 'GHOST'})
        self.assertEqual(caught.exception.code, 'group_not_found')


class TestNotifyLock(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = make_desk(self.tmp.name)
        setup_board(self.desk, [session('A', capacity=4)], [])

    def test_notify_transitions_held_to_locked_and_is_idempotent(self):
        self.desk.apply(apply_doc('G1', choices=['A']))
        response = self.desk.notify({'notice_id': 'N1', 'request_id': 'G1'})
        self.assertEqual(response['outcome'], 'notified')
        self.assertEqual(response['receipt']['status'], 'notified')
        again = self.desk.notify({'notice_id': 'N1', 'request_id': 'G1'})
        self.assertTrue(again['duplicate'])
        # 不同通知记录再次通知同一已锁定团体：幂等语义为 already_notified。
        second = self.desk.notify({'notice_id': 'N2', 'request_id': 'G1'})
        self.assertEqual(second['outcome'], 'already_notified')

    def test_notify_waiting_group_rejected(self):
        # A 容量 4：先到的 4 人团直接满场，后到的 2 人团进入候补。
        self.desk.apply({'request_id': 'GH', 'group_id': 'GH', 'party_size': 4,
                         'choices': ['A'], 'submitted_at': 2})
        self.desk.apply({'request_id': 'GW', 'group_id': 'GW', 'party_size': 2,
                         'choices': ['A'], 'submitted_at': 3})
        self.assertEqual(self.desk.receipt('GW')['status'], 'waiting')
        with self.assertRaises(Problem) as caught:
            self.desk.notify({'notice_id': 'N-W', 'request_id': 'GW'})
        self.assertEqual(caught.exception.code, 'notify_requires_hold')


class TestWaitlistOrdering(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = make_desk(self.tmp.name)
        setup_board(self.desk, [session('A', capacity=2, order=1),
                                session('B', capacity=2, order=2),
                                session('C', capacity=2, order=3)], [
            seed('OCC-A', party=2, choices=['A'], status='held', sid='A'),
            seed('OCC-B', party=2, choices=['B'], status='held', sid='B'),
            seed('OCC-C', party=2, choices=['C'], status='held', sid='C'),
        ])

    def test_waitlist_positions_across_all_acceptable_sessions(self):
        result = self.desk.apply_batch({'applications': [
            apply_doc('W1', choices=['A', 'B', 'C'], submitted=3000),
            apply_doc('W2', choices=['A', 'B', 'C'], submitted=2000),  # 更早提交排前
        ]})
        w1 = next(r for r in result['results'] if r['request_id'] == 'W1')
        w2 = next(r for r in result['results'] if r['request_id'] == 'W2')
        # 排序键 (submitted_at, seq, request_id)：W2 先到，每个场次都是第 1。
        self.assertEqual(w2['waitlist_positions'], {'A': 1, 'B': 1, 'C': 1})
        self.assertEqual(w1['waitlist_positions'], {'A': 2, 'B': 2, 'C': 2})
        board = self.desk.board()
        for sid in ('A', 'B', 'C'):
            queue = [w['request_id'] for w in board['waitlist'] if w['session_id'] == sid]
            self.assertEqual(queue, ['W2', 'W1'])


class TestNarrativeScenario(unittest.TestCase):
    def test_replay_sample_script_satisfies_every_clause(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        desk = GroupSeatDesk(Path(tmp.name) / 'narrative.sqlite3', load_settings(),
                             clock=lambda: 1780003600)
        scenario = load_group_scenario()
        transcript = run_scenario(desk, scenario)

        def receipt(rid):
            return desk.receipt(rid)

        race1 = receipt('G-RACE-1')
        race2 = receipt('G-RACE-2')
        new = receipt('G-NEW')
        chain = receipt('G-CHAIN')
        c2 = receipt('G-C2')
        wait = receipt('G-WAIT')
        new2 = receipt('G-NEW2')

        # 两团争最后一组座位：先提交的一团留成并随后通知锁定，另一团候补 A 第 1。
        self.assertEqual(race1['status'], 'notified')
        self.assertEqual(race1['current_session']['session_id'], 'A')
        self.assertEqual(race2['status'], 'waiting')
        self.assertEqual(race2['waitlist_positions'], {'A': 1})

        # 新单触发一次有界改场：G-CHAIN 从 C 迁到 B，新团留 C，回执写明挪位清单。
        self.assertEqual(new['status'], 'held')
        self.assertEqual(new['current_session']['session_id'], 'C')
        self.assertEqual(new['decision']['ruling'], 'relocated')
        self.assertEqual([m['request_id'] for m in new['decision']['moves']], ['G-CHAIN'])
        self.assertEqual([(m['from_session'], m['to_session'])
                           for m in new['decision']['moves']], [('C', 'B')])
        self.assertEqual(chain['status'], 'held')
        self.assertEqual(chain['current_session'], {'session_id': 'B', 'title': '二号场·分馆', 'epoch': 2})

        # 改场后晚到的旧 epoch=1/C 撤单被忽略，B 场留位原样保留。
        stale_event = next(e for e in chain['events'] if e['event_id'] == 'C-STALE-CHAIN')
        self.assertEqual(stale_event['outcome'], 'ignored_stale_assignment')
        board = desk.board()
        b_session = next(s for s in board['sessions'] if s['session_id'] == 'B')
        self.assertEqual(b_session['occupied'], 6)  # G-B1(4) + G-CHAIN(2)

        # 当前场撤单生效并 FIFO 递补 G-WAIT 进 C。
        self.assertEqual(c2['status'], 'cancelled')
        ok_event = next(e for e in c2['events'] if e['event_id'] == 'C-OK-C2')
        self.assertEqual(ok_event['outcome'], 'applied')
        self.assertEqual(wait['status'], 'held')
        self.assertEqual(wait['current_session']['session_id'], 'C')

        # 对照新单在一号场找不到安全挪位：裁定不挪位，候补 A 第 2。
        self.assertEqual(new2['status'], 'waiting')
        self.assertEqual(new2['decision']['ruling'], 'waitlisted')
        self.assertEqual(new2['decision']['reason'], 'locked_or_rooted_blocker')
        self.assertEqual(new2['waitlist_positions'], {'A': 2})

        # 全局容量不变量。
        for s in board['sessions']:
            self.assertLessEqual(s['occupied'], s['capacity'])
        self.assertEqual(board['sessions'][0]['occupied'], 6)   # A 满
        self.assertEqual(board['sessions'][2]['occupied'], 4)   # C 满（G-NEW + G-WAIT）
        waitlist = [(w['session_id'], w['request_id']) for w in board['waitlist']]
        self.assertIn(('A', 'G-RACE-2'), waitlist)
        self.assertIn(('A', 'G-NEW2'), waitlist)

        # 回放记录可按回执编号取到每团最后状态。
        self.assertEqual(receipt_from_transcript(transcript, 'G-NEW')['request_id'], 'G-NEW')


class TestHttpAndCliEntry(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.desk = VisitDesk(Path(self.tmp.name) / 'entry.sqlite3', load_settings())

    def site(self):
        service = Service(('127.0.0.1', 0), self.desk)
        thread = threading.Thread(target=service.serve_forever, args=(0.01,), daemon=True)
        thread.start()

        def stop():
            service.shutdown()
            thread.join(timeout=2)
            service.server_close()

        self.addCleanup(stop)
        return 'http://127.0.0.1:' + str(service.server_port)

    def ask(self, site, route, body=None, method=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(site + route, data=data,
                          headers={'Content-Type': 'application/json'}, method=method)
        try:
            with urlopen(request, timeout=5) as result:
                return result.status, json.load(result)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_group_routes_under_original_visit_prefix_and_group_prefix(self):
        site = self.site()
        routes = self.ask(site, '/routes')[1]['routes']
        self.assertIn('POST /api/group/apply', routes)
        self.assertIn('POST /api/visit/group/apply', routes)

        setup_doc = {'sessions': [session('A', capacity=4)], 'groups': []}
        status, _ = self.ask(site, '/api/group/setup', setup_doc)
        self.assertEqual(status, 200)
        # 原入口前缀同样可以给团体留位。
        status, receipt = self.ask(site, '/api/visit/group/apply', apply_doc('G1', choices=['A']))
        self.assertEqual(status, 200)
        self.assertEqual(receipt['status'], 'held')
        status, readback = self.ask(site, '/api/group/receipt?request_id=G1')
        self.assertEqual(status, 200)
        self.assertEqual(readback['current_session']['session_id'], 'A')
        # 撤单走 HTTP。
        status, cancel = self.ask(site, '/api/group/cancel',
                                  {'cancel_id': 'C1', 'request_id': 'G1'})
        self.assertEqual(status, 200)
        self.assertEqual(cancel['outcome'], 'applied')
        # 未知回执 404。
        status, error = self.ask(site, '/api/group/receipt?request_id=NOPE')
        self.assertEqual(status, 404)
        self.assertEqual(error['error'], 'group_not_found')

    def test_cli_group_demo_and_board_run(self):
        env = os.environ | {'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
        proc = subprocess.run([sys.executable, '-m', 'archivevisit', 'group', 'demo'],
                              capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        outcomes = []
        for step in data['steps']:
            response = step.get('response') or {}
            if step['op'] == 'cancel':
                outcomes.append(response.get('outcome'))
        self.assertIn('ignored_stale_assignment', outcomes)
        self.assertIn('applied', outcomes)

        db = Path(self.tmp.name) / 'cli-group.sqlite3'
        proc = subprocess.run([sys.executable, '-m', 'archivevisit', '--db', str(db),
                               'group', 'board'], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        board = json.loads(proc.stdout)
        self.assertEqual(board['sessions'], [])

        setup_file = Path(self.tmp.name) / 'setup.json'
        setup_file.write_text(json.dumps(
            {'sessions': [session('A', capacity=2)], 'groups': []}, ensure_ascii=False),
            encoding='utf-8')
        proc = subprocess.run([sys.executable, '-m', 'archivevisit', '--db', str(db),
                               'group', 'setup', str(setup_file)],
                              capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        apply_file = Path(self.tmp.name) / 'apply.json'
        apply_file.write_text(json.dumps(apply_doc('CLI1', choices=['A']), ensure_ascii=False),
                              encoding='utf-8')
        proc = subprocess.run([sys.executable, '-m', 'archivevisit', '--db', str(db),
                               'group', 'apply', str(apply_file)],
                              capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        receipt = json.loads(proc.stdout)
        self.assertEqual(receipt['status'], 'held')
        proc = subprocess.run([sys.executable, '-m', 'archivevisit', '--db', str(db),
                               'group', 'receipt', 'CLI1'],
                              capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['current_session']['session_id'], 'A')


if __name__ == '__main__':
    unittest.main()
