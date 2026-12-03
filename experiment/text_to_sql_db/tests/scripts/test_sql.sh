#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
output_dir="$script_dir/../results"
response_file="$output_dir/test_sql_response.json"
mkdir -p -- "$output_dir"
temporary_output=$(mktemp "$output_dir/.test_sql_response.XXXXXX")
trap 'rm -f -- "$temporary_output"' EXIT

bash "$script_dir/get_gold_answer.sh" --preview dw_4685 > "$temporary_output" <<'GOLD_SQL'
WITH inner_cte AS ( WITH SubjectUnitsStddev AS ( SELECT sos.SUBJECT_TITLE, STDDEV(sos.TOTAL_UNITS) AS total_units_stddev FROM SUBJECT_OFFERED so JOIN SUBJECT_OFFERED_SUMMARY sos ON so.COMPOSITE_SUBJECT_KEY = sos.COMPOSITE_SUBJECT_KEY WHERE so.OFFER_DEPT_NAME = 'Harvard Cross-Enrollment Prog' GROUP BY sos.SUBJECT_TITLE HAVING COUNT(*) > 5 ORDER BY total_units_stddev DESC ), Subjects2012SU AS ( SELECT t1.SUBJECT_TITLE, t1.SUBJECT_ID, t1.OFFER_DEPT_NAME, t0.ACADEMIC_YEAR, t0.TERM_DESCRIPTION, MIN(t1.NUM_ENROLLED_STUDENTS) OVER ( ORDER BY t0.ACADEMIC_YEAR ROWS BETWEEN 3 PRECEDING AND 1 FOLLOWING ) AS window_column FROM ACADEMIC_TERMS t0 JOIN SUBJECT_OFFERED t1 ON t0.TERM_CODE = t1.TERM_CODE JOIN SUBJECT_OFFERED_SUMMARY t2 ON t1.TERM_CODE = t2.TERM_CODE WHERE t1.TERM_CODE = '2012SU' ) SELECT s2.SUBJECT_TITLE, s2.SUBJECT_ID, s2.OFFER_DEPT_NAME, s2.ACADEMIC_YEAR, s2.TERM_DESCRIPTION, s2.window_column, s1.total_units_stddev FROM Subjects2012SU s2 JOIN SubjectUnitsStddev s1 ON s2.SUBJECT_TITLE = s1.SUBJECT_TITLE ) SELECT icte.SUBJECT_TITLE, icte.SUBJECT_ID, icte.OFFER_DEPT_NAME, icte.ACADEMIC_YEAR, icte.TERM_DESCRIPTION, icte.window_column, icte.total_units_stddev, max_enroll.max_enrolled_students FROM inner_cte icte JOIN ( SELECT so.SUBJECT_TITLE, MAX(so.NUM_ENROLLED_STUDENTS) AS max_enrolled_students FROM SUBJECT_OFFERED so GROUP BY so.SUBJECT_TITLE ) max_enroll ON icte.SUBJECT_TITLE = max_enroll.SUBJECT_TITLE ORDER BY icte.SUBJECT_TITLE, icte.SUBJECT_ID;
GOLD_SQL

mv -fT -- "$temporary_output" "$response_file"
cat -- "$response_file"
