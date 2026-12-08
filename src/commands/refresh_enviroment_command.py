import datetime
import os
import subprocess
import uuid

import click

from src.ComposeManager import ComposeManager
from src.DatabaseManager import DatabaseManager
from src.EnvManager import EnvManager
from src.constants import DB_USER
from src.decorators import require_initiated, require_database, prevent_on_enviroment
from src.helper import remove_file_in_container

LIVE = 'live'
BACKUP_FOLDER = 'backups'


@click.command('refresh-enviroment')
@click.argument('enviroment')
@click.option('--sync-src', is_flag=True,
              help='Replace volumes/<env>/src with volumes/live/src (a tgz backup is created first). '
                   'Use this when the environment code is behind live, otherwise the live database may not fit the '
                   'code of the environment.')
@click.option('--jobs', default=4, show_default=True, type=int, help='Parallel jobs for pg_restore.')
@click.pass_context
def refresh_enviroment_cli(ctx, enviroment, sync_src, jobs):
    refresh_enviroment(enviroment, ctx.obj['compose_manager'], ctx.obj['env_manager'], sync_src=sync_src, jobs=jobs)


def get_enviroment_domain(enviroment: str, env_manager: EnvManager) -> str:
    domain = env_manager.read_value('DOMAIN')
    if enviroment.startswith('odoo_dev_'):
        return f"{enviroment.removeprefix('odoo_dev_')}.{domain}"
    return f'{enviroment}.{domain}'


def escape_db(name: str, env_manager: EnvManager) -> bool:
    """Neutralize a copy of the live database so it can not interact with the outside world as if it were live.

    Every statement is only executed if the table/column exists, so this works for all odoo versions and module sets.
    Project specific statements (e.g. API keys of custom integrations, website domains) belong into
    `refresh_<enviroment>.sql` next to the docker-compose.yml, see `run_custom_sql`."""
    if name.lower() == LIVE:
        click.echo("Cannot escape the live database manually.", err=True)
        exit(1)

    is_dev = env_manager.read_value('DEV', '0') == '1'
    base_url = f"{'http' if is_dev else 'https'}://{get_enviroment_domain(name, env_manager)}"

    # (table, column or None, statement)
    escape_statements = [
        # No mails in or out
        ('fetchmail_server', None, 'DELETE FROM fetchmail_server;'),
        ('ir_mail_server', None, 'DELETE FROM ir_mail_server;'),
        # No scheduled actions
        ('ir_cron', None, 'UPDATE ir_cron SET active = FALSE;'),
        # No queued background jobs from live (e.g. exports to external APIs)
        ('queue_job', None, "UPDATE queue_job SET state = 'cancelled' "
                            "WHERE state NOT IN ('done', 'failed', 'cancelled');"),
        # Payment providers only in test mode (Odoo >= 16, before: payment_acquirer). Manual providers (wire
        # transfer) stay as they are.
        ('payment_provider', 'state', "UPDATE payment_provider SET state = 'test' "
                                      "WHERE state = 'enabled' AND code NOT IN ('custom', 'none');"),
        ('payment_acquirer', 'state', "UPDATE payment_acquirer SET state = 'test' "
                                      "WHERE state = 'enabled' AND provider NOT IN ('transfer', 'manual');"),
        # Shipping connectors (DHL, DPD, ...) must not create real labels
        ('delivery_carrier', 'prod_environment', 'UPDATE delivery_carrier SET prod_environment = FALSE '
                                                 'WHERE prod_environment;'),
        # New identity + own URL
        ('ir_config_parameter', None, f"UPDATE ir_config_parameter SET value = '{uuid.uuid4()}' "
                                      f"WHERE key = 'database.uuid';"),
        ('ir_config_parameter', None, f"UPDATE ir_config_parameter SET value = '{base_url}' "
                                      f"WHERE key = 'web.base.url';"),
        # Odoo >= 16 shows a "neutralized database" banner with this
        ('ir_config_parameter', None, "INSERT INTO ir_config_parameter (key, value, create_date, write_date) "
                                      "SELECT 'database.is_neutralized', 'true', now(), now() WHERE NOT EXISTS "
                                      "(SELECT 1 FROM ir_config_parameter WHERE key = 'database.is_neutralized');"),
    ]

    database_manager = DatabaseManager(name, DB_USER, env_manager.read_value('MASTER_DB_PASSWORD'))

    try:
        for table, column, escape_statement in escape_statements:
            if not database_manager.table_exists(table):
                click.echo(f"  Table {table} does not exist. Skipping...")
                continue
            if column and not database_manager.column_exists(table, column):
                click.echo(f"  Column {table}.{column} does not exist. Skipping...")
                continue
            database_manager._run_sql_command(escape_statement, True)
        return True
    except Exception as e:
        click.echo(f"Failed to escape database {name}: {e}", err=True)
        raise


