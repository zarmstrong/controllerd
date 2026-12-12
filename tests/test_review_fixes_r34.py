"""Regression tests for the thirty-fourth review round's findings."""

import json
import os
import subprocess
import time

from conftest import FakeDocker

from controllerd.dockerctl import Docker, DockerError
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a changed-during-build record keeps the service stale even if the image
#    couldn't be inspected right after the build
def test_changed_during_build_without_image_stays_stale(settings, checkout):
    target = checkout / "app" / "Dockerfile"

    class Blind(FakeDocker):
        blind = False

        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            original = target.read_text()
            target.write_text(original + "# temporary\n")  # docker reads this ...
            target.write_text(original)  # ... then it's undone
            self.blind = True  # and the image can't be inspected afterwards
            return super().up_build(services, log, cancel)

        def images(self, containers):
            return {} if self.blind else super().images(containers)

        def container_images_by_id(self, ids):
            # (Since review round 10 of 3d the image of a counted container
            # is read by its ID: that read fails too.)
            if self.blind:
                raise DockerError("docker inspect failed: i/o timeout")
            return super().container_images_by_id(ids)

    docker = Blind({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["image"] == ""
    docker.blind = False  # inspection works again
    ops.repos(refresh=True)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]

