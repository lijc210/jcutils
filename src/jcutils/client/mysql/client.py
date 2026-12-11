from __future__ import annotations

import os
import threading
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeAlias, TypeVar

try:
    import pymysql
    from dbutils.pooled_db import PooledDB
except ModuleNotFoundError as e:
    raise ImportError("请先安装依赖：pip install PyMySQL DBUtils 或 uv add PyMySQL DBUtils") from e


# ==================== 类型定义 ====================

CursorType: TypeAlias = Literal["dict", "tuple"]
PoolType: TypeAlias = Literal["normal", "stream"]
QueryArgs: TypeAlias = tuple[Any, ...] | list[Any] | Mapping[str, Any] | None
Row: TypeAlias = dict[str, Any] | tuple[Any, ...]
RowT = TypeVar("RowT", dict[str, Any], tuple[Any, ...])


@dataclass(frozen=True)
class FetchMeta:
    """查询元数据快照。

    description: 游标列描述，非查询语句为 None。
    rowcount: 驱动返回的行数；具体含义取决于游标类型和 SQL。
    """

    description: tuple[tuple[Any, ...], ...] | None = None
    rowcount: int = -1

    @property
    def columns(self) -> list[str]:
        """返回列名列表。"""
        return [column[0] for column in self.description or ()]


@dataclass(frozen=True)
class ExecuteMeta:
    """SQL 执行元数据。"""

    rowcount: int = -1
    lastrowid: int | None = None


