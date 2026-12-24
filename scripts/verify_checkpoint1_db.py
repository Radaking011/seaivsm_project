from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

env_test = dotenv_values('.env.test')
print('=== 1. Test app user connection to seaivsm_test ===')
test_url = URL.create(
    drivername='postgresql+psycopg',
    username=env_test['TEST_DB_USER'],
    password=env_test['TEST_DB_PASSWORD'],
    host=env_test['TEST_DB_HOST'],
    port=int(env_test['TEST_DB_PORT']),
    database=env_test['TEST_DB_NAME'],
)
test_engine = create_engine(test_url)
with test_engine.connect() as conn:
    info = conn.execute(text("SELECT current_user, session_user, current_database(), current_setting('is_superuser');")).fetchone()
    print('  Connected as:', info[0], '| session:', info[1], '| DB:', info[2], '| superuser:', info[3])
    # check privileges
    for tbl in ['event_classifications', 'classification_history', 'production_orders']:
        privs = {act: conn.execute(text(f"SELECT has_table_privilege('{env_test['TEST_DB_USER']}', '{tbl}', '{act}');")).scalar() for act in ['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']}
        print(f'  Privileges on {tbl}: {privs}')
test_engine.dispose()

print('\n=== 2. Check production role seaivsm_app_user untouched ===')
maint_url = URL.create(
    drivername='postgresql+psycopg',
    username=env_test['TEST_DB_ADMIN_USER'],
    password=env_test['TEST_DB_ADMIN_PASSWORD'],
    host=env_test['TEST_DB_HOST'],
    port=int(env_test['TEST_DB_PORT']),
    database='postgres',
)
maint_engine = create_engine(maint_url)
with maint_engine.connect() as conn:
    roles = conn.execute(text("SELECT rolname, rolsuper, rolcanlogin FROM pg_roles WHERE rolname IN ('seaivsm_app_user', 'seaivsm_test_app_user');")).fetchall()
    for r in roles:
        print(f'  Role: {r[0]} | Superuser: {r[1]} | CanLogin: {r[2]}')
maint_engine.dispose()
