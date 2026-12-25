"""用本机管道或 Unix 套接字分发任务，不同临时会话并行，同一会话串行。"""

from collections import deque
from contextlib import ExitStack
from queue import Empty, Queue
from threading import Event, Lock, Thread
import hashlib
import json
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener, answer_challenge, deliver_challenge
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time

from runner_defaults import CLI_ARGS, EFFORT, MODEL, TIER, cli_environment, project_config


START_TIMEOUT = 15
RPC_TIMEOUT = 30


class Unavailable(Exception):
    """仅在任务发送前报告，调用方可以安全地改用 codex exec。"""


class RPCError(RuntimeError):
    """An explicit error response from the CLI, not a lost response."""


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
        return rf"\\.\pipe\codex-cli-runner-v3-{suffix}"
    path = str(state / "terminal-v3.sock")
    if len(os.fsencode(path)) >= 104:
        raise Unavailable("Unix 套接字路径过长，请缩短 CODEX_HOME")
    return path


def terminal_command(state, cli):
    worker = [sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()), str(state), cli]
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
    if sys.platform == "darwin":
        return worker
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
    if command[0] == sys.executable:
        with (state / "runner-v3.log").open("w") as log:
            launcher = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=log)
    else:
        launcher = subprocess.Popen(command)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(0.1)
        try:
            return Client(address, authkey=key)
        except (FileNotFoundError, ConnectionRefusedError):
            if launcher.poll() not in (None, 0):
                break
    raise Unavailable(f"常驻 CLI 启动失败，请检查终端和 {state / 'server-v3.log'}")


def dispatch(state, cli, request):
    address = pipe_name(state)
    try:
        key = (state / "terminal.key").read_bytes()
        if len(key) != 32:
            raise FileNotFoundError("实例密钥尚未写入")
        conn = Client(address, authkey=key)
    except (FileNotFoundError, ConnectionRefusedError):
        if request.get("action") == "reuse":
            raise Unavailable("常驻 CLI 不可用，无法复用当前会话。") from None
        conn = start_locked(state, cli)
    with conn:
        conn.send_bytes(json.dumps(request).encode())
        while True:
            event = json.loads(conn.recv_bytes())
            if "error" in event:
                sys.exit(event["error"])
            if "done" in event:
                return
            yield event


