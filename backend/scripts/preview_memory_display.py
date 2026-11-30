"""Preview existing memories read-only; --generate makes one Gemini call and saves private comparisons."""
import argparse
import html
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.repositories.analyses import AnalysesRepository
from app.repositories.memories import MemoriesRepository
from app.services.gemini import GeminiError, GeminiExtractor
from app.services.memory_capture import MemoryCaptureService
from app.services.memory_display_preview import CONTRACT_VERSION, PROMPT_VERSION, collect_inputs, generate, recheck
from app.services.memory_versions import MemoryVersionsService
from scripts.backfill_memory_embeddings import target_uid

REPORT_DIR = Path(__file__).resolve().parents[2] / 'data/private/memory-display-preview'


def save_report(report, directory=REPORT_DIR):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stem = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex
    json_path, html_path = directory / (stem + '.json'), directory / (stem + '.html')
    def escape(value):
        return html.escape(str(value), quote=True)
    rows = ''.join('<tr><td>' + '<hr>'.join(escape(source['content']) for source in item['original_records'])
        + '</td><td>' + escape(item['current']['text']) + '</td><td>' + escape(item['display_text']) + '</td></tr>'
        for item in report['items'])
    page = ('<!doctype html><html lang="zh-TW"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
        '<title>記憶精簡預覽</title><style>body{font-family:system-ui;margin:24px;line-height:1.6}'
        'table{border-collapse:collapse;width:100%;table-layout:fixed}td,th{border:1px solid #aaa;'
        'padding:12px;vertical-align:top;white-space:pre-wrap;overflow-wrap:anywhere}</style>'
        '<h1>記憶精簡預覽</h1><p>僅供人工比較，未修改資料庫或向量。新版文字尚未驗收。</p>'
        '<table><thead><tr><th>原話</th><th>目前記憶</th><th>精簡預覽</th></tr></thead><tbody>'
        + rows + '</tbody></table></html>')
    if report.get('display_mode') == 'tree':
        from app.services.memory_tree_preview import render_tree
        cards = []
        for item in report['items']:
            group_info = ''
            if report.get('group_preview'):
                kind_names = {'episode': '同段經歷', 'plan': '持續計畫', 'singleton': '單筆保留', 'uncertain': '關係待釐清'}
                group_info = ('<p class="muted">' + escape(kind_names[item['group_kind']]) + ' · '
                    + str(len(item['memory_ids'])) + ' 筆記憶</p><p class="muted">'
                    + escape(item['reason']) + '</p>')
            dates = '、'.join(dict.fromkeys(source['created_at'] for source in item['original_records']))
            originals = ''.join('<blockquote>' + escape(source['content']) + '</blockquote>' for source in item['original_records'])
            refs = ''.join('<li>' + escape(node['text']) + '：' + escape('、'.join(node['source_record_ids']))
                + ('<br>Memory：' + escape('、'.join(node['source_memory_ids'])) if report.get('group_preview') else '')
                + '</li>' for node in item['tree']['nodes'])
            cards.append('<article><p class="muted">來源記錄時間（非事件時間，含時區）：' + escape(dates) + '</p>'
                + group_info + render_tree(item['tree']) + '<details class="original"><summary>查看原話、目前文字與節點來源</summary>'
                + originals + '<p>目前記憶：' + escape(item['current']['text']) + '</p><ul>' + refs + '</ul></details></article>')
        page = ('<!doctype html><html lang="zh-TW"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            '<title>Gemini 樹狀記憶預覽</title><style>body{font:16px/1.7 system-ui;background:#f5f5ef;color:#263b34;margin:0}'
            'main{max-width:860px;margin:auto;padding:20px 14px}article{background:white;border:1px solid #dce2d8;border-radius:16px;padding:18px;margin:16px 0;overflow-wrap:anywhere}'
            'summary{cursor:pointer;min-height:40px;padding:5px 0}.tree{list-style:none;border-left:1px solid #b7c8ba;padding-left:18px;margin-left:8px}'
            '.tree>li{position:relative;margin:8px 0}.tree>li:before{content:"";position:absolute;left:-18px;top:16px;width:12px;border-top:1px solid #b7c8ba}'
            '.tree span{display:block;padding:3px 0}.muted{color:#69746d;font-size:12px}.original{border-top:1px solid #ddd;margin-top:14px;font-size:13px}'
            'blockquote{white-space:pre-wrap;border-left:2px solid #bacbbd;margin:8px 0;padding:8px 12px}</style><main><h1>Gemini 樹狀記憶預覽</h1>'
            '<p>以下樹狀內容由 Gemini 產生，尚待人工核對；不是先前的手工示範。沒有修改資料庫、向量或正式畫面。層次不自動代表因果。</p>'
            '<p class="muted">' + escape(report['model']) + ' · ' + escape(report['prompt_version']) + '</p>' + ''.join(cards) + '</main></html>')
        if report.get('group_preview'):
            page = page.replace('Gemini 樹狀記憶預覽', 'Gemini 跨筆記憶統合預覽').replace('<p>以下樹狀內容',
                '<p>僅評估本批候選，不代表完整歷史；底層記憶未合併、刪除或覆蓋。</p><p>以下樹狀內容')
    for path, text in [(json_path, json.dumps(report, ensure_ascii=False, indent=2)), (html_path, page)]:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
            stream.write(text)
    return json_path, html_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uid', help='Defaults to configured admin; other targets require AI and Atlas allowlists.')
    parser.add_argument('--limit', type=int, choices=range(1, 11), default=10)
    parser.add_argument('--run', action='store_true', help='Read-only database selection preview')
    parser.add_argument('--generate', action='store_true', help='Send selected private sources to configured Gemini once')
    parser.add_argument('--tree', action='store_true', help='Generate experimental reading trees instead of short display text')
    args = parser.parse_args(argv)
    if args.generate and not args.run:
        parser.error('--generate requires --run')
    if not args.run:
        print(json.dumps({'mode': 'offline', 'database_written': False, 'provider_calls': 0,
            'hint': 'Use --run to inspect selection; add --generate for one Gemini call.'}))
        return 0
    connection, attempts = None, 0
    try:
        settings = get_settings()
        uid = target_uid(settings, args.uid)
        connection = DatabaseConnection(settings); connection.open()
        db = connection.database
        if db is None:
            raise ValueError('database_unavailable')
        reader = MemoryVersionsService(MemoryCaptureService(db['records'],
            AnalysesRepository(db['analyses']), None, ''), MemoriesRepository(db['memories']))
        items, expected = collect_inputs(reader, uid, args.limit)
        result = {'state': 'succeeded', 'mode': 'readonly_preview', 'target_uid': uid,
            'memory_count': len(items), 'selection': 'newest_eligible_within_100_scanned',
            'input_characters': len(json.dumps({'items': items}, ensure_ascii=False)),
            'planned_provider_calls_max': int(bool(items)), 'database_written': False, 'provider_calls': 0}
        if args.tree and items:
            from app.services.memory_tree_preview import encode_tree_inputs
            result['input_characters'] = len(encode_tree_inputs(items))
        if args.generate and items:
            recheck(reader, uid, expected)
            if not settings.gemini_api_key:
                raise ValueError('not_configured')
            attempts = 1
            generator, prompt_version, contract_version = generate, PROMPT_VERSION, CONTRACT_VERSION
            if args.tree:
                from app.services.memory_tree_preview import generate_tree, PROMPT_VERSION as TREE_PROMPT, CONTRACT_VERSION as TREE_CONTRACT
                generator, prompt_version, contract_version = generate_tree, TREE_PROMPT, TREE_CONTRACT
            output = generator(GeminiExtractor(settings.gemini_api_key, settings.gemini_model), items)
            recheck(reader, uid, expected)
            report = {'target_uid': uid, 'model': settings.gemini_model, 'prompt_version': prompt_version,
                'contract_version': contract_version, 'created_at': datetime.now(timezone.utc).isoformat(),
                'display_mode': 'tree' if args.tree else 'text',
                'human_review_required': True, 'database_written': False,
                'items': [{**item, 'display_text': '' if args.tree else output[item['memory_id']],
                    **({'tree': output[item['memory_id']]} if args.tree else {})} for item in items]}
            paths = save_report(report)
            result.update(mode='generated_private_preview', provider_calls=1,
                report=str(paths[0]), html_report=str(paths[1]), human_review_required=True)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        safe = {'sources_changed', 'owner_mismatch', 'invalid_selection', 'input_limit',
            'invalid_result', 'database_unavailable', 'not_configured'}
        reason = exc.reason if isinstance(exc, GeminiError) else str(exc) if str(exc) in safe else 'preview_failed'
        print(json.dumps({'state': 'failed', 'reason': reason, 'database_written': False,
            'provider_calls': attempts, 'automatic_retry': False}))
        return 1
    finally:
        if connection is not None:
            connection.close()


if __name__ == '__main__':
    raise SystemExit(main())
