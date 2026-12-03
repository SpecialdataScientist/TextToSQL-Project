"""Evaluate recorded text-to-SQL agent answers and save a JSON report."""

import json
from pathlib import Path
from statistics import mean
import sys

if __package__:
    from .evaluate_schema_retrieval import reject_nonfinite_json, save_report, utc_now, valid_seconds
else:
    from evaluate_schema_retrieval import reject_nonfinite_json, save_report, utc_now, valid_seconds


EVALUATION_ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = EVALUATION_ROOT / "dataset/mcp_based_gen_sql_test_open_router.json"
RESULT_DIR = EVALUATION_ROOT / "result/text_to_sql_agent"
FORMAT_VERSION = 1

# Allow the experiment's benchmark comparator to be imported when running this file directly.
PROJECT_ROOT = str(EVALUATION_ROOT.parent)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from experiment.text_to_sql_agent.tests.scripts.compare_answers import compare


def is_row_array(value):
    if not isinstance(value, list):
        return False
    if not value:
        return True
    width = len(value[0]) if isinstance(value[0], list) else 0
    return width > 0 and all(
        isinstance(row, list) and len(row) == width
        and all(cell is None or type(cell) in (str, int, float, bool) for cell in row)
        for row in value
    )


def score_answer(item):
    if item.get("status", "success") != "success":
        return None, item.get("msg") or "Agent request failed"

    answer = item.get("answer")
    gold_answer = item.get("gold_answer")
    if not is_row_array(answer):
        return None, "answer must be an array of result rows"
    if not is_row_array(gold_answer):
        return None, "gold_answer must be an array of result rows"

    if item.get("answer_file"):
        row_count = item.get("row_count")
        if type(row_count) is not int or row_count < len(answer):
            return None, "Invalid row_count for answer preview"
        if row_count != len(gold_answer):
            return False, f"row count {row_count} != {len(gold_answer)}"
        if row_count > len(answer):
            return None, "Only a preview of the answer is available"

    reason = compare(answer, gold_answer)
    return reason is None, reason


def evaluate_item(index, item):
    if isinstance(item, dict):
        exact_match, reason = score_answer(item)
    else:
        item = {"status": "error"}
        exact_match, reason = None, "Dataset item must be a JSON object"

    elapsed_time = item.get("elapsed_time")
    return {
        **item,
        "index": index,
        "id": item.get("id", index),
        "status": item.get("status", "success"),
        "elapsed_time": elapsed_time if valid_seconds(elapsed_time) else None,
        "metrics": {"exact_match": exact_match},
        "reason": reason,
    }


def summarize(rows):
    matches = [row["metrics"]["exact_match"] for row in rows]
    match_count = matches.count(True)
    mismatch_count = matches.count(False)
    evaluated_count = match_count + mismatch_count
    elapsed_times = [
        row["elapsed_time"] for row in rows
        if row["status"] == "success" and row["elapsed_time"] is not None
    ]
    return {
        "total_count": len(rows),
        "evaluated_count": evaluated_count,
        "match_count": match_count,
        "mismatch_count": mismatch_count,
        "unscored_count": len(rows) - evaluated_count,
        "exact_match_rate": match_count / evaluated_count if evaluated_count else None,
        "latency_count": len(elapsed_times),
        "mean_latency_seconds": mean(elapsed_times) if elapsed_times else None,
    }


def evaluate(*, dataset_path=DATASET_PATH, result_dir=RESULT_DIR, progress=print):
    """Score the recorded dataset and write one complete report."""
    started_at = utc_now()
    dataset_path = Path(dataset_path).resolve()
    items = json.loads(dataset_path.read_text(encoding="utf-8"), parse_constant=reject_nonfinite_json)
    if not isinstance(items, list):
        raise ValueError("Dataset must be a JSON list")

    rows = [evaluate_item(index, item) for index, item in enumerate(items)]
    report = {
        "format_version": FORMAT_VERSION,
        "evaluation_type": "text_to_sql_agent",
        "configuration": {"dataset_path": str(dataset_path)},
        "started_at": started_at,
        "updated_at": utc_now(),
        "state": "complete",
        "summary": summarize(rows),
        "results": rows,
    }
    output_path = Path(result_dir).resolve() / f"{dataset_path.stem}.json"
    save_report(output_path, report)
    progress(f"Text-to-SQL 에이전트 평가 결과 저장: {output_path}")
    progress(json.dumps(report["summary"], ensure_ascii=False, indent=2, allow_nan=False))
    return report


def main():
    try:
        evaluate()
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError) as error:
        print(f"Text-to-SQL 에이전트 평가 실행 실패: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
