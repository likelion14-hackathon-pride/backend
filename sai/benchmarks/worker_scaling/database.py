import os


BENCH_SUFFIX = '_bench'
DEFAULT_DATABASE = 'sai_bench'


class BenchDatabaseError(RuntimeError):
    pass


# 하니스는 실행마다 모든 테이블을 비운다. 이름이 _bench 로 끝나지 않는 DB에서는 절대 돌지 않게 막는다.
def check_bench_name(name):
    if not name or not str(name).endswith(BENCH_SUFFIX):
        raise BenchDatabaseError(
            f'벤치마크 DB 이름은 {BENCH_SUFFIX} 로 끝나야 합니다: {name!r}'
        )

    return name


# settings 가 DB_NAME 을 환경변수에서 먼저 읽으므로, django.setup 전에 덮어쓰면 운영·개발 DB 설정을 건드리지 않는다.
# Worker 하위 프로세스도 같은 환경변수를 물려받는다.
def use_bench_database(name):
    os.environ['DB_NAME'] = check_bench_name(name)
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

    import django

    django.setup()

    from django.conf import settings

    check_bench_name(settings.DATABASES['default']['NAME'])


def ensure_database():
    import psycopg
    from django.conf import settings
    from psycopg import sql

    database = settings.DATABASES['default']
    name = check_bench_name(database['NAME'])
    with psycopg.connect(
        dbname='postgres',
        user=database['USER'],
        password=database['PASSWORD'],
        host=database['HOST'],
        port=database['PORT'],
        autocommit=True,
    ) as connection:
        exists = connection.execute(
            'SELECT 1 FROM pg_database WHERE datname = %s', [name]
        ).fetchone()
        if exists is None:
            connection.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))

    return exists is None


def migrate():
    from django.core.management import call_command

    call_command('migrate', interactive=False, verbosity=0)


def reset_data():
    from django.core.management import call_command
    from django.db import connection

    check_bench_name(connection.settings_dict['NAME'])
    # flush 는 시퀀스도 초기화한다. 실행마다 Job id 가 1부터 시작해 claim 순서가 같아진다.
    call_command('flush', interactive=False, verbosity=0)


def server_version():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute('SHOW server_version')
        return cursor.fetchone()[0]


def database_stats():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT xact_commit, xact_rollback, deadlocks '
            'FROM pg_stat_database WHERE datname = current_database()'
        )
        commits, rollbacks, deadlocks = cursor.fetchone()

    return {'commits': commits, 'rollbacks': rollbacks, 'deadlocks': deadlocks}


def lock_wait_sample():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FILTER (WHERE wait_event_type = 'Lock'), "
            "count(*) FILTER (WHERE state = 'active') "
            'FROM pg_stat_activity '
            'WHERE datname = current_database() AND pid <> pg_backend_pid()'
        )
        waiting, active = cursor.fetchone()

    return waiting, active
