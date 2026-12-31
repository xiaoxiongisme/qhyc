"""G-3 真库冒烟测试的静态 fixture 与 Top 60 用例数据（由实证验证器固化，勿手改语义）。

本文件仅含纯 Python 字面量，不 import 任何第三方包，可在宿主或容器内安全加载。
配套引擎与编排器见 ``scripts/ops/guard_db_smoke.py``。
"""

WL_CODES = ['RB',
 'HC',
 'CU',
 'AL',
 'ZN',
 'AU',
 'AG',
 'BU',
 'RU',
 'FU',
 'MA',
 'TA',
 'FG',
 'SR',
 'CF',
 'OI',
 'RM',
 'M',
 'Y',
 'P',
 'A',
 'C',
 'CS',
 'JD',
 'LH',
 'PP',
 'L',
 'V',
 'EG',
 'PG',
 'SA',
 'UR',
 'PF',
 'EB',
 'BR',
 'SI',
 'LC',
 'SH']

TABLE_OV = {'public.v5x_signal_log': {'action': "'OPEN'",
                           'source': "'live'",
                           'symbol': "'RB888'",
                           'price_real': '100.0',
                           'adj_offset': '0.0',
                           'price_ba': '100.0'},
 'ops.scheduled_task': {'enabled': 'true',
                        'executor': "'crontab'",
                        'schedule': "'0 * * * *'",
                        'expected_gap_days': '1'},
 'cfg_feature_switch': {'enabled': 'false'},
 'l0_raw.minute_bar': {'open': '100',
                       'high': '101',
                       'low': '99',
                       'close': '100.5',
                       'volume': '10',
                       'symbol': "'RB888'",
                       'layer': "'continuous'",
                       'src': "'akshare_1min'"},
 'l1_mkt.bar_5m': {'open': '100',
                   'high': '101',
                   'low': '99',
                   'close': '100.5',
                   'volume': '10',
                   'symbol': "'RB888'"},
 'l1_mkt.bar_60m': {'open': '100',
                    'high': '101',
                    'low': '99',
                    'close': '100.5',
                    'volume': '10',
                    'symbol': "'RB888'"},
 'l2_adj.bar_5m_ba': {'open': '100',
                      'high': '101',
                      'low': '99',
                      'close': '100.5',
                      'volume': '10',
                      'symbol': "'RB888'",
                      'adj_offset': '0'},
 'l2_adj.bar_60m_ba': {'open': '100',
                       'high': '101',
                       'low': '99',
                       'close': '100.5',
                       'volume': '10',
                       'symbol': "'RB888'",
                       'adj_offset': '0'},
 'l0_raw.daily_bar': {'open': '100',
                      'high': '101',
                      'low': '99',
                      'close': '100.5',
                      'volume': '10',
                      'symbol': "'RB888'"}}

NOISY_DEL = ['l0_raw.minute_bar',  # CL-20261226-204：基座自动造数(ts=now())在非交易时段跑 smoke 会残留为 offhours 行
           'ops.scheduled_task',
 'ops.scheduled_task_run',
 'ops.invariant_run',
 'ops.invariant_check',
 'ops.optimization_kpi_snapshot',
 'ops.push_send_ledger',
 'public.anomaly_ticket',
 'public.execution_order',
 'public.execution_fill',
 'public.v5x_signal_log',
 'public.fusion_signal_log',
 'ops.bar_synth_watermark',
 'public.cfg_feature_switch',
 'public.cfg_calendar_seed_meta',
 'ops.config_snapshot',
 'l3_ref.dim_main_contract_inferred',
 'l3_ref.main_contract_map',
 'public.main_contract_map',
 'l2_adj.roll_segment',
 'public.roll_segment',
 'ops.l0_src_conflict',
 'ops.l0_guard_baseline',
 'ops.host_oom_event',
 'l0_raw.data_quality_flag',
 'l0_raw.contract_daily',
 'l2_adj.factor_value',
 'public.factor_value',
 'l1_mkt.member_position_rank_summary',
 'l0_raw.member_position_rank',
 'public.member_position_rank',
 'l0_raw.warehouse_receipt',
 'public.model_weights']

BASE_SQL = ['DELETE FROM l3_ref.tradable_variety',
 "INSERT INTO l3_ref.tradable_variety (variety_code, effective_from) VALUES ('RB', CURRENT_DATE - 60),('HC', "
 "CURRENT_DATE - 60),('CU', CURRENT_DATE - 60),('AL', CURRENT_DATE - 60),('ZN', CURRENT_DATE - 60),('AU', "
 "CURRENT_DATE - 60),('AG', CURRENT_DATE - 60),('BU', CURRENT_DATE - 60),('RU', CURRENT_DATE - 60),('FU', "
 "CURRENT_DATE - 60),('MA', CURRENT_DATE - 60),('TA', CURRENT_DATE - 60),('FG', CURRENT_DATE - 60),('SR', "
 "CURRENT_DATE - 60),('CF', CURRENT_DATE - 60),('OI', CURRENT_DATE - 60),('RM', CURRENT_DATE - 60),('M', "
 "CURRENT_DATE - 60),('Y', CURRENT_DATE - 60),('P', CURRENT_DATE - 60),('A', CURRENT_DATE - 60),('C', "
 "CURRENT_DATE - 60),('CS', CURRENT_DATE - 60),('JD', CURRENT_DATE - 60),('LH', CURRENT_DATE - 60),('PP', "
 "CURRENT_DATE - 60),('L', CURRENT_DATE - 60),('V', CURRENT_DATE - 60),('EG', CURRENT_DATE - 60),('PG', "
 "CURRENT_DATE - 60),('SA', CURRENT_DATE - 60),('UR', CURRENT_DATE - 60),('PF', CURRENT_DATE - 60),('EB', "
 "CURRENT_DATE - 60),('BR', CURRENT_DATE - 60),('SI', CURRENT_DATE - 60),('LC', CURRENT_DATE - 60),('SH', "
 'CURRENT_DATE - 60)',
 'DELETE FROM public.futures_rule',
 'INSERT INTO public.futures_rule (trade_date, exchange, variety, code, multiplier, tick_size, margin_ratio, '
 'price_limit)\n'
 "       SELECT d::date, 'SHFE', 'RB', 'rb2505', 10, 1, 0.1, 0.1 FROM generate_series(CURRENT_DATE - 20, "
 "CURRENT_DATE + 50, interval '1 day') d\n"
 '       WHERE extract(isodow FROM d) < 6 AND NOT EXISTS (SELECT 1 FROM l3_ref.calendar_holiday h WHERE h.holiday_date = d::date) ON CONFLICT DO NOTHING',
 'DELETE FROM public.cfg_calendar_seed_meta',
 "INSERT INTO public.cfg_calendar_seed_meta (key, value, updated_at) VALUES ('seeded_through', (CURRENT_DATE "
 "+ 1)::text, now()), ('calendar_through', (CURRENT_DATE + 45)::text, now())",
 'DELETE FROM public.daily_bar',
 'INSERT INTO public.daily_bar (symbol, trade_date, open, high, low, close, volume)\n'
 "       SELECT 'RB888', d::date, 100, 101, 99, 100, 10 FROM generate_series(CURRENT_DATE - 10, "
 "CURRENT_DATE, interval '1 day') d\n"
 '       WHERE extract(isodow FROM d) < 6 ON CONFLICT DO NOTHING']

