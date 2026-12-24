"""Every place that names a package version must name the one in requirements.txt."""
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PIN = re.compile(r"([A-Za-z][A-Za-z0-9_.-]*)==([0-9][0-9A-Za-z.]*)")


def pins(name, only=lambda line: True):
    out = {}
    for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
        if not line.lstrip().startswith("#") and only(line):
            for pkg, ver in PIN.findall(line):
                out.setdefault(re.sub(r"[-_.]+", "-", pkg).lower(), set()).add(ver)
    return out


@pytest.mark.parametrize("where", ["packaging/flatpak/com.patchworkpdf.app.yaml",
                                   "docs/BUILD_AND_DEPLOY_LINUX.md"])
def test_other_lists_match_requirements(where):
    main, other = pins("requirements.txt"), pins(where)
    assert "pypdf" in other
    assert {k: v for k, v in other.items() if k in main and not v <= main[k]} == {}
    assert set(other) <= set(main)


def test_every_requirement_is_pinned():
    for name in ("requirements.txt", "constraints.txt"):
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            assert not line or PIN.match(line), f"{name}: {line}"


@pytest.mark.parametrize("where,command", [
    ("packaging/win/build_installer.bat", "check_deps.py"),
    ("packaging/macos/make_dmg.sh", "check_deps.py"),
    (".github/workflows/build.yml", "check_deps.py"),
    (".github/workflows/build.yml", "run_tests.py"),
])
def test_builds_are_gated(where, command):
    assert command in (ROOT / where).read_text(encoding="utf-8")


def test_one_python_version_everywhere():
    want = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    ci = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    assert ci.count("actions/setup-python") == ci.count("python-version-file: .python-version") == 2
    assert not re.search(r"python-version:", ci)
    for name in ("docs/BUILD_AND_DEPLOY_WINDOWS.md", "docs/BUILD_AND_DEPLOY_MACOS.md"):
        assert f"| Python {want}" in (ROOT / name).read_text(encoding="utf-8")
    iss = (ROOT / "packaging/win/installer.iss").read_text(encoding="utf-8-sig")
    assert set(re.findall(r"exe\.win-amd64-(\d+\.\d+)", iss)) == {want}
    assert ".python-version" in (ROOT / "packaging/win/build_installer.bat").read_text(encoding="utf-8")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
