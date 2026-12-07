"""Metrics for labeled intent, rewrite and retrieval datasets."""


def evaluate(rows):
    if not rows:
        raise ValueError("evaluation dataset is empty")
    fields = ("intent", "expected_intent", "query", "expected_query", "relevant_ids", "retrieved_ids")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"evaluation row {index} must be an object")  # noqa: TRY004 - public validation error
        missing = [field for field in fields if field not in row]
        if missing:
            raise ValueError(f"evaluation row {index} missing fields: {', '.join(missing)}")
    intent = sum(row["intent"] == row["expected_intent"] for row in rows) / len(rows)
    rewrite = sum(row["query"].strip().casefold() == row["expected_query"].strip().casefold() for row in rows) / len(rows)
    recalls = []
    recalls_at_5 = []
    reciprocal_ranks_at_5 = []
    for row in rows:
        relevant = set(row["relevant_ids"])
        if relevant:
            recalls.append(len(relevant.intersection(row["retrieved_ids"])) / len(relevant))
            top = row["retrieved_ids"][:5]
            recalls_at_5.append(len(relevant.intersection(top)) / len(relevant))
            first = next((rank for rank, ident in enumerate(top, 1) if ident in relevant), None)
            reciprocal_ranks_at_5.append(1 / first if first else 0.0)
    return {"intent_accuracy": intent, "rewrite_exact_match": rewrite,
            "retrieval_recall": sum(recalls) / len(recalls) if recalls else None,
            "retrieval_recall_at_5": sum(recalls_at_5) / len(recalls_at_5) if recalls_at_5 else None,
            "retrieval_mrr_at_5": sum(reciprocal_ranks_at_5) / len(reciprocal_ranks_at_5) if reciprocal_ranks_at_5 else None,
            "examples": len(rows), "recall_examples": len(recalls)}
