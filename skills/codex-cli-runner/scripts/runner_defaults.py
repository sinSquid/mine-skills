"""Model settings shared by the runner's app server and one-shot CLI."""

import os

MODEL = "gpt-6.2-sol"
EFFORT = "high"
TIER = "fast"
CLI_ARGS = ("-c", f"model={MODEL}", "-c", f"model_reasoning_effort={EFFORT}",
            "-c", f"service_tier={TIER}")


def cli_environment():
    env = dict(os.environ, CODEX_CLI_RUNNER_ACTIVE="1", RUST_LOG="error")
    env.pop("CODEX_THREAD_ID", None)
    # The standalone CLI has its own sandbox helpers and no desktop provisioning service.
    if os.name == "nt":
        env.pop("CODEX_WINDOWS_REGISTERED_CORE", None)
    return env


def project_config(root):
    # Only the Git root already verified by the caller, scoped to this task.
    if os.name != "nt":
        return {}
    index = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    return {"shell_environment_policy.set.GIT_CONFIG_COUNT": str(index + 1),
            f"shell_environment_policy.set.GIT_CONFIG_KEY_{index}": "safe.directory",
            f"shell_environment_policy.set.GIT_CONFIG_VALUE_{index}": root}
