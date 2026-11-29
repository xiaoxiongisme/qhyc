-- CL-20261129-16 · 修正：08:45 / 14:45 两个作业的 DB cron 星期位
--
-- 095 首次落地时写成 ``45 8 * * 1-5``（照抄标准 crontab 直觉），但
-- ``ops.scheduled_task.schedule`` 是被 ``CronTrigger.from_crontab`` 消费的，
-- 而在 apscheduler 里 **0=周一 … 6=周日**，于是 ``1-5`` 实际是**周二~周六**：
-- 每个周一既不出盘前清单也不出收盘小结，且没有任何报错。
--
-- 这不是猜测：``_c_weekly_dow`` 在 2026-11-29 22:0x 的守卫运行里直接判
-- 「five_min_s2_brief=45 8 * * 1-5 实得星期[1,2,3,4,5] 期望[0,1,2,3,4](mon-fri)」
-- 并阻断。同类历史事故：``inventory_weekly=0 17 * * 1-5`` 让每个周一断供
-- （CL-20261109-21），故现有工作日作业一律写 ``0-4``。
--
-- 代码侧 ``CronTrigger(day_of_week="mon-fri", ...)`` 语义正确，无需改动；
-- 本迁移只修字典值（频率单一真相），resync/重启后生效。
BEGIN;

UPDATE ops.scheduled_task
SET schedule = '45 8 * * 0-4',
    schedule_desc = '工作日 08:45（开盘前 15 分钟；0-4 = 周一~周五）',
    updated_at = now()
WHERE task_id = 'five_min_s2_brief';

UPDATE ops.scheduled_task
SET schedule = '45 14 * * 0-4',
    schedule_desc = '工作日 14:45（收盘前 15 分钟；0-4 = 周一~周五）',
    updated_at = now()
WHERE task_id = 'five_min_s2_eod';

COMMIT;
