# Copyright Kevin Deldycke <kevin@deldycke.com> and contributors.
#
# This program is Free Software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 59 Temple Place - Suite 330, Boston, MA  02111-1307, USA.

"""Checks on the docs pages that list the test suite, and on the readme assets."""

from __future__ import annotations

import importlib.util
import re
from collections import UserDict
from pathlib import Path

import extra_platforms
import pytest
from extra_platforms import ALL_AGENTS

from mail_deduplicate.cli import Preset, preset_words
from mail_deduplicate.mail_box import BoxFormat

TESTS_DIR = Path(__file__).parent
"""Directory of the test suite."""

PROJECT_ROOT = TESTS_DIR.parent
"""Repository root."""

DOCS_DIR = PROJECT_ROOT / "docs"
"""Directory of the documentation sources."""

TESTS_PAGE = DOCS_DIR / "tests.md"
"""API page of the `tests` package, beside one `tests.{module}.md` page per module."""

ASSETS_DIR = PROJECT_ROOT / "docs" / "assets"
"""Directory holding the pictures the readme and the docs embed."""

CAPTURE_SCRIPT = PROJECT_ROOT / "docs" / "cli_screenshots_update.py"
"""Script drawing the CLI captures the readme and the docs embed."""

CLI_PAGE = DOCS_DIR / "cli.md"
"""Documentation page with the help screen of every command."""

DESIGN_PAGE = PROJECT_ROOT / "docs" / "design.md"
"""Documentation page with the table of the presets."""

FORMATS_PAGE = PROJECT_ROOT / "docs" / "formats.md"
"""Documentation page with the table of the box formats."""

NO_DOCS = "The documentation sources are not part of this tree."
"""Why a test reading `docs/` skips in the sdist, which ships the tests alone."""


