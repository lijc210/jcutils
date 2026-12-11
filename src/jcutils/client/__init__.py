"""
@File    :   __init__.py
@Time    :   2021/01/23 18:41:53
@Author  :   lijc210@gmail.com
@Desc    :   None
"""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # 仅供 IDE 静态分析，运行时不执行
    from .amap.client import AmapClient, AmapError
    from .clickhouse.client import ClickhouseClient, DictClickhouseClient, TupleClickhouseClient
    from .clickhouse.jdbc_client import ClickhouseConnectClient
    from .consul.async_client import AsyncConsulClient
    from .consul.client import ConsulClient
    from .dataworks.client import DataworksClient
    from .dingtalk.bot import DingTalkBot
    from .elasticsearch.client import EsClient, EsClient6
    from .email.client import ImaplibClient
    from .etcd.async_client import AsyncEtcdClient
    from .etcd.client import EtcdClient
    from .ftp.client import FtpClient
    from .hbase.client import HbaseClient
    from .hbase.thrift2_client import HbaseThrift2Client
    from .hdfs.client import HdfsClient
    from .hive.client import HiveClient
    from .kafka.client import KafkaClient
    from .ldap.client import LdapClient
    from .maxcompute.client import MaxComputeClient
    from .mongo.client import MongoClient
    from .mssql.client import DictMsSqlClient, MsSqlClient, TupleMsSqlClient
    from .mysql.async_client import AsyncMySQLClient, DictAsyncMySQLClient, TupleAsyncMySQLClient
    from .mysql.client import DictMySqlClient, MySqlClient, TupleMySqlClient
    from .nacos.async_client import AsyncNacosClient
    from .nacos.client import NacosClient
    from .odbc.client import PyodbcClient
    from .postgres.async_client import AsyncPostgresClient
    from .postgres.client import DictPostgresClient, PostgresClient, TuplePostgresClient
    from .presto.client import DictPrestoClient, PrestoClient, TuplePrestoClient
    from .qiniu.client import QiniuClient
    from .qyweixin.bot import QyWeixinBot
    from .qyweixin.client import QyWeixinClient
    from .redis.async_client import AsyncRedisClient
    from .redis.client import RedisClient
    from .s3.client import S3Bucket
    from .sqlite.client import DictSqlite3Client, Sqlite3Client, TupleSqlite3Client
    from .weixin.client import WeixinClient


# 名称 -> 子模块路径，用于 PEP 562 模块级 __getattr__ 懒加载。
_LAZY_IMPORTS: dict[str, str] = {
    "ClickhouseClient": ".clickhouse.client",
    "DictClickhouseClient": ".clickhouse.client",
    "TupleClickhouseClient": ".clickhouse.client",
    "ClickhouseConnectClient": ".clickhouse.jdbc_client",
    "ConsulClient": ".consul.client",
    "AsyncConsulClient": ".consul.async_client",
    "DataworksClient": ".dataworks.client",
    "EsClient": ".elasticsearch.client",
    "EsClient6": ".elasticsearch.client",
    "ImaplibClient": ".email.client",
    "FtpClient": ".ftp.client",
    "HbaseClient": ".hbase.client",
    "HbaseThrift2Client": ".hbase.thrift2_client",
    "HdfsClient": ".hdfs.client",
    "HiveClient": ".hive.client",
    "KafkaClient": ".kafka.client",
    "LdapClient": ".ldap.client",
    "MaxComputeClient": ".maxcompute.client",
    "AmapClient": ".amap.client",
    "AmapError": ".amap.client",
    "MongoClient": ".mongo.client",
    "MsSqlClient": ".mssql.client",
    "DictMsSqlClient": ".mssql.client",
    "TupleMsSqlClient": ".mssql.client",
    "AsyncMySQLClient": ".mysql.async_client",
    "DictAsyncMySQLClient": ".mysql.async_client",
    "TupleAsyncMySQLClient": ".mysql.async_client",
    "MySqlClient": ".mysql.client",
    "DictMySqlClient": ".mysql.client",
    "TupleMySqlClient": ".mysql.client",
    "PyodbcClient": ".odbc.client",
    "AsyncPostgresClient": ".postgres.async_client",
    "PostgresClient": ".postgres.client",
    "DictPostgresClient": ".postgres.client",
    "TuplePostgresClient": ".postgres.client",
    "PrestoClient": ".presto.client",
    "DictPrestoClient": ".presto.client",
    "TuplePrestoClient": ".presto.client",
    "QiniuClient": ".qiniu.client",
    "DingTalkBot": ".dingtalk.bot",
    "QyWeixinBot": ".qyweixin.bot",
    "QyWeixinClient": ".qyweixin.client",
    "AsyncRedisClient": ".redis.async_client",
    "RedisClient": ".redis.client",
    "S3Bucket": ".s3.client",
    "Sqlite3Client": ".sqlite.client",
    "DictSqlite3Client": ".sqlite.client",
    "TupleSqlite3Client": ".sqlite.client",
    "WeixinClient": ".weixin.client",
    "AsyncEtcdClient": ".etcd.async_client",
    "EtcdClient": ".etcd.client",
    "AsyncNacosClient": ".nacos.async_client",
    "NacosClient": ".nacos.client",
}


def __getattr__(name: str) -> Any:
    """首次访问时才导入对应子模块，导入失败则直接抛出异常。"""
    module_path = _LAZY_IMPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    # 缓存结果，后续访问不再经过 __getattr__
    value = getattr(importlib.import_module(module_path, package=__name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS))


__all__ = [
    "AsyncMySQLClient",
    "DictAsyncMySQLClient",
    "TupleAsyncMySQLClient",
    "MySqlClient",
    "DictMySqlClient",
    "TupleMySqlClient",
    "AsyncPostgresClient",
    "PostgresClient",
    "DictPostgresClient",
    "TuplePostgresClient",
    "AsyncRedisClient",
    "RedisClient",
    "ClickhouseClient",
    "DictClickhouseClient",
    "TupleClickhouseClient",
    "ClickhouseConnectClient",
    "DataworksClient",
    "DingTalkBot",
    "EsClient",
    "EsClient6",
    "ImaplibClient",
    "FtpClient",
    "HbaseClient",
    "HbaseThrift2Client",
    "HdfsClient",
    "HiveClient",
    "KafkaClient",
    "LdapClient",
    "MaxComputeClient",
    "MongoClient",
    "MsSqlClient",
    "DictMsSqlClient",
    "TupleMsSqlClient",
    "PyodbcClient",
    "PrestoClient",
    "DictPrestoClient",
    "TuplePrestoClient",
    "QiniuClient",
    "S3Bucket",
    "Sqlite3Client",
    "DictSqlite3Client",
    "TupleSqlite3Client",
    "QyWeixinClient",
    "QyWeixinBot",
    "WeixinClient",
    "AsyncEtcdClient",
    "EtcdClient",
    "AsyncNacosClient",
    "NacosClient",
    "ConsulClient",
    "AsyncConsulClient",
    "AmapClient",
    "AmapError",
]