class _MySqlClientBase(Generic[RowT]):
    """MySQL 连接池客户端基类。

    行类型由子类的 ``_cursorclass`` 决定：``DictMySqlClient`` / ``MySqlClient``
    返回 dict，``TupleMySqlClient`` 返回 tuple。

    支持：
    - 普通查询和流式查询两个独立连接池。
    - 连接池懒加载。
    - 参数化查询。
    - 普通查询、分批查询和流式查询。
    - 查询及执行元数据。
    - 自动管理连接和游标。
    - 事务上下文管理。
    - 连接健康检查。
    - 线程安全的连接池初始化。

    注意：
    - 普通连接池使用客户端缓存结果的游标。
    - 流式连接池使用 PyMySQL SSCursor。
    - close() 应在业务请求和查询全部结束后调用。
    """

    # 行形状由子类固定，避免字符串开关导致类型与运行时漂移
    _cursorclass: CursorType = "dict"

    def __init__(
        self,
        host: str = "",
        user: str = "",
        passwd: str = "",
        db: str = "",
        port: int = 3306,
        charset: str = "utf8mb4",
        mincached: int = 2,
        maxcached: int = 5,
        maxconnections: int = 10,
        blocking: bool = True,
        ping: int = 1,
        stream_maxconnections: int = 1,
        connect_timeout: int = 10,
        read_timeout: int = 30,
        write_timeout: int = 30,
        maxusage: int = 0,
    ) -> None:
        """
        Args:
            host: MySQL 主机地址。
            user: 用户名。
            passwd: 密码。
            db: 数据库名称。
            port: 端口。
            charset: 字符集。
            mincached: 普通连接池初始空闲连接数。
            maxcached: 普通连接池最大空闲连接数。
            maxconnections: 普通连接池最大连接数。
            blocking: 连接池满时是否阻塞等待。
            ping: 连接健康检查频率。
            stream_maxconnections: 流式连接池最大连接数。
            connect_timeout: 建立连接超时（秒）。
            read_timeout: 读取超时（秒）。
            write_timeout: 写入超时（秒）。
            maxusage: 单个连接最大复用次数，0 表示不限制。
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

        # 普通连接池配置
        self.mincached = mincached
        self.maxcached = maxcached
        self.maxconnections = maxconnections
        self.blocking = blocking
        self.ping_interval = ping

        # 流式连接池配置
        self.stream_maxconnections = stream_maxconnections

        # 连接参数
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.maxusage = maxusage

        # 连接池对象：懒加载
        self._normal_pool: PooledDB | None = None
        self._stream_pool: PooledDB | None = None

        # 保护连接池的初始化、获取和关闭操作
        self._pool_lock = threading.RLock()

    # ==================== 连接池管理 ====================

    def _get_or_create_normal_pool(self) -> PooledDB:
        """获取或创建普通连接池。"""

        with self._pool_lock:
            if self._normal_pool is None:
                cursor_class = (
                    pymysql.cursors.DictCursor
                    if self.cursorclass == "dict"
                    else pymysql.cursors.Cursor
                )

                self._normal_pool = PooledDB(
                    creator=pymysql,
                    mincached=self.mincached,
                    maxcached=self.maxcached,
                    maxconnections=self.maxconnections,
                    blocking=self.blocking,
                    ping=self.ping_interval,
                    maxusage=self.maxusage,
                    host=self.host,
                    user=self.user,
                    passwd=self.passwd,
                    db=self.db,
                    port=self.port,
                    charset=self.charset,
                    cursorclass=cursor_class,
                    connect_timeout=self.connect_timeout,
                    read_timeout=self.read_timeout,
                    write_timeout=self.write_timeout,
                    autocommit=True,
                )

            return self._normal_pool

    def _get_or_create_stream_pool(self) -> PooledDB:
        """获取或创建流式连接池。"""

        with self._pool_lock:
            if self._stream_pool is None:
                cursor_class = (
                    pymysql.cursors.SSDictCursor
                    if self.cursorclass == "dict"
                    else pymysql.cursors.SSCursor
                )

                self._stream_pool = PooledDB(
                    creator=pymysql,
                    mincached=0,
                    maxcached=0,
                    maxconnections=self.stream_maxconnections,
                    blocking=True,
                    ping=1,
                    maxusage=self.maxusage,
                    host=self.host,
                    user=self.user,
                    passwd=self.passwd,
                    db=self.db,
                    port=self.port,
                    charset=self.charset,
                    cursorclass=cursor_class,
                    connect_timeout=self.connect_timeout,
                    read_timeout=self.read_timeout,
                    write_timeout=self.write_timeout,
                    autocommit=True,
                )

            return self._stream_pool

    def get_connection(self, pool_type: PoolType = "normal") -> Any:
        """从指定连接池获取连接。"""

        with self._pool_lock:
            if pool_type == "normal":
                pool = self._get_or_create_normal_pool()
            elif pool_type == "stream":
                pool = self._get_or_create_stream_pool()
            else:
                raise ValueError(f"不支持的连接池类型: {pool_type}")

            return pool.connection()

    def ping(self, pool_type: PoolType = "normal") -> bool:
        """检查数据库连接是否可用。

        Args:
            pool_type: 连接池类型，normal / stream。

        Returns:
            连接可用返回 True，否则返回 False。
        """

        try:
            with self.get_connection(pool_type) as conn:
                conn.ping(reconnect=False)
        except Exception:
            return False

        return True

    def close(self) -> None:
        """关闭所有连接池。

        应在所有查询任务结束后调用，不要与正在执行的查询并发关闭。
        """

        with self._pool_lock:
            normal_pool = self._normal_pool
            stream_pool = self._stream_pool

            self._normal_pool = None
            self._stream_pool = None

            if normal_pool is not None:
                normal_pool.close()

            if stream_pool is not None:
                stream_pool.close()

    def __enter__(self) -> _MySqlClientBase[RowT]:
        return self

    def __exit__(
        self,
        exc_type: Any,
        exc_val: Any,
        exc_tb: Any,
    ) -> None:
        self.close()

    # ==================== 内部辅助方法 ====================

    @staticmethod
    def _validate_batch_size(batch_size: int) -> None:
        """检查批次大小。"""

        if isinstance(batch_size, bool) or not isinstance(batch_size, int):
            raise TypeError("batch_size 必须是整数")

        if batch_size <= 0:
            raise ValueError("batch_size 必须大于 0")

    @staticmethod
    def _get_fetch_meta(cursor: Any) -> FetchMeta:
        """获取查询元数据快照。"""

        description = cursor.description

        return FetchMeta(
            description=(
                tuple(tuple(item) for item in description) if description is not None else None
            ),
            rowcount=cursor.rowcount,
        )

    # ==================== 查询方法 ====================

    def fetchone(
        self,
        sql: str,
        args: QueryArgs = None,
    ) -> RowT | None:
        """查询单条记录。"""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)
                return cursor.fetchone()
            finally:
                cursor.close()

    def fetchone_with_meta(
        self,
        sql: str,
        args: QueryArgs = None,
    ) -> tuple[RowT | None, FetchMeta]:
        """查询单条记录，同时返回元数据。"""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)
                row = cursor.fetchone()
                meta = self._get_fetch_meta(cursor)
                return row, meta
            finally:
                cursor.close()

    def fetchall(
        self,
        sql: str,
        args: QueryArgs = None,
    ) -> list[RowT]:
        """查询所有记录。"""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)
                return cursor.fetchall()
            finally:
                cursor.close()

    def fetchall_with_meta(
        self,
        sql: str,
        args: QueryArgs = None,
    ) -> tuple[list[RowT], FetchMeta]:
        """查询所有记录，同时返回元数据。"""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)
                results = cursor.fetchall()
                meta = self._get_fetch_meta(cursor)
                return results, meta
            finally:
                cursor.close()

    def fetchmany(
        self,
        sql: str,
        batch_size: int = 100,
        args: QueryArgs = None,
    ) -> Generator[list[RowT], None, None]:
        """分批返回查询结果。

        注意：使用普通游标，execute() 时结果集可能已全部缓存到客户端。
        """

        self._validate_batch_size(batch_size)

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)

                while True:
                    batch = cursor.fetchmany(batch_size)
                    if not batch:
                        break
                    yield batch
            finally:
                cursor.close()

    def fetch_iter(
        self,
        sql: str,
        batch_size: int = 1000,
        args: QueryArgs = None,
    ) -> Generator[RowT, None, None]:
        """流式查询，逐条返回记录。

        使用 SSCursor，避免在客户端缓存整个结果集。
        """

        self._validate_batch_size(batch_size)

        with self.get_connection("stream") as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)

                while True:
                    results = cursor.fetchmany(batch_size)
                    if not results:
                        break

                    yield from results
            finally:
                cursor.close()

    def fetch_val(
        self,
        sql: str,
        args: QueryArgs = None,
        column: int = 0,
    ) -> Any:
        """查询单个值。

        column: 列索引，从 0 开始。
        """

        if isinstance(column, bool) or not isinstance(column, int):
            raise TypeError("column 必须是整数")

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)
                result = cursor.fetchone()

                if result is None:
                    return None

                if isinstance(result, dict):
                    columns = self._get_fetch_meta(cursor).columns
                    return result.get(columns[column])

                return result[column]
            finally:
                cursor.close()

    # ==================== 数据操作方法 ====================

    def execute(
        self,
        sql: str,
        args: QueryArgs = None,
    ) -> int:
        """执行 SQL，返回受影响的行数。"""

        return self.execute_with_meta(sql, args).rowcount

    def execute_with_meta(
        self,
        sql: str,
        args: QueryArgs = None,
    ) -> ExecuteMeta:
        """执行 SQL，同时返回执行元数据。"""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, args)

                return ExecuteMeta(
                    rowcount=cursor.rowcount,
                    lastrowid=cursor.lastrowid,
                )
            finally:
                cursor.close()

    def executemany(
        self,
        sql: str,
        args_list: Sequence[Sequence[Any] | Mapping[str, Any]],
    ) -> int:
        """批量执行 SQL，返回受影响的行数。"""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.executemany(sql, args_list)
                return cursor.rowcount
            finally:
                cursor.close()

    # ==================== 事务方法 ====================

    @contextmanager
    def transaction(self) -> Generator[Any, None, None]:
        """事务上下文管理器，返回共享同一连接的游标。

        块内全部语句成功后自动提交，出现任意异常时回滚。事务内请使用
        返回的游标执行 SQL，不要调用客户端自身的 execute / fetch 系列
        方法，那些方法会从连接池另取连接。

        Yields:
            当前事务的游标。
        """

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                conn.begin()
                yield cursor
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cursor.close()


class DictMySqlClient(_MySqlClientBase[dict[str, Any]]):
    """dict 行客户端。"""

    _cursorclass: CursorType = "dict"


class TupleMySqlClient(_MySqlClientBase[tuple[Any, ...]]):
    """tuple 行客户端。"""

    _cursorclass: CursorType = "tuple"


class MySqlClient(DictMySqlClient):
    """MySQL 客户端，默认为 dict 行。"""


# ==================== 使用示例 ====================

if __name__ == "__main__":
    with MySqlClient(
        host=os.getenv("MYSQL_HOST", "127.0.0.1"),
        user=os.getenv("MYSQL_USER", ""),
        passwd=os.getenv("MYSQL_PASSWORD", ""),
        db=os.getenv("MYSQL_DB", ""),
        port=int(os.getenv("MYSQL_PORT", "3306")),
    ) as client:
        # 单条查询
        result = client.fetchone("SELECT * FROM userdata.dict_professionalterm LIMIT 1")
        print("fetchone:", result)

        # 查询元数据
        result, meta = client.fetchone_with_meta(
            "SELECT * FROM userdata.dict_professionalterm LIMIT 1"
        )
        print("columns:", meta.columns)

        # 普通分批查询
        from contextlib import closing

        total_count = 0
        with closing(
            client.fetchmany(
                "SELECT * FROM userdata.dict_professionalterm LIMIT 25",
                batch_size=5,
            )
        ) as batches:
            for batch in batches:
                total_count += len(batch)

        print("fetchmany total:", total_count)

        # 查询单个值
        value = client.fetch_val("SELECT COUNT(*) FROM userdata.dict_professionalterm")
        print("fetch_val:", value)

        # 流式查询
        count = 0
        with closing(
            client.fetch_iter("SELECT * FROM userdata.dict_professionalterm LIMIT 10")
        ) as rows:
            for row in rows:
                count += 1

        print("fetch_iter:", count)

        # 执行 SQL
        # affected_rows = client.execute(
        #     "UPDATE users SET name=%s WHERE id=%s",
        #     ("Tom", 1),
        # )

        # 执行 SQL 并获取元数据
        # meta = client.execute_with_meta(
        #     "INSERT INTO users(name) VALUES (%s)",
        #     ("Tom",),
        # )
        # print(meta.rowcount, meta.lastrowid)
