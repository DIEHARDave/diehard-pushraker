#!/usr/bin/env python3
"""Refill python/ with pushraker and the pure-Python packages it needs.

Kiln OS has no pip, so the plugin ships its Python packages, the way
kiln-notify ships Apprise. Kiln's own Python already has Pillow and Jinja2
(pushraker's other two requirements), so they are left out.

    python tools/vendor.py              # latest pushraker from PyPI
    python tools/vendor.py 0.3.6        # a given version
    python tools/vendor.py --git https://github.com/DIEHARDave/pushraker@test/all-prs
                                        # a branch, tag or commit (built here)
    python tools/vendor.py --wheel dist/pushraker-0.4.3-py3-none-any.whl

Runs on any machine with pip (Windows, Linux, macOS): only wheels that
work on any platform are taken (py3-none-any), so nothing in python/ is
built for the machine it ran on. PyYAML has no such wheel: it is built
from source with its C extension off.
"""

import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TARGET = os.path.join(REPO, "python")

# Apprise's requirements, plus requests' (pushraker needs requests too)
PURE = ["apprise", "requests", "urllib3", "certifi", "idna",
        "charset_normalizer", "click", "markdown", "requests_oauthlib",
        "oauthlib"]

# Fixes to pushraker that upstream doesn't have yet: (file, old, new).
# A fix that no longer applies (upstream changed the line) is reported.
PATCHES = [
    # Beside pushraker's version at the top of the page: the version of
    # DIEHARDave's add-ons around it (Discord cards, update notices), from
    # /server/pushraker_addons/info, so it's clear which one changed.
    ("pushraker/web/index.html",
     "el('pr-version').textContent = data.meta.version ? `pushraker ${data.meta.version}` : '';",
     'el(\'pr-version\').textContent = data.meta.version ? `pushraker ${data.meta.version}` : \'\'; fetch(\'/server/pushraker_addons/info\').then(r => r.ok ? r.json() : null).then(j => { const a = j && j.result; const o = el(\'pr-addons\'); if (o) o.remove(); if (!a || !a.version) return; const s = document.createElement(\'span\'); s.id = \'pr-addons\'; const l = document.createElement(\'a\'); l.href = a.url; l.target = \'_blank\'; l.style.margin = \'0\'; l.textContent = "DIEHARDave\'s plugins"; s.append(\' - with \', l, \' \' + a.version); el(\'pr-version\').after(s); }).catch(() => {});'),
    # First setup fills in the printer URL for the buttons from this
    # page's address, without its port (:82 on Kiln OS and Zmod, a page of
    # its own): the buttons open the printer's web UI. The Fill in
    # choices are unchanged.
    ("pushraker/web/index.html",
     "if (!viaMoonraker()) return location.protocol + '//' + location.host;",
     "if (!viaMoonraker()) return location.protocol + '//' + hostname();"),
    # (Gone into pushraker itself: the printer's name in the header, the
    # hook variables in one line, pushraker.conf outside /run, the
    # filament change row fix.)
    # The System section (software update notices) above Custom:
    # web/system.js, served at /pushraker-updates/ next to the update
    # confirm page. It adds nothing when pushraker has these itself.
    ("pushraker/web/index.html",
     '</body>',
     '<script src="/pushraker-updates/system.js"></script>\n</body>'),
]


def pip(*args, env=None):
    cmd = [sys.executable, "-m", "pip", "--disable-pip-version-check",
           "-q", *args]
    print("+", " ".join(cmd[3:]))
    subprocess.run(cmd, check=True, env=env)


def build_wheel(spec: str, tmp: str) -> str:
    """A pushraker wheel built from git (URL@ref): the PR branches and test
    builds that aren't on PyPI."""
    url, _, ref = spec.rpartition("@") if "@" in spec.split("://", 1)[-1] \
        else (spec, "", "")
    src = os.path.join(tmp, "src")
    subprocess.run(["git", "clone", "-q", url, src], check=True)
    if ref:
        subprocess.run(["git", "-C", src, "checkout", "-q", ref], check=True)
    head = subprocess.run(["git", "-C", src, "rev-parse", "--short", "HEAD"],
                          check=True, capture_output=True,
                          text=True).stdout.strip()
    print(f"+ pushraker from {url} {ref or 'default branch'} ({head})")
    dist = os.path.join(tmp, "dist")
    pip("wheel", "--no-deps", "-w", dist, src)
    wheels = [f for f in os.listdir(dist) if f.startswith("pushraker-")]
    if not wheels:
        raise SystemExit("no pushraker wheel was built")
    return os.path.join(dist, wheels[0])


def main() -> int:
    args = sys.argv[1:]
    version = wheel = git = None
    if args[:1] == ["--git"] and len(args) > 1:
        git = args[1]
    elif args[:1] == ["--wheel"] and len(args) > 1:
        wheel = os.path.abspath(args[1])
    elif args:
        version = args[0]
    tmp = tempfile.mkdtemp(prefix="pushraker-vendor-")
    out = os.path.join(tmp, "python")
    try:
        if git:
            wheel = build_wheel(git, tmp)
        if wheel:
            pip("install", "--target", out, "--no-deps", wheel)
            pkg = None
        else:
            pkg = f"pushraker=={version}" if version else "pushraker"
        pip("install", "--target", out, "--no-deps", "--only-binary=:all:",
            "--platform", "any", "--implementation", "py",
            "--python-version", "3.14", *([pkg] if pkg else []), *PURE)
        env = dict(os.environ, PYYAML_FORCE_LIBYAML="0")
        pip("install", "--target", out, "--no-deps", "--no-binary", "pyyaml",
            "pyyaml", env=env)
        # Leftovers that don't belong on the printer: compiled extensions
        # built for this machine, caches, console scripts
        for root, dirs, files in os.walk(out, topdown=False):
            for f in files:
                if f.endswith((".so", ".pyd", ".pyc")):
                    os.remove(os.path.join(root, f))
            for d in dirs:
                if d == "__pycache__":
                    shutil.rmtree(os.path.join(root, d))
        shutil.rmtree(os.path.join(out, "bin"), ignore_errors=True)

        failed = []
        for rel, old, new in PATCHES:
            path = os.path.join(out, rel)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if new in text:
                continue
            if old not in text:
                failed.append(rel)
                continue
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text.replace(old, new, 1))
            print(f"patched {rel}")

        shutil.rmtree(TARGET, ignore_errors=True)
        shutil.copytree(out, TARGET)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    for name in sorted(os.listdir(TARGET)):
        if name.endswith(".dist-info"):
            print("  ", name[:-len(".dist-info")])
    if failed:
        print("WARNING: these fixes no longer apply (check whether upstream "
              "fixed them, then drop them from PATCHES):", *failed)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
