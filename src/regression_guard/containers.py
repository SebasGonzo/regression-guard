"""Docker environment profiles: trusted, user-level definitions; repositories only name them.

A repository policy may say `kind = "docker"` and `profile = "<name>"` for a project directory.
What that name runs (image, how to reach the docker CLI, extra read-only mounts) is defined
only in the user's profiles file, never by the repository:

  REGRESSION_GUARD_PROFILES, or ~/.regression-guard/profiles.toml

  [docker.<name>]
  image = "registry/image:tag"              # must already exist locally; never pulled
  docker = ["docker"]                       # e.g. ["wsl", "-u", "root", "--exec", "docker"]
  python = "python3"                        # interpreter inside the image
  pythonpath = ["/deps"]                    # appended after /src (the project)
  mounts = ["/host/deps:/deps:ro"]          # read-only only
  tmpfs = ["/var/lib/app"]                  # empty writable paths the code expects (ephemeral)

Each test file runs in a new container: removed on exit, no network, read-only root, no
capabilities, no new privileges, a tmpfs /tmp, the project mounted read-only at /src and
PYTHONPATH=/src first, so the image's own copy of the code is never what is tested."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath

ENV = "REGRESSION_GUARD_PROFILES"
FIELDS = {"image", "docker", "python", "pythonpath", "mounts", "tmpfs"}


def profiles_file() -> Path:
    return Path(os.environ.get(ENV) or Path.home() / ".regression-guard" / "profiles.toml")


def docker_profile(name: str) -> tuple[dict | None, str]:
    """(profile, "") or (None, reason the profile cannot be used)."""
    path = profiles_file()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"docker profile {name!r} is not defined (no {path})."
    except (OSError, ValueError, UnicodeError) as exc:
        return None, f"Cannot read docker profiles {path}: {exc}"
    profiles = data.get("docker", {})
    if not isinstance(profiles, dict):
        return None, f"docker profiles in {path} must be a table."
    profile = profiles.get(name)
    if not isinstance(profile, dict):
        return None, f"docker profile {name!r} is not defined in {path}."
    unknown = set(profile) - FIELDS
    image = profile.get("image")
    docker = profile.get("docker", ["docker"])
    python = profile.get("python", "python3")
    pythonpath = profile.get("pythonpath", [])
    mounts = profile.get("mounts", [])
    tmpfs = profile.get("tmpfs", [])
    problems = []
    if unknown:
        problems.append("unsupported fields " + ", ".join(sorted(unknown)))
    if not isinstance(image, str) or not image.strip() or image.startswith("-"):
        problems.append("image must be a nonempty image reference")
    if not _strings(docker) or not docker:
        problems.append("docker must be a nonempty list of strings")
    if not isinstance(python, str) or not python or python.startswith("-"):
        problems.append("python must be an interpreter name")
    if not _strings(pythonpath) or not all(PurePosixPath(p).is_absolute() for p in pythonpath):
        problems.append("pythonpath must list absolute container paths")
    if not _strings(mounts) or not all(m.endswith(":ro") and m.count(":") >= 2 for m in mounts):
        problems.append("mounts must be read-only (source:target:ro)")
    if not _strings(tmpfs) or not all(PurePosixPath(p).is_absolute() and ":" not in p
                                      and p not in ("/", "/src") for p in tmpfs):
        problems.append("tmpfs must list absolute container paths other than / and /src")
    if problems:
        return None, f"docker profile {name!r} in {path}: " + "; ".join(problems) + "."
    return {"image": image, "docker": list(docker), "python": python,
            "pythonpath": list(pythonpath), "mounts": list(mounts), "tmpfs": list(tmpfs)}, ""


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def host_path(path: Path, docker: list[str]) -> str:
    """The project path as the docker daemon's host sees it (WSL: C:\\x -> /mnt/c/x)."""
    if Path(docker[0]).stem.lower() == "wsl" and PureWindowsPath(path).drive:
        windows = PureWindowsPath(path)
        return "/mnt/" + windows.drive[0].lower() + "/" + "/".join(windows.parts[1:])
    return str(path)


def inspect_command(profile: dict) -> list[str]:
    return [*profile["docker"], "image", "inspect", "--format", "{{.Id}}", profile["image"]]


def run_command(profile: dict, project: Path, seconds: float, argv: list[str]) -> list[str]:
    """docker run for one test command (argv after the interpreter), bounded by `timeout` so
    the container ends by itself even when the client process is killed at the deadline."""
    pythonpath = ":".join(["/src", *profile["pythonpath"]])
    # Inspection and launch are separate: never pull if the local image disappears.
    command = [*profile["docker"], "run", "--rm", "--pull=never", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--tmpfs", "/tmp:exec", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
               "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "-e", "NO_COLOR=1", "-e", "CI=1",
               "-e", f"PYTHONPATH={pythonpath}",
               "-v", f"{host_path(project, profile['docker'])}:/src:ro", "-w", "/src"]
    for mount in profile["mounts"]:
        command += ["-v", mount]
    for path in profile.get("tmpfs", []):
        command += ["--tmpfs", path]
    # KILL cannot be ignored by a test; retain subsecond budgets instead of rounding up.
    return command + ["--entrypoint", "timeout", profile["image"], "-s", "KILL", f"{max(0.001, seconds):.3f}",
                      profile["python"], *argv]
