"""
@File    :   clickhouse_client.py
@Time    :   2021/01/23 18:41:53
@Author  :   lijc210@gmail.com
@Desc    :
ClickHouse 连接客户端，内部使用 with 上下文管理器自动管理连接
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
    cast,
)

try:
    from clickhouse_driver import connect
    from clickhouse_driver.dbapi.extras import DictCursor
except ModuleNotFoundError:
    raise ImportError("请先安装：pip install clickhouse-driver or uv add clickhouse-driver")
except Exception as e:
    raise ImportError(f"clickhouse_driver 导入失败: {e}")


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


class _ClickhouseClientBase(Generic[RowT]):
    """ClickHouse 连接客户端基类。

    行类型由子类的 ``_cursorclass`` 决定：``DictClickhouseClient`` 返回 dict，
    ``TupleClickhouseClient`` 返回 tuple。
    """

    _cursorclass: CursorType = "dict"

    def __init__(
        self,
        host: str = "",
        user: str = "",
        passwd: str = "",
        db: str = "",
        port: int = 9000,
        charset: str = "utf8",
        max_execution_time: int = 420,
    ) -> None:
        """
        ClickHouse 连接客户端

        :param host: 主机地址
        :param user: 用户名
        :param passwd: 密码
        :param db: 数据库名
        :param port: 端口号，默认 9000
        :param charset: 字符集，默认 utf8
        :param max_execution_time: 最大执行时间（秒）
        """
        if self._cursorclass not in ("dict", "tuple"):
            raise ValueError(f"不支持的游标类型: {self._cursorclass}，可选值为 dict / tuple")

        self.host = host
        self.user = user
        self.passwd = passwd
        self.db = db
        self.charset = charset
        self.port = port
        self.cursorclass = self._cursorclass
        self.max_execution_time = max_execution_time

    def get_connection(self) -> Any:
        """
        获取一个数据库连接

        :return: 连接对象
        """
        conn = connect(
            host=self.host,
            user=self.user,
            password=self.passwd,
            database=self.db,
            port=self.port,
            settings={"max_execution_time": self.max_execution_time},
        )
        return conn

    def get_cursor(self, conn: Any) -> Any:
        """
        根据配置获取游标

        :param conn: 数据库连接
        :return: 游标对象
        """
        if self.cursorclass == "dict":
            cursor = conn.cursor(DictCursor)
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

        ClickHouse 不支持事务，此方法仅用于统一接口：块内异常会直接抛出，
        不会执行提交或回滚。
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                yield cursor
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
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> Generator[RowT, None, None]:
        """
        流式查询，使用原生 execute_iter 按 block 流式推送，不会将全量数据加载到内存。
        逐批获取数据，避免内存溢出
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 生成器，可以迭代获取每条记录
        """
        with self.get_connection() as conn:
            # 原生 Client 对象
            native_client = conn._make_client()
            query_iter = native_client.execute_iter(
                sql,
                params=args or {},
                with_column_types=True,
            )
            # 第一个元素固定是列元数据 [(col_name, col_type), ...]
            try:
                columns_with_types = next(query_iter)
                column_names = [col[0] for col in columns_with_types]
            except StopIteration:
                return

            for row in query_iter:
                if self.cursorclass == "dict":
                    yield cast(RowT, dict(zip(column_names, row)))
                else:
                    yield cast(RowT, row)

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
                result = cursor.execute(sql, args)
                # ClickHouse 不支持事务，无需 commit
                return result
            except Exception as e:
                raise e
            finally:
                cursor.close()

    def executemany(self, sql: str, sqlDataList: Sequence[Sequence[Any]]) -> int:
        """
        批量执行 SQL 语句
        :param sql: SQL 语句
        :param sqlDataList: 数据列表，如 [['a','b','c'], ['d','f','e']]
        :return: 受影响的行数
        """
        with self.get_connection() as conn:
            cursor = self.get_cursor(conn)
            try:
                result = cursor.executemany(sql, sqlDataList)
                # ClickHouse 不支持事务，无需 commit
                return result
            except Exception as e:
                raise e
            finally:
                cursor.close()


class DictClickhouseClient(_ClickhouseClientBase[dict[str, Any]]):
    """dict 行客户端。"""

    _cursorclass: CursorType = "dict"


class TupleClickhouseClient(_ClickhouseClientBase[tuple[Any, ...]]):
    """tuple 行客户端。"""

    _cursorclass: CursorType = "tuple"


class ClickhouseClient(DictClickhouseClient):
    """ClickHouse 客户端，默认为 dict 行。"""


if __name__ == "__main__":
    DATABASES_CK1_DB_HOST = os.environ.get("DATABASES_CK1_DB_HOST", "")
    DATABASES_CK1_DB_USER = os.environ.get("DATABASES_CK1_DB_USER", "")
    DATABASES_CK1_DB_PASSWD = os.environ.get("DATABASES_CK1_DB_PASSWD", "")
    DATABASES_CK1_DB_DB = os.environ.get("DATABASES_CK1_DB_DB", "")
    DATABASES_CK1_DB_PORT = os.environ.get("DATABASES_CK1_DB_PORT", 9000)

    # 创建连接池客户端
    ck_client = ClickhouseClient(
        host=DATABASES_CK1_DB_HOST,
        user=DATABASES_CK1_DB_USER,
        passwd=DATABASES_CK1_DB_PASSWD,
        db=DATABASES_CK1_DB_DB,
        port=int(DATABASES_CK1_DB_PORT),
    )

    # 查询单条记录
    sql = "SELECT * FROM system.tables LIMIT 1"
    result = ck_client.fetchone(sql)
    print("fetchone:", result)

    # 分批获取数据
    total_count = 0
    for batch in ck_client.fetchmany("SELECT * FROM system.tables LIMIT 25", batch_size=5):
        print("当前批次数量:", len(batch))
        total_count += len(batch)
    print("fetchmany total:", total_count)

    # 查询所有记录
    sql = "SELECT * FROM system.tables LIMIT 10"
    results = ck_client.fetchall(sql)
    print("fetchall count:", len(results))

    # 流式查询
    count = 0
    for row in ck_client.fetch_iter("SELECT * FROM system.tables LIMIT 10"):
        count += 1
    print("fetch_iter:", count)
