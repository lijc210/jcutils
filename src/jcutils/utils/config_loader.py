# coding: utf-8
"""
nacos-sdk-python
pyapollo-zenkilan
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dotenv import dotenv_values, load_dotenv

from .logging_ import configure_logging, parse_log_level

if TYPE_CHECKING:
    from schema import AppConfig  # 只有 IDE/类型检查时才执行，运行时跳过


# .env 会在导入时被 load_dotenv 写入 os.environ，这里先记录这些「副本」：
# 之后重新读取 .env 时，副本不应覆盖文件里的新值（真实的进程环境变量仍然优先）
_DOTENV_INJECTED = {
    k: v for k, v in dotenv_values(".env").items() if v is not None and k not in os.environ
}

# 先加载 .env（不覆盖已有环境变量）
load_dotenv(override=False)

# 末参哨兵：区分「没传 default」和「显式传了 default=None」
_MISSING = object()


logger = logging.getLogger(__name__)


def _setup_logging() -> None:
    """
    初始化本模块日志输出（默认 INFO，安装即可见）。

    - 用 LOG_LEVEL 覆盖，如 DEBUG、WARNING；未设置时默认 INFO
    - 设为 OFF/NONE/DISABLE 时不做任何初始化，完全交给使用方的 logging 配置
    - 使用方已配置 logging（root 或本 logger 已有 handler）时只同步级别，
      不重复添加 handler，日志经 propagate 由使用方统一输出
    """
    level = parse_log_level()
    if level is None:
        return

    logger.setLevel(level)

    # 使用方已配置 logging 时跟随其配置，不重复添加 handler
    if logger.handlers or logging.getLogger().handlers:
        return

    # 未配置过 logging 的使用方：自带控制台 handler，保证默认可见
    configure_logging(log_level=level, name=__name__, propagate=False)


_setup_logging()


class ConfigLoader:
    """配置加载器"""

    _config_dict: dict = {}
    # 归一化 key -> (原始 key, 值)，供动态读取使用，刷新时整体替换
    _dynamic_index: dict[str, tuple[str, Any]] = {}
    # load_config(init_dirs=True) 注入的派生配置项，动态刷新时需要保留
    _injected_keys: set[str] = set()
    _snapshot_at: float = 0.0  # 快照时间点（time.monotonic）
    _refresh_lock = threading.Lock()

    SCHEMA_PATH = os.path.join(os.getcwd(), "schema.py")
    CACHE_TTL = 300  # 秒，5分钟
    # 动态读取的刷新间隔：进程内每 TTL 秒最多回源一次；设为 0 表示每次读取都回源
    DYNAMIC_TTL = int(os.getenv("CONFIG_DYNAMIC_TTL") or CACHE_TTL)

    @staticmethod
    def _get_cache_file(source: str, app_id: str) -> Path:
        """按配置源返回对应的缓存文件路径"""
        return Path(tempfile.gettempdir()) / f"{app_id}_config_cache_{source}.json"

    @classmethod
    def _save_cache(cls, config: dict, cache_file: Path) -> None:
        """将配置写入系统临时目录缓存"""
        try:
            cache_file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
            logger.info("[config] 缓存已写入: %s", cache_file)
        except Exception as e:
            logger.warning("[config] 缓存写入失败（忽略）: %s", e)

    @classmethod
    def _load_cache(cls, cache_file: Path) -> dict | None:
        """读取本地缓存，过期或不存在返回 None"""
        try:
            if cache_file.exists():
                age = time.time() - cache_file.stat().st_mtime
                if age < cls.CACHE_TTL:
                    logger.info(
                        "[config] 使用本地缓存（%ss 前，TTL=%ss）: %s",
                        int(age),
                        cls.CACHE_TTL,
                        cache_file,
                    )
                    return json.loads(cache_file.read_text(encoding="utf-8"))
                logger.info("[config] 缓存已过期（%ss > %ss），重新拉取", int(age), cls.CACHE_TTL)
        except Exception as e:
            logger.warning("[config] 读取缓存失败（忽略）: %s", e)
        return None

    @classmethod
    def _load_remote_with_fallback(cls, loader_func, source: str, app_id: str) -> dict:
        """
        优先读本地缓存（TTL 内），
        缓存过期则拉取远程并更新缓存，
        远程失败则降级使用过期缓存，
        无缓存才真正抛异常。
        """

        cache_file = cls._get_cache_file(source, app_id)  # 统一在这里获取一次

        # 1. 缓存有效，直接返回
        cached = cls._load_cache(cache_file)
        if cached is not None:
            ENV = os.getenv("ENV", default="dev").lower()
            logger.info("[config] ENV: %s，APP_ID: %s", ENV, app_id)
            return cached

        # 2. 尝试拉取远程
        try:
            config = loader_func()
            cls._save_cache(config, cache_file)
            return config
        except Exception as e:
            logger.error("[config] 远程拉取失败: %s", e)

        # 3. 降级：使用过期缓存
        try:
            if cache_file.exists():
                logger.warning("[config] 降级使用过期缓存: %s", cache_file)
                return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception as e2:
            logger.error("[config] 读取过期缓存也失败: %s", e2)

        # 4. 无任何缓存，真正报错
        raise RuntimeError("远程配置拉取失败，且无本地缓存可用，请检查配置中心连接")

    @staticmethod
    def _merge_with_env(source_config: dict) -> dict:
        """只用环境变量覆盖配置源中已有的 key，避免系统环境变量污染业务配置

        启动时由 load_dotenv 从 .env 注入 os.environ 的副本不算环境变量，
        否则 .env 被修改后，重新读取也只会拿到启动时的旧值。
        """
        merged = dict(source_config)
        for k in source_config:
            env_value = os.environ.get(k)
            if env_value is not None and _DOTENV_INJECTED.get(k) != env_value:
                merged[k] = env_value
        return merged

    @classmethod
    def _load_from_nacos(cls) -> dict:
        """从 Nacos 拉取配置，合并环境变量（环境变量优先级更高）"""
        # 按需导入：使用其他配置源时无需安装 nacos 依赖
        from ..client import NacosClient

        APP_ID = os.getenv("APP_ID", default="")
        ENV = os.getenv("ENV", "dev").lower()

        NACOS_SERVER = os.getenv("NACOS_SERVER", default="")
        NACOS_NAMESPACE = os.getenv("NACOS_NAMESPACE", "").lower() or ENV
        NACOS_GROUP = os.getenv("NACOS_GROUP", default="")
        NACOS_USERNAME = os.getenv("NACOS_USERNAME", default="")
        NACOS_PASSWORD = os.getenv("NACOS_PASSWORD", default="")

        logger.info("[config] 从 Nacos 加载配置: %s", NACOS_SERVER)
        logger.info("[config] ENV: %s，APP_ID: %s", ENV, APP_ID)

        if (
            not NACOS_SERVER
            or not NACOS_NAMESPACE
            or not NACOS_GROUP
            or not APP_ID
            or not NACOS_USERNAME
            or not NACOS_PASSWORD
        ):
            raise ValueError(
                "使用 Nacos 时必须配置 NACOS_SERVER、NACOS_NAMESPACE、NACOS_GROUP、APP_ID、NACOS_USERNAME 和 NACOS_PASSWORD"
            )

        nacos_client = NacosClient(
            server=NACOS_SERVER,
            namespace=NACOS_NAMESPACE,
            username=NACOS_USERNAME,
            password=NACOS_PASSWORD,
        )

        try:
            nacos_config = nacos_client.get_dict(APP_ID, NACOS_GROUP)
        finally:
            nacos_client.shutdown()

        if not nacos_config:
            raise Exception(f"Nacos 配置拉取失败: DATA_ID={APP_ID}, GROUP={NACOS_GROUP}")

        nacos_config["APP_ID"] = APP_ID
        nacos_config["ENV"] = NACOS_NAMESPACE

        return cls._merge_with_env(nacos_config)

    @classmethod
    def _load_from_apollo(cls) -> dict:
        """从 Apollo 拉取所有命名空间配置，合并环境变量（环境变量优先级更高）"""
        try:
            from pyapollo.client import ApolloClient  # type: ignore
        except ModuleNotFoundError:
            raise ImportError("请先安装：pip install pyapollo-zenkilan or uv add pyapollo-zenkilan")

        APP_ID = os.getenv("APP_ID", default="")
        ENV = os.getenv("ENV", "DEV").lower()

        APOLLO_META_SERVER_ADDRESS = os.getenv("APOLLO_META_SERVER_ADDRESS", default="")
        APOLLO_APP_SECRET = os.getenv("APOLLO_APP_SECRET", default="")
        APOLLO_CLUSTER = os.getenv("APOLLO_CLUSTER", default="default")

        APOLLO_NAMESPACES = os.getenv("APOLLO_NAMESPACES", "application").split(",")

        logger.info("[config] 从 Apollo 加载配置: %s", APOLLO_META_SERVER_ADDRESS)
        logger.info("[config] ENV: %s，APP_ID: %s", ENV, APP_ID)

        if not APOLLO_META_SERVER_ADDRESS:
            raise ValueError("APOLLO_META_SERVER_ADDRESS 未配置")

        client = ApolloClient(
            meta_server_address=APOLLO_META_SERVER_ADDRESS,
            app_id=APP_ID,
            app_secret=APOLLO_APP_SECRET,
            cluster=APOLLO_CLUSTER,
            env=ENV,
            namespaces=APOLLO_NAMESPACES,
        )

        apollo_config = {}
        for ns in APOLLO_NAMESPACES:
            ns_config = client._cache.get(ns.strip(), {})
            for k, v in ns_config.items():
                apollo_config[k] = str(v) if isinstance(v, dict) else v

        if not apollo_config:
            raise Exception(f"Apollo 配置为空: APP_ID={APP_ID}, NAMESPACES={APOLLO_NAMESPACES}")

        apollo_config["APP_ID"] = APP_ID
        apollo_config["ENV"] = ENV

        return cls._merge_with_env(apollo_config)

    @classmethod
    def _load_from_consul(cls) -> dict:
        """从 Consul KV 拉取配置，合并环境变量（环境变量优先级更高）

        依赖：pip install python-consul2

        KV 路径约定（两种方式二选一）：
          1. 显式指定前缀：CONSUL_PREFIX=myapp/prod/
          2. 自动拼接：{APP_ID}/{ENV}/  →  例如 myapp/dev/

        KV 结构示例：
          myapp/dev/DB_HOST        → "127.0.0.1"
          myapp/dev/DB_PORT        → "5432"
          myapp/dev/feature/ENABLE → "true"   # 子目录 "/" 会被替换为 "_"，key 变为 FEATURE_ENABLE
        """
        # 按需导入：使用其他配置源时无需安装 consul 依赖
        from ..client import ConsulClient

        APP_ID = os.getenv("APP_ID", default="")
        ENV = os.getenv("ENV", default="dev").lower()

        CONSUL_SCHEME = os.getenv("CONSUL_SCHEME", default="http")
        CONSUL_HOST = os.getenv("CONSUL_HOST", default="127.0.0.1")
        CONSUL_PORT = int(os.getenv("CONSUL_PORT", default="8500"))
        CONSUL_TOKEN = os.getenv("CONSUL_TOKEN", default="")
        CONSUL_PREFIX = os.getenv("CONSUL_PREFIX", default="")

        # 优先用 CONSUL_PREFIX，否则自动拼接 {APP_ID}/{ENV}/
        kv_prefix = CONSUL_PREFIX or f"{APP_ID}/{ENV}"

        logger.info("[config] 从 Consul 加载配置: %s:%s", CONSUL_HOST, CONSUL_PORT)
        logger.info("[config] KV prefix: %s", kv_prefix)

        with ConsulClient(
            host=CONSUL_HOST,
            port=CONSUL_PORT,
            scheme=CONSUL_SCHEME,
            token=CONSUL_TOKEN or None,
        ) as consul_client:
            consul_config = consul_client.get_prefix_dict(kv_prefix)

        if not consul_config:
            raise Exception(f"Consul 配置拉取后为空: prefix={kv_prefix}")

        consul_config["APP_ID"] = APP_ID or kv_prefix.strip("/").split("/")[0]
        consul_config["ENV"] = ENV

        return cls._merge_with_env(consul_config)

    @classmethod
    def _load_from_etcd(cls) -> dict:
        """从 etcd 拉取配置，合并环境变量（环境变量优先级更高）

        KV 路径约定（两种方式二选一）：
        1. 显式指定前缀：ETCD_PREFIX=myapp/prod/
        2. 自动拼接：{APP_ID}/{ENV}/  →  例如 myapp/dev/

        KV 结构示例：
        myapp/dev/DB_HOST  → "127.0.0.1"
        myapp/dev/DB_PORT  → "5432"

        Value 支持两种格式：
        1. 直接值：  "127.0.0.1"
        2. 多行 env 格式：
                DB_HOST=127.0.0.1
                DB_PORT=5432
        """
        # 按需导入：使用其他配置源时无需安装 etcd 依赖
        from ..client import EtcdClient

        APP_ID = os.getenv("APP_ID", default="")
        ENV = os.getenv("ENV", default="dev").lower()

        ETCD_HOST = os.getenv("ETCD_HOST", default="127.0.0.1")
        ETCD_PORT = int(os.getenv("ETCD_PORT", default="2379"))
        ETCD_SCHEME = os.getenv("ETCD_SCHEME", default="http")
        ETCD_PREFIX = os.getenv("ETCD_PREFIX", default="")
        ETCD_USERNAME = os.getenv("ETCD_USERNAME", default="")
        ETCD_PASSWORD = os.getenv("ETCD_PASSWORD", default="")

        kv_prefix = ETCD_PREFIX or f"/{APP_ID}/{ENV}"

        logger.info("[config] 从 etcd 加载配置: %s:%s", ETCD_HOST, ETCD_PORT)
        logger.info("[config] KV prefix: %s", kv_prefix)

        def _fetch():
            client = EtcdClient(
                host=ETCD_HOST,
                port=ETCD_PORT,
                protocol=ETCD_SCHEME,
                username=ETCD_USERNAME,
                password=ETCD_PASSWORD,
            )
            with client:
                items = client.get_prefix(kv_prefix)
                if not items:
                    raise Exception(f"etcd KV 配置为空或路径不存在: prefix={kv_prefix}")
                return items

        try:
            kvs = _fetch()
        except Exception as e:
            err_msg = str(e)
            if "user name is empty" in err_msg or "authentication failed" in err_msg:
                raise Exception(
                    f"etcd 认证失败，请检查 ETCD_HOST、ETCD_PORT 和 ETCD_SCHEME 配置。原始错误: {err_msg}"
                ) from e
            raise

        result = {}
        for full_key, value in kvs:
            relative_key = full_key[len(kv_prefix) :]

            lines = value.splitlines()
            if len(lines) > 1 or (len(lines) == 1 and "=" in value):
                for line in lines:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("=", 1)
                    if len(parts) == 2:
                        k, v = parts
                        result[k.strip()] = v.strip()
            else:
                config_key = relative_key.replace("/", "_").upper()
                if config_key:
                    result[config_key] = value

        if not result:
            raise Exception(f"etcd 配置解析后为空: prefix={kv_prefix}")

        result["APP_ID"] = APP_ID or kv_prefix.strip("/").split("/")[0]
        result["ENV"] = ENV

        return cls._merge_with_env(result)

    @classmethod
    def _load_from_local(cls) -> dict:
        """从 .env 读取配置，合并环境变量"""

        APP_ID = os.getenv("APP_ID", default="")
        ENV = os.getenv("ENV", default="dev").lower()

        logger.info("[config] 从 .env 加载配置")
        logger.info("[config] ENV: %s，APP_ID: %s", ENV, APP_ID)

        local_config = dict(dotenv_values(".env"))
        local_config["APP_ID"] = APP_ID
        local_config["ENV"] = ENV
        return cls._merge_with_env(local_config)

    @staticmethod
    def _infer_type(value: str) -> str:
        if not value:  # 加上空值保护
            return "str"
        if value.lower() in ("true", "false"):
            return "bool"
        try:
            int(value)
            return "int"
        except ValueError:
            pass
        try:
            float(value)
            return "float"
        except ValueError:
            pass
        return "str"

    @staticmethod
    def _cast_value(value: str, type_hint: str):
        """将字符串值按类型提示转换为对应的 Python 类型"""
        if not isinstance(value, str):
            return value  # 非字符串（已经是正确类型）直接返回
        if type_hint == "bool":
            return value.lower() == "true"
        if type_hint == "int":
            return int(value)
        if type_hint == "float":
            return float(value)
        return value  # str，保持原样

    @staticmethod
    def _format_key(key: str) -> str:
        return key.replace("-", "_").replace(".", "_").upper()

    @classmethod
    def _build_schema_content(cls, raw: dict) -> str:
        lines = [
            "from pydantic import BaseModel",
            "",
            "",
            "class AppConfig(BaseModel):",
        ]
        if not raw:
            lines.append("    pass")
        for key, value in sorted(raw.items()):
            k = cls._format_key(key)
            t = cls._infer_type(str(value))
            lines.append(f"    {k}: {t}")
        return "\n".join(lines)

    @classmethod
    def _load_schema_module(cls) -> type[AppConfig]:
        """动态加载或重载 schema 模块，返回最新的 AppConfig 类"""
        if "schema" in sys.modules:
            module = importlib.reload(sys.modules["schema"])
        else:
            spec = importlib.util.spec_from_file_location("schema", cls.SCHEMA_PATH)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules["schema"] = module
        return getattr(module, "AppConfig")

    @classmethod
    def sync_schema(cls) -> type[AppConfig]:
        """判断 schema.py 是否存在或发生变化，按需生成，返回最新的 AppConfig 类"""
        new_content = cls._build_schema_content(cls._config_dict)

        if os.path.exists(cls.SCHEMA_PATH):
            with open(cls.SCHEMA_PATH, "r", encoding="utf-8") as f:
                existing_content = f.read()
            if existing_content == new_content:
                logger.info("[config] schema.py 无变化，跳过生成")
            else:
                logger.info("[config] schema.py 已变化，更新生成")
                with open(cls.SCHEMA_PATH, "w", encoding="utf-8") as f:
                    f.write(new_content)
                logger.info("[config] schema.py 更新完成，共 %s 个配置项", len(cls._config_dict))
        else:
            logger.info("[config] schema.py 不存在，生成中")
            with open(cls.SCHEMA_PATH, "w", encoding="utf-8") as f:
                f.write(new_content)
            logger.info("[config] schema.py 生成完成，共 %s 个配置项", len(cls._config_dict))

        return cls._load_schema_module()

    @classmethod
    def _get_dirs(cls, APP_ID: str) -> tuple[str, str]:
        """
        获取应用数据和日志目录
        优先使用环境变量，生产环境用 /data，开发环境自动适配

        Returns:
            tuple[str, str]: (data_dir, log_dir)
        """
        # 1. 环境变量优先（最高优先级）
        data_dir_env = os.environ.get(f"{APP_ID.upper()}_DATA_DIR")
        log_dir_env = os.environ.get(f"{APP_ID.upper()}_LOG_DIR")

        if data_dir_env and log_dir_env:
            os.makedirs(data_dir_env, exist_ok=True)
            os.makedirs(log_dir_env, exist_ok=True)
            return data_dir_env, log_dir_env

        # 2. 检查是否在 Docker 容器中
        in_docker = os.path.exists("/.dockerenv")

        # 3. 根据环境选择基础路径
        if in_docker or sys.platform.startswith("linux"):
            # 生产环境或 Linux 服务器
            # 数据：/data/{APP_ID}/data
            # 日志：/data/logs/{APP_ID}
            data_dir = f"/data/{APP_ID}/data"
            log_dir = f"/data/logs/{APP_ID}"

        elif sys.platform == "darwin":
            # Mac 开发：使用 ~/data
            base = os.path.join(os.path.expanduser("~"), "data", APP_ID)
            data_dir = os.path.join(base, "data")
            log_dir = os.path.join(os.path.expanduser("~"), "data", "logs", APP_ID)

        elif sys.platform == "win32":
            # Windows 开发：使用 D:\data 或 C:\data
            drive = "D:\\" if os.path.exists("D:\\") else "C:\\"
            data_dir = os.path.join(drive, APP_ID, "data")
            log_dir = os.path.join(drive, "logs", APP_ID)
        else:
            # 其他：fallback
            data_dir = os.path.join("/var", "lib", APP_ID, "data")
            log_dir = os.path.join("/var", "log", APP_ID)

        # 确保目录存在
        os.makedirs(data_dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)

        return data_dir, log_dir

    @classmethod
    def _fetch_source_config(cls) -> dict:
        """按 CONFIG_SOURCE 回源拉取配置（不修改内存快照）"""
        CONFIG_SOURCE = os.getenv("CONFIG_SOURCE", "local").lower()
        ENV = os.getenv("ENV", "dev").lower()
        APP_ID = os.getenv("APP_ID", "")
        if not ENV:
            raise ValueError("ENV 未配置")
        if not APP_ID:
            raise ValueError("APP_ID 未设置")

        # local 模式不需要缓存（本地 .env 读取极快）
        if CONFIG_SOURCE == "nacos":
            return cls._load_remote_with_fallback(cls._load_from_nacos, CONFIG_SOURCE, APP_ID)
        if CONFIG_SOURCE == "apollo":
            return cls._load_remote_with_fallback(cls._load_from_apollo, CONFIG_SOURCE, APP_ID)
        if CONFIG_SOURCE == "consul":
            return cls._load_remote_with_fallback(cls._load_from_consul, CONFIG_SOURCE, APP_ID)
        if CONFIG_SOURCE == "etcd":
            return cls._load_remote_with_fallback(cls._load_from_etcd, CONFIG_SOURCE, APP_ID)
        return cls._load_from_local()

    @classmethod
    def _set_config(cls, config: dict) -> None:
        """整体替换内存快照（单次赋值，读方不会看到半成品）"""
        cls._config_dict = config
        cls._dynamic_index = {cls._format_key(k): (k, v) for k, v in config.items()}
        cls._snapshot_at = time.monotonic()

    @classmethod
    def _refresh_snapshot(cls) -> None:
        """按 DYNAMIC_TTL 刷新内存快照

        - TTL 内直接复用，不产生任何 IO
        - 已有其他线程在刷新时不阻塞，继续使用旧快照
        - 回源失败时保留旧快照，不会把调用方的请求打挂
        """
        if cls._snapshot_at and time.monotonic() - cls._snapshot_at < cls.DYNAMIC_TTL:
            return
        # 冷启动（还没有任何快照）时阻塞等待，避免并发请求拿到空快照；
        # 有快照时不阻塞，用旧值先响应，不让请求等配置中心
        if not cls._refresh_lock.acquire(blocking=not cls._snapshot_at):
            return

        try:
            # 拿到锁后二次确认，避免并发线程重复回源
            if cls._snapshot_at and time.monotonic() - cls._snapshot_at < cls.DYNAMIC_TTL:
                return

            try:
                config = cls._fetch_source_config()
            except Exception as e:
                # 失败也让 TTL 生效，避免每个请求都去捶配置中心
                cls._snapshot_at = time.monotonic()
                logger.warning("[config] 动态刷新失败，沿用内存中的旧配置: %s", e)
                return

            # 派生配置（DATA_DIR/LOGS_DIR 等）不在配置源里，刷新时保留
            for k in cls._injected_keys:
                if k in cls._config_dict and k not in config:
                    config[k] = cls._config_dict[k]

            cls._set_config(config)
            logger.info("[config] 动态配置已刷新，共 %s 项", len(config))
        finally:
            cls._refresh_lock.release()

    @classmethod
    def load_config(cls, init_dirs: bool = False) -> AppConfig:
        """
        根据 CONFIG_SOURCE 判断配置来源：
        - nacos  → 从 Nacos 拉取，再合并环境变量
        - apollo → 从 Apollo 拉取，再合并环境变量
        - consul → 从 Consul KV 拉取，再合并环境变量
        - etcd   → 从 etcd KV 拉取，再合并环境变量
        - local（默认）→ 从 .env 读取，再合并环境变量
        """
        config_dict = cls._fetch_source_config()

        if init_dirs:
            # 按需创建目录
            APP_ID = config_dict.get("APP_ID", "")
            data_dir, logs_dir = cls._get_dirs(APP_ID)
            for d in [data_dir, logs_dir]:
                os.makedirs(d, exist_ok=True)
            # 注入到 config_dict，schema 会自动生成这两个字段
            config_dict["DATA_DIR"] = data_dir
            config_dict["LOGS_DIR"] = logs_dir
            cls._injected_keys.update(("DATA_DIR", "LOGS_DIR"))

        cls._set_config(config_dict)

        # 生成/更新 schema.py，并拿到当次运行最新的 AppConfig 类
        LatestAppConfig = cls.sync_schema()

        # 按 schema 字段定义的类型，将字符串值转换为正确的 Python 类型
        typed_config = {}
        for k, v in config_dict.items():
            if k not in LatestAppConfig.model_fields:  # 忽略 schema 中未定义的字段
                continue
            type_hint = cls._infer_type(str(v))
            typed_config[k] = cls._cast_value(str(v), type_hint)

        app_config = LatestAppConfig.model_construct(**typed_config)

        return app_config

    @classmethod
    def reload(cls) -> None:
        """立即回源刷新内存快照（只更新动态读取的数据，不重新生成 schema.py）"""
        cls._snapshot_at = 0.0
        cls._refresh_snapshot()

    @classmethod
    def get_value(cls, key: str, default: Any = _MISSING) -> Any:
        """动态读取单个配置项，适合在请求处理中读取「可能被修改」的参数

        与启动时生成的 AppConfig 快照不同，本方法会按 DYNAMIC_TTL 检查配置源是否变化，
        命中 TTL 时只做一次内存字典查找，不会产生网络或磁盘 IO。

        - 读取优先级与启动时一致：环境变量 > 配置源（nacos/apollo/consul/etcd/.env）
        - key 兼容 `db_host` / `db.host` / `db-host` 三种写法
        - 值的类型转换规则与启动时一致（true/false → bool、整数 → int、小数 → float）

        Args:
            key: 配置项名称，需在配置源中存在
            default: 配置项不存在时返回的默认值；不传且配置项不存在时抛 KeyError

        Returns:
            配置项的值（已按启动时的规则完成类型转换）
        """
        cls._refresh_snapshot()
        entry = cls._dynamic_index.get(cls._format_key(key))
        if entry is None:
            if default is _MISSING:
                raise KeyError(f"配置项不存在: {key}")
            return default
        return cls._cast_value(entry[1], cls._infer_type(str(entry[1])))

    @classmethod
    def get_json_value(cls, key: str, default: Any = _MISSING) -> Any:
        """动态读取 JSON 格式的配置项（如 `{"a": 1}`、`[1, 2]`）

        - 值本身已是 dict/list 时直接返回
        - JSON 解析失败：传了 default 返回 default，否则抛 ValueError
        - 兜底规则同 get_value：配置项不存在时，传了 default 返回 default，否则抛 KeyError
        """
        try:
            value = cls.get_value(key)
        except KeyError:
            if default is _MISSING:
                raise
            return default

        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except ValueError as e:
            if default is _MISSING:
                raise ValueError(f"配置项不是合法 JSON: {key}={value!r}") from e
            logger.warning("[config] 配置项 JSON 解析失败，返回默认值: %s=%r (%s)", key, value, e)
            return default
