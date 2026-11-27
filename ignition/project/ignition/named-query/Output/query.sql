SELECT product, target_qty, good_out, due_ts,
       CASE WHEN on_track THEN 'Yes' WHEN NOT on_track THEN 'No' END AS on_track
FROM v_output_vs_target
WHERE run_id = :run_id AND line = :line
ORDER BY due_ts ASC NULLS LAST, product