def _cli_screenshots():
    """Load `docs/cli_screenshots_update.py` by path, `docs` being no package.

    Skips the calling test where the script is missing.
    """
    if not CAPTURE_SCRIPT.is_file():
        pytest.skip(NO_DOCS)
    spec = importlib.util.spec_from_file_location(
        "cli_screenshots_update", CAPTURE_SCRIPT
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.once
@pytest.mark.parametrize(
    "preset", [preset for preset in Preset if preset_words(preset)], ids=str
)
def test_design_page_spells_out_each_preset(preset):
    """`docs/design.md` lists the options each preset stands for.

    The table of the page is written by hand, so a preset changing its options has
    to change the table too.
    """
    if not DESIGN_PAGE.is_file():
        pytest.skip(NO_DOCS)

    assert f"`{preset_words(preset)}`" in DESIGN_PAGE.read_text(encoding="UTF-8")


@pytest.mark.once
def test_every_test_module_has_a_page():
    """Each module of the test suite has one API page under `docs/`, and no other.

    `repomatic update-docs` writes the page of a new module, but never deletes the
    page of a module that is gone: that page then fails the build on a module
    autodoc cannot import.
    """
    if not TESTS_PAGE.is_file():
        pytest.skip(NO_DOCS)

    documented = {
        module
        for page in DOCS_DIR.glob("tests*.md")
        for module in re.findall(
            r"^\.\. automodule:: (\S+)$",
            page.read_text(encoding="UTF-8"),
            flags=re.MULTILINE,
        )
    }
    modules = {"tests"} | {
        f"tests.{path.stem}"
        for path in TESTS_DIR.glob("*.py")
        if path.stem != "__init__"
    }

    missing = sorted(modules - documented)
    stale = sorted(documented - modules)
    assert not missing, f"No API page documents: {missing}."
    assert not stale, f"API pages document modules that do not exist: {stale}."


@pytest.mark.once
@pytest.mark.parametrize("box_format", BoxFormat, ids=str)
def test_formats_page_lists_each_box_format(box_format):
    """`docs/formats.md` opens a table row with each box format.

    The table of the page is written by hand, so a new format has to add its row.
    Only a row that opens with the format counts: the table of what a copy keeps
    names formats in its other columns.
    """
    if not FORMATS_PAGE.is_file():
        pytest.skip(NO_DOCS)

    page = FORMATS_PAGE.read_text(encoding="UTF-8")
    row = re.compile(rf"^\| `{box_format}` ", flags=re.MULTILINE)
    assert row.search(page), f"`docs/formats.md` has no table row for `{box_format}`."


@pytest.mark.once
def test_cli_page_renders_the_command_tree():
    """`docs/cli.md` renders the help of every command from one `{click:tree}` block.

    The block covers each option by construction, so only its removal can leave an
    option out of the published reference.
    """
    if not CLI_PAGE.is_file():
        pytest.skip(NO_DOCS)

    page = CLI_PAGE.read_text(encoding="UTF-8")
    assert re.search(r"^```\{click:tree\} mdedup$", page, flags=re.MULTILINE), (
        "`docs/cli.md` has no `{click:tree} mdedup` block."
    )


def _pages_embedding(stem: str) -> list[Path]:
    """The readme and docs pages that embed the capture named `stem`."""
    pages = [PROJECT_ROOT / "readme.md", *sorted((PROJECT_ROOT / "docs").glob("*.md"))]
    return [
        page
        for page in pages
        if f"assets/{stem}.svg" in page.read_text(encoding="UTF-8")
    ]


@pytest.mark.once
def test_every_cli_capture_is_embedded():
    """Each capture `docs/cli_screenshots_update.py` writes is embedded in a page.

    That page is the readme or a docs page, and no SVG in `docs/assets/` outlives the
    capture that produced it.

    The stems of the captures are the file names the pages link, so renaming one
    in the script breaks a page silently: GitHub serves a 404 where the readme's
    picture was, and nothing in a docs build reads that URL. The reverse direction
    rots the same way: a capture dropped from the script leaves its SVG in the
    tree, unreferenced and never refreshed again.
    """
    if not ASSETS_DIR.is_dir():
        pytest.skip(NO_DOCS)

    captures = _cli_screenshots().CAPTURES
    assert captures, "no capture left in docs/cli_screenshots_update.py"

    unlinked = [entry.stem for entry in captures if not _pages_embedding(entry.stem)]
    assert not unlinked, f"no page embeds a picture of: {unlinked}."

    stems = {entry.stem for entry in captures}
    orphans = [path.name for path in ASSETS_DIR.glob("*.svg") if path.stem not in stems]
    assert not orphans, f"SVGs no capture produces: {orphans}."


@pytest.mark.once
def test_pages_show_the_command_their_picture_runs():
    """A page embedding a capture shows the command line the capture ran.

    The picture and the command sit side by side, and a reader compares them: an
    option changed in one and not the other reads as the picture disagreeing with
    the instructions. Nothing compares the two, since the command is prose to
    every other check here.

    A capture forcing an error is the exception: its command reproduces nothing
    on a reader's boxes, so its page explains the picture instead.
    """
    if not ASSETS_DIR.is_dir():
        pytest.skip(NO_DOCS)

    for entry in _cli_screenshots().CAPTURES:
        if entry.injected:
            continue
        for page in _pages_embedding(entry.stem):
            assert entry.command_line in page.read_text(encoding="UTF-8"), (
                f"{page.relative_to(PROJECT_ROOT)} embeds {entry.stem} but never "
                f"shows the command it pictures: {entry.command_line}"
            )


@pytest.mark.once
def test_cli_capture_prompts_fit_their_window():
    """Every captured command line fits its window on one row.

    `docs/cli_screenshots_update.py` rejects an over-long invocation before it
    draws one, but the guard only runs when someone recaptures by hand. This runs
    the same guard over the committed captures instead, so an option added to a
    capture and not to its picture cannot land unnoticed.

    A wrapped prompt reads as two commands, and the second one opens mid-option:
    the picture would teach an invocation nobody can type.
    """
    module = _cli_screenshots()
    for entry in module.CAPTURES:
        # Exits with a message naming the row that overflows.
        module.check_column_budget(entry)


@pytest.mark.once
def test_captures_run_outside_any_agent(monkeypatch):
    """The captures run without any variable that makes `mdedup` detect an agent.

    The bug report asks a detected agent to show it to its user, a line no person
    running `mdedup` sees. Each agent `extra-platforms` detects reads a variable of
    its own, so a new release can name one the capture script does not drop.
    """
    read: set[str] = set()

    class Spy(UserDict):
        """An empty environment that records every variable looked up in it."""

        def __contains__(self, name):
            read.add(name)
            return False

        def get(self, name, default=None):
            read.add(name)
            return default

    names: set[str] = set()
    with monkeypatch.context() as patch:
        patch.setattr("extra_platforms.detection.environ", Spy())
        for agent in ALL_AGENTS:
            read.clear()
            # The cached detection function would answer for this machine instead.
            getattr(extra_platforms, agent.detection_func_id).__wrapped__()
            # The control: the detection reads the environment through the spy.
            assert read, f"{agent.id} read no variable through the spy."
            names |= read

    for name in names:
        monkeypatch.setenv(name, "1")
    leaked = names & set(_cli_screenshots().capture_environment())
    assert not leaked, f"the captures keep the agent variables: {sorted(leaked)}."


@pytest.mark.once
def test_self_referencing_urls_name_a_file_the_tree_holds():
    """A `raw.githubusercontent.com` URL to this repository names a file it carries.

    This covers the URLs that point at the `main` branch.

    Nothing else resolves these: they are fetched by a reader far from any test,
    on GitHub and on PyPI, where the readme is the whole page. Renaming a file
    under `docs/assets/` therefore breaks every surface at once, with no build
    and no link check in between.

    A URL pinned to a tag names a historical tree and is skipped, the working
    copy being no evidence about what that tag held.
    """
    if not ASSETS_DIR.is_dir():
        pytest.skip(NO_DOCS)

    url_re = re.compile(
        r"https://raw\.githubusercontent\.com/kdeldycke/mail-deduplicate/"
        r"(?:refs/heads/)?main/(?P<path>[^\s<>\"')|]+)"
    )
    files = [
        *sorted((PROJECT_ROOT / "mail_deduplicate").rglob("*.py")),
        *sorted((PROJECT_ROOT / "tests").glob("*.py")),
        *sorted((PROJECT_ROOT / "docs").glob("*.md")),
        PROJECT_ROOT / "readme.md",
    ]
    hits = []
    for path in files:
        if not path.is_file():
            continue
        lines = path.read_text(encoding="UTF-8").splitlines()
        for lineno, line in enumerate(lines, 1):
            for match in url_re.finditer(line):
                target = match.group("path")
                if not (PROJECT_ROOT / target).is_file():
                    source = path.relative_to(PROJECT_ROOT)
                    hits.append(f"{source}:{lineno} names {target}")
    assert not hits, "URLs naming a file the tree no longer holds:\n" + "\n".join(hits)
