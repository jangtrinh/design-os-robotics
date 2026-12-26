#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""README.md, docs/llms.txt and docs/index.html only name commands, flags, API routes and links that exist.

A documented command line goes through the script's own argument parser, which is
stopped as soon as parsing ends, so no tool does any work and no port is opened.
"""
import argparse
import contextlib
import html
import io
import re
import runpy
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
DOCS = ("README.md", "docs/llms.txt", "docs/index.html")
SCRIPTS = {p.name: p for p in (ROOT / "tools").rglob("*.py")}
APP = (ROOT / "tools/mochi-soul-engine/app.py").read_text(encoding="utf-8")


class Parsed(Exception):
    """The script accepted its command line."""


def read(doc: str) -> str:
    text = (ROOT / doc).read_text(encoding="utf-8")
    return html.unescape(re.sub(r"</?(?:code|pre)\b[^>]*>", "`", text)) if doc.endswith(".html") else text


def command_lines(text: str) -> set[str]:
    """Every documented call of a script under tools/, without the leading python3."""
    joined = text.replace("\\\n", " ")
    fenced = re.findall(r"^\s*python3 (tools/[^\n`]*)", joined, re.M)
    inline = re.findall(r"`(?:python3 )?((?:tools/)?[\w./-]+\.py [^`\n]+)`", joined)
    return {re.split(r"&&|\s#", c)[0].strip() for c in fenced + inline}


def parse_error(script: Path, argv: list[str]) -> str:
    """Run the script up to the end of argument parsing; return its complaint, or ""."""
    real_init, real_parse = argparse.ArgumentParser.__init__, argparse.ArgumentParser.parse_args

    def init(self, *a, **kw):
        real_init(self, *a, **{**kw, "allow_abbrev": False})

    def parse(self, *a, **kw):
        real_parse(self, *a, **kw)
        raise Parsed

    err = io.StringIO()
    path = list(sys.path)
    try:
        with mock.patch.object(argparse.ArgumentParser, "__init__", init), \
             mock.patch.object(argparse.ArgumentParser, "parse_args", parse), \
             mock.patch.object(sys, "argv", [str(script), *argv]), \
             contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(script), run_name="__main__")
    except Parsed:
        return ""
    except SystemExit as stop:
        return (err.getvalue().strip().splitlines() or [f"exit {stop.code}"])[-1] if stop.code else ""
    finally:
        sys.path[:] = path
    return "finished without parsing its arguments"


class DocsMatchTools(unittest.TestCase):
    def test_documented_commands_parse(self):
        checked = 0
        for doc in DOCS:
            for line in sorted(command_lines(read(doc))):
                name, *argv = shlex.split(line)
                with self.subTest(doc=doc, command=line):
                    script = ROOT / name if "/" in name else SCRIPTS.get(name)
                    self.assertTrue(script and script.is_file(), "no such script")
                    if "import argparse" in script.read_text(encoding="utf-8"):
                        self.assertEqual(parse_error(script, argv), "")
                        checked += 1
        self.assertGreater(checked, 5, "found almost no commands: the pattern no longer fits the docs")

    def test_flags_named_beside_a_script_exist(self):
        for doc in DOCS[:2]:
            for line in read(doc).splitlines():
                names = set(re.findall(r"\((?:https://\S+?/)?tools/(?:[\w-]+/)*([\w-]+\.py)\)", line))
                if len(names) != 1:
                    continue
                source = SCRIPTS[names.pop()].read_text(encoding="utf-8")
                for flag in re.findall(r"`(--[a-z-]+)", line):
                    with self.subTest(doc=doc, flag=flag):
                        self.assertTrue(f'"{flag}"' in source, "the script has no such flag")

    def test_api_routes_exist(self):
        get, post = APP.split("def do_POST", 1)
        for doc in DOCS:
            for method, route in set(re.findall(r"(?:\b(GET|POST) )?(/api/[\w./-]*\w)", read(doc))):
                with self.subTest(doc=doc, route=f"{method} {route}".strip()):
                    source = {"GET": get, "POST": post}.get(method, APP)
                    self.assertTrue(f'"{route}"' in source, "app.py has no such route")

    def test_studio_port_is_the_default_one(self):
        port = re.search(r'"MOCHI_STUDIO_PORT", "(\d+)"', APP).group(1)
        named = r"(?:127\.0\.0\.1|localhost):(\d{4})|\bport `?(\d{4})|app\.py --port (\d{4})"
        checked = 0
        for doc in (*DOCS, "tools/mochi-soul-engine/studio.html"):
            for found in re.findall(named, read(doc)):
                checked += 1
                with self.subTest(doc=doc):
                    self.assertEqual("".join(found), port)
        self.assertGreater(checked, 5, "found almost no ports: the pattern no longer fits the docs")

    def test_repository_links_use_the_real_owner(self):
        for doc in DOCS:
            for owner in set(re.findall(r"github\.com/([\w-]+)/design-os-robotics", read(doc))) | set(
                re.findall(r"([\w-]+)\.github\.io/design-os-robotics", read(doc))
            ):
                with self.subTest(doc=doc):
                    self.assertEqual(owner, "jangtrinh")


if __name__ == "__main__":
    unittest.main()
