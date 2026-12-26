"""九期复核探针 6：trade_calendar 结构 + 是否能解释 331。"""
import sys

sys.path.insert(0, "/app")
from sqlalchemy import create_engine, text

from app.core.config import get_settings

engine = create_engine(get_settings().db_url)


def q(sql, **kw):
    with engine.connect() as c:
        return c.execute(text(sql), kw).all()


cols = q("""SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema='l3_ref' AND table_name='trade_calendar' ORDER BY ordinal_position""")
print("cols:", cols)
print("rows:", q("SELECT count(*) FROM l3_ref.trade_calendar")[0][0])
for r in q("SELECT * FROM l3_ref.trade_calendar LIMIT 3"):
    print("  sample:", r)
