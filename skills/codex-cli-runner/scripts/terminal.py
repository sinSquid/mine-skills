"""用本机管道或 Unix 套接字串行分发任务，复用原生 Codex 终端。"""

from contextlib import ExitStack
import hashlib
import json
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time


class Unavailable(Exception):
    """仅在任务发送前报告，调用方可以安全地改用 codex exec。"""


def lock_file(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def pipe_name(state):
    if os.name == "nt":
        suffix = hashlib.sha256(str(state.resolve()).lower().encode()).hexdigest()[:20]
        return rf"\\.\pipe\codex-cli-runner-{suffix}"
    path = str(state / "terminal.sock")
    if len(os.fsencode(path)) >= 104:
        raise Unavailable("Unix 套接字路径过长，请缩短 CODEX_HOME")
    return path


def terminal_command(state, cli):
    worker = [sys.executable, "-B", str(Path(__file__).resolve()), str(state), cli]
    if os.name == "nt":
        if shutil.which("wt.exe"):
            profile = os.getenv("CODEX_CLI_RUNNER_PROFILE")
            return ["wt.exe", "-w", "0", "new-tab", *(["-p", profile] if profile else []),
                    "--title", "Codex CLI Runner", "--suppressApplicationTitle", "-d", str(state), *worker]
        raise Unavailable("找不到 Windows Terminal")
    if os.getenv("TMUX") and shutil.which("tmux"):
        return ["tmux", "new-window", "-n", "Codex CLI Runner", *worker]
    if os.getenv("SSH_CONNECTION") or os.getenv("CI"):
        raise Unavailable("远程或 CI 环境没有活动的 tmux 会话")
    if sys.platform == "darwin" and os.getenv("TERM_PROGRAM") == "iTerm.app":
        script = """on run argv
            tell application "iTerm2"
                tell current window to create tab with default profile command (item 1 of argv)
            end tell
        end run"""
        return ["osascript", "-e", script, shlex.join(worker)]
    if os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"):
        if os.getenv("KONSOLE_VERSION") and shutil.which("konsole"):
            return ["konsole", "--new-tab", "-e", *worker]
        if shutil.which("gnome-terminal"):
            return ["gnome-terminal", "--tab", "--", *worker]
        if shutil.which("konsole"):
            return ["konsole", "--new-tab", "-e", *worker]
    raise Unavailable("未检测到支持自动开标签页的终端，可在目标终端运行 --foreground")


def websocket_client(state):
    sys.path.insert(0, str(state / "lib"))
    try:
        from websockets.sync.client import connect as open_socket
        import websockets
        if not 15 <= int(websockets.__version__.split(".")[0]) < 17:
            raise Unavailable("常驻模式需要 websockets>=15,<17")
        return open_socket
    except ImportError as error:
        raise Unavailable("常驻模式需要 websockets>=15,<17") from error
    finally:
        sys.path.pop(0)


def ensure_key(state):
    key = state / "terminal.key"
    if not key.exists():
        with key.open("xb") as stream:
            stream.write(secrets.token_bytes(32))
    return key.read_bytes()


def connect(state, cli):
    address = pipe_name(state)
    key = ensure_key(state)
    try:
        return Client(address, authkey=key)
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    command = terminal_command(state, cli)
    websocket_client(state)
    launcher = subprocess.Popen(command)
    for _ in range(150):
        time.sleep(0.1)
        try:
            return Client(address, authkey=key)
        except (FileNotFoundError, ConnectionRefusedError):
            if launcher.poll() not in (None, 0):
                break
    raise Unavailable(f"常驻 CLI 启动失败，请检查终端和 {state / 'server.log'}")


def dispatch(state, cli, request):
    with (state / "client.lock").open("a+b") as lock:
        try:
            lock_file(lock)
        except OSError:
            sys.exit("常驻 CLI 正在处理其他任务。")
        with connect(state, cli) as conn:
            conn.send_bytes(json.dumps(request).encode())
            while True:
                event = json.loads(conn.recv_bytes())
                if "error" in event:
                    sys.exit(event["error"])
                if "done" in event:
                    return
                yield event


class Server:
    def __init__(self, ws, cli, url, process):
        self.process = process
        self.ws = ws
        self.cli = cli
        self.url = url
        self.ui = None
        self.session = None
        self.sequence = 0
        self.conn = None
        self.call("initialize", {"clientInfo": {"name": "codex-cli-runner", "version": "1"}})
        self.send({"method": "initialized"})

    def send(self, message):
        self.ws.send(json.dumps(message))

    def receive(self):
        while True:
            try:
                message = json.loads(self.ws.recv(timeout=0.25))
            except TimeoutError:
                if self.conn and self.conn.poll():
                    raise ConnectionAbortedError("任务调用方已断开")
                continue
            if "method" in message and "id" in message:
                self.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported"}})
                continue
            return message

    def call(self, method, params):
        self.sequence += 1
        self.send({"id": self.sequence, "method": method, "params": params})
        while True:
            message = self.receive()
            if message.get("id") == self.sequence:
                if "error" in message:
                    raise RuntimeError(message["error"]["message"])
                return message["result"]

    def emit(self, **event):
        self.conn.send_bytes(json.dumps(event).encode())

    def watch_ui(self, ui):
        ui.wait()
        if ui is self.ui:
            self.ws.close()
            self.process.terminate()
            os._exit(0)

    def show(self, task, session):
        if not self.ui or session != self.session:
            if self.ui:
                previous, self.ui = self.ui, None
                previous.terminate()
                previous.wait()
            self.ui = subprocess.Popen([self.cli, "--remote", self.url,
                                        "--remote-auth-token-env", "RUNNER_TOKEN",
                                        "-C", task["cwd"], *(["resume", session] if session else [])],
                                       cwd=task["cwd"])
            self.session = session
            threading.Thread(target=self.watch_ui, args=(self.ui,), daemon=True).start()
            time.sleep(1)
            if self.ui.poll() is not None:
                raise RuntimeError("Codex 交互界面启动失败。")
        if self.conn:
            self.emit(status=f"Codex CLI PID {self.ui.pid}")

    def run(self, task):
        if task.get("start") and not self.ui:
            self.show(task, None)
            return
        if task.get("start"):
            self.call("config/read", {})
            self.emit(status=f"Codex CLI PID {self.ui.pid}")
            return
        if self.session:
            current = self.call("thread/read", {"threadId": self.session})["thread"]
            if current["status"]["type"] == "active":
                raise RuntimeError("请等待交互任务结束后再分发。")
        params = {"cwd": task["cwd"], "sandbox": task["mode"], "approvalPolicy": "never"}
        resume = task["resume"]
        if resume:
            params["threadId"] = resume
        info = self.call("thread/resume" if resume else "thread/start", params)
        session = info["thread"]["id"]
        expected = "workspaceWrite" if task["mode"] == "workspace-write" else "readOnly"
        if (info["sandbox"]["type"] != expected or info["approvalPolicy"] != "never"
                or Path(info["cwd"]) != Path(task["cwd"]) or (resume and resume != session)):
            raise RuntimeError("CLI 返回的项目、权限或会话不匹配。")
        if info["thread"].get("status", {}).get("type") == "active":
            raise RuntimeError("当前 Codex 会话仍在执行任务。")
        self.emit(type="thread.started", thread_id=session)
        turn = self.call("turn/start", {"threadId": session, "input": [
            {"type": "text", "text": task["instructions"]}]})["turn"]["id"]
        try:
            self.show(task, session)
            while True:
                message = self.receive()
                data = message.get("params", {})
                if data.get("threadId") != session:
                    continue
                method = message.get("method")
                if method == "turn/completed" and data["turn"]["id"] == turn:
                    result = data["turn"]
                    if result["status"] != "completed":
                        raise RuntimeError((result.get("error") or {}).get("message", result["status"]))
                    self.emit(type="turn.completed")
                    return
                if method == "item/completed" and data.get("turnId") == turn:
                    item = data["item"]
                    if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                        self.emit(type="item.completed", item={"type": "agent_message", "text": item["text"]})
                    elif item["type"] == "commandExecution":
                        self.emit(status=f"命令结束 · 退出码 {item.get('exitCode')}")
                    elif item["type"] == "fileChange":
                        self.emit(status=f"文件变更 · {len(item['changes'])} 项")
        except (ConnectionError, EOFError):
            self.conn = None
            self.call("turn/interrupt", {"threadId": session, "turnId": turn})
            raise


def serve(state, cli, directory=None):
    os.environ.update(CODEX_CLI_RUNNER_ACTIVE="1", RUST_LOG="error")
    os.environ.pop("CODEX_THREAD_ID", None)
    open_socket = websocket_client(state)
    address = pipe_name(state)
    if Path(cli).suffix.lower() == ".cmd":
        native = Path(cli).parent.glob(
            "node_modules/@openai/codex/node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe")
        cli = str(next(native, cli))
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        url = f"ws://127.0.0.1:{port.getsockname()[1]}"
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    with ExitStack() as stack:
        lock = stack.enter_context((state / "server.lock").open("a+b"))
        try:
            lock_file(lock)
        except OSError:
            sys.exit("已有常驻 CLI，请使用 --start 检查。")
        if os.name != "nt" and Path(address).is_socket():
            Path(address).unlink()
        process = subprocess.Popen([cli, "app-server", "--listen", url, "--ws-auth",
                                    "capability-token", "--ws-token-sha256", digest],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=stack.enter_context((state / "server.log").open("w")))
        stack.callback(process.terminate)
        os.environ["RUNNER_TOKEN"] = token
        for _ in range(80):
            if process.poll() is not None:
                sys.exit("启动失败，查看 server.log")
            try:
                ws = open_socket(url, additional_headers={"Authorization": f"Bearer {token}"},
                                 proxy=None, max_size=None)
                break
            except ConnectionRefusedError:
                time.sleep(0.1)
        else:
            sys.exit("CLI 启动超时")
        stack.callback(ws.close)
        server = Server(ws, cli, url, process)
        listener = stack.enter_context(Listener(address, authkey=ensure_key(state)))
        if directory:
            server.show({"cwd": str(directory)}, None)
        while process.poll() is None:
            with listener.accept() as conn:
                server.conn = conn
                try:
                    server.run(json.loads(conn.recv_bytes()))
                    server.emit(done=True)
                except (EOFError, ConnectionError):
                    pass
                except RuntimeError as error:
                    server.emit(error=str(error)[:300])
                finally:
                    server.conn = None


if __name__ == "__main__":
    try:
        serve(Path(sys.argv[1]), sys.argv[2])
    except Unavailable as error:
        sys.exit(str(error))
