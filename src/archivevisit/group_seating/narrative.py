"""开放日团体留位叙事脚本：回放 ``sample_data/group_open_day.json``。

测试与 ``python -m archivevisit group-demo`` 共用同一份脚本，保证演示的
每一条业务规则都有可执行、可断言的落点。
"""

import json
from pathlib import Path

from ..storage import Problem

ROOT = Path(__file__).resolve().parents[3]
SCENARIO_PATH = ROOT / 'sample_data' / 'group_open_day.json'


def load_scenario(path=None):
    location = Path(path) if path else SCENARIO_PATH
    with location.open(encoding='utf-8') as handle:
        return json.load(handle)


def run_scenario(desk, document=None):
    """在给定 :class:`GroupSeatDesk` 上完整回放叙事，返回逐步骤记录。"""
    scenario = document or load_scenario()
    transcript = {'scenario': scenario.get('scenario', '团体留位仲裁叙事'), 'setup': None, 'steps': []}
    transcript['setup'] = desk.setup(scenario['board'])
    for index, step in enumerate(scenario.get('steps', ())):
        op = step.get('op')
        entry = {'index': index, 'op': op, 'label': step.get('label')}
        if op == 'batch':
            entry['response'] = desk.apply_batch(step['document'])
        elif op == 'apply':
            entry['response'] = desk.apply(step['document'])
        elif op == 'receipt':
            entry['response'] = desk.receipt(step['request_id'])
        elif op == 'cancel':
            entry['response'] = desk.cancel(step['document'])
        elif op == 'notify':
            entry['response'] = desk.notify(step['document'])
        elif op == 'board':
            entry['response'] = desk.board()
        else:
            raise Problem('unknown_scenario_op', f'unknown step op: {op}', 400)
        transcript['steps'].append(entry)
    transcript['final_board'] = desk.board()
    return transcript


def receipt_from_transcript(transcript, request_id):
    """从回放记录中取某团体最后一次回执（receipt 步骤或操作响应内的 receipt）。"""
    latest = None
    for entry in transcript['steps']:
        response = entry.get('response') or {}
        if entry['op'] == 'receipt' and response.get('request_id') == request_id:
            latest = response
        elif isinstance(response, dict) and response.get('receipt', {}).get('request_id') == request_id:
            latest = response['receipt']
        elif entry['op'] == 'apply' and response.get('request_id') == request_id:
            latest = response
        elif entry['op'] == 'batch':
            for result in response.get('results', ()):
                if result.get('request_id') == request_id:
                    latest = result
    return latest
