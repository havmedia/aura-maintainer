import subprocess
import uuid

import psycopg

from src.errors import OperationOnDatabaseDeniedException, DatabaseAlreadyExistsException

DB_PORT = 5432

try:
    from typing import Self
except ImportError: # pragma: no cover
    from typing import TypeVar
    Self = TypeVar("Self")


class DatabaseManager:
    def __init__(self, name: str, user: str, password: str, port: str = DB_PORT):
        self.name = name
        self.exists = self.db_exists(self.name)
        self.user = user
        self.password = password
        self.port = port

    def _connect(self):
        return psycopg.connect(
            f"host=127.0.0.1 port={self.port} dbname={self.name} user={self.user} password={self.password}")

    def _run_sql_command(self, sql: str, autocommit: bool = False):
        with self._connect() as conn:
            conn.autocommit = autocommit
            cursor = conn.execute(sql.encode())
            conn.commit()
        return cursor

    def dump_db(self, destination_path: str) -> str:
        path = f'{destination_path}/{self.name}_{uuid.uuid4()}.dump'

        result = subprocess.run(
            ['docker', 'compose', 'exec', '-T', 'db', 'sh', '-c', f'pg_dump -U postgres -Fc {self.name} > {path}'],
            capture_output=True, text=True)

        result.check_returncode()

        return path

    def drop_db(self) -> bool:
        if self.name == 'live':
            raise OperationOnDatabaseDeniedException('Cannot drop live database')
        result = subprocess.run(
            # --force terminates open connections (e.g. a postgres exporter), otherwise dropdb fails
            ['docker', 'compose', 'exec', '-T', 'db', 'sh', '-c', f'dropdb --if-exists --force -U postgres {self.name}'],
            capture_output=True, text=True)

        result.check_returncode()

        self.exists = False

        return True

    def create(self) -> bool:
        if self.exists or self.db_exists(self.name):
            raise DatabaseAlreadyExistsException('Database already exists')

        self.create_db(self.name, self.user)

        self.exists = True

        return True

    @classmethod
    def from_dump(cls, name: str, user: str, password: str, path: str, jobs: int = 1) -> Self:
        """Create the database `name` and restore the custom-format dump at `path` (inside the db container).

        pg_restore exits with 1 as soon as a single statement fails, which also happens for harmless things like
        extensions that only a superuser may create (e.g. pg_stat_statements). Therefore a non-zero exit code does
        not raise here; the stderr output is kept in `restore_errors` and the caller has to verify the result
        (see `table_count`)."""
        if cls.db_exists(name):
            raise DatabaseAlreadyExistsException('Database already exists')

        cls.create_db(name, user)
        result = subprocess.run(['docker', 'compose', 'exec', '-T', 'db', 'sh', '-c',
                                 f'pg_restore --jobs={int(jobs)} --no-acl --no-owner -d {name} -U {user} {path}'],
                                capture_output=True, text=True)

        instance = cls(name, user, password)
        instance.restore_errors = result.stderr if result.returncode != 0 else ''
        return instance

    @staticmethod
    def db_exists(name: str) -> bool:
        # Check if database exists but also check for other errors
        result = subprocess.run(
            ['docker', 'compose', 'exec', 'db', 'sh', '-c', f'psql -lqt | cut -d \| -f 1 | grep -qw {name}'],
            capture_output=True, text=True)

        return result.returncode == 0

    @staticmethod
    def create_db(name: str, user: str) -> bool:
        result = subprocess.run(['docker', 'compose', 'exec', 'db', 'sh', '-c', f'createdb -U {user} {name}'],
                                capture_output=True, text=True)

        result.check_returncode()

        return True

    def table_count(self) -> int:
        """Number of tables in the public schema. Used to verify a restore.

        Views are not counted: views of extensions a non-superuser can not create (pg_stat_statements) are missing
        after every restore."""
        cursor = self._run_sql_command(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'",
            True)
        return cursor.fetchone()[0]

    def table_exists(self, table: str) -> bool:
        cursor = self._run_sql_command(
            f"SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            f"WHERE table_schema = 'public' AND table_name = '{table}')", True)
        return cursor.fetchone()[0]

    def column_exists(self, table: str, column: str) -> bool:
        cursor = self._run_sql_command(
            f"SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            f"WHERE table_schema = 'public' AND table_name = '{table}' AND column_name = '{column}')", True)
        return cursor.fetchone()[0]

    def run_sql_file(self, file_path: str) -> str:
        """Run a SQL file from the host against this database (psql, stops at the first error)."""
        with open(file_path, 'rb') as sql_file:
            result = subprocess.run(['docker', 'compose', 'exec', '-T', 'db', 'psql', '-U', 'postgres', '-d', self.name,
                                     '-v', 'ON_ERROR_STOP=1', '-f', '-'],
                                    stdin=sql_file, capture_output=True)
        if result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
        return result.stdout.decode()

    def add_user(self, name: str, password: str):
        self._run_sql_command(f"""CREATE ROLE {name} LOGIN CREATEDB PASSWORD \'{password}\'""", True)

    def remove_user(self, name: str):
        self._run_sql_command(f"""DROP ROLE IF EXISTS {name}""", True)