def run_custom_sql(name: str, env_manager: EnvManager) -> bool:
    path = f'refresh_{name}.sql'
    if not os.path.exists(path):
        click.echo(f"  No {path} found. Skipping...")
        return False
    database_manager = DatabaseManager(name, DB_USER, env_manager.read_value('MASTER_DB_PASSWORD'))
    output = database_manager.run_sql_file(path)
    click.echo(output)
    return True


def verify_restore(enviroment_database: DatabaseManager, live_database: DatabaseManager):
    live_tables = live_database.table_count()
    enviroment_tables = enviroment_database.table_count()
    if live_tables != enviroment_tables:
        raise click.ClickException(
            f'Restore incomplete: live has {live_tables} tables, {enviroment_database.name} has {enviroment_tables}. '
            f'pg_restore output:\n{enviroment_database.restore_errors}')
    click.echo(f"  {enviroment_tables} tables restored.")
    if enviroment_database.restore_errors:
        click.echo("  pg_restore reported errors (usually harmless, e.g. extensions that need a superuser):")
        click.echo(enviroment_database.restore_errors)


def sync_src_from_live(enviroment: str):
    source = f'volumes/{LIVE}/src/'
    target = f'volumes/{enviroment}/src/'
    if not os.path.isdir(source) or not os.path.isdir(target):
        raise click.ClickException(f'{source} or {target} does not exist. Are the modules mounted?')
    os.makedirs(BACKUP_FOLDER, exist_ok=True)
    backup = f'{BACKUP_FOLDER}/{enviroment}_src_{datetime.datetime.now():%Y%m%d-%H%M%S}.tgz'
    click.echo(f"  Backup of {target} to {backup}")
    subprocess.run(['tar', '--exclude=__pycache__', '-czf', backup, '-C', f'volumes/{enviroment}', 'src'], check=True)
    subprocess.run(['rsync', '-a', '--delete', '--delete-excluded', '--exclude=/.claude', '--exclude=__pycache__',
                    source, target], check=True)


def copy_filestore(enviroment: str):
    live_folder_path = f'volumes/{LIVE}/filestore/{LIVE}'
    # The filestore folder is named after the database, which is named after the enviroment
    enviroment_folder_path = f'volumes/{enviroment}/filestore/{enviroment}'
    os.makedirs(os.path.dirname(enviroment_folder_path), exist_ok=True)
    subprocess.run(['rm', '-rf', enviroment_folder_path], check=True)
    subprocess.run(['cp', '-a', live_folder_path, enviroment_folder_path], check=True)


@require_initiated
@require_database
@prevent_on_enviroment(LIVE)
def refresh_enviroment(enviroment, compose_manager: ComposeManager, env_manager: EnvManager, sync_src=False,
                       jobs=4):
    db_password = env_manager.read_value('MASTER_DB_PASSWORD')

    if enviroment != 'pre':
        # Check if the environment exists
        if enviroment not in compose_manager.services.keys() or not enviroment.startswith('odoo'):
            click.echo(f"The environment {enviroment} does not exist or isn't an odoo env.", err=True)
            exit(1)
    click.echo(f"Refreshing {enviroment} environment")

    live_database = DatabaseManager(LIVE, 'postgres', db_password)

    # Dump first: the environment keeps running and its database stays untouched if the dump fails
    click.echo("* Dump live database (this takes a while)")
    path = live_database.dump_db('/tmp')
    try:
        click.echo("* Stopping environment")
        compose_manager.stop([enviroment])

        if sync_src:
            click.echo("* Sync source code from live")
            sync_src_from_live(enviroment)

        click.echo("* Removing old database")
        DatabaseManager(enviroment, 'postgres', db_password).drop_db()

        click.echo('* Restore dump (this takes a while)')
        enviroment_db_password = env_manager.read_value(f'{enviroment}_DB_PASSWORD'.upper())
        enviroment_database = DatabaseManager.from_dump(enviroment, enviroment, enviroment_db_password, path, jobs)
    finally:
        click.echo('* Remove dump')
        remove_file_in_container('db', path)

    click.echo('* Verify restore')
    verify_restore(_as_superuser(enviroment_database, db_password), live_database)

    # Escape before anything else, the environment must never run with live settings
    click.echo('* Escape new DB')
    escape_db(enviroment, env_manager=env_manager)
    click.echo('* Run project specific SQL')
    run_custom_sql(enviroment, env_manager=env_manager)

    click.echo('* Copy Filestore')
    copy_filestore(enviroment)

    click.echo("* Starting environment")
    compose_manager.start([enviroment])
    click.echo(f"Refreshed {enviroment}.")


def _as_superuser(database: DatabaseManager, db_password: str) -> DatabaseManager:
    """from_dump returns a manager with the credentials of the environment user. Queries are run as postgres."""
    superuser_database = DatabaseManager(database.name, 'postgres', db_password)
    superuser_database.restore_errors = database.restore_errors
    return superuser_database
