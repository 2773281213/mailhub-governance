#!/usr/bin/env python3
"""MailHub 一键本地启动器：自动准备 .env、可选初始化演示数据并启动服务。

用法：
    python scripts/run_local.py                     # 读取或自动生成 .env 后启动
    python scripts/run_local.py --demo              # 写入合成演示数据并启动（不碰真实库）
    python scripts/run_local.py --port 8020 --open  # 指定端口并自动打开浏览器
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env"
PLACEHOLDER = "replace-with-a-long-random-secret"


def load_dotenv(path: Path = ENV_FILE) -> bool:
    """从 .env 加载尚未设置的环境变量，不覆盖外部已显式传入的值。"""
    if not path.exists():
        return False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)
    return True


def ensure_env_file(path: Path = ENV_FILE, *, port: int = 8018) -> bool:
    """没有 .env 或密钥仍是占位值时，自动生成安全的本地 .env。返回是否写入了新文件。"""
    if path.exists():
        text = path.read_text(encoding="utf-8")
        if f"MAILHUB_SECRET={PLACEHOLDER}" in text:
            fresh = secrets.token_urlsafe(48)
            path.write_text(text.replace(f"MAILHUB_SECRET={PLACEHOLDER}", f"MAILHUB_SECRET={fresh}", 1),
                            encoding="utf-8")
            print(f"[MailHub] 检测到 .env 中的占位密钥，已自动替换为随机密钥：{path}", flush=True)
            return True
        return False

    secret = secrets.token_urlsafe(48)
    content = (
        "# 由 scripts/run_local.py 自动生成的本地配置（已由 .gitignore 排除）\n"
        f"MAILHUB_SECRET={secret}\n"
        "MAILHUB_DB=data/mailhub.db\n"
        "MAILHUB_TZ=Asia/Shanghai\n"
        f"MAILHUB_PUBLIC_URL=http://127.0.0.1:{port}\n"
    )
    path.write_text(content, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    print(f"[MailHub] 已自动生成本地配置文件 {path}", flush=True)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="MailHub 本地一键启动器")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8018, help="监听端口（默认 8018）")
    parser.add_argument("--demo", action="store_true", help="使用 data/demo.db 合成演示数据启动")
    parser.add_argument("--demo-count", type=int, default=120, help="演示邮件数（默认 120）")
    parser.add_argument("--demo-password", default="demo-pass-2026", help="演示模式管理密码")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))

    if args.demo:
        os.environ.setdefault("MAILHUB_SECRET", "demo-secret-not-for-production-0123456789")
        os.environ["MAILHUB_DB"] = str(ROOT / "data" / "demo.db")
        os.environ.setdefault("MAILHUB_PUBLIC_URL", f"http://{args.host}:{args.port}")
        import subprocess
        cmd = [
            sys.executable, str(ROOT / "scripts" / "seed_demo.py"),
            "--db", str(ROOT / "data" / "demo.db"),
            "--count", str(args.demo_count),
            "--admin-password", args.demo_password,
            "--reset",
        ]
        res = subprocess.run(cmd, cwd=ROOT, env=os.environ.copy())
        if res.returncode != 0:
            return res.returncode
        print(f"[MailHub] 演示模式已就绪：访问 http://{args.host}:{args.port} ，密码为 --demo-password 指定值",
              flush=True)
    else:
        if not os.environ.get("MAILHUB_SECRET"):
            ensure_env_file(port=args.port)
            load_dotenv()
        os.environ.setdefault("MAILHUB_PUBLIC_URL", f"http://{args.host}:{args.port}")

    if args.open:
        url = f"http://{args.host}:{args.port}"
        threading.Thread(
            target=lambda: (time.sleep(1.5), webbrowser.open(url)),
            daemon=True,
        ).start()

    import uvicorn
    uvicorn.run("app:app", host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
