"""Plan repeatable patch releases from main; no network or credentials required."""

import argparse
import re
import subprocess
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def version_tuple(value):
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError(f"Expected a stable X.Y.Z version, got {value!r}")
    return tuple(map(int, match.groups()))


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def has_authored_changes(text):
    heading = re.search(r"^## Changes[ \t]*$", text, re.MULTILINE)
    if heading:
        body = re.split(r"^#{1,2}[ \t]+", text[heading.end():], maxsplit=1, flags=re.MULTILINE)[0]
    else:
        body = ""
    return bool(body.strip()) and "No changes recorded yet." not in body


def require_authored_changes(text):
    if not has_authored_changes(text):
        raise ValueError("Release notes must contain an authored Changes section")


def plan(root):
    tags = git(root, "tag", "--merged", "HEAD", "--list", "v*").splitlines()
    stable = [tag for tag in tags if VERSION.fullmatch(tag)]
    if not stable:
        raise ValueError("No stable release tag on main; bootstrap a release manually")
    latest = max(stable, key=version_tuple)
    current = tomllib.loads((root / "orchestrator/pyproject.toml").read_text())["project"]["version"]
    if version_tuple(current) < version_tuple(latest):
        raise ValueError("Package version is older than the newest release tag")
    if version_tuple(current) > version_tuple(latest):
        notes = root / f"release-notes/v{current}.md"
        if not notes.is_file() or not notes.read_text().startswith(f"# Neural Amplifier v{current}\n"):
            raise ValueError("Version bump on main has no matching versioned release notes")
        require_authored_changes(notes.read_text())
        return "release", f"v{current}"
    if git(root, "rev-parse", "HEAD") == git(root, "rev-parse", f"{latest}^{{commit}}"):
        # Also permits retrying publication after tagging succeeded but upload failed.
        return "release", latest
    if not has_authored_changes((root / "release-notes/unreleased.md").read_text()):
        # Nothing release-worthy is recorded yet (for example a docs-only push).
        # Wait for authored notes instead of failing a preparation that must refuse.
        return "idle", ""
    major, minor, patch = version_tuple(current)
    return "prepare", f"v{major}.{minor}.{patch + 1}"


def prepare(root, tag):
    version_tuple(tag)
    version = tag.removeprefix("v")
    project = root / "orchestrator/pyproject.toml"
    project_text = project.read_text()
    old = tomllib.loads(project_text)["project"]["version"]
    if version_tuple(version) <= version_tuple(old):
        raise ValueError("Prepared version must increase")
    notes_dir = root / "release-notes"
    target = notes_dir / f"v{version}.md"
    if target.exists():
        raise ValueError(f"Refusing to overwrite {target.name}")
    source = notes_dir / "unreleased.md"
    text = source.read_text()
    require_authored_changes(text)
    # Drop the old heading and preparation instructions; preserve authored sections.
    sections = text.find("\n## ")
    if sections < 0:
        raise ValueError("Unreleased notes must contain a level-two section")
    target.write_text(f"# Neural Amplifier v{version}\n" + text[sections:])
    source.write_text(
        "# Neural Amplifier: unreleased\n\n"
        f"Changes on `main` since v{version}.\n\n"
        "## Changes\n\nNo changes recorded yet.\n\n"
        "## Not tested for this release\n\nNo release validation recorded yet.\n"
    )
    project.write_text(project_text.replace(f'version = "{old}"', f'version = "{version}"', 1))


def tag_release(root, tag):
    version_tuple(tag)
    existing = git(root, "tag", "--list", tag)
    if existing:
        if git(root, "rev-parse", f"{tag}^{{commit}}") != git(root, "rev-parse", "HEAD"):
            raise ValueError("Existing release tag points at a different commit")
        return
    mode, planned_tag = plan(root)
    if mode != "release" or planned_tag != tag:
        raise ValueError("Only a prepared version on main can be tagged")
    subprocess.run(["git", "-C", str(root), "tag", "-a", tag,
                    "-m", f"Neural Amplifier {tag}"], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "prepare", "tag"])
    parser.add_argument("--tag")
    args = parser.parse_args()
    if args.command in {"prepare", "tag"}:
        if not args.tag:
            parser.error(f"{args.command} requires --tag")
        if args.command == "prepare":
            prepare(ROOT, args.tag)
        else:
            tag_release(ROOT, args.tag)
    else:
        mode, tag = plan(ROOT)
        print(f"mode={mode}\ntag={tag}")


if __name__ == "__main__":
    main()
