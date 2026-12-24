# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Assemble one Lambda tree inside the publish's build stage (standard library only).

Run by ``lambda_build``'s generated Dockerfiles, in the AWS Lambda Python 3.12 base
image on the build host's own platform:

    python3 lambda_tree.py <source> <out> <prefix>

It copies ``source`` into ``out`` without its tests, its requirements files or any
cached bytecode, makes every file readable by everyone (and every directory
searchable), and then writes an unchecked-hash ``.pyc`` for every ``.py`` under
``out``, recording each source path as ``<prefix>/<path relative to out>``. The files
are compiled one after another in sorted order in this one process, so the same
files give the same bytes (``compileall -j`` would not: the order its workers take
files in changes ``marshal``'s reference flags). A file of the source that does not
compile fails the build; one of an installed package (some ship templates or files
for other Python versions) is reported and left without bytecode.
"""

import os
import py_compile
import shutil
import stat
import sys

SKIP_DIRS = {"__pycache__", ".pytest_cache", "tests"}


def is_test_or_build_file(name: str) -> bool:
    return (
        name.endswith(".pyc")
        or name == "conftest.py"
        or (name.startswith("requirements") and name.endswith(".txt"))
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
    )


def copy_source(source: str, out: str) -> set:
    """Copy the source into ``out``; the paths copied, relative to ``out``."""
    copied: set = set()
    for root, dirs, files in os.walk(source):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        relative = os.path.relpath(root, source)
        target = os.path.normpath(os.path.join(out, relative))
        os.makedirs(target, exist_ok=True)
        for name in sorted(files):
            if is_test_or_build_file(name):
                continue
            shutil.copyfile(os.path.join(root, name), os.path.join(target, name))
            copied.add(os.path.normpath(os.path.join(relative, name)))
    return copied


def normalize_modes(out: str) -> None:
    for root, dirs, files in os.walk(out):
        for name in dirs:
            os.chmod(os.path.join(root, name), 0o755)
        for name in files:
            path = os.path.join(root, name)
            mode = os.stat(path).st_mode
            os.chmod(path, 0o755 if mode & stat.S_IXUSR else 0o644)
    os.chmod(out, 0o755)


def sources(out: str) -> list:
    found = []
    for root, dirs, files in os.walk(out):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            if name.endswith(".py"):
                found.append(os.path.relpath(os.path.join(root, name), out))
    return sorted(found)


def compile_all(out: str, prefix: str) -> list:
    """Compile every module; ``(relative path, error)`` for each that does not."""
    failures = []
    for relative in sources(out):
        try:
            py_compile.compile(
                os.path.join(out, relative),
                dfile=prefix.rstrip("/") + "/" + relative.replace(os.sep, "/"),
                doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
        except (py_compile.PyCompileError, SyntaxError, ValueError) as error:
            failures.append((relative, str(error)))
    return failures


def main(source: str, out: str, prefix: str) -> int:
    os.makedirs(out, exist_ok=True)
    copied = copy_source(source, out)
    failures = compile_all(out, prefix)
    normalize_modes(out)
    fatal = [(path, error) for path, error in failures if path in copied]
    for path, error in failures:
        kind = "error" if (path, error) in fatal else "warning: an installed package's file"
        print(f"{kind}: {path} does not compile: {error}", file=sys.stderr)
    compiled = len(sources(out)) - len(failures)
    print(f"{len(copied)} source files, {compiled} modules compiled for {prefix}")
    return 1 if fatal else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
