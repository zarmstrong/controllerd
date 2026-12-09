"""Variables the console's self-update helper treats on its own (stdlib only).

The helper (ops.Ops._self_update) is a `docker run` of the console's image
that gets the console's process environment by name, except these: the
container's own variables (the helper container has its own values) and the
ones controllerd sets for the helper itself (different values there). Shared
by ops.py (the helper's launch) and config.py, which refuses them in
CONTROLLERD_COMPOSE_ENV_PASSTHROUGH: a console build and a self-update build
would interpolate different values.
"""

# The console container's own variables, not the environment it was given.
CONTAINER_ENV = {"HOSTNAME", "HOME", "PATH", "PWD", "OLDPWD", "SHLVL", "_", "TERM", "GPG_KEY"}
# Set by the console for the helper (`-e NAME=value`), to the helper's values.
HELPER_SET = {"CONTROLLERD_DATA_DIR", "CONTROLLERD_COMPOSE_DIR", "CONTROLLERD_SELF_SERVICE",
              "CONTROLLERD_REPO_ROOT", "CONTROLLERD_IN_CONTAINER"}
