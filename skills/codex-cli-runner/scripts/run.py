#!/usr/bin/env python3
"""在指定项目运行一轮 Codex CLI，向主对话输出简短事件和最终答复。"""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import UUID

sys.dont_write_bytecode = True
from runner_defaults import CLI_ARGS, cli_environment, project_config


def report(message):
    print(message, file=sys.stderr, flush=True)


def project_info(directory):
    def git(*args):
        result = subprocess.run(["git", *args], cwd=directory, capture_output=True, text=True, encoding="utf-8")
        return result.stdout.strip() if result.returncode == 0 else ""

    root = git("rev-parse", "--show-toplevel")
    if not root:
        sys.exit("请指定 Git 工作区内的项目目录。")
    branch = git("branch", "--show-current") or git("rev-parse", "HEAD")
    return {"cwd": str(directory), "root": root, "branch": branch}


def execute_once(cli, directory, mode, instructions, root):
    command = [cli, "exec", "--ephemeral", *CLI_ARGS, "--json", "--sandbox", mode, "-c", 'approval_policy="never"']
    for key, value in project_config(root).items():
        command.extend(["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"])
    command.append("-")
    with subprocess.Popen(command, cwd=directory, env=cli_environment(), text=True, encoding="utf-8",
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            with process.stdin:
                process.stdin.write(instructions)
            for line in process.stdout:
                yield json.loads(line)
        except BaseException:
            if process.poll() is None:
                process.terminate()
            raise
    if process.returncode:
        sys.exit(f"CLI 退出码 {process.returncode}，请核对现场。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--write", action="store_true", help="仅用于已授权的工作区写入")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--start", action="store_true", help="启动或检查常驻 CLI")
    modes.add_argument("--foreground", action="store_true", help="在当前交互终端运行常驻 CLI")
    modes.add_argument("--once", action="store_true", help="使用 codex exec 运行一轮")
    modes.add_argument("--status", action="store_true", help="查看当前聊天关联的 CLI 会话")
    modes.add_argument("--link", type=UUID, help="关联当前范围内已有的聊天 ID 或 CLI 会话 ID")
    modes.add_argument("--unlink", action="store_true", help="解除当前聊天关联，下次创建独立会话")
    args = parser.parse_args()
    if (args.start or args.foreground) and args.write:
        parser.error("启动常驻 CLI 时不能指定 --write")
    if not (args.start or args.foreground or args.project):
        parser.error("请提供 --project 或 --start")
    if os.getenv("CODEX_CLI_RUNNER_ACTIVE"):
        sys.exit("禁止从执行会话再次分发任务。")
    cli = shutil.which("codex")
    if not cli:
        sys.exit("PATH 中没有终端 codex。")
    state = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "codex-cli-runner"
    state = state.expanduser().resolve()
    state.mkdir(mode=0o700, exist_ok=True)
    parent = os.getenv("CODEX_THREAD_ID")
    if parent and (state / parent).is_file():
        sys.exit("执行会话禁止递归分发。")
    directory = (args.project or Path.cwd()).expanduser().resolve(strict=True)
    if not directory.is_dir():
        parser.error("项目路径必须是目录")
    if not args.once:
        from terminal import Unavailable, dispatch, serve
    if args.start or args.foreground:
        try:
            if args.foreground:
                if not sys.stdin.isatty() or not sys.stdout.isatty():
                    parser.error("--foreground 需要交互终端")
                serve(state, cli, directory)
                return
            for event in dispatch(state, cli, {"start": True, "cwd": str(directory)}):
                report(event["status"])
        except Unavailable as error:
            sys.exit(str(error))
        report("常驻 CLI 已就绪。")
        return
    project = project_info(directory)
    mode = "workspace-write" if args.write else "read-only"
    if args.status or args.link or args.unlink:
        if not parent:
            parser.error("关联操作需要 CODEX_THREAD_ID")
        action = "link" if args.link else "unlink" if args.unlink else "status"
        request = dict(project, parent=parent, mode=mode, action=action, target=str(args.link or ""))
        try:
            for event in dispatch(state, cli, request):
                report(event["status"])
        except Unavailable as error:
            sys.exit(str(error))
        return
    task = sys.stdin.read().strip()
    if not task:
        sys.exit("请通过标准输入传入任务。")
    instructions = f"""你是本轮 CLI 执行者。项目 {directory}，分支 {project['branch']}，权限 {mode}。
直接完成下方任务，禁止再次委派、调用 codex 或 codex-cli-runner。遵守全局和项目 AGENTS.md。
本轮授权仅以下方任务为准。保留已有改动，禁止提交、推送、部署、对外发送消息和修改设备网络。
只读时禁止任何写入。写入时仅修改明确授权的范围。遇到权限或范围阻塞，报告事实，不绕过限制。
简要返回结论、关键路径、实际验证命令和结果、未验证项或阻塞。不要输出凭据或长日志。

{task}"""
    report(f"[启动] {cli} · {directory} · {project['branch']} · {mode}")
    def task_events():
        if not args.once:
            try:
                yield from dispatch(state, cli, {
                    "cwd": str(directory), "mode": mode, "instructions": instructions,
                    "parent": parent, "branch": project["branch"], "root": project["root"],
                })
                return
            except Unavailable as error:
                report(f"[单次执行] {error}，使用 codex exec。")
        yield from execute_once(cli, directory, mode, instructions, project["root"])

    final = ""
    completed = False
    session = None
    for event in task_events():
        if "status" in event:
            report(event["status"])
            continue
        kind = event.get("type")
        if kind == "thread.started":
            session = UUID(event["thread_id"])
            report(f"[临时执行] {session}")
        elif kind == "item.completed":
            item = event["item"]
            action = item["type"]
            if action == "agent_message":
                final = item["text"].strip()
            elif action == "command_execution":
                report(f"[命令结束] 退出码 {item.get('exit_code')}")
            elif action == "file_change":
                report(f"[文件] {len(item['changes'])} 项 · {item.get('status')}")
        elif kind in ("error", "turn.failed"):
            error = event.get("error") or event
            report(f"[CLI] {str(error.get('message', kind))[:300]}")
        elif kind == "turn.completed":
            completed = True
    if not completed or not session or not final:
        sys.exit("未获得完整结果。请核对现场后再继续。")
    print(final)


if __name__ == "__main__":
    try:
        main()
    except (EOFError, ConnectionError):
        sys.exit("常驻 CLI 连接中断，请核对任务状态。")