# 60 个已实证「干净绿 + 脏数据必红 + 空分母语义符合声明」的 block INVARIANT 用例
SMOKE_CASES_RAW = [{'key': 'BAR-GRID-VALID',
  'clean': ['DELETE FROM l1_mkt.bar_5m',
            'DELETE FROM l1_mkt.bar_15m',
            'DELETE FROM l1_mkt.bar_30m',
            'DELETE FROM l1_mkt.bar_60m',
            'DELETE FROM l2_adj.bar_5m_ba',
            'DELETE FROM l2_adj.bar_15m_ba',
            'DELETE FROM l2_adj.bar_30m_ba',
            'DELETE FROM l2_adj.bar_60m_ba',
            'INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB888', date_trunc('day', now()) + interval '9 hours' + interval '5 "
            "minutes', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'dirty': ['INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('CU888', date_trunc('day', now()) + interval '9 hours' + interval '3 "
            "minutes', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'empty': [],
  'expect_empty_false': False,
  'note': '非网格桶',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'L0-NO-OFFHOURS-BAR',
  'clean': ['INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB888', ((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '10:00') "
            "AT TIME ZONE 'Asia/Shanghai', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'dirty': ['INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('CU888', ((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '05:00') "
            "AT TIME ZONE 'Asia/Shanghai', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'L0 offhours',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-L1-NO-FUTURE-BUCKET',
  'clean': ['INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB888', now() - interval '1 hour', 100, 101, 99, 100.5, 10, 1000, 100)",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('CU888', now() - interval '1 hour', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'dirty': ['INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('CU888', now() + interval '3 hours', 100, 101, 99, 100.5, 10, 1000, "
            '100)'],
  'empty': [],
  'expect_empty_false': False,
  'note': '无源未来桶',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-OHLC-SELF-CONSISTENT',
  'clean': [],
  'dirty': ["UPDATE l1_mkt.bar_5m SET high = 1, low = 50 WHERE symbol='RB888'"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'OHLC 自洽',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-NO-VOLUME-SENTINEL',
  'clean': [],
  'dirty': ["UPDATE l1_mkt.bar_5m SET volume = -5 WHERE symbol='RB888'"],
  'empty': [],
  'expect_empty_false': False,
  'note': '负成交量',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'VAR-L2-NO-INDEX',
  'clean': ['INSERT INTO l2_adj.bar_5m_ba (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB888', now() - interval '2 hours', 100, 101, 99, 100.5, 10, 1000, "
            '100)'],
  'dirty': ['INSERT INTO l2_adj.bar_5m_ba (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB8888', now() - interval '2 hours', 100, 101, 99, 100.5, 10, 1000, "
            '100)'],
  'empty': [],
  'expect_empty_false': False,
  'note': 'BA 含 8888',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'BA-PRICE-IDENTITY',
  'clean': ["INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume) VALUES ('RB888', "
            "((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '10:00') AT TIME ZONE 'Asia/Shanghai', "
            '100, 101, 99, 100, 10) ON CONFLICT DO NOTHING',
            'INSERT INTO l2_adj.bar_5m_ba (symbol, bucket, open, high, low, close, volume, adj_offset) '
            "VALUES ('RB888', ((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '10:00') AT TIME ZONE "
            "'Asia/Shanghai', 105, 106, 104, 105, 10, 5) ON CONFLICT DO NOTHING"],
  'dirty': ["UPDATE l2_adj.bar_5m_ba SET close = 130 WHERE symbol='RB888' AND bucket = ((now() AT TIME ZONE "
            "'Asia/Shanghai')::date - 1 + time '10:00') AT TIME ZONE 'Asia/Shanghai'"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'BA 恒等式',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'SYNTH-WATERMARK-SAFE',
  'clean': ["INSERT INTO ops.bar_synth_watermark (key, covered_until) VALUES ('l1_bar_synth', now() - "
            "interval '5 minutes')",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB2505', now() - interval '3 minutes', 100, 101, 99, 100.5, 10, 1000, "
            '100)'],
  'dirty': ["UPDATE ops.bar_synth_watermark SET covered_until = now() + interval '3 days' WHERE "
            "key='l1_bar_synth'"],
  'empty': ['DELETE FROM ops.bar_synth_watermark'],
  'expect_empty_false': True,
  'note': '水位前移',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'V5X-SCAN-OFF',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('v5x_scan', 'v5x_scan', 'smoke', 'crontab', '5,35 * * * *', false, 'scripts/ops/x.py') "
            'ON CONFLICT (task_id) DO NOTHING'],
  'dirty': ["UPDATE ops.scheduled_task SET enabled = true WHERE task_id='v5x_scan'"],
  'empty': ["DELETE FROM ops.scheduled_task WHERE task_id='v5x_scan'"],
  'expect_empty_false': True,
  'note': 'v5x_scan 启用',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-SWITCH-JOB-CONSIST',
  'clean': ['DELETE FROM ops.scheduled_task',
            'DELETE FROM public.cfg_feature_switch',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('five_min_scan', 'five_min_scan', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('five_min_sim_scan_enabled', 'five_min_sim_scan_enabled', true) ON CONFLICT (switch_key) DO "
            'UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('five_min_s2_scan', 'five_min_s2_scan', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('five_min_s2_sim_enabled', 'five_min_s2_sim_enabled', true) ON CONFLICT (switch_key) DO UPDATE "
            'SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('five_min_s2_watermark_shadow', 'five_min_s2_watermark_shadow', 'smoke', 'apscheduler', "
            "'0 * * * *', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('five_min_s2_watermark_shadow_enabled', 'five_min_s2_watermark_shadow_enabled', true) ON "
            'CONFLICT (switch_key) DO UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('five_min_exit_scan', 'five_min_exit_scan', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('five_min_exit_sim_enabled', 'five_min_exit_sim_enabled', true) ON CONFLICT (switch_key) DO "
            'UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('five_min_s2_brief', 'five_min_s2_brief', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('five_min_s2_push_enabled', 'five_min_s2_push_enabled', true) ON CONFLICT (switch_key) DO "
            'UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('five_min_s2_eod', 'five_min_s2_eod', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('five_min_s2_push_enabled', 'five_min_s2_push_enabled', true) ON CONFLICT (switch_key) DO "
            'UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('v5x_scan', 'v5x_scan', 'smoke', 'apscheduler', '0 * * * *', true, 'scripts/ops/x.py') "
            'ON CONFLICT (task_id) DO NOTHING',
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('v5x_live_enabled', 'v5x_live_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('v5x_close_scan', 'v5x_close_scan', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('v5x_live_enabled', 'v5x_live_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('v5x_hourly_brief', 'v5x_hourly_brief', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('v5x_live_enabled', 'v5x_live_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('v5x_snapshot', 'v5x_snapshot', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('v5x_live_enabled', 'v5x_live_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('v5x_backfill', 'v5x_backfill', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('v5x_live_enabled', 'v5x_live_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('factor_v1v6_daily', 'factor_v1v6_daily', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('factor_v1v6_enabled', 'factor_v1v6_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('factor_ic_monitor_daily', 'factor_ic_monitor_daily', 'smoke', 'apscheduler', '0 * * * "
            "*', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('factor_ic_monitor_enabled', 'factor_ic_monitor_enabled', true) ON CONFLICT (switch_key) DO "
            'UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('factor_value_daily', 'factor_value_daily', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('factor_value_enabled', 'factor_value_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('collect_member_rank_summary_daily', 'collect_member_rank_summary_daily', 'smoke', "
            "'apscheduler', '0 * * * *', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('member_rank_summary_enabled', 'member_rank_summary_enabled', true) ON CONFLICT (switch_key) "
            'DO UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('factor_value_b_daily', 'factor_value_b_daily', 'smoke', 'apscheduler', '0 * * * *', "
            "true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('factor_value_enabled', 'factor_value_enabled', true) ON CONFLICT (switch_key) DO UPDATE SET "
            'enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('factor_freshness_daily', 'factor_freshness_daily', 'smoke', 'apscheduler', '0 * * * "
            "*', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('factor_freshness_enabled', 'factor_freshness_enabled', true) ON CONFLICT (switch_key) DO "
            'UPDATE SET enabled=true',
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('data_selfcheck_daily', 'data_selfcheck_daily', 'smoke', 'apscheduler', '0 * * * *', "
            "true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('data_selfcheck_enabled', 'data_selfcheck_enabled', true) ON CONFLICT (switch_key) DO UPDATE "
            'SET enabled=true'],
  'dirty': ["UPDATE ops.scheduled_task SET enabled = false WHERE task_id = 'five_min_scan'"],
  'empty': ['DELETE FROM ops.scheduled_task'],
  'expect_empty_false': True,
  'note': '开关同向',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-PUSH-DELIVERY-HEALTHY',
  'clean': ["INSERT INTO ops.push_send_ledger (sent_at, source, channel, ok, title) VALUES (now(), 's', "
            "'pushplus', true, 't'), (now(), 's', 'pushplus', true, 't')"],
  'dirty': ["INSERT INTO ops.push_send_ledger (sent_at, source, channel, ok, title) VALUES (now(), 's', "
            "'pushplus', false, 't'), (now(), 's', 'pushplus', false, 't'), (now(), 's', 'pushplus', false, "
            "'t')"],
  'empty': [],
  'expect_empty_false': False,
  'note': '推送连败',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'PUSH-SPOOL-REPLAY-HEALTHY',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule) VALUES '
            "('push_spool_replay', 'push_spool_replay', 'smoke', 'crontab', '0 * * * *') ON CONFLICT "
            '(task_id) DO NOTHING',
            'INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('push_spool_replay', 'success', now() - interval '10 minutes', now() - "
            "interval '9 minutes', 60, 'ok')"],
  'dirty': ['INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('push_spool_replay', 'failed', now() - interval '1 minutes', now() - interval "
            "'9 minutes', 60, 'Traceback ModuleNotFoundError')"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'spool 崩溃',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-REAPED-ABORT-ONLY',
  'clean': ["INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule) VALUES ('t1', 't1', "
            "'smoke', 'crontab', '0 * * * *'), ('t2', 't2', 'smoke', 'crontab', '0 * * * *') ON CONFLICT "
            '(task_id) DO NOTHING',
            'INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('t1', 'aborted', now() - interval '10 minutes', now() - interval '9 minutes', "
            "60, 'reaped stale running on boot')"],
  'dirty': ['INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('t2', 'aborted', now() - interval '5 minutes', now() - interval '9 minutes', "
            "60, 'ValueError: boom')"],
  'empty': [],
  'expect_empty_false': False,
  'note': '非 reaped aborted',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-TASK-RUN-DURATION-SANITY',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule) VALUES '
            "('five_min_s2_scan', 'five_min_s2_scan', 'smoke', 'crontab', '0 * * * *') ON CONFLICT (task_id) "
            'DO NOTHING',
            'INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('five_min_s2_scan', 'success', now() - interval '10 minutes', now() - interval "
            "'9 minutes', 10, 'ok')"],
  'dirty': ['INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('five_min_s2_scan', 'running', now() - interval '60 minutes', NULL, NULL, "
            "'ok')"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'running 僵尸',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-EXIT-SCAN-FAIL',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule) VALUES '
            "('five_min_exit_scan', 'five_min_exit_scan', 'smoke', 'crontab', '0 * * * *') ON CONFLICT "
            '(task_id) DO NOTHING',
            'INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES "
            "('five_min_exit_scan', 'success', now() - interval '30 minutes', now() - interval '29 minutes', 60, 'exit_plan_failed: 0'), "
            "('five_min_exit_scan', 'success', now() - interval '25 minutes', now() - interval '24 minutes', 60, 'exit_plan_failed: 0'), "
            "('five_min_exit_scan', 'success', now() - interval '20 minutes', now() - interval '19 minutes', 60, 'exit_plan_failed: 0'), "
            "('five_min_exit_scan', 'success', now() - interval '15 minutes', now() - interval '14 minutes', 60, 'exit_plan_failed: 0'), "
            "('five_min_exit_scan', 'success', now() - interval '10 minutes', now() - interval '9 minutes', 60, 'exit_plan_failed: 0'), "
            "('five_min_exit_scan', 'success', now() - interval '5 minutes', now() - interval '4 minutes', 60, 'exit_plan_failed: 0')"],
  'dirty': ['INSERT INTO ops.scheduled_task_run (task_id, status, started_at, finished_at, duration_s, '
            "message) VALUES ('five_min_exit_scan', 'success', now() - interval '1 minute', now(), 60, "
            "'exit_plan_failed: 4')"],
  'empty': ["DELETE FROM ops.scheduled_task_run WHERE task_id='five_min_exit_scan'"],
  'expect_empty_false': False,
  'note': '离场失败',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-ANOMALY-TICKETS-CLEAN',
  'clean': ['INSERT INTO public.anomaly_ticket (symbol, trade_date, field, status, created_at) VALUES '
            "('RB888', CURRENT_DATE - 5, 'close', 'resolved', now() - interval '40 days')"],
  'dirty': ['INSERT INTO public.anomaly_ticket (symbol, trade_date, field, status, created_at) VALUES '
            "('CU888', CURRENT_DATE, 'close', 'open', now() - interval '1 hours')"],
  'empty': [],
  'expect_empty_false': False,
  'note': '工单积压',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'VAR-SIGNAL-IN-WHITELIST',
  'clean': ['INSERT INTO public.v5x_signal_log (dedupe_key, symbol, bar_ts, action, side, price_ba, '
            "adj_offset, price_real, source, created_at) VALUES ('k1', 'RB888', now() - interval '10 "
            "minutes', 'OPEN', 'long', 100, 0, 100, 'live', now())"],
  'dirty': ['DELETE FROM public.v5x_signal_log',
            'INSERT INTO public.v5x_signal_log (dedupe_key, symbol, bar_ts, action, side, price_ba, '
            "adj_offset, price_real, source, created_at) VALUES ('k1', 'ZZ888', now() - interval '10 "
            "minutes', 'OPEN', 'long', 100, 0, 100, 'live', now())"],
  'empty': [],
  'expect_empty_false': False,
  'note': '越界信号',
  'wl': None,
  'dirty_wl': ['RB'],
  'empty_wl': ['RB']},
 {'key': 'VAR-INDEX-IN-SCOPE',
  'clean': ['INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB8888', now() - interval '2 hours', 100, 101, 99, 100.5, 10, 1000, "
            '100)'],
  'dirty': ['INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('ZZZ8888', now() - interval '2 hours', 100, 101, 99, 100.5, 10, 1000, "
            '100)'],
  'empty': [],
  'expect_empty_false': False,
  'note': '口径外 8888',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-DB-OOM-KILL-WATCH',
  'clean': ['DELETE FROM ops.host_oom_collect_state',
            'INSERT INTO ops.host_oom_collect_state (id, last_run_at) VALUES (1, now())'],
  'dirty': ["INSERT INTO ops.host_oom_event (killed_at, pid, process, detail) VALUES (now() - interval '5 "
            "minutes', 123, 'postgres', 'oom-kill')"],
  'empty': ['DELETE FROM ops.host_oom_collect_state'],
  'expect_empty_false': True,
  'note': 'OOM kill（CL-20261228-10：注入5分钟前OOM验证连续无OOM<60min必FAIL）',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-CALENDAR-FRESH',
  'clean': [],
  'dirty': ["DELETE FROM public.cfg_calendar_seed_meta WHERE key='seeded_through'"],
  'empty': ['DELETE FROM public.futures_rule'],
  'expect_empty_false': True,
  'note': '日历新鲜',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'CALENDAR-COVERAGE-HORIZON',
  'clean': [],
  'dirty': ['UPDATE public.cfg_calendar_seed_meta SET value = (CURRENT_DATE + 5)::text WHERE '
            "key='calendar_through'"],
  'empty': ['DELETE FROM public.cfg_calendar_seed_meta'],
  'expect_empty_false': True,
  'note': '日历前向边界',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'MINUTE-CONTINUOUS-CONTINUITY',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('continuous_gap_backfill', 'continuous_gap_backfill', 'smoke', 'apscheduler', '3-58/5 * "
            "* * *', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING"],
  'dirty': ["UPDATE ops.scheduled_task SET enabled = false WHERE task_id = 'continuous_gap_backfill'"],
  'empty': ["DELETE FROM ops.scheduled_task WHERE task_id = 'continuous_gap_backfill'"],
  'expect_empty_false': True,
  'note': '回补字典',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'ROLL-FREQ-PARITY',
  'clean': ['INSERT INTO l2_adj.roll_segment (symbol, freq, seg_no, seg_start, roll_delta, cum_offset) '
            "VALUES ('RB888', 'min15', 1, now() - interval '10 days', 50, 50), ('RB888', 'min15', 2, now() - "
            "interval '5 days', 50, 100), ('RB888', 'min5', 1, now() - interval '10 days', 100, 100), "
            "('RB888', 'min30', 1, now() - interval '10 days', 100, 100), ('RB888', 'min60', 1, now() - "
            "interval '10 days', 100, 100)"],
  'dirty': ["UPDATE l2_adj.roll_segment SET roll_delta = 10 WHERE freq = 'min5'"],
  'empty': ['DELETE FROM l2_adj.roll_segment'],
  'expect_empty_false': True,
  'note': '四频 roll_delta',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'BA-NONPOSITIVE-GUARDED',
  'clean': [],
  'dirty': ["INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume) VALUES ('RB888', "
            "now() - interval '2 hours', -10, -5, -20, -8, 10)"],
  'empty': [],
  'expect_empty_false': False,
  'note': '非正价',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-CALIBER-SINGLE-SIDE-2020',
  'clean': ['INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, open_interest, '
            "layer) VALUES ('M2005', '2019-12-30 02:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), "
            "('M2005', '2019-12-30 03:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('M2005', "
            "'2020-01-02 02:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('M2005', '2020-01-02 "
            "03:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('RB2005', '2019-12-30 02:00+00', 100, "
            "101, 99, 100, 100, 1000, 'contract'), ('RB2005', '2019-12-30 03:00+00', 100, 101, 99, 100, 100, "
            "1000, 'contract'), ('RB2005', '2020-01-02 02:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), "
            "('RB2005', '2020-01-02 03:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('MA2005', "
            "'2019-12-30 02:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('MA2005', '2019-12-30 "
            "03:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('MA2005', '2020-01-02 02:00+00', 100, "
            "101, 99, 100, 100, 1000, 'contract'), ('MA2005', '2020-01-02 03:00+00', 100, 101, 99, 100, 100, "
            "1000, 'contract'), ('IF2001', '2019-12-30 02:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), "
            "('IF2001', '2019-12-30 03:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('IF2001', "
            "'2020-01-02 02:00+00', 100, 101, 99, 100, 100, 1000, 'contract'), ('IF2001', '2020-01-02 "
            "03:00+00', 100, 101, 99, 100, 100, 1000, 'contract')"],
  'dirty': ["UPDATE l0_raw.minute_bar SET open_interest = 10000 WHERE symbol='M2005' AND ts >= '2020-01-01'"],
  'empty': ["DELETE FROM l0_raw.minute_bar WHERE symbol IN ('M2005','RB2005','MA2005','IF2001')"],
  'expect_empty_false': True,
  'note': '跨 2020 量仓比',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-WAREHOUSE-RECEIPT-COVERAGE',
  'clean': ['\n'
            '    INSERT INTO l0_raw.warehouse_receipt (report_date, exchange, symbol, warehouse, '
            'receipt_qty)\n'
            "    SELECT d.trade_date, e.exchange, e.exchange || '2505_' || g.n, 'W1', 100\n"
            '    FROM (SELECT DISTINCT trade_date FROM public.futures_rule WHERE trade_date < CURRENT_DATE '
            'ORDER BY trade_date DESC LIMIT 7) d\n'
            "    CROSS JOIN (VALUES ('DCE'), ('GFEX'), ('CZCE'), ('SHFE')) e(exchange)\n"
            '    CROSS JOIN generate_series(1, 5) g(n)\n'],
  'dirty': ["DELETE FROM l0_raw.warehouse_receipt WHERE exchange = 'DCE'"],
  'empty': ['DELETE FROM l0_raw.warehouse_receipt'],
  'expect_empty_false': True,
  'note': '仓单四所覆盖',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-MPR-DCE-COVERAGE',
  'clean': ['\n'
            '    INSERT INTO public.member_position_rank (trade_date, exchange, symbol, member, rank, '
            'long_pos, short_pos)\n'
            "    SELECT d.trade_date, 'DCE', 'm' || g.n || '2505', 'M1', g.n, 1000, 1000\n"
            '    FROM (SELECT DISTINCT trade_date FROM public.futures_rule WHERE trade_date >= CURRENT_DATE '
            '- 40 AND trade_date < CURRENT_DATE) d\n'
            '    CROSS JOIN generate_series(1, 10) g(n)\n'],
  'dirty': ['DELETE FROM public.member_position_rank WHERE trade_date = (SELECT max(trade_date) FROM '
            'public.member_position_rank)'],
  'empty': ['DELETE FROM public.member_position_rank'],
  'expect_empty_false': True,
  'note': 'DCE MPR 覆盖',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-GUARD-RUN-COMPLETE',
  'clean': ['INSERT INTO ops.invariant_run (run_id, finished_at, n_total, n_fail, n_waived, n_warn) VALUES '
            "('smoke_run_1', CASE WHEN (now() AT TIME ZONE 'Asia/Shanghai')::time >= time '11:10' THEN "
            "((now() AT TIME ZONE 'Asia/Shanghai')::date + time '10:00') AT TIME ZONE 'Asia/Shanghai' ELSE "
            "((now() AT TIME ZONE 'Asia/Shanghai')::date - 1 + time '10:00') AT TIME ZONE 'Asia/Shanghai' "
            'END, 2, 0, 0, 0)',
            'INSERT INTO ops.invariant_check (run_id, check_key, title, severity, status, checked_at) VALUES '
            "('smoke_run_1', 'A', 'A', 'block', 'PASS', now()), ('smoke_run_1', 'B', 'B', 'block', 'PASS', "
            'now())'],
  'dirty': ["DELETE FROM ops.invariant_check WHERE check_key = 'B'"],
  'empty': ['DELETE FROM ops.invariant_run'],
  'expect_empty_false': True,
  'note': '守卫轮次完整',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'CAL-FUTURES-RULE-FRESH',
  'clean': [],
  'dirty': ['DELETE FROM public.futures_rule',
            'INSERT INTO public.futures_rule (trade_date, exchange, variety, code) VALUES (CURRENT_DATE - '
            "10, 'SHFE', 'RB', 'rb2505')"],
  'empty': ['DELETE FROM public.futures_rule'],
  'expect_empty_false': True,
  'note': '日历新鲜度',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-SCHEDULE-PARITY',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, meta) '
            "VALUES ('v5x_scan', 'v5x_scan', 'p', 'manual', '5,35 * * * *', false, '{}'::jsonb), "
            "('fusion_scan', 'fusion_scan', 'p', 'manual', 'manual', false, '{}'::jsonb), ('v5x_snapshot', "
            '\'v5x_snapshot\', \'p\', \'apscheduler\', \'20 15 * * 0-4\', true, \'{"code_cron": '
            '"CronTrigger(day_of_week=mon-fri, hour=15, minute=20)"}\'::jsonb)'],
  'dirty': ["UPDATE ops.scheduled_task SET schedule = '10,40 * * * *' WHERE task_id = 'v5x_scan'"],
  'empty': ["DELETE FROM ops.scheduled_task WHERE task_id IN ('v5x_scan', 'v5x_snapshot')"],
  'expect_empty_false': True,
  'note': 'v5x_scan 节奏',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'STRATEGY-SINGLE-PUSH-SOURCE',
  'clean': ['INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('fusion_v34_live_enabled', 'a', false), ('v5x_live_enabled', 'b', false)"],
  'dirty': ['UPDATE public.cfg_feature_switch SET enabled = true WHERE switch_key IN '
            "('fusion_v34_live_enabled', 'v5x_live_enabled')"],
  'empty': [],
  'expect_empty_false': False,
  'note': '双推送源同时开',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'VAR-WHITELIST-NONEMPTY',
  'clean': [],
  'dirty': [],
  'empty': [],
  'expect_empty_false': True,
  'note': '白名单空',
  'wl': ['RB'],
  'dirty_wl': [],
  'empty_wl': []},
 {'key': 'EXEC-FILL-NO-ORPHAN',
  'clean': ['INSERT INTO execution_order (id, symbol_continuous, real_symbol, action, direction, price, '
            'price_space, price_type, channel, lots, idempotency_key, status, created_at) VALUES (9001, '
            "'RB888', 'RB2505', 'OPEN', 'BUY', 3500, 'raw', 'LIMIT', 'SIM', 1, 'k9001', 'FILLED', now())",
            'INSERT INTO execution_fill (order_id, broker_fill_id, fill_ts, fill_price, fill_lots, fee, '
            "fee_source) VALUES (9001, 'F1', now(), 3500, 1, 3, 'actual')"],
  'dirty': ['INSERT INTO execution_order (id, symbol_continuous, real_symbol, action, direction, price, '
            'price_space, price_type, channel, lots, idempotency_key, status, created_at) VALUES (9002, '
            "'CU888', 'CU2505', 'OPEN', 'BUY', 70000, 'raw', 'LIMIT', 'SIM', 1, 'k9002', 'PARTIAL', now())"],
  'empty': [],
  'expect_empty_false': False,
  'note': '孤儿成交单',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'FEE-WHITELIST-UNIQUE',
  'clean': ["INSERT INTO l3_ref.dim_exchange (exchange_code, exchange_name) VALUES ('SHFE', 'SHFE') ON "
            'CONFLICT (exchange_code) DO NOTHING',
            'DELETE FROM l3_ref.dim_trading_cost',
            'INSERT INTO l3_ref.dim_trading_cost (exchange, variety_code, instrument_kind, action, '
            'scope_kind, fee_type, fee_value, broker_markup_type, source, effective_from, effective_to) '
            "VALUES ('SHFE', 'RB', 'FUTURE', 'OPEN', 'ALL', 'PCT', 0.0001, 'NONE', 'test', CURRENT_DATE - "
            '10, NULL)'],
  'dirty': ['INSERT INTO l3_ref.dim_trading_cost (exchange, variety_code, instrument_kind, action, '
            'scope_kind, fee_type, fee_value, broker_markup_type, source, effective_from, effective_to) '
            "VALUES ('SHFE', 'RB', 'FUTURE', 'OPEN', 'MONTHS', 'PCT', 0.001, 'NONE', 'test2', CURRENT_DATE - "
            '1, NULL)'],
  'empty': ['DELETE FROM l3_ref.dim_trading_cost'],
  'expect_empty_false': False,
  'note': '费率唯一',
  'wl': None,
  'dirty_wl': ['RB'],
  'empty_wl': ['RB']},
 {'key': 'OPS-KPI-SNAPSHOT-FRESH',
  'clean': ['INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'O', 'kpi_0', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'O', 'kpi_1', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'O', 'kpi_2', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'O', 'kpi_3', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'S', 'kpi_0', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'S', 'kpi_1', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'S', 'kpi_2', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'S', 'kpi_3', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'D', 'kpi_0', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'D', 'kpi_1', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'D', 'kpi_2', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'D', 'kpi_3', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'I', 'kpi_0', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'I', 'kpi_1', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'I', 'kpi_2', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'I', 'kpi_3', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'E', 'kpi_0', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'E', 'kpi_1', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'E', 'kpi_2', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'E', 'kpi_3', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'G', 'kpi_0', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'G', 'kpi_1', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'G', 'kpi_2', 1.0, 'test', 'ok', 'smoke', "
            'now())',
            'INSERT INTO ops.optimization_kpi_snapshot (snapshot_date, layer, kpi_key, kpi_value, caliber, '
            "state, source, captured_at) VALUES (CURRENT_DATE, 'G', 'kpi_3', 1.0, 'test', 'ok', 'smoke', "
            'now())'],
  'dirty': ["DELETE FROM ops.optimization_kpi_snapshot WHERE layer = 'G'"],
  'empty': ['DELETE FROM ops.optimization_kpi_snapshot'],
  'expect_empty_false': True,
  'note': 'KPI 六层',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-MAIN-CONTRACT-INFER-FRESH',
  'clean': ['INSERT INTO public.main_contract_map (trade_date, exchange, underlying, product, main_symbol, '
            "src) VALUES (CURRENT_DATE - 1, 'SHFE', 'RB2505', 'RB', 'RB2505', 'infer')",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('infer_main_contract_daily', 'infer_main_contract_daily', 'smoke', 'apscheduler', '0 * "
            "* * *', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO l3_ref.dim_main_contract_inferred (variety_code, trade_date, inferred_symbol, '
            "method) VALUES ('RB', CURRENT_DATE - 1, 'RB2505', 'price_mad'), ('HC', CURRENT_DATE - 1, "
            "'HC2505', 'price_mad'), ('CU', CURRENT_DATE - 1, 'CU2505', 'price_mad'), ('AL', CURRENT_DATE - "
            "1, 'AL2505', 'price_mad'), ('ZN', CURRENT_DATE - 1, 'ZN2505', 'price_mad'), ('AU', CURRENT_DATE "
            "- 1, 'AU2505', 'price_mad'), ('AG', CURRENT_DATE - 1, 'AG2505', 'price_mad'), ('BU', "
            "CURRENT_DATE - 1, 'BU2505', 'price_mad'), ('RU', CURRENT_DATE - 1, 'RU2505', 'price_mad'), "
            "('FU', CURRENT_DATE - 1, 'FU2505', 'price_mad'), ('MA', CURRENT_DATE - 1, 'MA2505', "
            "'price_mad'), ('TA', CURRENT_DATE - 1, 'TA2505', 'price_mad'), ('FG', CURRENT_DATE - 1, "
            "'FG2505', 'price_mad'), ('SR', CURRENT_DATE - 1, 'SR2505', 'price_mad'), ('CF', CURRENT_DATE - "
            "1, 'CF2505', 'price_mad'), ('OI', CURRENT_DATE - 1, 'OI2505', 'price_mad'), ('RM', CURRENT_DATE "
            "- 1, 'RM2505', 'price_mad'), ('M', CURRENT_DATE - 1, 'M2505', 'price_mad'), ('Y', CURRENT_DATE "
            "- 1, 'Y2505', 'price_mad'), ('P', CURRENT_DATE - 1, 'P2505', 'price_mad'), ('A', CURRENT_DATE - "
            "1, 'A2505', 'price_mad'), ('C', CURRENT_DATE - 1, 'C2505', 'price_mad'), ('CS', CURRENT_DATE - "
            "1, 'CS2505', 'price_mad'), ('JD', CURRENT_DATE - 1, 'JD2505', 'price_mad'), ('LH', CURRENT_DATE "
            "- 1, 'LH2505', 'price_mad'), ('PP', CURRENT_DATE - 1, 'PP2505', 'price_mad'), ('L', "
            "CURRENT_DATE - 1, 'L2505', 'price_mad'), ('V', CURRENT_DATE - 1, 'V2505', 'price_mad'), ('EG', "
            "CURRENT_DATE - 1, 'EG2505', 'price_mad'), ('PG', CURRENT_DATE - 1, 'PG2505', 'price_mad'), "
            "('SA', CURRENT_DATE - 1, 'SA2505', 'price_mad'), ('UR', CURRENT_DATE - 1, 'UR2505', "
            "'price_mad'), ('PF', CURRENT_DATE - 1, 'PF2505', 'price_mad'), ('EB', CURRENT_DATE - 1, "
            "'EB2505', 'price_mad'), ('BR', CURRENT_DATE - 1, 'BR2505', 'price_mad'), ('SI', CURRENT_DATE - "
            "1, 'SI2505', 'price_mad'), ('LC', CURRENT_DATE - 1, 'LC2505', 'price_mad'), ('SH', CURRENT_DATE "
            "- 1, 'SH2505', 'price_mad')"],
  'dirty': ["DELETE FROM l3_ref.dim_main_contract_inferred WHERE variety_code <> 'RB'"],
  'empty': ['DELETE FROM l3_ref.dim_main_contract_inferred'],
  'expect_empty_false': True,
  'note': '主力反推字典',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-SCHEDULE-SOURCE-ALIGNED',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_ops_monitor', 'cron_ops_monitor', 'smoke', 'crontab', '*/10 * * * *', true, "
            "'scripts/ops/ops_monitor.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_ops_monitor_daily', 'cron_ops_monitor_daily', 'smoke', 'crontab', '5 16 * * *', "
            "true, 'scripts/ops/ops_monitor.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_ops_cleanup', 'cron_ops_cleanup', 'smoke', 'crontab', '15 3 * * *', true, "
            "'scripts/ops/ops_cleanup.sh') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_weekly_pgdump', 'cron_weekly_pgdump', 'smoke', 'crontab', '0 3 * * 0', true, "
            "'scripts/ops/weekly_pgdump.sh') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_backup_health_daily', 'cron_backup_health_daily', 'smoke', 'crontab', '0 6 * * "
            "*', true, 'scripts/ops/backup_health_check.sh') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_manual_tunnel_url_sync', 'cron_manual_tunnel_url_sync', 'smoke', 'crontab', '* * "
            "* * *', true, 'scripts/ops/manual_tunnel_url_sync.sh') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('cron_dr_restore_drill', 'cron_dr_restore_drill', 'smoke', 'crontab', '10 5 * * 0', "
            "true, 'scripts/ops/dr_restore_drill.sh') ON CONFLICT (task_id) DO NOTHING"],
  'dirty': ["UPDATE ops.scheduled_task SET target = '/opt/qhyc-ops/ops_cleanup.sh' WHERE task_id = "
            "'cron_ops_cleanup'",
            "UPDATE ops.scheduled_task SET target = '/home/ubuntu/qhyc_work/scripts/dr_restore_drill.sh' "
            "WHERE task_id = 'cron_dr_restore_drill'"],
  'empty': ['DELETE FROM ops.scheduled_task'],
  'expect_empty_false': True,
  'note': '运维脚本（含 DR）target 收编',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'L2-ROLL-GAP-DATA',
  'clean': ['INSERT INTO l2_adj.roll_segment (symbol, freq, seg_no, seg_start, roll_delta, cum_offset) '
            "VALUES ('PF888', 'min30', 1, '2026-11-04 21:30+08', 100, 320), ('PF888', 'min60', 1, "
            "'2026-11-04 22:00+08', 100, 320)",
            'INSERT INTO l2_adj.bar_60m_ba (symbol, bucket, open, high, low, close, volume, adj_offset) '
            "VALUES ('PF888', '2026-11-04 22:00+08', 6000, 6010, 5990, 6005, 10, 320)"],
  'dirty': ["UPDATE l2_adj.roll_segment SET seg_start = '2026-11-04 15:00+08' WHERE symbol='PF888' AND "
            "freq='min60'"],
  'empty': ["DELETE FROM l2_adj.roll_segment WHERE symbol='PF888'"],
  'expect_empty_false': True,
  'note': 'PF888 夜盘换月段',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-MPR-DCE-CONTRACT-CONTINUITY',
  'clean': ['INSERT INTO l0_raw.member_position_rank (trade_date, exchange, symbol, member, rank, long_pos) '
            "SELECT (CURRENT_DATE - g.n), 'DCE', 'm2705', 'M1', 1, 50000 FROM generate_series(1, 3) g(n)"],
  'dirty': ['UPDATE l0_raw.member_position_rank SET long_pos = 500 WHERE trade_date = CURRENT_DATE - 1'],
  'empty': [],
  'expect_empty_false': False,
  'note': 'DCE 合约持仓腰斩',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-L0-REALTIME-FRESH',
  'clean': ['\n'
            '    WITH d AS (SELECT max(trade_date) AS td FROM public.futures_rule WHERE trade_date < '
            'CURRENT_DATE)\n'
            '    INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src)\n'
            "    SELECT 'RB888', ((d.td::text || ' 09:00:00')::timestamp AT TIME ZONE 'Asia/Shanghai') + "
            "(g.n || ' minutes')::interval, 100, 101, 99, 100, 10, 'continuous', 'akshare_1min'\n"
            '    FROM d CROSS JOIN generate_series(0, 119) g(n)\n'],
  'dirty': ["DELETE FROM l0_raw.minute_bar WHERE src='akshare_1min'"],
  'empty': ['DELETE FROM public.futures_rule WHERE trade_date < CURRENT_DATE'],
  'expect_empty_false': True,
  'note': 'L0 实时主连覆盖',
  'wl': ['RB'],
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'POSITION-SYNC-SWITCH-DECLARED',
  'clean': ['INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('position_sync_enabled', 'a', false), ('fusion_v34_live_enabled', 'b', false)"],
  'dirty': ["DELETE FROM public.cfg_feature_switch WHERE switch_key = 'position_sync_enabled'"],
  'empty': ['DELETE FROM public.cfg_feature_switch'],
  'expect_empty_false': True,
  'note': '开关登记行在位',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'EVID-WAIVER-DECISION-GATE',
  'clean': [],
  'dirty': ['INSERT INTO ops.invariant_check (run_id, check_key, title, severity, status, waiver_ref, '
            "checked_at) VALUES ('r1', 'X1', 'X1', 'block', 'WAIVED', 'CL-NO-SUCH-CL', now())"],
  'empty': [],
  'expect_empty_false': False,
  'note': '临时占位-下面覆盖',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'ML-WEIGHT-DB-NO-OVERRIDE-ZERO',
  'clean': ['DELETE FROM public.model_weights'],
  'dirty': ["INSERT INTO public.model_weights (model, weight) VALUES ('xgb_pool', 0.25)"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'veto 模型入权重表',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'L1-SESSION-GRID',
  'clean': ['INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('RB888', ((CURRENT_DATE - 1) + time '10:05') AT TIME ZONE "
            "'Asia/Shanghai', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'dirty': ['INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume, amount, '
            "open_interest) VALUES ('CU888', ((CURRENT_DATE - 1) + time '09:00') AT TIME ZONE "
            "'Asia/Shanghai', 100, 101, 99, 100.5, 10, 1000, 100)"],
  'empty': [],
  'expect_empty_false': False,
  'note': '旧网格残留标签',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': '5M-GATE-INDEX-LAYER',
  'clean': ['INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) VALUES '
            "('RB8888', now(), 100, 101, 99, 100, 10, 'index', 'incr_synth_8888')"],
  'dirty': ["DELETE FROM l0_raw.minute_bar WHERE layer='index'"],
  'empty': ["DELETE FROM l0_raw.minute_bar WHERE layer='index'"],
  'expect_empty_false': True,
  'note': '指数层近期无分钟数据',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-SMOOTH-EXT-FRESH',
  'clean': ["DELETE FROM public.main_continuous WHERE product='RB'",
            'INSERT INTO public.main_continuous (product, trade_date, raw_close, adj_close, src, underlying) '
            "VALUES ('RB', CURRENT_DATE, 3500, 3500, 'csv_smooth_ext', 'RB2505')"],
  'dirty': ["DELETE FROM public.main_continuous WHERE src='csv_smooth_ext'"],
  'empty': ["DELETE FROM public.main_continuous WHERE src='csv_smooth_ext'"],
  'expect_empty_false': True,
  'note': '平滑主连延伸滞后',
  'wl': ['RB'],
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-L0-INDEX-COVERAGE',
  'clean': ['\n'
            '    INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src)\n'
            "    SELECT s.symbol, ((CASE WHEN (now() AT TIME ZONE 'Asia/Shanghai')::time < time '15:30' AND "
            '(SELECT max(trade_date) FROM public.futures_rule WHERE trade_date <= CURRENT_DATE) = '
            'CURRENT_DATE\n'
            '     THEN (SELECT max(trade_date) FROM public.futures_rule WHERE trade_date < CURRENT_DATE)\n'
            '     ELSE (SELECT max(trade_date) FROM public.futures_rule WHERE trade_date <= CURRENT_DATE) '
            "END)::text || ' 09:30:00')::timestamp AT TIME ZONE 'Asia/Shanghai' + (g.n || ' "
            "minutes')::interval, 100, 101, 99, 100, 10, 'index', 'incr_synth_8888'\n"
            '    FROM l3_ref.v_tradable_scope s CROSS JOIN generate_series(0, 34) g(n)\n'
            "    WHERE s.symbol LIKE '%8888'\n"],
  'dirty': ["DELETE FROM l0_raw.minute_bar WHERE layer='index' AND symbol <> 'RB8888'"],
  'empty': ["DELETE FROM l0_raw.minute_bar WHERE layer='index'"],
  'expect_empty_false': True,
  'note': '8888 指数覆盖腰斩',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-L0-INDEX-HIST-COVERAGE',
  'clean': ['\n'
            '    INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src)\n'
            "    SELECT s.symbol, ((d.td::text || ' 09:30:00')::timestamp AT TIME ZONE 'Asia/Shanghai') + "
            "(g.n || ' minutes')::interval, 100, 101, 99, 100, 10, 'index', 'incr_synth_8888'\n"
            '    FROM (SELECT DISTINCT trade_date AS td FROM public.futures_rule WHERE trade_date < '
            'CURRENT_DATE ORDER BY 1 DESC LIMIT 6) d\n'
            '    CROSS JOIN l3_ref.v_tradable_scope s CROSS JOIN generate_series(0, 34) g(n)\n'
            "    WHERE s.symbol LIKE '%8888'\n"],
  'dirty': ["DELETE FROM l0_raw.minute_bar WHERE layer='index' AND (ts AT TIME ZONE 'Asia/Shanghai')::date = "
            '(SELECT max(trade_date) FROM public.futures_rule WHERE trade_date < CURRENT_DATE)'],
  'empty': ["DELETE FROM l0_raw.minute_bar WHERE layer='index'"],
  'expect_empty_false': True,
  'note': '8888 近 6 日历史洞',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'ROLL-SEG-PENDING',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('roll_segment_build', 'roll_segment_build', 'smoke', 'apscheduler', '0 * * * *', true, "
            "'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING"],
  'dirty': ["UPDATE ops.scheduled_task SET enabled = false WHERE task_id = 'roll_segment_build'"],
  'empty': ["DELETE FROM ops.scheduled_task WHERE task_id = 'roll_segment_build'"],
  'expect_empty_false': True,
  'note': '换月落段作业被关',
  'wl': ['RB'],
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-CONTRACT-DAILY-CLEAN',
  'clean': ['INSERT INTO l0_raw.data_quality_flag (table_name, symbol, trade_date, reason, detail, '
            "detected_at) VALUES ('l0_raw.contract_daily', 'RB2505', CURRENT_DATE - 1, "
            "'contract_year_mismatch', '{}', now()), ('l0_raw.contract_daily', 'RB2505', CURRENT_DATE - 1, "
            "'contract_alias_duplicate', '{}', now())"],
  'dirty': ["DELETE FROM l0_raw.data_quality_flag WHERE reason = 'contract_alias_duplicate'"],
  'empty': ['DELETE FROM l0_raw.data_quality_flag'],
  'expect_empty_false': True,
  'note': 'contract_daily 工单分列',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-GAP-BACKFILL-TS-WINDOW',
  'clean': ['DELETE FROM l0_raw.minute_bar'],
  'dirty': ['INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) VALUES '
            "('RB2505', ((CURRENT_DATE - 1) + time '05:00') AT TIME ZONE 'Asia/Shanghai', 100, 101, 99, 100, "
            "10, 'contract', 'akshare_1min')"],
  'empty': [],
  'expect_empty_false': False,
  'note': 'contract 层幽灵非时段 bar',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-L0-LAYERS-FRESH',
  'clean': ["INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume) VALUES ('RB888', "
            "now() - interval '2 hours', 100, 101, 99, 100, 10)",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) VALUES '
            "('RB2505', now() - interval '2 hours', 100, 101, 99, 100, 10, 'contract', 'akshare_1min'), "
            "('RB888', now() - interval '2 hours', 100, 101, 99, 100, 10, 'continuous', 'akshare_1min'), "
            "('RB8888', now() - interval '2 hours', 100, 101, 99, 100, 10, 'index', 'incr_synth_8888')"],
  'dirty': ["DELETE FROM l0_raw.minute_bar WHERE layer = 'contract'",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) VALUES '
            "('RB2505', now() - interval '5 days', 100, 101, 99, 100, 10, 'contract', 'akshare_1min')"],
  'empty': ['DELETE FROM l1_mkt.bar_60m'],
  'expect_empty_false': True,
  'note': 'L0 layer 与 L1 交易日同步',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'L0-UNIVERSE-NOT-STALE',
  'clean': ['INSERT INTO l3_ref.contract_universe (symbol, variety_code, exchange, is_active, captured_at) '
            "SELECT 'RB' || (2500 + g.n), 'RB', 'SHFE', true, now() FROM generate_series(1, 120) g(n)",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) SELECT '
            "'RB' || (2500 + g.n), now() - interval '1 hour', 100, 101, 99, 100, 10, 'contract', "
            "'akshare_1min' FROM generate_series(1, 120) g(n)"],
  'dirty': ["DELETE FROM l0_raw.minute_bar WHERE layer='contract'",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) SELECT '
            "'RB' || (2500 + g.n), now() - interval '20 days', 100, 101, 99, 100, 10, 'contract', "
            "'akshare_1min' FROM generate_series(1, 120) g(n)"],
  'empty': ['UPDATE l3_ref.contract_universe SET is_active = false'],
  'expect_empty_false': True,
  'note': 'active 合约水位覆盖',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': '5M-BAR-FRESH',
  'clean': ['DELETE FROM ops.bar_synth_watermark',
            "INSERT INTO ops.bar_synth_watermark (key, covered_until) VALUES ('l1_bar_synth', "
            "date_trunc('hour', now()) + floor(extract(minute from now()) / 5) * interval '5 minutes')",
            'INSERT INTO l0_raw.minute_bar (symbol, ts, open, high, low, close, volume, layer, src) SELECT '
            "s, date_trunc('hour', now()) + floor(extract(minute from now()) / 5) * interval '5 minutes', "
            "100, 101, 99, 100, 10, 'continuous', 'akshare_1min' FROM (VALUES "
            "('EB888'),('SR888'),('FG888'),('JD888'),('MA888'),('M888'),('UR888'),('PP888'),('A888'),('BU888')) "
            'v(s)',
            'INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume) SELECT s, '
            "date_trunc('hour', now()) + floor(extract(minute from now()) / 5) * interval '5 minutes', 100, "
            '101, 99, 100, 10 FROM (VALUES '
            "('EB888'),('SR888'),('FG888'),('JD888'),('MA888'),('M888'),('UR888'),('PP888'),('A888'),('BU888')) "
            'v(s)'],
  'dirty': ["DELETE FROM l1_mkt.bar_5m WHERE symbol = 'CU888' OR symbol = 'EB888'",
            "INSERT INTO l1_mkt.bar_5m (symbol, bucket, open, high, low, close, volume) VALUES ('EB888', "
            "now() - interval '4 hours', 100, 101, 99, 100, 10)"],
  'empty': ['DELETE FROM ops.bar_synth_watermark'],
  'expect_empty_false': True,
  'note': '5m 逐品种追平+水位',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'V5X-LIVE-WIRED',
  'clean': ['INSERT INTO public.cfg_feature_switch (switch_key, switch_name, enabled) VALUES '
            "('v5x_live_enabled', 'v5x', false) ON CONFLICT (switch_key) DO NOTHING"],
  'dirty': ['INSERT INTO public.v5x_signal_log (dedupe_key, symbol, bar_ts, action, side, price_ba, '
            "adj_offset, price_real, source, created_at) VALUES ('k_bad', 'RB888', now(), 'OPEN', 'long', "
            "100, 10, 100, 'live', now())"],
  'empty': ['DELETE FROM public.v5x_signal_log'],
  'expect_empty_false': False,
  'note': 'BA 价泄漏未反解',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-L2-FRESH',
  'clean': ['\n'
            '    INSERT INTO l1_mkt.bar_60m (symbol, bucket, open, high, low, close, volume)\n'
            "    SELECT symbol, now() - interval '2 hours', 100, 101, 99, 100, 10\n"
            "    FROM l3_ref.v_tradable_scope WHERE symbol ~ '^[A-Za-z]+888$' ON CONFLICT DO NOTHING\n",
            '\n'
            '    INSERT INTO l2_adj.bar_60m_ba (symbol, bucket, open, high, low, close, volume, adj_offset)\n'
            "    SELECT symbol, now() - interval '2 hours', 100, 101, 99, 100, 10, 0\n"
            "    FROM l3_ref.v_tradable_scope WHERE symbol ~ '^[A-Za-z]+888$' ON CONFLICT DO NOTHING\n"],
  'dirty': ['DELETE FROM l2_adj.bar_60m_ba'],
  'empty': ['DELETE FROM l1_mkt.bar_60m'],
  'expect_empty_false': True,
  'note': 'BA 与 L1 同交易日',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'ML-XGB-SHADOW-LOGGED',
  'clean': ['INSERT INTO ops.model_shadow_pred (as_of_date, target_date, symbol, model, p_up, pred_dir, '
            "caliber) VALUES (CURRENT_DATE, CURRENT_DATE + 1, 'RB888', 'xgb_pool', 0.55, 'up', 'test')"],
  'dirty': ['UPDATE ops.model_shadow_pred SET as_of_date = CURRENT_DATE - 30'],
  'empty': ['DELETE FROM ops.model_shadow_pred'],
  'expect_empty_false': False,
  'note': '影子预测停更',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'DATA-DAILY-DERIVED-FRESH',
  'clean': ['INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('daily_derived_reconcile', 'daily_derived_reconcile', 'smoke', 'apscheduler', '35 20 * "
            "* *', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            'INSERT INTO ops.scheduled_task (task_id, name, purpose, executor, schedule, enabled, target) '
            "VALUES ('infer_main_contract_daily', 'infer_main_contract_daily', 'smoke', 'apscheduler', '30 "
            "18 * * *', true, 'scripts/ops/x.py') ON CONFLICT (task_id) DO NOTHING",
            "INSERT INTO l0_raw.spot_basis (report_date, exchange, symbol) SELECT trade_date, 'SHFE', 'RB' "
            '|| g.n FROM (SELECT trade_date FROM (SELECT DISTINCT trade_date FROM public.futures_rule WHERE '
            'trade_date <= CURRENT_DATE ORDER BY 1 DESC LIMIT 3) d) d CROSS JOIN generate_series(1, 40) g(n) '
            'ON CONFLICT DO NOTHING',
            'INSERT INTO l3_ref.main_contract_map (trade_date, exchange, product, main_symbol, underlying) '
            "SELECT trade_date, 'SHFE', 'P' || g.n, 'RB2505', 'RB2505' FROM (SELECT trade_date FROM (SELECT "
            'DISTINCT trade_date FROM public.futures_rule WHERE trade_date <= CURRENT_DATE ORDER BY 1 DESC '
            'LIMIT 3) d) d CROSS JOIN generate_series(1, 40) g(n) ON CONFLICT DO NOTHING',
            'INSERT INTO l3_ref.dim_main_contract_inferred (variety_code, trade_date, inferred_symbol) '
            "SELECT 'V' || g.n, trade_date, 'RB2505' FROM (SELECT trade_date FROM (SELECT DISTINCT "
            'trade_date FROM public.futures_rule WHERE trade_date <= CURRENT_DATE ORDER BY 1 DESC LIMIT 3) '
            'd) d CROSS JOIN generate_series(1, 40) g(n) ON CONFLICT DO NOTHING'],
  'dirty': ['DELETE FROM l0_raw.spot_basis'],
  'empty': ['DELETE FROM l0_raw.spot_basis'],
  'expect_empty_false': True,
  'note': '日频派生链新鲜',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'OPS-FACTOR-MPR-COVERAGE',
  'clean': ['INSERT INTO l2_adj.factor_registry (factor_id, name, category, data_sources, horizon, version, '
            "enabled) VALUES ('member_net_z', 'member_net_z', 'sentiment', ARRAY['x'], '5d', '1.0', true), "
            "('member_net_ts_z', 'member_net_ts_z', 'sentiment', ARRAY['x'], '5d', '1.1', true), "
            "('member_ls_z', 'member_ls_z', 'sentiment', ARRAY['x'], '5d', '1.0', true), ('member_trend_z', "
            "'member_trend_z', 'sentiment', ARRAY['x'], '5d', '1.0', true), ('vol_concentration_z', "
            "'vol_concentration_z', 'sentiment', ARRAY['x'], '5d', '1.0', true) ON CONFLICT (factor_id) DO "
            'NOTHING',
            'INSERT INTO l1_mkt.member_position_rank_summary (report_date, symbol, version) SELECT '
            "trade_date, 'RB' || g.n || '888', 'v1' FROM (SELECT DISTINCT trade_date FROM "
            'public.futures_rule WHERE trade_date < CURRENT_DATE AND trade_date >= CURRENT_DATE - 14 ORDER '
            'BY trade_date DESC LIMIT 7) d CROSS JOIN generate_series(1, 40) g(n)',
            'INSERT INTO l2_adj.factor_value (factor_id, trade_date, symbol, available_at, version) SELECT '
            "f.factor_id, d.trade_date, 'RB' || g.n || '888', d.trade_date, 'v1' FROM (SELECT DISTINCT "
            'trade_date FROM public.futures_rule WHERE trade_date < CURRENT_DATE AND trade_date >= '
            "CURRENT_DATE - 14 ORDER BY trade_date DESC LIMIT 7) d CROSS JOIN (VALUES ('member_net_z'), "
            "('member_net_ts_z'), ('member_ls_z'), ('member_trend_z'), ('vol_concentration_z')) f(factor_id) "
            'CROSS JOIN generate_series(1, 40) g(n)'],
  'dirty': ['DELETE FROM l2_adj.factor_value WHERE trade_date = (SELECT max(trade_date) FROM '
            'l2_adj.factor_value)'],
  'empty': ['DELETE FROM l1_mkt.member_position_rank_summary'],
  'expect_empty_false': True,
  'note': '会员因子逐日覆盖',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None},
 {'key': 'FACTOR-Z-TS-DISTINCT',
  'clean': ['INSERT INTO l2_adj.factor_registry (factor_id, name, category, data_sources, horizon, version, '
            "enabled) VALUES ('member_net_z', 'a', 'sentiment', ARRAY['x'], '5d', '1.0', true), "
            "('member_net_ts_z', 'b', 'sentiment', ARRAY['x'], '5d', '1.1', true) ON CONFLICT (factor_id) DO "
            'UPDATE SET version = EXCLUDED.version',
            'INSERT INTO l2_adj.factor_value (factor_id, trade_date, symbol, z_value, available_at, version) '
            "VALUES ('member_net_ts_z', CURRENT_DATE - 1, 'RB888', 1.8, CURRENT_DATE - 1, 'v1'), "
            "('member_net_ts_z', CURRENT_DATE - 2, 'RB888', -1.5, CURRENT_DATE - 2, 'v1'), "
            "('member_net_ts_z', CURRENT_DATE - 1, 'CU888', 1.6, CURRENT_DATE - 1, 'v1')"],
  'dirty': ["UPDATE l2_adj.factor_registry SET version = '0.9' WHERE factor_id = 'member_net_ts_z'"],
  'empty': ["DELETE FROM l2_adj.factor_value WHERE factor_id = 'member_net_ts_z'"],
  'expect_empty_false': True,
  'note': '时序 z 注册与分布',
  'wl': None,
  'dirty_wl': None,
  'empty_wl': None}]
