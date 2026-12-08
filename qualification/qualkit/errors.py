"""Exit codes and the exceptions that carry them."""

from __future__ import annotations

# Outcomes of a run that got past the guard.
EXIT_PASS = 0
EXIT_FAIL = 1  # a scenario, the fixture or the teardown failed
EXIT_USAGE = 2  # argparse
EXIT_DEADLINE = 3  # the global deadline fired (teardown still ran)
EXIT_INTERRUPTED = 4  # SIGTERM/SIGINT/SIGHUP (teardown still ran)

# Refusals: the host is not provably disposable, or the run can't start
# safely. Nothing on the host was changed when one of these is returned.
REFUSALS = {
    "not-disposable": 10,  # CONTROLLERD_QUALIFICATION is not "disposable"
    "not-github-hosted": 11,  # GITHUB_ACTIONS/RUNNER_ENVIRONMENT, without --disposable-vm
    "not-root": 12,  # the fixture lives at the owner's paths (/opt, /root/.ssh)
    "remote-docker": 13,  # DOCKER_HOST/DOCKER_CONTEXT/the context endpoint isn't the local socket
    "owner-paths-exist": 14,  # /opt/docker, /opt/controllerd or a fixture path already exists
    "docker-unavailable": 15,  # the local daemon doesn't answer read-only queries
    "existing-resources": 16,  # containers/networks/volumes of the fixture already exist
    "results-path": 17,  # --results exists or can't be created exclusively
    "source": 18,  # --source isn't a usable, complete git checkout
}


class Refusal(Exception):
    """The run refuses to start. name is one of REFUSALS."""

    def __init__(self, name: str, message: str) -> None:
        if name not in REFUSALS:
            raise ValueError(f"unknown refusal {name!r}")
        super().__init__(message)
        self.name = name
        self.code = REFUSALS[name]
        self.message = message

    def line(self) -> str:
        return f"qualify: refused [{self.name}]: {self.message}"


class DeadlineExceeded(Exception):
    """The global deadline (or the teardown's own budget) ran out."""


class Interrupted(BaseException):
    """A termination signal arrived (BaseException: no `except Exception` swallows it)."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"signal {signum}")
        self.signum = signum


class RunAborted(Exception):
    """The run can't safely go on (e.g. a command it could not stop is still
    running in the console): the rest is skipped and the teardown runs."""


class CommandTimeout(Exception):
    """One command exceeded its own timeout (the run's deadline was still open)."""


class ScenarioFailed(Exception):
    """An assertion of a scenario did not hold (message is a short detail)."""


class ScenarioSkipped(Exception):
    """A scenario can't run here (message is the reason)."""
