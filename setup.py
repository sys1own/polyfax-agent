"""Compile the Rust `polyfax-ir` engine and ship it inside the wheel."""

import os
import shutil
import subprocess
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.dist import Distribution

ROOT = Path(__file__).resolve().parent


class BuildWithEngine(build_py):
    def run(self):
        super().run()
        if getattr(self, "editable_mode", False):
            return
        # An external CARGO_TARGET_DIR is honoured; a relative one is relative to the source tree, as cargo sees it.
        target = ROOT / (os.environ.get("CARGO_TARGET_DIR") or "target")
        subprocess.run(["cargo", "build", "--release", "-p", "polyfax-ir", "--target-dir", str(target)],
                       cwd=ROOT, check=True)
        destination = Path(self.build_lib) / "polyfax_agent" / "_bin"
        destination.mkdir(parents=True, exist_ok=True)
        name = "polyfax-ir.exe" if (target / "release" / "polyfax-ir.exe").exists() else "polyfax-ir"
        shutil.copy2(target / "release" / name, destination / name)


class PlatformDistribution(Distribution):
    def has_ext_modules(self):
        return True


setup(cmdclass={"build_py": BuildWithEngine}, distclass=PlatformDistribution)
