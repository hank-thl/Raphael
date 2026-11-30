from copy import deepcopy
import json
from unittest.mock import Mock

import pytest

from app.services.memory_tree_preview import generate_tree, render_tree
from scripts.preview_memory_display import save_report


def sample():
    items = [{'memory_id': 'm1', 'current': {'text': '原文', 'evidence': {'sources': [{'record_id': 'r1'}]}},
        'original_records': [{'record_id': 'r1', 'content': '<script>原文</script>', 'created_at': '2026-11-28T12:00:00+00:00'}]}]
    output = {'items': [{'memory_id': 'm1', 'title': '反思', 'nodes': [
        {'node_id': 1, 'parent_id': None, 'text': '經驗', 'source_record_ids': ['r1']},
        {'node_id': 2, 'parent_id': 1, 'text': '感受：很累', 'source_record_ids': ['r1']}]}]}
    return items, output


def test_valid_tree_preserves_order_sources_and_one_call():
    items, raw = sample()
    provider = Mock(); provider.generate.return_value = raw
    tree = generate_tree(provider, items)['m1']
    assert tree['nodes'][1]['parent_id'] == 1
    assert provider.generate.call_count == 1
    supplied = json.loads(provider.generate.call_args.args[0])['items'][0]
    assert 'current' not in supplied
    assert supplied['source_fragments'] == items[0]['current']['evidence']['sources']
    assert supplied['original_records'] == items[0]['original_records']
    assert items == sample()[0]


@pytest.mark.parametrize('case', ['foreign_memory', 'duplicate_memory', 'foreign_source', 'duplicate_source',
    'cycle', 'missing_parent', 'duplicate_node', 'blank', 'depth', 'extra'])
def test_invalid_tree_stops_without_retry(case):
    items, raw = sample(); tree = raw['items'][0]; node = tree['nodes'][1]
    if case == 'foreign_memory': tree['memory_id'] = 'other'
    elif case == 'duplicate_memory': raw['items'].append(deepcopy(tree))
    elif case == 'foreign_source': node['source_record_ids'] = ['other']
    elif case == 'duplicate_source': node['source_record_ids'] = ['r1', 'r1']
    elif case == 'cycle': tree['nodes'][0]['parent_id'] = 2
    elif case == 'missing_parent': node['parent_id'] = 3
    elif case == 'duplicate_node': node['node_id'] = 1
    elif case == 'blank': node['text'] = ' '
    elif case == 'depth':
        for i in range(3, 6): tree['nodes'].append({**node, 'node_id': i, 'parent_id': i-1})
    elif case == 'extra': node['cause'] = 'invented'
    provider = Mock(); provider.generate.return_value = raw
    with pytest.raises(ValueError): generate_tree(provider, items)
    assert provider.generate.call_count == 1


def test_tree_report_is_escaped_private_and_expandable(tmp_path):
    items, raw = sample(); raw['items'][0]['nodes'][0]['text'] = '<img src=x>'
    provider = Mock(); provider.generate.return_value = raw
    tree = generate_tree(provider, items)['m1']
    rendered = render_tree(tree)
    assert '<img' not in rendered and '&lt;img' in rendered and '<details open>' in rendered
    report = {'display_mode': 'tree', 'model': 'gemini-test', 'prompt_version': 'tree-v1',
        'items': [{**items[0], 'display_text': '', 'tree': tree}]}
    paths = save_report(report, tmp_path)
    page = paths[1].read_text()
    assert '<script>' not in page and '&lt;script&gt;' in page
    assert '由 Gemini 產生' in page and '非事件時間' in page
    assert paths[1].stat().st_mode & 0o777 == 0o600
