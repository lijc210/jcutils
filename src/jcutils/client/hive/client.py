"""
Created on 2016/11/22 0022 17:31
@author: lijc210@gmail.com
Desc: python下远程查询hive
"""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Generator, List, Optional, Tuple

try:
    from pyhive import hive
except ModuleNotFoundError:
    raise ImportError(
        '请先安装：pip install pyhive thrift thrift_sasl or uv add "pyhive pyhive thrift thrift_sasl"'
    )
except Exception as e:
    raise ImportError(f"pyhive 导入失败: {e}")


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


class HiveClient:
    def __init__(self, host="10.10.23.11", port=10000, authMechanism="PLAIN", username="lijicong"):
        self.host = host
        self.port = port
        self.authMechanism = authMechanism
        self.username = username

    def Conn(self):
        conn = hive.Connection(host=self.host, port=self.port, username=self.username)
        cursor = conn.cursor()
        return conn, cursor
        return conn, cursor

    def query(self, sql):
        conn, cursor = self.Conn()
        cursor.execute(sql)
        results = cursor.fetchall()
        cursor.close()
        conn.close()
        return results

    def ping(self) -> bool:
        """检查数据库连接是否可用。

        :return: 连接可用返回 True，否则返回 False
        """
        try:
            conn, cursor = self.Conn()
            try:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            finally:
                cursor.close()
                conn.close()
        except Exception:
            return False
        return True

    @contextmanager
    def transaction(self) -> Generator[Any, None, None]:
        """事务上下文管理器，返回共享同一连接的游标。

        Hive 不支持事务，此方法仅用于统一接口：块内异常会直接抛出，
        不会执行提交或回滚。
        """
        conn, cursor = self.Conn()
        try:
            yield cursor
        finally:
            cursor.close()
            conn.close()

    def fetchone_with_meta(self, sql: str) -> Tuple[Any, FetchMeta]:
        """
        查询单条记录，同时返回元数据
        :param sql: SQL 语句
        :return: (单条记录, FetchMeta)
        """
        conn, cursor = self.Conn()
        try:
            cursor.execute(sql)
            row = cursor.fetchone()
            description = cursor.description
            meta = FetchMeta(
                description=(
                    tuple(tuple(item) for item in description)
                    if description is not None
                    else None
                ),
                rowcount=getattr(cursor, "rowcount", -1),
            )
            return row, meta
        finally:
            cursor.close()
            conn.close()

    def fetchall_with_meta(self, sql: str) -> Tuple[List[Any], FetchMeta]:
        """
        查询所有记录，同时返回元数据
        :param sql: SQL 语句
        :return: (结果列表, FetchMeta)
        """
        conn, cursor = self.Conn()
        try:
            cursor.execute(sql)
            results = cursor.fetchall()
            description = cursor.description
            meta = FetchMeta(
                description=(
                    tuple(tuple(item) for item in description)
                    if description is not None
                    else None
                ),
                rowcount=getattr(cursor, "rowcount", -1),
            )
            return results, meta
        finally:
            cursor.close()
            conn.close()


if __name__ == "__main__":
    hive_client = HiveClient()
    sql = "select keywords from dw.kn1_tf_documents_idf limit 10"
    print(hive_client.query(sql))
