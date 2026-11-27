SELECT station, state, reason_code, start_ts, end_ts
FROM v_state_timeline
WHERE run_id = :run_id AND line = :line
ORDER BY start_ts DESC, station, end_ts DESC
LIMIT 50
