-- CL-20270102-01：监测台账唯一键修正为 event_id（同一事件跨 run_mode 幂等，防重复计数）
DELETE FROM fund_shadow.fund_event_watch a
 WHERE EXISTS (SELECT 1 FROM fund_shadow.fund_event_watch b
                WHERE b.event_id = a.event_id AND b.watch_id < a.watch_id);

ALTER TABLE fund_shadow.fund_event_watch
    DROP CONSTRAINT IF EXISTS uq_fund_event_watch_candidate;

ALTER TABLE fund_shadow.fund_event_watch
    ADD CONSTRAINT uq_fund_event_watch_event UNIQUE (event_id);
