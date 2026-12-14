-- CL-20261214-11: 跨年交易日历覆盖（2027 官方节假日 + 覆盖边界）。
--
-- 实证（2026-12-14 22:2x）：
--   futures_rule max(trade_date)=2026-12-15，seeded_through=2026-12-15；
--   akshare futures_rule(date=) 对 2026-12-16 及以后**一律** ValueError: No tables found
--   → 「无行且 > seeded_through」对任何未来日期恒成立；
--   is_trading_day(2027-01-01)=True（元旦·周五，休市）、2027-02-05 亦 True。
-- 后果：节假日仍会跑 S2 盘前计划/复盘/扫描并推送无行情的计划。
--
-- 处置：显式登记法定节假日（来源=国务院办公厅 国办发明电〔2026〕10号，2026-11-05 发布），
-- 并把 2027 交易日（工作日 − 法定节假日）派生进独立日历，覆盖边界记到 2027-12-31。
-- 期货日盘休市与交易所节假日一致；调休上班日均为周末，本就无期货交易，故无需登记。
BEGIN;

CREATE TABLE IF NOT EXISTS l3_ref.calendar_holiday (
    holiday_date date        PRIMARY KEY,
    name         text        NOT NULL,
    source       text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE l3_ref.calendar_holiday IS
  '期货日盘休市的法定节假日（只登记落在工作日、真实影响交易的假日；周末不登记）。'
  '用途：app/data/trade_calendar.is_futures_trading_day 在 calendar_through 覆盖区内做'
  '显式排除，替代「无行就猜周一~周五」。来源=国务院办公厅年度节假日安排。CL-20261214-11';

COMMENT ON COLUMN l3_ref.calendar_holiday.source IS
  '来源文号/出处，例如 国办发明电〔2026〕10号（2027年节假日安排）';

INSERT INTO l3_ref.calendar_holiday(holiday_date, name, source) VALUES
    ('2027-01-01', '元旦',   '国办发明电〔2026〕10号'),
    ('2027-02-05', '春节',   '国办发明电〔2026〕10号'),
    ('2027-02-08', '春节',   '国办发明电〔2026〕10号'),
    ('2027-02-09', '春节',   '国办发明电〔2026〕10号'),
    ('2027-02-10', '春节',   '国办发明电〔2026〕10号'),
    ('2027-02-11', '春节',   '国办发明电〔2026〕10号'),
    ('2027-02-12', '春节',   '国办发明电〔2026〕10号'),
    ('2027-04-05', '清明节', '国办发明电〔2026〕10号'),
    ('2027-05-03', '劳动节', '国办发明电〔2026〕10号'),
    ('2027-05-04', '劳动节', '国办发明电〔2026〕10号'),
    ('2027-05-05', '劳动节', '国办发明电〔2026〕10号'),
    ('2027-06-09', '端午节', '国办发明电〔2026〕10号'),
    ('2027-09-15', '中秋节', '国办发明电〔2026〕10号'),
    ('2027-10-01', '国庆节', '国办发明电〔2026〕10号'),
    ('2027-10-04', '国庆节', '国办发明电〔2026〕10号'),
    ('2027-10-05', '国庆节', '国办发明电〔2026〕10号'),
    ('2027-10-06', '国庆节', '国办发明电〔2026〕10号'),
    ('2027-10-07', '国庆节', '国办发明电〔2026〕10号')
ON CONFLICT (holiday_date) DO NOTHING;

-- 2027 交易日 = 工作日 − 法定节假日（source 可区分于 sina 源，便于回溯口径）
INSERT INTO l3_ref.trade_date_calendar(trade_date, source)
SELECT d::date, 'gov_holiday_2027'
FROM generate_series('2027-01-01'::date, '2027-12-31'::date, interval '1 day') AS d
WHERE extract(isodow FROM d) < 6
  AND NOT EXISTS (
      SELECT 1 FROM l3_ref.calendar_holiday h WHERE h.holiday_date = d::date)
ON CONFLICT (trade_date) DO NOTHING;

-- 覆盖边界：calendar_through 语义见 app/data/trade_calendar.py 模块注释
INSERT INTO cfg_calendar_seed_meta(key, value) VALUES
    ('calendar_through', '2027-12-31'),
    ('sina_synced_on', to_char(now() AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD'))
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();

COMMIT;
