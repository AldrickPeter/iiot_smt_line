SELECT shift, finished, good, rework, scrap, fpy
FROM v_quality
WHERE run_id = :run_id AND line = :line
  AND (:shift = '*' OR shift = :shift)
ORDER BY shift, finished DESC, good DESC, rework DESC, scrap DESC, fpy DESC NULLS LAST
