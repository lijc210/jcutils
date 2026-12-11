"""
@File    :   mssql_client.py
@Time    :   2021/01/23 18:41:53
@Author  :   lijc210@gmail.com
@Desc    :
Microsoft SQL Server 连接池客户端，内部使用 with 上下文管理器自动管理连接
支持普通查询和流式查询
"""

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    Generator,
    Generic,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    TypeAlias,
    TypeVar,
    Union,
)

try:
    import pymssql
except ModuleNotFoundError:
    raise ImportError("请先安装：pip install pymssql or uv add pymssql")
except Exception as e:
    raise ImportError(f"pymssql 导入失败: {e}")

try:
    from dbutils.pooled_db import PooledDB
except ModuleNotFoundError:
    raise ImportError("请先安装：pip install DBUtils or uv add DBUtils")
except Exception as e:
    raise ImportError(f"DBUtils 导入失败: {e}")


@dataclass(frozen=True)
class FetchMeta:
    """查询元数据快照。

    description: 游标列描述，非查询语句为 None。
    rowcount: 驱动返回的行数；具体含义取决于游标类型和 SQL。
    """

    description: Optional[Tuple[Tuple[Any, ...], ...]] = None
    rowcount: int = -1

    @property
    def columns(self) -> List[str]:
        """返回列名列表。"""

        return [column[0] for column in self.description or ()]


CursorType: TypeAlias = Literal["dict", "tuple"]
RowT = TypeVar("RowT", dict[str, Any], tuple[Any, ...])


