import json

import pytest

from zerorepo.rtl_impl.module_planner.utils.json_repair import repair_json_payload
from zerorepo.rtl_impl.public_progress import split_public_result


@pytest.mark.parametrize('fenced', [False, True])
def test_latex_source_anchors_keep_literal_backslashes(fenced):
    anchor = r'The state is $sa_{ij}$ for $i,j \in \{0,1,2,3\}$.'
    raw = '{"fact_ledger":{"facts":[{"text_grounding":[{"start_line_anchor":"' + anchor + '"}]}]}}'
    if fenced:
        raw = '```json\n' + raw + '\n```'
    result = repair_json_payload(raw)
    assert result['fact_ledger']['facts'][0]['text_grounding'][0]['start_line_anchor'] == anchor


def test_valid_json_escapes_quotes_and_unicode_are_unchanged():
    data = {'text': 'line one\n"quote"\t中文', 'source': r'\in \{x\}', 'rtl': '\\escaped_identifier '}
    assert repair_json_payload(json.dumps(data)) == data
    assert repair_json_payload(r'{"text":"\u4e2d\u6587"}') == {'text': '中文'}


def test_invalid_unicode_escape_is_preserved_as_literal_source():
    assert repair_json_payload(r'{"source":"\unknown and \uZZZZ"}') == {'source': r'\unknown and \uZZZZ'}


def test_repair_does_not_accept_structurally_invalid_values():
    with pytest.raises(ValueError, match=r'line 1, column'):
        repair_json_payload('{"fact_ledger": ???}')


def test_public_report_is_separated_after_literal_escape_repair():
    raw = r'{"_public_start":{"summary":"提取 AES 规格"},"fact_ledger":{"anchor":"$i \in \{0,1\}$"},"_public_progress":{"summary":"保留原文公式"}}'
    cleaned, public, payload = split_public_result(raw)
    assert public == {'summary': '保留原文公式'}
    assert json.loads(cleaned) == payload == {'fact_ledger': {'anchor': r'$i \in \{0,1\}$'}}


def test_fact_round_accepts_formula_output_without_another_model_request(tmp_path):
    from test_compact_planning import task_and_runner
    calls = []
    def backend(**kwargs):
        calls.append(kwargs)
        return r'{"requirements":[{"text":"$i \in \{0,1,2,3\}$", "source_refs":["S1"]}]}'
    task, runner = task_and_runner(tmp_path, backend)
    payload = runner.run(task, end_stage='stage1')
    assert len(calls) == 1
    assert payload[0].text == r'$i \in \{0,1,2,3\}$'


def test_exhausted_parse_attempt_does_not_promise_another_retry(tmp_path):
    from test_compact_planning import task_and_runner
    from zerorepo.rtl_impl.module_planner.utils.execution import PlanningBudgetExceeded
    calls = []
    def backend(**kwargs):
        calls.append(kwargs)
        return '{"requirements": ???}'
    task, runner = task_and_runner(tmp_path, backend)
    runner.llm_client.executor.max_attempts = 2
    with pytest.raises(PlanningBudgetExceeded):runner.run(task, end_stage='stage1')
    assert len(calls) == 2
    with pytest.raises(PlanningBudgetExceeded):runner.run(task, resume=True, end_stage='stage1')
    assert len(calls) == 2
