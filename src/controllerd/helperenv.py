"""Variables the console's self-update helper treats on its own (stdlib only).

The helper (ops.Ops._self_update) is a `docker run` of the console's image
that gets the console's process environment by name, except these: the
container's own variables (the helper container has its own values) and the
ones controllerd sets for the helper itself (different values there), and
the ones the helper's `sh -c` sets or resets before it execs (SHELL_SET). Shared
by ops.py (the helper's launch) and config.py, which refuses them in
CONTROLLERD_COMPOSE_ENV_PASSTHROUGH: a console build and a self-update build
would interpolate different values. HOME and PATH are among them, and
compose gets them in both modes anyway: the console checks that the helper's
(from its image, helper_value) equal its own before launching it.
"""

# The console container's own variables, not the environment it was given.
CONTAINER_ENV = {"HOSTNAME", "HOME", "PATH", "PWD", "OLDPWD", "SHLVL", "_", "TERM", "GPG_KEY"}
# Set by the console for the helper (`-e NAME=value`), to the helper's values.
HELPER_SET = {"CONTROLLERD_DATA_DIR", "CONTROLLERD_COMPOSE_DIR", "CONTROLLERD_SELF_SERVICE",
              "CONTROLLERD_REPO_ROOT", "CONTROLLERD_IN_CONTAINER"}

# The helper starts through `sh -c` (ops.HELPER_SCRIPT) before it execs
# controllerd: /bin/sh in the image (python:*-slim, Debian) is dash, which
# like busybox ash and any POSIX sh owns these variables. dash resets IFS,
# OPTIND, PPID and PWD at startup whatever the environment says (and fails
# on a non-numeric OPTIND before running anything); the others are the
# shell's own too (prompts, LINENO, SHLVL and `_` that other shells set),
# so the helper's values are the shell's, not the console's. Not in
# CONTAINER_ENV (whose contents tests/compat freezes): config.py refuses
# them in CONTROLLERD_COMPOSE_ENV_PASSTHROUGH alongside it.
SHELL_SET = {"IFS", "OPTIND", "PPID", "PS1", "PS2", "PS4", "LINENO", "PWD", "OLDPWD", "SHLVL", "_"}

# Of CONTAINER_ENV, the ones compose gets (composeenv: both modes hand them
# on) and interpolates: the helper's come from its image, else from Docker's
# defaults (helper_value), and must equal the console's
# (ops.Ops._verify_helper_env).
HELPER_DEFAULTED = ("HOME", "PATH")
# What Docker gives a Linux container whose image sets no PATH
# (moby oci.DefaultPathEnv).
DOCKER_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _image_env(config: dict) -> dict:
    env = {}
    for entry in config.get("Env") or []:
        if not isinstance(entry, str):
            raise ValueError("the image's Config.Env isn't a list of NAME=value strings")
        name, sep, value = entry.partition("=")
        if sep:
            env[name] = value
    return env


def _user_home(user: str) -> str:
    """Docker's HOME for a container whose environment has none (docker run
    reference: "HOME: set based on the value of USER"; runc's user lookup):
    the user's home in the image's /etc/passwd (this console's own: the
    helper runs its image), "/" for a numeric uid it doesn't list; root
    when the image names no user."""
    import pwd

    name = (user or "").split(":", 1)[0] or "root"
    try:
        entry = pwd.getpwuid(int(name)) if name.isdigit() else pwd.getpwnam(name)
    except KeyError:
        if name.isdigit():
            return "/"
        raise LookupError(f"the image's user {name!r} isn't in /etc/passwd") from None
    return entry.pw_dir


def helper_value(name: str, config: dict) -> str:
    """The value of name (HELPER_DEFAULTED) in a container of the image
    whose `docker image inspect` Config is config, run with no -e for it:
    the image's own (ENV), else Docker's default."""
    if not isinstance(config, dict):
        raise ValueError("the image's Config isn't an object")
    env = _image_env(config)
    if name in env:
        return env[name]
    if name == "PATH":
        return DOCKER_DEFAULT_PATH
    if name == "HOME":
        user = config.get("User") or ""
        if not isinstance(user, str):
            raise ValueError("the image's Config.User isn't a string")
        return _user_home(user)
    raise ValueError(f"no Docker default for {name}")