class _MsSqlClientBase(Generic[RowT]):
    """SQL Server 连接池客户端基类。

    行类型由子类的 ``_cursorclass`` 决定：``DictMsSqlClient`` 返回 dict，
    ``TupleMsSqlClient`` 返回 tuple。
    """

    _cursorclass: CursorType = "dict"

    def __init__(
        self,
        host: str = "",
        user: str = "",
        passwd: str = "",
        db: str = "",
        port: int = 1433,
        charset: str = "utf8",
        autocommit: bool = True,
        timeout: Optional[int] = None,
        mincached: int = 2,
        maxcached: int = 5,
        maxconnections: int = 10,
        blocking: bool = True,
        ping: int = 1,
    ) -> None:
        """
        SQL Server 连接池客户端

        :param host: 主机地址
        :param user: 用户名
        :param passwd: 密码
        :param db: 数据库名
        :param port: 端口号，默认 1433
        :param charset: 字符集，默认 utf8
        :param autocommit: 是否自动提交，默认 True
        :param timeout: 查询超时时间（秒）
        :param mincached: 连接池初始空闲连接数
        :param maxcached: 连接池最大空闲连接数
        :param maxconnections: 连接池最大连接数
        :param blocking: 连接池满时是否阻塞等待
        :param ping: 检查连接的频率，0=不检查，1=每次使用前检查
        """
        if self._cursorclass not in ("dict", "tuple"):
            raise ValueError(f"不支持的游标类型: {self._cursorclass}，可选值为 dict / tuple")

        self.host = host
        self.user = user
        self.passwd = passwd
        self.db = db
        self.port = port
        self.charset = charset
        self.cursorclass = self._cursorclass
        self.autocommit = autocommit
        self.timeout = timeout

        # 连接池配置参数
        self.mincached = mincached
        self.maxcached = maxcached
        self.maxconnections = maxconnections
        self.blocking = blocking
        # 避免与 ping() 方法同名，属性改用 ping_interval
        self.ping_interval = ping

        # 连接池对象（懒加载，首次使用时创建）
        self._pool: Optional[PooledDB] = None

    def _get_or_create_pool(self) -> PooledDB:
        """获取或创建连接池（懒加载）"""
        if self._pool is None:
            conn_params: Dict[str, Any] = {
                "host": self.host,
                "user": self.user,
                "password": self.passwd,
                "database": self.db,
                "charset": self.charset,
                "port": self.port,
                "autocommit": self.autocommit,
            }
            if self.timeout is not None:
                conn_params["timeout"] = self.timeout

            self._pool = PooledDB(
                creator=pymssql,
                mincached=self.mincached,
                maxcached=self.maxcached,
                maxconnections=self.maxconnections,
                blocking=self.blocking,
                ping=self.ping_interval,
                **conn_params,
            )
        return self._pool

    def get_connection(self) -> Any:
        """
        从连接池获取一个数据库连接

        :return: 连接对象
        """
        pool = self._get_or_create_pool()
        return pool.connection()

    def get_cursor(self, conn: Any) -> Any:
        """
        根据配置获取游标

        :param conn: 数据库连接
        :return: 游标对象
        """
        if self.cursorclass == "dict":
            cursor = conn.cursor(as_dict=True)
        else:
            cursor = conn.cursor()
        return cursor

    def ping(self) -> bool:
        """检查数据库连接是否可用。

        :return: 连接可用返回 True，否则返回 False
        """
        try:
            with self.get_connection() as conn:
                cursor = self.get_cursor(conn)
                try:
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
                finally:
                    cursor.close()
        except Exception:
            return False
        return True

    @contextmanager
    def transaction(self) -> Generator[Any, None, None]:
        """事务上下文管理器，返回共享同一连接的游标。

        块内全部语句成功后自动提交，出现任意异常时回滚。非 autocommit
        模式下才能保证真正的原子性。
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                yield cursor
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cursor.close()

    def fetchone(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> RowT | None:
        """
        查询单条记录
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 单条记录
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                result = cursor.fetchone()
                return result
            finally:
                cursor.close()

    def fetchone_with_meta(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> tuple[RowT | None, FetchMeta]:
        """
        查询单条记录，同时返回元数据
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: (单条记录, FetchMeta)
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                row = cursor.fetchone()
                description = cursor.description
                meta = FetchMeta(
                    description=(
                        tuple(tuple(item) for item in description)
                        if description is not None
                        else None
                    ),
                    rowcount=cursor.rowcount,
                )
                return row, meta
            finally:
                cursor.close()

    def fetchmany(
        self,
        sql: str,
        batch_size: int = 100,
        args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None,
    ) -> Generator[list[RowT], None, None]:
        """
        分批获取所有数据，每批返回一次

        :param sql: SQL 语句
        :param batch_size: 每批的数量，默认 100
        :param args: 参数化查询的参数，元组或字典类型
        :return: 生成器，每次返回一批数据
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                while True:
                    batch = cursor.fetchmany(batch_size)
                    if not batch:
                        break
                    yield batch
            finally:
                cursor.close()

    def fetchall(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> list[RowT]:
        """
        查询所有记录
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 所有记录列表
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                results = cursor.fetchall()
                return results
            finally:
                cursor.close()

    def fetchall_with_meta(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> tuple[list[RowT], FetchMeta]:
        """
        查询所有记录，同时返回元数据
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: (结果列表, FetchMeta)
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                results = cursor.fetchall()
                description = cursor.description
                meta = FetchMeta(
                    description=(
                        tuple(tuple(item) for item in description)
                        if description is not None
                        else None
                    ),
                    rowcount=cursor.rowcount,
                )
                return results, meta
            finally:
                cursor.close()

    def fetch_iter(
        self,
        sql: str,
        batch_size: int = 1000,
        args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None,
    ) -> Generator[RowT, None, None]:
        """
        流式查询，需要返回大数量时使用
        逐批获取数据，避免内存溢出
        :param sql: SQL 语句
        :param batch_size: 每批获取的记录数，默认 1000
        :param args: 参数化查询的参数，元组或字典类型
        :return: 生成器，可以迭代获取每条记录
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                while True:
                    results = cursor.fetchmany(batch_size)
                    if not results:
                        break
                    for row in results:
                        yield row
            finally:
                cursor.close()

    def fetch_val(
        self,
        sql: str,
        args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None,
        column: int = 0,
    ) -> Any:
        """
        查询单个值
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :param column: 要返回的列索引（默认为第 0 列）
        :return: 单个值
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                result = cursor.fetchone()
                if result is None:
                    return None
                if isinstance(result, dict):
                    # 如果是字典，通过列名或位置获取
                    columns = [desc[0] for desc in cursor.description]
                    column_name = columns[column]
                    return result.get(column_name)
                else:
                    # 如果是元组，通过位置获取
                    return result[column]
            finally:
                cursor.close()

    def execute(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> int:
        """
        执行 SQL 语句（insert/update/delete 等）
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 受影响的行数
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.execute(sql, args)
                if not self.autocommit:
                    conn.commit()
                return cursor.rowcount
            except Exception as e:
                if not self.autocommit:
                    conn.rollback()
                raise e
            finally:
                cursor.close()

    def executemany(self, sql: str, sqlDataList: Sequence[Sequence[Any]]) -> int:
        """
        批量执行 SQL 语句
        :param sql: SQL 语句
        :param sqlDataList: 数据列表，如 [['a','b','c'], ['d','f','e']]
        :return: lastrowid
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                cursor.executemany(sql, sqlDataList)
                if not self.autocommit:
                    conn.commit()
                lastrowid = getattr(cursor, "lastrowid", 0)
                return lastrowid
            except Exception as e:
                if not self.autocommit:
                    conn.rollback()
                raise e
            finally:
                cursor.close()


class DictMsSqlClient(_MsSqlClientBase[dict[str, Any]]):
    """dict 行客户端。"""

    _cursorclass: CursorType = "dict"


class TupleMsSqlClient(_MsSqlClientBase[tuple[Any, ...]]):
    """tuple 行客户端。"""

    _cursorclass: CursorType = "tuple"


class MsSqlClient(DictMsSqlClient):
    """SQL Server 客户端，默认为 dict 行。"""


if __name__ == "__main__":
    DATABASES_MSSQL_DB_HOST = os.environ.get("DATABASES_MSSQL_DB_HOST", "")
    DATABASES_MSSQL_DB_USER = os.environ.get("DATABASES_MSSQL_DB_USER", "")
    DATABASES_MSSQL_DB_PASSWD = os.environ.get("DATABASES_MSSQL_DB_PASSWD", "")
    DATABASES_MSSQL_DB_DB = os.environ.get("DATABASES_MSSQL_DB_DB", "")
    DATABASES_MSSQL_DB_PORT = os.environ.get("DATABASES_MSSQL_DB_PORT", 1433)

    # 创建连接池客户端（此时不会创建任何连接池）
    mssql_client = MsSqlClient(
        host=DATABASES_MSSQL_DB_HOST,
        user=DATABASES_MSSQL_DB_USER,
        passwd=DATABASES_MSSQL_DB_PASSWD,
        db=DATABASES_MSSQL_DB_DB,
        port=int(DATABASES_MSSQL_DB_PORT),
    )

    # fetchone
    sql = "select top 10 * from dbo.t_pur_requisition"
    result = mssql_client.fetchone(sql)
    print("fetchone:", result)

    # fetchmany
    total_count = 0
    for batch in mssql_client.fetchmany("select top 10 * from dbo.t_pur_requisition", batch_size=5):
        print("当前批次数量:", len(batch))
        total_count += len(batch)
    print("fetchmany total:", total_count)

    # 查询所有记录
    sql = "select top 10 * from dbo.t_pur_requisition"
    results = mssql_client.fetchall(sql)
    print("fetchall count:", len(results))

    # 流式查询
    count = 0
    for row in mssql_client.fetch_iter("select top 10 * from dbo.t_pur_requisition"):
        count += 1
    print("fetch_iter:", count)
