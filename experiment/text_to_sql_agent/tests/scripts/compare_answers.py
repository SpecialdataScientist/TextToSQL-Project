"""Compare inline or downloaded rows with the benchmark's expected answers."""

from collections import Counter
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys


def compare(rows, expected):
    if len(rows) != len(expected):
        return f"row count {len(rows)} != {len(expected)}"
    if not expected:
        return None
    if any(len(row) != len(expected[0]) for row in rows):
        return "column count differs"
    numeric = {index for row in expected for index, value in enumerate(row) if type(value) in (int, float, Decimal)}

    def key(row):
        # Preserve duplicates and text IDs. Compare fractional values at a shared precision.
        values = []
        for index, value in enumerate(row):
            if index not in numeric or value is None:
                values.append(value)
            else:
                number = Decimal(str(value))
                values.append(number if number == number.to_integral_value() else Decimal(format(number, ".11g")))
        return tuple(values)

    try:
        if Counter(map(key, rows)) != Counter(map(key, expected)):
            return "row values or multiplicities differ"
    except (InvalidOperation, ValueError):
        return "numeric result did not match the reference type"
    return None


def main():
    dataset_path, results_path = map(Path, sys.argv[1:])
    expected = {case["id"]: case["answer"] for case in json.loads(dataset_path.read_text(encoding="utf-8"))}
    cases = json.loads(results_path.read_text(encoding="utf-8"))
    failures = 0
    for case in cases:
        if case["status"] != "success":
            reason = case["msg"]
        else:
            rows = case["answer"]
            if case.get("answer_file"):
                with (results_path.parent / case["answer_file"]).open(encoding="utf-8") as stream:
                    rows = [json.loads(line) for line in stream]
            reason = compare(rows, expected[case["id"]])
        if reason:
            print(f"{case['id']}: {reason}")
            failures += 1
    if set(expected) != {case["id"] for case in cases}:
        print("The result and evaluation case IDs differ")
        return 1
    print(f"{len(cases) - failures}/{len(cases)} answers match")
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
