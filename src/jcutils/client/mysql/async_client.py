"""
@File    :   mysql_client_async.py
@Time    :   2021/01/23 18:41:53
@Author  :   lijc210@gmail.com
@Desc    :
MySQL 异步连接池客户端，内部使用 async with 上下文管理器自动管理连接
支持普通查询和流式查询两种独立的连接池
"""

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import (
    Any,
    AsyncGenerator,
    Dict,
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
    import aiomysql
    from aiomysql import Pool
except ModuleNotFoundError:
    raise ImportError("请先安装：pip install aiomysql or uv add aiomysql")
except Exception as e:
    raise ImportError(f"aiomysql 导入失败: {e}")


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
PoolType: TypeAlias = Literal["normal", "stream"]
RowT = TypeVar("RowT", dict[str, Any], tuple[Any, ...])


class _AsyncMySQLClientBase(Generic[RowT]):
    """MySQL 异步连接池客户端基类。

    行类型由子类的 ``_cursorclass`` 决定：``DictAsyncMySQLClient`` 返回 dict，
    ``TupleAsyncMySQLClient`` 返回 tuple。
    """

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
        echo: bool = False,
    ):
        """
        MySQL 异步连接池客户端

        :param host: 主机地址
        :param user: 用户名
        :param passwd: 密码
        :param db: 数据库名
        :param port: 端口号，默认 3306
        :param charset: 字符集，默认 utf8mb4
        :param mincached: 普通连接池初始空闲连接数
        :param maxcached: 普通连接池最大空闲连接数
        :param maxconnections: 普通连接池最大连接数
        :param blocking: 连接池满时是否阻塞等待
        :param echo: 是否输出 SQL 日志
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
        self.echo = echo

        # 普通连接池配置参数
        self.mincached = mincached
        self.maxcached = maxcached
        self.maxconnections = maxconnections
        self.blocking = blocking

        # 流式连接池配置参数
        self.stream_minconnections = 1

        # 普通连接池对象（懒加载，首次使用时创建）
        self._normal_pool: Optional[Pool] = None

        # 流式连接池对象（懒加载，首次使用时创建）
        self._stream_pool: Optional[Pool] = None

    def _get_cursor_class(self, pool_type: PoolType = "normal") -> Any:
        """根据连接池类型获取游标类，行形状由 ``_cursorclass`` 决定。"""
        if pool_type == "stream":
            return aiomysql.SSDictCursor if self.cursorclass == "dict" else aiomysql.SSCursor

        return aiomysql.DictCursor if self.cursorclass == "dict" else aiomysql.Cursor

    async def _get_or_create_normal_pool(self) -> Any:
        """获取或创建普通连接池（懒加载）"""
        if self._normal_pool is None:
            cursorclass = self._get_cursor_class("normal")
            # 创建普通连接池
            self._normal_pool = await aiomysql.create_pool(
                host=self.host,
                port=self.port,
                user=self.user,
                password=self.passwd,
                db=self.db,
                charset=self.charset,
                minsize=self.mincached,
                maxsize=self.maxconnections,
                autocommit=True,
                cursorclass=cursorclass,
                echo=self.echo,
                connect_timeout=30,
            )
        return self._normal_pool

    async def _get_or_create_stream_pool(self) -> Any:
        """获取或创建流式连接池（懒加载）"""
        if self._stream_pool is None:
            cursorclass = self._get_cursor_class("stream")
            # 创建流式连接池（使用服务端游标）
            self._stream_pool = await aiomysql.create_pool(
                host=self.host,
                port=self.port,
                user=self.user,
                password=self.passwd,
                db=self.db,
                charset=self.charset,
                minsize=0,
                maxsize=self.stream_minconnections,
                autocommit=True,
                cursorclass=cursorclass,
                echo=self.echo,
                connect_timeout=30,
            )
        return self._stream_pool

    async def get_connection(self, pool_type: str = "normal"):
        """
        从指定类型的连接池获取一个连接

        :param pool_type: 连接池类型，normal/stream
        :return: 连接对象
        """
        if pool_type == "stream":
            pool = await self._get_or_create_stream_pool()
        else:
            pool = await self._get_or_create_normal_pool()
        return pool.acquire()

    async def ping(self) -> bool:
        """检查数据库连接是否可用。

        :return: 连接可用返回 True，否则返回 False
        """
        try:
            async with await self.get_connection("normal") as conn:
                await conn.ping(reconnect=False)
        except Exception:
            return False
        return True

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[Any, None]:
        """事务上下文管理器，返回共享同一连接的游标。

        块内全部语句成功后自动提交，出现任意异常时回滚。事务内请使用
        返回的游标执行 SQL。
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await conn.begin()
                    yield cursor
                    await conn.commit()
                except Exception:
                    await conn.rollback()
                    raise

    async def fetchone(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> RowT | None:
        """
        查询单条记录
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 单条记录
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    result = await cursor.fetchone()
                    return result
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def fetchone_with_meta(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> tuple[RowT | None, FetchMeta]:
        """
        查询单条记录，同时返回元数据
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: (单条记录, FetchMeta)
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    row = await cursor.fetchone()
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
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def fetchmany(
        self,
        sql: str,
        batch_size: int = 100,
        args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None,
    ) -> AsyncGenerator[list[RowT], None]:
        """
        分批获取所有数据，每批返回一次

        :param sql: SQL 语句
        :param batch_size: 每批的数量，默认 100
        :param args: 参数化查询的参数，元组或字典类型
        :return: 生成器，每次返回一批数据
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    while True:
                        batch = await cursor.fetchmany(batch_size)
                        if not batch:
                            break
                        yield batch
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def fetchall(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> list[RowT]:
        """
        查询所有记录
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 所有记录列表
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    results = await cursor.fetchall()
                    return results
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def fetchall_with_meta(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> tuple[list[RowT], FetchMeta]:
        """
        查询所有记录，同时返回元数据
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: (结果列表, FetchMeta)
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    results = await cursor.fetchall()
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
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def fetch_iter(
        self,
        sql: str,
        batch_size: int = 1000,
        args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None,
    ) -> AsyncGenerator[RowT, None]:
        """
        流式查询，需要返回大数量时使用
        使用服务端游标(SSCursor)逐批获取数据，避免内存溢出
        :param sql: SQL 语句
        :param batch_size: 每批获取的记录数，默认 1000
        :param args: 参数化查询的参数，元组或字典类型
        :return: 生成器，可以迭代获取每条记录
        """
        async with await self.get_connection("stream") as conn:
            async with conn.cursor(self._get_cursor_class("stream")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    while True:
                        results = await cursor.fetchmany(batch_size)
                        if not results:
                            break
                        for row in results:
                            yield row
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def fetch_val(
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
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    await cursor.execute(sql, args)
                    result = await cursor.fetchone()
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
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def execute(
        self, sql: str, args: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None
    ) -> int:
        """
        执行 SQL 语句（insert/update/delete 等）
        :param sql: SQL 语句
        :param args: 参数化查询的参数，元组或字典类型
        :return: 受影响的行数
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    result = await cursor.execute(sql, args)
                    await conn.commit()
                    return result
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def executemany(self, sql: str, sqlDataList: Sequence[Sequence[Any]]) -> int:
        """
        批量执行 SQL 语句
        :param sql: SQL 语句
        :param sqlDataList: 数据列表，如 [['a','b','c'], ['d','f','e']]
        :return: lastrowid
        """
        async with await self.get_connection("normal") as conn:
            async with conn.cursor(self._get_cursor_class("normal")) as cursor:
                try:
                    rowcount = await cursor.executemany(sql, sqlDataList)
                    await conn.commit()
                    return rowcount
                except Exception as e:
                    await conn.rollback()
                    raise e

    async def close(self):
        """关闭所有连接池"""
        if self._normal_pool:
            self._normal_pool.close()
            await self._normal_pool.wait_closed()
        if self._stream_pool:
            self._stream_pool.close()
            await self._stream_pool.wait_closed()

    async def __aenter__(self) -> "_AsyncMySQLClientBase[RowT]":
        """支持异步上下文管理器"""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """退出时关闭连接池"""
        await self.close()


class DictAsyncMySQLClient(_AsyncMySQLClientBase[dict[str, Any]]):
    """dict 行客户端。"""

    _cursorclass: CursorType = "dict"


class TupleAsyncMySQLClient(_AsyncMySQLClientBase[tuple[Any, ...]]):
    """tuple 行客户端。"""

    _cursorclass: CursorType = "tuple"


class AsyncMySQLClient(DictAsyncMySQLClient):
    """MySQL 异步客户端，默认为 dict 行。"""


# 运行示例
if __name__ == "__main__":

    async def main():
        # 连接信息通过环境变量提供，避免把主机/账号/密码写进代码
        mysql_client = AsyncMySQLClient(
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            user=os.getenv("MYSQL_USER", ""),
            passwd=os.getenv("MYSQL_PASSWORD", ""),
            db=os.getenv("MYSQL_DB", ""),
            port=int(os.getenv("MYSQL_PORT", "3306")),
        )

        try:
            # 查询单条记录
            sql = "select * from userdata.dict_professionalterm limit 1"
            result = await mysql_client.fetchone(sql)
            print("fetchone:", result)

            # 分批获取数据
            total_count = 0
            async for batch in mysql_client.fetchmany(
                "select * from userdata.dict_professionalterm limit 25", batch_size=5
            ):
                print("当前批次数量:", len(batch))
                total_count += len(batch)
            print("fetchmany total:", total_count)

            # 查询所有记录
            sql = "select * from userdata.dict_professionalterm limit 5"
            results = await mysql_client.fetchall(sql)
            print("fetchall count:", len(results))

            # 流式查询
            count = 0
            async for row in mysql_client.fetch_iter(
                "select * from userdata.dict_professionalterm limit 10"
            ):
                count += 1
            print("fetch_iter:", count)

        finally:
            await mysql_client.close()

    # asyncio.run(main())
