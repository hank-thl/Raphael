"""Synthetic Gemini trial; optional isolated MongoDB category persistence."""

import argparse
import json
import math
import time
from datetime import datetime, timezone

from app.core.config import get_settings
from app.schemas.extraction import ExtractionInput, SourceRecord
from app.services.gemini import CONTRACT_VERSION, PROMPT_VERSION, GeminiError, GeminiExtractor

# Synthetic acceptance examples, never fetched from private records.
TOPIC_CASES = {
    'topics-travel': '一月想去長崎，但還不知道具體時間',
    'topics-question': 'ACT講的價值跟阿德勒講的自我價值一樣嗎',
    'topics-feeling': '我現在一個人突然覺得有點孤單但是又不想解決',
    'topics-activity': '今天上陶藝課很開心',
}
TOPIC_CATALOG = ['專案', '旅行', '學習', '心情', '心理']


SYNTHETIC_CATEGORY_OWNER = "__raphael_synthetic_categories_v1__"


def analyze_with_categories(settings, extractor, data):
    from app.db import DatabaseConnection
    from app.repositories.content_types import ContentTypesRepository
    from app.services.classification import ClassificationService
    connection = DatabaseConnection(settings)
    try:
        connection.open()
        if connection.database is None:
            raise GeminiError("category_storage_unavailable")
        repository = ContentTypesRepository(connection.database['content_types'])
        return ClassificationService(extractor, repository).analyze(SYNTHETIC_CATEGORY_OWNER, data)
    except GeminiError:
        raise
    except Exception:
        # Database errors can contain credentials; never expose raw driver messages.
        raise GeminiError("category_storage_failed") from None
    finally:
        connection.close()


def example(case: str) -> ExtractionInput:
    stamp = datetime(2026, 11, 14, 4, 0, tzinfo=timezone.utc)
    if case in TOPIC_CASES:
        return ExtractionInput(
            target=SourceRecord(record_id="sample_1", content=TOPIC_CASES[case], created_at=stamp),
            timezone="Asia/Taipei", existing_topics=TOPIC_CATALOG,
        )
    if case in ("work_intent", "work_context", "unclear_followup"):
        text = "測試看看記憶的整合怎麼樣" if case != "unclear_followup" else "試試看這個怎麼樣"
        return ExtractionInput(
            target=SourceRecord(record_id="sample_2", content=text, created_at=stamp),
            context=([SourceRecord(record_id="sample_1", content="正在開發 Raphael 的記憶整合功能。", created_at=stamp)]
                     if case == "work_context" else []), timezone="Asia/Taipei")
    if case == "context":
        return ExtractionInput(
            target=SourceRecord(record_id="sample_2", content="茶飲70元，甜點110元。", created_at=stamp),
            context=[SourceRecord(record_id="sample_1", content="今天買了茶飲和甜點，共180元。", created_at=stamp)],
            timezone="Asia/Taipei",
        )
    text = "asdfasdfasdf" if case == "noise" else "今天上陶藝課很開心，下個月想去京都，但還沒決定。"
    return ExtractionInput(target=SourceRecord(record_id="sample_1", content=text, created_at=stamp), timezone="Asia/Taipei")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["multi", "context", "noise", "work_intent", "work_context", "unclear_followup", *TOPIC_CASES], default="multi")
    parser.add_argument("--dry-run", action="store_true", help="Show synthetic input without calling Gemini")
    parser.add_argument("--with-categories", action="store_true", help="Read/write only synthetic-owner content types in MongoDB; never read records")
    parser.add_argument("--read-timeout", type=float, default=120, help="Response inactivity timeout in seconds (1-300, default 120)")
    args = parser.parse_args()
    if not math.isfinite(args.read_timeout) or not 1 <= args.read_timeout <= 300:
        parser.error("--read-timeout must be between 1 and 300 seconds")
    data = example(args.case)
    if args.dry_run:
        print(data.model_dump_json(indent=2))
        print("Dry run: no API request or database access.")
        return 0
    settings = get_settings()
    started = time.monotonic()
    category_id = None
    try:
        extractor = GeminiExtractor(settings.gemini_api_key, settings.gemini_model, read_timeout=args.read_timeout)
        if args.with_categories:
            result, category_id = analyze_with_categories(settings, extractor, data)
        else:
            result = extractor.analyze(data)
    except GeminiError as exc:
        print(f"Gemini test failed: {exc.reason}. Check backend configuration/network/quota.")
        print(f"Elapsed: {time.monotonic() - started:.1f}s; read timeout: {args.read_timeout:g}s.")
        if exc.status_code is not None:
            print(f"HTTP status: {exc.status_code}")
        hints = {
            "connect_timeout": "Connection/TLS establishment timed out. Check network access to generativelanguage.googleapis.com; increasing read timeout will not fix this.",
            "read_timeout": "Timed out waiting for response data. The request may already have reached Google; avoid repeated immediate retries. No successful JSON response was received.",
            "write_timeout": "Timed out sending the request. Check network stability.",
            "pool_timeout": "Timed out acquiring a connection.",
            "network_error": "Network request failed before a usable response. Check DNS, TLS and direct HTTPS connectivity.",
        }
        if exc.reason in hints:
            print(hints[exc.reason])
        return 1
    print(json.dumps({"provider": "gemini", "model": settings.gemini_model,
                      "prompt_version": PROMPT_VERSION, "contract_version": CONTRACT_VERSION,
                      "content_type_id": category_id,
                      "analysis": result.model_dump()}, ensure_ascii=False, indent=2))
    print("Preview only: no records or memories were written.")
    if args.with_categories:
        print("Synthetic-owner content type was reused or created in MongoDB.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
