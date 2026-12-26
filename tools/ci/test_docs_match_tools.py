#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-PolyForm-Shield-1.0.0
# SPDX-FileCopyrightText: 2026 Jang Trinh
"""README.md, docs/llms.txt and docs/index.html only name commands, flags, API routes and links that exist,
and every size, version and benchmark figure is the one in the code or in plans/reports/.

A documented command line goes through the script's own argument parser, which is
stopped as soon as parsing ends, so no tool does any work and no port is opened.
"""
import argparse
import contextlib
import html
import io
import json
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
LIVING = (*DOCS, "CONTEXT.md", ".project-agent.md", "docs/ART-DIRECTION.md",
          *(p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "knowledge").glob("0*.md"))))
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tools/mochi-soul-engine")]
import engine
from mmap_assets import PARTITION_BYTES


def report(name: str) -> dict:
    return json.loads((ROOT / f"plans/reports/benchmark-{name}.json").read_text(encoding="utf-8"))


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

    def test_llms_txt_is_the_same_in_both_places(self):
        self.assertTrue((ROOT / "llms.txt").is_file(), "llms.txt is missing at the root of the repository")
        self.assertEqual(read("llms.txt"), read("docs/llms.txt"), "copy docs/llms.txt over llms.txt")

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

    def assert_figures(self, docs, pattern: str, *allowed: str, at_least: int = 1) -> None:
        found = [(doc, value) for doc in docs for value in re.findall(pattern, read(doc))]
        self.assertGreaterEqual(len(found), at_least, f"{pattern} no longer fits the docs")
        for doc, value in found:
            with self.subTest(doc=doc, pattern=pattern):
                self.assertIn(value, allowed, f"update {doc}: the code or the report in plans/reports/ now says otherwise")

    def test_pack_sizes(self):
        gifs = [p.stat().st_size for p in (ROOT / "themes/procedural-mochi").glob("*.gif") if p.stem != "mochi_60fps_spring_transition"]
        pack = report("avatar-perf")["2. Procedural Mochi-21 (Code)"]["summary"]
        self.assertEqual((len(gifs), sum(gifs)), (21, pack["total_gif_bytes"]))
        self.assertAlmostEqual(pack["flash_free_mb"], (PARTITION_BYTES - pack["total_bin_bytes"]) / 2**20)
        self.assert_figures(LIVING, r"(?<![\d.,])(2\d\d(?:\.\d\d)?)[ _]KB", f"{sum(gifs) / 1024:.2f}", f"{sum(gifs) / 1024:.0f}", at_least=10)
        self.assert_figures(LIVING, r"`([\d,]+)` bytes free", f"{PARTITION_BYTES - pack['total_bin_bytes']:,}")
        self.assert_figures(LIVING, r"→ ([\d,]+) B\b|\b(?:is|pack:) `?([\d,]+) B\b", ("", f"{pack['total_bin_bytes']:,}"))
        # A checksum depends on the fonts and the wake-word model in the reader's own dump.
        self.assertEqual([doc for doc in LIVING if re.search(r"(?i)checksum[ `]*0x|0x5867", read(doc))], [])
        self.assertNotIn("0x540000", (ROOT / "tools/benchmark-avatar-perf.py").read_text(encoding="utf-8"))

    def test_benchmark_figures(self):
        avatar = report("avatar-perf")["2. Procedural Mochi-21 (Code)"]["summary"]
        hud, reflex, studio = report("proactive-bridge"), report("reflex-60fps"), report("live-companion-app")["ac01_unified_pipeline"]
        idle = report("mochi-soul-engine-idle-runs")["summary"]  # the medians every headline uses
        for pattern, *allowed in (
            (r"([\d.]+)[ _][uµ]s/frame", f"{reflex['us_per_60hz_step']:.2f}", f"{avatar['avg_host_decode_us']:.1f}"),
            (r"([\d.]+)[ _][uµ]s/tick", f"{idle['us_per_math_tick_all_runs']['median']:.2f}"),
            (r"\(`([\d,]+) ticks/s`\)", f"{idle['ticks_per_sec_all_runs_median']:,.0f}"),
            (r"([\d.]+) [uµ]s(?:/tx|` SQLite)", f"{idle['us_per_sqlite_write_all_runs']['median']:.1f}"),
            (r"([\d.]+) ms/card", f"{hud['hud_render_ms']:.2f}"),
            (r"HUD[^\n]{0,60}?`([\d,]+) B`|PNG \(`([\d,]+) B`\)", ("", f"{hud['hud_png_bytes']:,}"), (f"{hud['hud_png_bytes']:,}", "")),
            (r"([\d.]+) µs/packet", f"{hud['validation_us_per_packet']:.2f}"),
            (r"([\d.]+) µs/event", f"{studio['mean_latency_us']:.2f}"),
            (r"`([\d,]+) events/s`", f"{studio['throughput_events_per_sec']:,.0f}"),
        ):
            self.assert_figures((*DOCS, "docs/ART-DIRECTION.md"), pattern, *allowed)

    def test_solver_size_on_the_landing_page(self):
        own = re.search(r"var vel = \{([^}]*)\}", read("docs/index.html"))[1].count(":")
        self.assert_figures(["docs/index.html"], r"(?:Live|driven by the) (\d+)-DOF", str(own), at_least=2)

    def test_names_come_from_the_code(self):
        commands = re.findall(r'add_parser\(\s*"([a-z-]+)"', (ROOT / "tools/robotctl.py").read_text(encoding="utf-8"))
        self.assert_figures(LIVING, r"python3 tools/robotctl\.py ([a-z][a-z-]+)", *commands, at_least=4)
        self.assert_figures(LIVING, r"ota_0`(?:(?!ota_1)[^\n])*?`?\*{0,2}v(\d+\.\d+\.\d+)", "2.4.2", at_least=4)
        help_text = (ROOT / "tools/cook-procedural-avatar.py").read_text(encoding="utf-8")
        for number, name in engine.STAGE_NAMES.items():
            self.assertIn(f"{number}={name.split(': ')[1]}", help_text)

    def test_repository_links_use_the_real_owner(self):
        for doc in DOCS:
            for owner in set(re.findall(r"github\.com/([\w-]+)/design-os-robotics", read(doc))) | set(
                re.findall(r"([\w-]+)\.github\.io/design-os-robotics", read(doc))
            ):
                with self.subTest(doc=doc):
                    self.assertEqual(owner, "jangtrinh")


if __name__ == "__main__":
    unittest.main()
