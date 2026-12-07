from unittest.mock import MagicMock, patch

import click
import pytest

from src.commands import refresh_enviroment_command as cmd


@pytest.fixture
def env_manager():
    values = {'DOMAIN': 'example.com', 'DEV': '0', 'MASTER_DB_PASSWORD': 'master', 'PRE_DB_PASSWORD': 'pre'}
    manager = MagicMock()
    manager.read_value.side_effect = lambda key, default=None: values.get(key, default)
    return manager


class TestEnviromentDomain:
    def test_pre(self, env_manager):
        assert cmd.get_enviroment_domain('pre', env_manager) == 'pre.example.com'

    def test_dev_env(self, env_manager):
        assert cmd.get_enviroment_domain('odoo_dev_pr12', env_manager) == 'pr12.example.com'


class TestEscapeDb:
    @patch.object(cmd, 'DatabaseManager')
    def test_escapes_the_enviroment_database(self, database_manager_cls, env_manager):
        database = database_manager_cls.return_value
        database.table_exists.return_value = True
        database.column_exists.return_value = True

        cmd.escape_db('pre', env_manager)

        # Regression: the statements were executed in the "postgres" maintenance database before
        database_manager_cls.assert_called_once_with('pre', 'postgres', 'master')
        statements = [c.args[0] for c in database._run_sql_command.call_args_list]
        assert 'DELETE FROM ir_mail_server;' in statements
        assert 'UPDATE ir_cron SET active = FALSE;' in statements
        assert any("payment_provider SET state = 'test'" in s for s in statements)
        assert any('delivery_carrier SET prod_environment = FALSE' in s for s in statements)
        assert any("queue_job SET state = 'cancelled'" in s for s in statements)
        assert any("'https://pre.example.com' WHERE key = 'web.base.url'" in s for s in statements)

    @patch.object(cmd, 'DatabaseManager')
    def test_skips_missing_tables_and_columns(self, database_manager_cls, env_manager):
        database = database_manager_cls.return_value
        database.table_exists.side_effect = lambda table: table not in ('queue_job', 'payment_acquirer')
        database.column_exists.side_effect = lambda table, column: table != 'delivery_carrier'

        cmd.escape_db('pre', env_manager)

        statements = ' '.join(c.args[0] for c in database._run_sql_command.call_args_list)
        assert 'queue_job' not in statements
        assert 'payment_acquirer' not in statements
        assert 'delivery_carrier' not in statements
        assert 'payment_provider' in statements

    def test_refuses_live(self, env_manager):
        with pytest.raises(SystemExit):
            cmd.escape_db('live', env_manager)


class TestVerifyRestore:
    def test_ok_with_harmless_errors(self):
        enviroment = MagicMock(table_count=MagicMock(return_value=10), restore_errors='pg_stat_statements')
        live = MagicMock(table_count=MagicMock(return_value=10))
        cmd.verify_restore(enviroment, live)

    def test_incomplete(self):
        enviroment = MagicMock(table_count=MagicMock(return_value=3), restore_errors='disk full')
        enviroment.name = 'pre'
        live = MagicMock(table_count=MagicMock(return_value=10))
        with pytest.raises(click.ClickException):
            cmd.verify_restore(enviroment, live)


class TestRefreshEnviroment:
    def _run(self, env_manager, compose_manager, **kwargs):
        with patch('src.decorators.get_service_health', return_value='healthy'):
            cmd.refresh_enviroment('pre', compose_manager, env_manager, **kwargs)

    @patch.object(cmd, 'copy_filestore')
    @patch.object(cmd, 'run_custom_sql')
    @patch.object(cmd, 'escape_db')
    @patch.object(cmd, 'verify_restore')
    @patch.object(cmd, 'remove_file_in_container')
    @patch.object(cmd, 'DatabaseManager')
    def test_order(self, database_manager_cls, remove_file, verify, escape, custom_sql, filestore, env_manager):
        calls = MagicMock()
        compose_manager = MagicMock(initiated=True)
        database_manager_cls.return_value.dump_db.side_effect = lambda path: (calls.dump(), '/tmp/live.dump')[1]
        compose_manager.stop.side_effect = lambda services: calls.stop()
        database_manager_cls.return_value.drop_db.side_effect = lambda: calls.drop()
        database_manager_cls.from_dump.side_effect = lambda *args: (calls.restore(), MagicMock(restore_errors=''))[1]
        escape.side_effect = lambda *args, **kwargs: calls.escape()
        filestore.side_effect = lambda *args: calls.filestore()
        compose_manager.start.side_effect = lambda services: calls.start()

        with patch('src.commands.refresh_enviroment_command.click.get_current_context',
                   return_value=MagicMock(obj={'compose_manager': compose_manager})):
            self._run(env_manager, compose_manager)

        assert [c[0] for c in calls.method_calls] == ['dump', 'stop', 'drop', 'restore', 'escape', 'filestore',
                                                      'start']
        remove_file.assert_called_once_with('db', '/tmp/live.dump')

    @patch.object(cmd, 'copy_filestore')
    @patch.object(cmd, 'escape_db')
    @patch.object(cmd, 'remove_file_in_container')
    @patch.object(cmd, 'DatabaseManager')
    def test_failed_restore_removes_dump_and_keeps_env_stopped(self, database_manager_cls, remove_file, escape,
                                                               filestore, env_manager):
        compose_manager = MagicMock(initiated=True)
        database_manager_cls.return_value.dump_db.return_value = '/tmp/live.dump'
        database_manager_cls.return_value.table_count.side_effect = [3, 10]

        with patch('src.commands.refresh_enviroment_command.click.get_current_context',
                   return_value=MagicMock(obj={'compose_manager': compose_manager})):
            with pytest.raises(click.ClickException):
                self._run(env_manager, compose_manager)

        remove_file.assert_called_once_with('db', '/tmp/live.dump')
        escape.assert_not_called()
        filestore.assert_not_called()
        compose_manager.start.assert_not_called()
        compose_manager.up.assert_not_called()
