"""PostgreSQL connection pool (psycopg 3). Rows are returned as dicts."""

from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from .config import settings

pool: ConnectionPool[Connection[DictRow]] = ConnectionPool(
    settings.database_url,
    connection_class=Connection[DictRow],
    kwargs={"row_factory": dict_row},
    min_size=1,
    max_size=5,
    open=False,
)
