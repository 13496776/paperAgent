"""Start a local PaperAgent test environment on Windows, macOS or Linux."""
import argparse
import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "paperagent.config.json"
EXAMPLE = ROOT / "paperagent.config.example.json"
JWT_KEY_FILE = ROOT / ".paperagent-jwt-key"


@contextmanager
def compose_config_override(root=ROOT):
    """Forward launcher config without writing credential values to the override."""
    from corecoder.runtime_config import FIELDS

    # Compose owns database/Redis addresses; legacy SQLite/Chroma settings do not
    # apply to this PostgreSQL deployment.
    ignored = {"database_url", "redis_url", "sqlite_path", "chroma_path"}
    environment = {value: None for key, value in FIELDS.items() if key not in ignored}
    volumes = []
    for variable, target in (("PAPER_EMBED_MODEL", "/paperagent-models/embedding"),
                             ("PAPER_RERANK_MODEL", "/paperagent-models/reranker")):
        value = os.environ.get(variable, "").strip()
        if not value:
            continue
        path = Path(value).expanduser()
        candidate = path if path.is_absolute() else root / path
        explicitly_local = (path.is_absolute() or PureWindowsPath(value).is_absolute()
                            or value.startswith(("./", "../", ".\\", "..\\", "~")))
        if candidate.exists() or explicitly_local:
            if not candidate.is_dir():
                raise ValueError(f"{variable} local model directory does not exist or is not a directory: {value}")
            volumes.append({"type": "bind", "source": str(candidate.resolve()).replace("$", "$$"),
                            "target": target, "read_only": True,
                            "bind": {"create_host_path": False}})
            environment[variable] = target
    override = {"services": {"agent": {"environment": environment, "volumes": volumes}}}
    fd, temporary = tempfile.mkstemp(prefix="paperagent-compose-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(override, output, ensure_ascii=False)
        yield temporary
    finally:
        os.unlink(temporary)


def local_jwt_key(path=JWT_KEY_FILE):
    """Persist the local signing key so unexpired tokens survive a restart."""
    if path.exists():
        key = path.read_text(encoding="utf-8").strip()
        if not key:
            raise RuntimeError(f"Local JWT key file is empty: {path}")
        return key
    fd, temporary = tempfile.mkstemp(prefix=".paperagent-jwt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(secrets.token_urlsafe(48))
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
        key = path.read_text(encoding="utf-8").strip()
        if not key:
            raise RuntimeError(f"Local JWT key file is empty: {path}")
        return key
    finally:
        os.unlink(temporary)


def check_port(port):
    with socket.socket() as sock:
        sock.settimeout(0.5)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"Port {port} is already in use. Stop the existing service and retry.")


def wait_for_http(url, process, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Service exited with code {process.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.25)
    raise RuntimeError(f"Service did not respond within {timeout} seconds: {url}")


def ensure_redis(url):
    import redis

    client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    try:
        client.ping()
        return None
    except redis.RedisError as exc:
        if url not in ("redis://127.0.0.1:6379/0", "redis://localhost:6379/0") or not shutil.which("docker"):
            raise RuntimeError("Redis is unavailable. Start Redis and check redis_url in the configuration.") from exc
    name = "paperagent-local-" + secrets.token_hex(4)
    result = subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1:6379:6379", "-v", "paperagent-redis-data:/data", "redis:7", "redis-server", "--appendonly", "yes"],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError("Could not start Redis with Docker. Start Redis manually and retry.")
    try:
        for _ in range(40):
            try:
                client.ping()
                return name
            except redis.RedisError:
                time.sleep(0.25)
        raise RuntimeError("Redis container started but did not respond")
    except BaseException:
        subprocess.run(["docker", "stop", name], capture_output=True, check=False)
        raise


def stop_process(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def main():
    parser = argparse.ArgumentParser(description="Start the PaperAgent local test environment")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--setup", action="store_true", help="install Python and frontend dependencies, then exit")
    actions.add_argument("--check", action="store_true", help="run Python tests and frontend build, then exit")
    actions.add_argument("--detach", action="store_true", help="start Compose in the background")
    actions.add_argument("--stop", action="store_true", help="stop Compose without deleting data volumes")
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.stop:
        if not shutil.which("docker"):
            raise RuntimeError("Install Docker with the Compose plugin before stopping the workbench")
        if not os.environ.get("DATABASE_PASSWORD"):
            raise RuntimeError("Set DATABASE_PASSWORD before stopping the workbench")
        if not os.environ.get("CORECODER_JWT_KEY"):
            # Compose validates this variable even for down; its value is not
            # used by any container during shutdown. Do not create a key file.
            os.environ["CORECODER_JWT_KEY"] = "compose-stop-placeholder-not-used-by-containers"
        subprocess.run(["docker", "compose", "-f", str(ROOT / "java-backend" / "compose.yaml"), "down"],
                       check=True, cwd=ROOT)
        return
    if args.setup:
        npm = shutil.which("npm")
        if not npm:
            raise RuntimeError("Install Node.js and npm before running --setup")
        subprocess.run([sys.executable, "-m", "pip", "install", "-e", ".[web,papers,dev]", "fakeredis[lua]"],
                       check=True, cwd=ROOT)
        subprocess.run([npm, "ci"], check=True, cwd=ROOT / "web")
        return
    node = shutil.which("node")
    vite = ROOT / "web" / "node_modules" / "vite" / "bin" / "vite.js"
    if args.check:
        if not node or not vite.is_file():
            raise RuntimeError("Install Node.js, then run: cd web && npm ci")
        from corecoder.runtime_config import FIELDS

        test_env = os.environ.copy()
        for name in FIELDS.values():
            test_env.pop(name, None)
        test_env.pop("PAPER_CONFIG_PATH", None)
        test_env["PAPER_DISABLE_CONFIG"] = "1"
        subprocess.run([sys.executable, "-m", "pytest", "tests/", "-q", "-rs"], check=True, cwd=ROOT, env=test_env)
        subprocess.run([node, "--test", "tests/workflowSync.test.mjs", "tests/batchUpload.test.mjs", "tests/idempotency.test.mjs"], check=True, cwd=ROOT / "web")
        vue_tsc = ROOT / "web" / "node_modules" / "vue-tsc" / "bin" / "vue-tsc.js"
        subprocess.run([node, str(vue_tsc), "--noEmit"], check=True, cwd=ROOT / "web")
        subprocess.run([node, str(vite), "build"], check=True, cwd=ROOT / "web")
        return
    if not CONFIG.exists():
        # Exclusive creation preserves an existing file if two launchers start together.
        with CONFIG.open("x", encoding="utf-8") as output:
            output.write(EXAMPLE.read_text(encoding="utf-8"))
        print(f"Created {CONFIG}. Fill in an API key and model paths, then run this command again.")
        return
    from corecoder.runtime_config import apply_runtime_config

    apply_runtime_config(CONFIG)
    if not os.environ.get("OPENAI_API_KEY") and not os.environ.get("DEEPSEEK_API_KEY"):
        raise RuntimeError("Set deepseek_api_key or openai_api_key in paperagent.config.json")
    size = int(os.environ.get("PAPER_CHUNK_SIZE", "1024"))
    overlap = int(os.environ.get("PAPER_CHUNK_OVERLAP", "50"))
    threshold = float(os.environ.get("PAPER_RERANK_THRESHOLD", "0.3"))
    if size <= 0 or not 0 <= overlap < size or not 0 <= threshold <= 1:
        raise ValueError("Check chunk_size, chunk_overlap and rerank_threshold in the configuration")
    if int(os.environ.get("PAPER_RETRIEVAL_LIMIT", "5")) < 1 or int(os.environ.get("PAPER_RETRIEVAL_CANDIDATES", "30")) < 1:
        raise ValueError("retrieval_limit and retrieval_candidates must be positive")
    timeout = float(os.environ.get("PAPER_LLM_TIMEOUT", "60"))
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("llm_timeout_seconds must be positive and finite")
    retrieval_timeout = float(os.environ.get("PAPER_RETRIEVAL_TIMEOUT", "180"))
    if not math.isfinite(retrieval_timeout) or retrieval_timeout <= 0:
        raise ValueError("retrieval_timeout_seconds must be positive and finite")
    arxiv_interval = float(os.environ.get("PAPER_ARXIV_SEARCH_INTERVAL", "10"))
    if not math.isfinite(arxiv_interval) or arxiv_interval < 3:
        raise ValueError("arxiv_search_interval_seconds must be finite and at least 3")
    arxiv_timeout = float(os.environ.get("PAPER_ARXIV_API_TIMEOUT", "20"))
    if not math.isfinite(arxiv_timeout) or arxiv_timeout <= 0:
        raise ValueError("arxiv_api_timeout_seconds must be positive and finite")
    if not shutil.which("docker"):
        raise RuntimeError("Install Docker with the Compose plugin before starting the workbench")
    if not os.environ.get("DATABASE_PASSWORD"):
        raise RuntimeError("Set DATABASE_PASSWORD before starting the workbench")
    if "CORECODER_JWT_KEY" not in os.environ:
        os.environ["CORECODER_JWT_KEY"] = local_jwt_key()
    check_port(3000)
    with compose_config_override() as override:
        command = ["docker", "compose", "-f", str(ROOT / "java-backend" / "compose.yaml"),
                   "-f", override, "up", "--build"]
        if args.detach:
            subprocess.run([*command, "-d"], check=True, cwd=ROOT)
            print("PaperAgent containers started. Open http://127.0.0.1:3000/ when ready.", flush=True)
            return
        process = None
        try:
            process = subprocess.Popen(command, cwd=ROOT)
            wait_for_http("http://127.0.0.1:3000/", process, timeout=600)
            print("PaperAgent is ready at http://127.0.0.1:3000/ . Press Ctrl+C to stop.", flush=True)
            webbrowser.open("http://127.0.0.1:3000/")
            exit_code = process.wait()
            if exit_code:
                raise RuntimeError(f"Compose exited with code {exit_code}")
        finally:
            stop_process(process)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except (RuntimeError, ValueError, TypeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