def start_locked(state, cli):
    deadline = time.monotonic() + START_TIMEOUT
    with (state / "client.lock").open("a+b") as lock:
        while True:
            try:
                lock_file(lock)
                break
            except (PermissionError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise Unavailable("等待常驻 CLI 启动锁超时")
                time.sleep(0.1)
        return connect(state, cli)


class Server:
    """One WebSocket reader routes RPC replies by ID and notifications by thread."""

    def __init__(self, ws, process):
        self.ws = ws
        self.process = process
        self.lock = Lock()
        self.pending = {}
        self.channels = {}
        self.sequence = 0
        self.closed = Event()
        Thread(target=self.receive, daemon=True).start()
        self.call("initialize", {"clientInfo": {"name": "codex-cli-runner", "version": "1"}})
        self.send({"method": "initialized"})

    def send(self, message):
        self.ws.send(json.dumps(message))

    def receive(self):
        try:
            while True:
                message = json.loads(self.ws.recv())
                if "method" in message and "id" in message:
                    self.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported"}})
                    continue
                with self.lock:
                    if "id" in message:
                        channel = self.pending.get(message["id"])
                    elif message.get("method") in ("turn/completed", "item/completed"):
                        channel = self.channels.get(message["params"]["threadId"])
                    else:
                        continue
                    if channel is not None:
                        channel.put(message)
        finally:
            with self.lock:
                self.closed.set()
                for channel in [*self.pending.values(), *self.channels.values()]:
                    channel.put(None)

    def call(self, method, params):
        reply = Queue()
        with self.lock:
            if self.closed.is_set():
                raise RuntimeError("常驻 CLI 连接已关闭")
            self.sequence += 1
            request_id = self.sequence
            self.pending[request_id] = reply
        try:
            self.send({"id": request_id, "method": method, "params": params})
            try:
                message = reply.get(timeout=RPC_TIMEOUT)
            except Empty:
                raise TimeoutError(f"{method} 等待 CLI 确认超时，请核对现场。") from None
            if message is None:
                raise RuntimeError("常驻 CLI 连接中断")
            if "error" in message:
                raise RPCError(message["error"]["message"])
            return message["result"]
        finally:
            with self.lock:
                self.pending.pop(request_id)


def emit(conn, **event):
    conn.send_bytes(json.dumps(event).encode())


class Session:
    """A FIFO with at most one active worker. Idle sessions retain only context."""

    def __init__(self, server):
        self.server = server
        self.thread_id = None
        self.jobs = deque()
        self.lock = Lock()
        self.uncertain = False

    def check_ready(self):
        # The caller holds the session lock.
        if self.uncertain:
            raise RuntimeError("上轮执行状态未确认，当前 CLI 会话暂停执行。")
        if self.server.closed.is_set():
            raise RuntimeError("常驻 CLI 连接已关闭。")
        if not self.thread_id:
            raise RuntimeError("目标 CLI 会话尚未创建。")

    def set_uncertain(self, uncertain):
        with self.lock:
            self.uncertain = uncertain

    def submit(self, conn, task, *, reuse=False):
        with self.lock:
            if reuse:
                self.check_ready()
            if self.jobs:
                emit(conn, status="同一 CLI 会话正在执行任务，已排队。")
            self.jobs.append((conn, task))
            if len(self.jobs) == 1:
                Thread(target=self.drain, daemon=True).start()

    def drain(self):
        while True:
            with self.lock:
                conn, task = self.jobs[0]
            with conn:
                try:
                    if not conn.poll():
                        self.run(conn, task)
                        emit(conn, done=True)
                except Exception as error:
                    try:
                        emit(conn, error=str(error)[:300])
                    except OSError:
                        pass
            with self.lock:
                self.jobs.popleft()
                if not self.jobs:
                    return

    def run(self, conn, task):
        if self.uncertain:
            raise RuntimeError("上轮执行状态未确认，当前 CLI 会话暂停执行。")
        parent = task.get("parent")
        session = self.thread_id
        if not session:
            info = self.server.call("thread/start", {
                "cwd": task["cwd"], "sandbox": task["mode"], "approvalPolicy": "never",
                "model": MODEL, "serviceTier": TIER, "ephemeral": True,
                "config": project_config(task["root"])})
            thread = info["thread"]
            expected = "workspaceWrite" if task["mode"] == "workspace-write" else "readOnly"
            if (thread.get("ephemeral") is not True or thread.get("path") is not None
                    or info["sandbox"]["type"] != expected or info["approvalPolicy"] != "never"
                    or Path(info["cwd"]) != Path(task["cwd"])):
                raise RuntimeError("CLI 未确认临时模式、目录或权限，已停止。")
            session = thread["id"]
            with self.lock:
                self.thread_id = session
        label = parent[-8:] if parent else "standalone"
        print(f"[{label}] {task['cwd']} · {task['branch']} · {task['mode']}", flush=True)
        emit(conn, type="thread.started", thread_id=session)
        events = Queue()
        with self.server.lock:
            self.server.channels[session] = events
        try:
            self.turn(conn, task, session, events)
        finally:
            with self.server.lock:
                self.server.channels.pop(session, None)

    def turn(self, conn, task, session, events):
        try:
            turn = self.server.call("turn/start", {
                "threadId": session, "model": MODEL, "effort": EFFORT, "serviceTier": TIER,
                "input": [{"type": "text", "text": task["instructions"]}],
            })["turn"]["id"]
            if not turn:
                raise RuntimeError("CLI 未返回本轮执行 ID。")
        except RPCError:
            raise
        except Exception:
            self.set_uncertain(True)
            raise
        try:
            result = self.wait_turn(events, turn, conn)
        except (OSError, EOFError):
            self.set_uncertain(True)
            try:
                self.server.call("turn/interrupt", {"threadId": session, "turnId": turn})
            except Exception:
                # A failed interrupt still allows the turn to finish on its own.
                pass
            self.wait_turn(events, turn)
            self.set_uncertain(False)
            raise
        except Exception:
            self.set_uncertain(True)
            raise
        # Losing the caller after this point cannot leave a running turn behind.
        if result["status"] != "completed":
            raise RuntimeError((result.get("error") or {}).get("message", result["status"]))
        emit(conn, type="turn.completed")

    def wait_turn(self, events, turn, conn=None):
        while True:
            if conn is not None and conn.poll():
                raise ConnectionAbortedError("任务调用方已断开")
            try:
                message = events.get(timeout=0.25 if conn is not None else None)
            except Empty:
                continue
            if message is None:
                raise RuntimeError("常驻 CLI 连接中断")
            data = message["params"]
            method = message["method"]
            if method == "turn/completed" and data["turn"]["id"] == turn:
                return data["turn"]
            if conn is not None and method == "item/completed" and data.get("turnId") == turn:
                item = data["item"]
                if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                    emit(conn, type="item.completed", item={"type": "agent_message", "text": item["text"]})


class Router:
    """Serialize binding changes and enqueueing, never wait for RPCs under the lock."""

    def __init__(self, server):
        self.server = server
        self.bindings = {}
        self.lock = Lock()

    def submit(self, conn, task):
        emit(conn, status=f"Codex CLI PID {self.server.process.pid}")
        if task.get("start"):
            config = self.server.call("config/read", {})["config"]
            emit(conn, status=" / ".join(str(config.get(key)) for key in
                                        ("model", "model_reasoning_effort", "service_tier")))
            return False
        with self.lock:
            return self.route(conn, task)

    def route(self, conn, task):
        parent = task.get("parent")
        scope = (Path(task["root"]), Path(task["cwd"]), task["branch"], task["mode"])
        bindings = self.bindings.setdefault(scope, {})
        session = bindings.get(parent)
        action = task.get("action")
        if action:
            if not parent:
                raise RuntimeError("缺少发起聊天 ID")
            if action == "reuse":
                if session is None:
                    raise RuntimeError("当前目录、分支和权限下没有已关联的 CLI 会话。")
                session.submit(conn, task, reuse=True)
                return True
            if action == "link":
                target = task["target"]
                session = bindings.get(target) or next(
                    (s for s in bindings.values() if s.thread_id == target), None)
                if session is None:
                    raise RuntimeError("当前目录、分支和权限下未找到目标聊天或 CLI 会话。")
                with session.lock:
                    session.check_ready()
                    bindings[parent] = session
            elif action == "unlink":
                bindings.pop(parent, None)
                session = None
            peers = [chat for chat, bound in bindings.items() if bound is session]
            thread = session.thread_id if session else None
            emit(conn, status=f"聊天 {parent} · CLI {thread or '未创建'} · 关联聊天 {', '.join(peers) or '无'}")
            return False
        if session is None:
            session = Session(self.server)
            if parent:
                bindings[parent] = session
        session.submit(conn, task)
        return True


def handle_client(conn, key, router):
    # Preserve Listener's mutual authentication without blocking other clients.
    try:
        deliver_challenge(conn, key)
        answer_challenge(conn, key)
        if conn.poll(START_TIMEOUT):
            if router.submit(conn, json.loads(conn.recv_bytes())):
                return  # The session worker now owns the connection.
            emit(conn, done=True)
    except (AuthenticationError, EOFError, ConnectionError):
        pass
    except Exception as error:
        try:
            emit(conn, error=str(error)[:300])
        except OSError:
            pass
    conn.close()


def accept_clients(listener, key, router):
    while not router.server.closed.is_set():
        try:
            conn = listener.accept()
        except OSError:
            router.server.closed.set()
            return
        Thread(target=handle_client, args=(conn, key, router), daemon=True).start()


def serve(state, cli, directory=None):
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
        lock = stack.enter_context((state / "server-v3.lock").open("a+b"))
        try:
            lock_file(lock)
        except OSError:
            sys.exit("已有常驻 CLI，请使用 --start 检查。")
        if os.name != "nt" and Path(address).is_socket():
            Path(address).unlink()
        process = subprocess.Popen([cli, "app-server", *CLI_ARGS, "--listen", url, "--ws-auth",
                                    "capability-token", "--ws-token-sha256", digest],
                                   env=cli_environment(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=stack.enter_context((state / "server-v3.log").open("w")))
        stack.callback(process.terminate)
        for _ in range(80):
            if process.poll() is not None:
                sys.exit(f"启动失败，查看 {state / 'server-v3.log'}")
            try:
                ws = open_socket(url, additional_headers={"Authorization": f"Bearer {token}"},
                                 proxy=None, max_size=None)
                break
            except ConnectionRefusedError:
                time.sleep(0.1)
        else:
            sys.exit("CLI 启动超时")
        stack.callback(ws.close)
        server = Server(ws, process)
        listener = stack.enter_context(Listener(address, backlog=32))
        print(f"Codex CLI PID {process.pid} · {MODEL} / {EFFORT} / {TIER} · 等待任务", flush=True)
        router = Router(server)
        Thread(target=accept_clients, args=(listener, ensure_key(state), router), daemon=True).start()
        server.closed.wait()


if __name__ == "__main__":
    try:
        serve(Path(sys.argv[1]), sys.argv[2])
    except Unavailable as error:
        sys.exit(str(error))
