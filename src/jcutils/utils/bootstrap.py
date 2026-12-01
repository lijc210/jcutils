from pathlib import Path


def initialize() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError as exc:
        raise RuntimeError("[bootstrap] python-dotenv 未安装，请执行 uv add python-dotenv") from exc

    env_file = Path.cwd() / ".env"

    if not env_file.is_file():
        print(f"[bootstrap] .env 文件不存在，跳过加载：{env_file}")
        return

    if not load_dotenv(env_file, override=False):
        print(f"[bootstrap] .env 文件未加载任何环境变量，跳过：{env_file}")
        return

    print("[bootstrap] .env 环境变量加载完成")
