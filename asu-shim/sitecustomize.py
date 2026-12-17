"""Patch upstream ASU for sensorbox: custom branches, and a 25.12 build fix.

Python imports this module automatically at interpreter start because
compose.yaml puts this directory on PYTHONPATH for asu-server and asu-worker.
It changes ASU's behaviour in memory only; the upstream image and its source
stay untouched, as GOALS.md requires.

Custom branches (branches.yaml)
-------------------------------
Upstream ASU declares a `branches_file` setting but never reads it, and even
with the branch defined it cannot build one whose ImageBuilder exists only
locally:

  - Versions, targets and profiles are validated against
    downloads.openwrt.org, which knows nothing about e.g. `zero2`.
  - The worker always pulls the ImageBuilder from ghcr.io first, and a tag
    that only openwrt-builder produced fails with ImageNotFound.

So for each branch in BRANCHES_FILE this:

  1. merges it into settings.branches;
  2. lists its name as a version;
  3. answers target/profile lookups from branches.yaml (`builder.target`,
     `arch`, `profiles`) instead of fetching upstream metadata;
  4. falls back to the local image when ghcr.io doesn't have that branch's
     ImageBuilder tag. Stock branches still always pull.

ImageBuilder ABI parsing (openwrt/asu#1684)
-------------------------------------------
The ImageBuilders for 25.12.0 through 25.12.6 misread a package that carries
any apk tag after `openwrt:abiversion`: the next tag's name ends up in the
list of packages to install. OpenWrt's 25.12 feeds are shared by every point
release and rebuilt continuously, and in December 2026 they gained an
`openwrt:section` tag, which broke every 25.12 build with

    openwrt:section (no such package): required by: world[openwrt:section]

So before each build this applies upstream's own one-line Makefile fix
(openwrt/openwrt 2781973f34) inside the build container. It does nothing to
an ImageBuilder that already has the fix or predates apk. Drop it once every
recipe is on a release that includes that commit.

Everything is patched before ASU's own modules import these names, which is
why this must run as sitecustomize rather than later. If anything here fails
the process exits: running ASU half-patched would fail builds with misleading
upstream errors.
"""

import importlib.util
import os
import sys


def _install_custom_branches(branches_file):
    import yaml
    from podman import errors
    from podman.domain.images_manager import ImagesManager

    from asu import util
    from asu.config import settings

    with open(branches_file) as fh:
        custom = yaml.safe_load(fh) or {}

    for name, branch in custom.items():
        branch.setdefault("enabled", True)
        branch.setdefault("snapshot", False)
        branch.setdefault("path", "releases/{version}")
        branch.setdefault("path_packages", "DEPRECATED")
        branch.setdefault("package_changes", [])
        if not branch.get("builder", {}).get("target") or not branch.get("arch"):
            raise ValueError(f"{name}: needs builder.target and arch")
        if not branch.get("profiles"):
            raise ValueError(f"{name}: needs a profiles list")
        settings.branches[name] = branch

    def custom_branch(version):
        name = util.get_branch(version)["name"]
        return custom.get(name)

    orig_reload_versions = util.reload_versions

    def reload_versions(app):
        changed = orig_reload_versions(app)
        # Upstream appends "<branch>-SNAPSHOT" for every branch. For a custom
        # branch that would select the setup.sh download path, which has
        # nothing to download, so offer only the bare name.
        app.versions[:] = [v for v in app.versions if v.removesuffix("-SNAPSHOT") not in custom]
        for name, branch in custom.items():
            if branch["enabled"]:
                app.versions.append(name)
        return changed

    orig_reload_targets = util.reload_targets

    def reload_targets(app, version):
        branch = custom_branch(version)
        if branch is None:
            return orig_reload_targets(app, version)
        app.targets[version] = {branch["builder"]["target"]: branch["arch"]}
        return True

    orig_reload_profiles = util.reload_profiles

    def reload_profiles(app, version, target):
        branch = custom_branch(version)
        if branch is None:
            return orig_reload_profiles(app, version, target)
        app.profiles[version][target] = (
            {p: p for p in branch["profiles"]}
            if target == branch["builder"]["target"]
            else {}
        )
        return True

    util.reload_versions = reload_versions
    util.reload_targets = reload_targets
    util.reload_profiles = reload_profiles

    local_tags = tuple("-" + util.get_container_version_tag(name) for name in custom)
    orig_pull = ImagesManager.pull

    def pull(self, repository, *args, **kwargs):
        try:
            return orig_pull(self, repository, *args, **kwargs)
        except errors.ImageNotFound:
            if repository.endswith(local_tags) and self.exists(repository):
                return self.get(repository)
            raise

    ImagesManager.pull = pull


# The tail of GetABISuffix in the ImageBuilder's Makefile, before and after
# openwrt/openwrt 2781973f34. Both are literal text with no sed
# metacharacters that need escaping in a basic regex or replacement, other
# than the backslash in '\n'.
_ABI_PARSE_BROKEN = "| grep openwrt:abiversion | awk -F= '{print $$2; exit}')"
_ABI_PARSE_FIXED = r"| tr ' ' '\\n' | grep '^openwrt:abiversion=' | cut -d= -f2)"


def _install_abi_parse_fix():
    # Imported here, after the other patches: asu.build binds names from
    # asu.util when it loads.
    from asu import build

    orig_inject_files = build.inject_files

    # inject_files is ASU's step for preparing a started build container. It
    # runs for every build, after a snapshot's setup.sh has unpacked the
    # ImageBuilder and before the first `make`.
    def inject_files(container, *args, **kwargs):
        rc, _, stderr = build.run_cmd(
            container,
            ["sed", "-i", f"s#{_ABI_PARSE_BROKEN}#{_ABI_PARSE_FIXED}#", "/builder/Makefile"],
        )
        if rc:
            raise RuntimeError(f"could not patch the ImageBuilder Makefile: {stderr}")
        return orig_inject_files(container, *args, **kwargs)

    build.inject_files = inject_files


_branches_file = os.environ.get("BRANCHES_FILE")
# PYTHONPATH reaches every interpreter in the container, including the
# isolated environment `uv run` builds the asu package in, which has none of
# ASU's dependencies (and its own VIRTUAL_ENV, so that can't tell them
# apart). podman-py is a hard ASU runtime dependency and never in a build
# environment, so it marks ASU's own venv.
_in_asu_venv = importlib.util.find_spec("podman") is not None
if _in_asu_venv:
    try:
        if _branches_file:
            _install_custom_branches(_branches_file)
        _install_abi_parse_fix()
    except Exception as exc:
        # site.py would print this and carry on with an unpatched ASU.
        sys.stderr.write(f"sensorbox asu-shim: {exc!r}\n")
        raise SystemExit(1)
