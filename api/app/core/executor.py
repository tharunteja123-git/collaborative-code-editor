import os
import shutil
import subprocess
import tempfile
import time
import docker
from docker.errors import ContainerError, APIError, DockerException
from docker.types import Ulimit

LANGUAGE_IMAGES = {
    "python": "collab-exec-python:latest",
    "javascript": "collab-exec-node:latest",
    "node": "collab-exec-node:latest",
}

RUN_COMMANDS = {
    "python": ["python3", "-c"],
    "javascript": ["-e"],
    "node": ["-e"],
}

MEMORY_LIMIT = "128m"
CPU_QUOTA = 50000     
TIMEOUT_SECONDS = 5

_client = None


def _get_docker_client():
    global _client
    if _client is None:
        _client = docker.from_env()
    return _client


def run_code(code: str, language: str) -> dict:
    if language not in LANGUAGE_IMAGES:
        return {
            "stdout": "",
            "stderr": f"Unsupported language: {language}",
            "exit_code": None,
            "timed_out": False,
            "execution_time_ms": 0,
        }

    image = LANGUAGE_IMAGES[language]
    command = RUN_COMMANDS[language] + [code]

    start = time.monotonic()
    container = None
    timed_out = False
    stdout = ""
    stderr = ""
    exit_code = None

    try:
        client = _get_docker_client()
        container = client.containers.run(
            image=image,
            command=command,
            detach=True,
            mem_limit=MEMORY_LIMIT,
            memswap_limit=MEMORY_LIMIT,   # prevents swap from bypassing the memory cap
            cpu_quota=CPU_QUOTA,
            network_disabled=True,        # no outbound network from inside the sandbox
            ulimits=[Ulimit(name="nproc", soft=64, hard=64)],  # cap forked processes
            security_opt=["no-new-privileges"],
            read_only=True,
            tmpfs={"/tmp": "size=16m"},
        )

        try:
            result = container.wait(timeout=TIMEOUT_SECONDS)
            exit_code = result.get("StatusCode")
        except Exception:
            # container exceeded the wall-clock timeout -> kill it
            timed_out = True
            container.kill()

        logs = container.logs(stdout=True, stderr=False).decode("utf-8", errors="replace")
        err_logs = container.logs(stdout=False, stderr=True).decode("utf-8", errors="replace")
        stdout, stderr = logs, err_logs

    except DockerException:
        return _run_subprocess_fallback(code, language)
    except ContainerError as e:
        stderr = str(e)
    except APIError as e:
        stderr = f"Docker API error: {e}"
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass

    elapsed_ms = int((time.monotonic() - start) * 1000)

    return {
        "stdout": stdout,
        "stderr": stderr if not timed_out else stderr + "\n[Execution timed out and was terminated]",
        "exit_code": exit_code,
        "timed_out": timed_out,
        "execution_time_ms": elapsed_ms,
    }

def _run_subprocess_fallback(code: str, language: str) -> dict:
    start = time.monotonic()

    if language == "python":
        binary = shutil.which("python3") or shutil.which("python")
        filename = "main.py"
        cmd = [binary, filename] if binary else None
    elif language in ("javascript", "node"):
        binary = shutil.which("node")
        filename = "index.js"
        cmd = [binary, filename] if binary else None
    else:
        return {
            "stdout": "",
            "stderr": f"Unsupported language: {language}",
            "exit_code": None,
            "timed_out": False,
            "execution_time_ms": 0,
        }

    if not cmd:
        return {
            "stdout": "",
            "stderr": f"Runtime not installed on host for '{language}'",
            "exit_code": 1,
            "timed_out": False,
            "execution_time_ms": int((time.monotonic() - start) * 1000),
        }

    # Avoid passing secrets/environment variables from the server process
    clean_env = {
        key: val
        for key, val in os.environ.items()
        if key in ("PATH", "LANG", "LC_ALL", "TERM")
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        script_path = os.path.join(tmpdir, filename)
        with open(script_path, "w", encoding="utf-8") as handle:
            handle.write(code)

        try:
            proc = subprocess.run(
                cmd,
                cwd=tmpdir,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
            )
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return {
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "exit_code": proc.returncode,
                "timed_out": False,
                "execution_time_ms": elapsed_ms,
            }
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            out = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            err = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            return {
                "stdout": out,
                "stderr": f"{err}\n[Execution timed out and was terminated]".strip(),
                "exit_code": None,
                "timed_out": True,
                "execution_time_ms": elapsed_ms,
            }