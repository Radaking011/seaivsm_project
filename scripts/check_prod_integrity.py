import sys
import os
sys.path.insert(0, os.getcwd())

from src.database import get_admin_database_engine
from sqlalchemy import text

engine = get_admin_database_engine()
with engine.connect() as conn:
    print('=== PRODUCTION DB (seaivsm_db) INTEGRITY CHECK ===')
    print('DB name:', conn.execute(text('SELECT current_database();')).scalar())
    print('production_orders count:', conn.execute(text('SELECT count(*) FROM production_orders;')).scalar())
    print('production_events count:', conn.execute(text('SELECT count(*) FROM production_events;')).scalar())
    print('event_classifications count:', conn.execute(text('SELECT count(*) FROM event_classifications;')).scalar())
    print('classification_history count:', conn.execute(text('SELECT count(*) FROM classification_history;')).scalar())
    print('seaivsm_app_user canlogin:', conn.execute(text("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'seaivsm_app_user';")).scalar())
engine.dispose()
