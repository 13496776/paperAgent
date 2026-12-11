"""Keep internal retrieval bookkeeping out of the user-facing answer."""

import re

_INTERNAL_KEYS = {
    "id", "paper_id", "chunk_id", "external_id", "created_at", "updated_at",
    "date_source", "index_version", "embedding_model", "reranker_model",
    "model", "chunk_size", "chunk_overlap", "paperlist_metadata", "status",
    "error", "provider", "ccf_verified", "ccf_source", "ccf_version",
    "fallback_reason", "budget_exhausted", "matched_paper_id", "scope", "tool",
}
_INTERNAL_TERMS = re.compile(
    r"\b(?:paper_id|chunk_id|external_id|created_at|updated_at|date_source|"
    r"index_version|embedding_model|reranker_model|chunk_size|chunk_overlap|"
    r"paperlist_metadata|content_scope|ccf_verified|ccf_source|ccf_version|"
    r"fallback_reason|budget_exhausted|list_corpus_papers|retrieve_chunks|"
    r"search_online|search_paperlist|import_paperlist|import_arxiv)\b"
    r"|\b[0-9a-f]{32,64}\b|\[E\d+\]|(?:证据与工具记录|检索覆盖与索引缺口|拼接说明)"
    r"|\bBearer\s+[A-Za-z0-9._~-]+|\bsk-[A-Za-z0-9_-]{12,}",
    re.IGNORECASE,
)


def delivery_evidence(value, question=""):
    """Give the delivery worker useful facts without opaque IDs or index settings."""
    if isinstance(value, list):
        return [delivery_evidence(item, question) for item in value]
    if not isinstance(value, dict):
        return value
    cleaned = {}
    for key, item in value.items():
        if key in _INTERNAL_KEYS:
            if key == "date_source" and item == "paperlist_published_at":
                cleaned["publication_date_note"] = "日期来自 Paperlist，不一定是会议论文集的正式出版日"
            if key == "paperlist_metadata" and isinstance(item, dict):
                for field in ("conference", "track", "decision", "links"):
                    if field in item:
                        cleaned[field] = delivery_evidence(item[field], question)
            continue
        if key == "coverage":
            if isinstance(item, dict) and item.get("warnings"):
                cleaned["coverage_warnings"] = item["warnings"]
            continue
        if key == "content_scope":
            cleaned["available_content"] = {
                "abstract": "仅有摘要", "metadata_only": "仅有题录",
                "full_text": "含正文", "full": "含正文",
            }.get(item, "内容范围未标明")
            continue
        if key == "papers" and isinstance(item, list) and question:
            matches = [paper for paper in item if isinstance(paper, dict)
                       and isinstance(paper.get("title"), str) and len(paper["title"]) >= 20
                       and paper["title"].casefold() in question.casefold()]
            if matches:
                item = matches
        cleaned[key] = delivery_evidence(item, question)
    return cleaned


def has_internal_artifacts(answer):
    """Reject obvious raw tool fields, opaque hashes and internal evidence markers."""
    return bool(_INTERNAL_TERMS.search(answer or ""))


_INTERPRETATION_REQUEST = re.compile(r"解读|分析|评述|点评|总结|概括|要点|解释|讨论|贡献|意义|interpret|analy[sz]e|summari[sz]e|explain", re.IGNORECASE)
_PROCESS_REQUEST = re.compile(r"检索过程|覆盖度|覆盖范围|索引状态|证据来源|缺失字段|核查过程|search process|coverage", re.IGNORECASE)
_ANALYSIS_SECTION = re.compile(r"(?m)^\s{0,3}(?:#{1,6}\s*)?(?:中文要点|摘要要点)(?:\s|[：:]|$)")
_PROCESS_SECTION = re.compile(r"(?m)^\s{0,3}(?:#{1,6}\s*)?(?:证据与覆盖度说明|证据与工具记录|检索覆盖与索引缺口|缺失字段汇总)(?:\s|[：:]|$)")
_PROCESS_NARRATION = re.compile(r"本次为纯本地检索|未进行在线检索|未执行导入|未发现索引缺失告警|没有歧义匹配")
_FULL_TEXT_LIMIT = re.compile(r"仅有摘要|没有导入全文|无全文|无法提供正文|无法提供实验细节")
_MISSING_FIELD = r"未提供|未记录|没有记录|为空|缺失|无法提供"


def has_unrequested_explanation(answer, question):
    """Catch common report sections in a simple bibliographic answer."""
    question, answer = question or "", answer or ""
    if not _INTERPRETATION_REQUEST.search(question) and _ANALYSIS_SECTION.search(answer):
        return True
    if _PROCESS_REQUEST.search(question):
        return False
    if _PROCESS_SECTION.search(answer) or _PROCESS_NARRATION.search(answer):
        return True
    if not re.search(r"全文|正文|实验|数据集|索引|覆盖", question) and _FULL_TEXT_LIMIT.search(answer):
        return True
    for field in ("DOI", "CCF", "代码链接", "期刊信息"):
        if field.casefold() in question.casefold():
            continue
        if re.search(rf"{re.escape(field)}.{{0,40}}(?:{_MISSING_FIELD})|(?:{_MISSING_FIELD}).{{0,40}}{re.escape(field)}",
                     answer, re.IGNORECASE):
            return True
    return False


def needs_rewrite(answer, question):
    return has_internal_artifacts(answer) or has_unrequested_explanation(answer, question)
