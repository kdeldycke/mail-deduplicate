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

from __future__ import annotations

import email.utils
import logging
import re
import sqlite3
import subprocess
import sys
from base64 import b64encode
from collections import Counter
from fractions import Fraction
from importlib.metadata import metadata
from mailbox import Maildir, mbox
from pathlib import Path

import click
import pytest
from click_extra.bug_report import (
    MAX_FRAMES,
    MAX_MESSAGE_LENGTH,
    REPORT_END,
    REPORT_START,
    REPORTS_FOLDER,
    cli_version,
    report_form_url,
    save_report,
)

from mail_deduplicate import bug_report, deduplicate
from mail_deduplicate.bug_report import (
    FAILURE_ATTRIBUTE,
    ISSUES_URL,
    REPORT_URL,
    SAMPLES,
    FailureLog,
    blame,
    capture,
    fingerprint,
    log_report,
)
from mail_deduplicate.cache import default_cache_dir
from mail_deduplicate.cli import mdedup
from mail_deduplicate.deduplicate import (
    Deduplicate,
    DuplicateSet,
    HashedMail,
    MailMeta,
    Stat,
    _hash_in_worker,
    _init_hash_worker,
    _init_select_worker,
    _select_in_worker,
)
from mail_deduplicate.mail import DedupMailMixin, TooFewHeaders
from mail_deduplicate.mail_box import BoxFormat, MaildirDedupMail, resolve_mail_path
from mail_deduplicate.strategy import Strategy

from .conftest import (
    ALL_FORMATS,
    MailFactory,
    assert_one_line_error,
    check_box,
    mail_files,
    metrics,
)

DOOMED_ID = "<doomed@orchard.example>"
"""`Message-ID` of the test mail that the patched code fails on."""

MAIL_FACTORY_CONTENT = ("foo@bar.com", "A duplicate mail", "Да, они летят.")
"""Header values and body of every `MailFactory` mail, which no report may show."""

PERSONAL = (
    "Clementine Orchard",
    "clementine@orchard.example",
    "quince@orchard.example",
    "Picnic in Lyon",
    "pear-123",
    "Fig-Boundary-77",
    "pommes",
    "plum tart",
    "harvest-plan.pdf",
)
"""Names, addresses and words the test mails spell out, and no fingerprint shows."""

PREAMBLE_MAIL = (
    b"From: Clementine Orchard <clementine@orchard.example>\r\n"
    b"To: quince@orchard.example\r\n"
    b"Subject: Picnic in Lyon\r\n"
    b"Date: Thu, 11 Oct 2018 09:30:00 +0800\r\n"
    b"Message-ID: <pear-123@orchard.example>\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="Fig-Boundary-77"\r\n'
    b"\r\n" + "Gâteau aux pommes préparé.\r\n".encode() + b"--Fig-Boundary-77\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"Content-Transfer-Encoding: 8bit\r\n"
    b"\r\n"
    b"Bring the plum tart.\r\n"
    b"--Fig-Boundary-77\r\n"
    b'Content-Type: application/pdf; name="harvest-plan.pdf"\r\n'
    b'Content-Disposition: attachment; filename="harvest-plan.pdf"\r\n'
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n" + b64encode(b"%PDF-1.4 apples and pears") + b"\r\n"
    b"--Fig-Boundary-77--\r\n"
)
"""A multipart mail with 8-bit UTF-8 bytes in its preamble, as in
https://github.com/kdeldycke/mail-deduplicate/issues/1085"""

EIGHT_BIT_MAIL = (
    "From: Clementine Orchard <clementine@orchard.example>\n"
    "To: quince@orchard.example\n"
    "Subject: Picnic in Lyon, à midi\n"
    "Date: [mail_date]\n"
    "Message-ID: <pear-123@orchard.example>\n"
    "Content-Type: text/plain; charset=us-ascii\n"
    "\n"
    "Bring the plum tart, à bientôt.\n"
).encode()
"""A mail with 8-bit header values, a body its charset cannot decode and a `Date`
that is no date, as in https://github.com/kdeldycke/mail-deduplicate/issues/954"""


def report_url(title: str) -> str:
    """The URL of the bug report form that a report links to, with `title` filled in."""
    return report_form_url(REPORT_URL, title)


def report_block(output: str) -> str:
    """The lines between the two markers of the bug report in a run's output."""
    start = output.index(REPORT_START)
    return output[start : output.index(REPORT_END, start)]


def saved_report(output: str) -> str:
    """The content of the file that the last line of a run's output names.

    The file sits in the reports folder of the cache, and holds the report as it is
    printed, from its headline to its end marker, without its own path.
    """
    *_, label, name = output.rstrip().splitlines()
    assert label == "This report is also saved in this file:"
    path = Path(name)
    assert path.parent == default_cache_dir() / REPORTS_FOLDER
    saved = path.read_text(encoding="UTF-8")
    start = output.index(saved.splitlines()[0])
    end = output.index(REPORT_END, start) + len(REPORT_END)
    assert saved == f"{output[start:end]}\n"
    assert name not in saved
    return saved


def fail_on_doomed(monkeypatch, method: str, error: Exception) -> None:
    """Make a method of the mails raise `error` on the mail carrying `DOOMED_ID`."""
    original = getattr(DedupMailMixin, method)

    def patched(self, *args, **kwargs):
        if self.get("Message-ID") == DOOMED_ID:
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DedupMailMixin, method, patched)


@pytest.fixture()
def worker_state(monkeypatch):
    """Isolate the state a worker function sets up when called in the test process."""
    monkeypatch.setattr(deduplicate, "_WORKER", {})
    root = logging.getLogger()
    level = root.level
    yield
    root.setLevel(level)


@pytest.mark.parametrize("raw", (PREAMBLE_MAIL, EIGHT_BIT_MAIL), ids=("mime", "8bit"))
def test_fingerprint_shows_no_content(raw):
    """A fingerprint shows no name, address, subject, body or file name."""
    present = [text for text in PERSONAL if text.encode() in raw]
    # The control: the mail does hold the personal data a leak would show.
    assert len(present) >= 5
    print_ = fingerprint(raw)
    assert [text for text in present if text in print_] == []


def test_fingerprint_shows_mime_structure():
    """The structure of a multipart mail shows, down to its preamble.

    The preamble is what https://github.com/kdeldycke/mail-deduplicate/issues/1085
    tripped on.
    """
    print_ = fingerprint(PREAMBLE_MAIL)
    assert print_.startswith(f"size: {len(PREAMBLE_MAIL)} B, line endings: CRLF\n")
    assert "  Date: 'Thu, 11 Oct 2018 09:30:00 +0800'" in print_
    assert "  MIME-Version: '1.0'" in print_
    assert "  Subject: <14 B ascii>" in print_
    assert "  Content-Type: multipart/mixed; boundary: <17 B ascii>" in print_
    assert re.search(r"multipart/mixed, preamble \d+ B 8-bit UTF-8", print_)
    assert "    text/plain; charset=utf-8, cte 8bit, payload" in print_
    assert re.search(r"application/pdf, cte base64, attachment, .* decoded", print_)


def test_fingerprint_shows_8bit_values():
    """8-bit header values and an undecodable body show by their kind of bytes.

    A `Date` shows as it is, even when it is no date.
    """
    print_ = fingerprint(EIGHT_BIT_MAIL)
    assert "line endings: LF" in print_
    assert "  Date: '[mail_date]'" in print_
    assert re.search(r"  Subject: <\d+ B 8-bit UTF-8>", print_)
    assert "text/plain; charset=us-ascii, payload" in print_
    assert "invalid for its charset" in print_


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        pytest.param(b"", "text/plain, payload empty", id="empty"),
        pytest.param(
            b"\x00\xff\xfe",
            "payload 3 B 8-bit, not UTF-8, control bytes",
            id="binary",
        ),
        pytest.param(
            b"Subject: \xff\xfe\x00\n\nbody",
            "Subject: <3 B 8-bit, not UTF-8, control bytes>",
            id="binary-header",
        ),
        pytest.param(
            b"a line with no colon\n\nbody",
            "defects MissingHeaderBodySeparatorDefect",
            id="no-header",
        ),
        # The defects the parser found show on the part they belong to.
        pytest.param(
            b"Content-Type: multipart/mixed; boundary=x\n\n--x\n"
            b"Content-Type: text/plain\n",
            "multipart/mixed, preamble none, epilogue none, defects "
            "CloseBoundaryNotFoundDefect",
            id="unclosed-boundary",
        ),
        pytest.param(
            b"Content-Type: message/rfc822\n\nnot a mail",
            "\n    text/plain, payload 10 B ascii, defects",
            id="rfc822-not-a-mail",
        ),
        pytest.param(
            b"Content-Type: text/plain; charset=\xff\xfe\n\nbody",
            "Content-Type: text/plain; ?: <10 B 8-bit, not UTF-8>",
            id="binary-charset",
        ),
        pytest.param(
            b"Content-Type: text/plain; charset=x-kiwi\n\nbody",
            "text/plain; charset=x-kiwi, payload 4 B ascii, unknown charset",
            id="unknown-charset",
        ),
        pytest.param(
            b"Subject: a\r\nTo: b\n\nbody\rmore\n",
            "line endings: mixed: 1 CRLF, 3 LF, 1 CR",
            id="mixed-line-endings",
        ),
    ),
)
def test_fingerprint_describes_broken_mails(raw, expected):
    """A broken mail still gets a fingerprint, which shows what is wrong with it."""
    print_ = fingerprint(raw)
    assert print_.startswith(f"size: {len(raw)} B, line endings: ")
    assert expected in print_


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        pytest.param(
            b"Subject: =?utf-8?B?UGVhcg==?=\n\nbody",
            "Subject: <20 B ascii, encoded words utf-8/B>",
            id="encoded-word",
        ),
        pytest.param(
            b"Date: " + b"7" * 300 + b"\n\nbody",
            f"Date: '{'7' * bug_report.MAX_VALUE_LENGTH}...'",
            id="long-date",
        ),
        # The 8-bit time zone name in the `Date` of issue 1117.
        pytest.param(
            b"Date: Sat, 10 Sep 2005 08:44:22 +0200 (Paris, Madrid (heure d'\xe9t\xe9))"
            b"\n\nbody",
            "Date: 'Sat, 10 Sep 2005 08:44:22 +0200 (<27 B 8-bit, not UTF-8>)'",
            id="8bit-date-comment",
        ),
        # The quoted parenthesis closes no comment.
        pytest.param(
            b"Date: Thu, 11 Oct 2018 09:30:00 +0800 (a \\) b (c)) (d)\n\nbody",
            "Date: 'Thu, 11 Oct 2018 09:30:00 +0800 (<10 B ascii>) (<1 B ascii>)'",
            id="nested-comments",
        ),
        pytest.param(
            b"Date: Thu, 11 Oct 2018 09:30:00 +0800 (Lyon\n\nbody",
            "Date: 'Thu, 11 Oct 2018 09:30:00 +0800 (<4 B ascii>'",
            id="unclosed-comment",
        ),
        # The semicolon quoted after an escaped quote splits no parameter.
        pytest.param(
            b'Content-Type: text/plain; name="a\\"b;c"\n\nbody',
            "Content-Type: text/plain; name: <8 B ascii>",
            id="escaped-quote",
        ),
        pytest.param(
            b"Content-Type: text/plain;; charset=utf-8\n\nbody",
            "Content-Type: text/plain; charset=utf-8",
            id="empty-parameter",
        ),
    ),
)
def test_fingerprint_shows_header_values(raw, expected):
    """Header values show by their shape, and a `Content-Type` by its structure.

    A `Date` shows as it is, but for its comments, up to a capped length.
    """
    assert expected in fingerprint(raw)


@pytest.mark.parametrize("name", sorted(bug_report.VERBATIM_HEADERS))
def test_fingerprint_masks_comments(name):
    """Each header shown as it is shows its comments by their shape alone."""
    print_ = fingerprint(f"{name}: 1.0 (Picnic in Lyon)\n\nbody".encode())
    assert f"  {name}: '1.0 (<14 B ascii>)'" in print_
    assert "Picnic in Lyon" not in print_


def test_fingerprint_failure_is_reported(monkeypatch):
    """A mail the fingerprint cannot describe gets a line saying so.

    The bug report still renders.
    """

    def fail(*args, **kwargs):
        raise RuntimeError("Unexpected quince.")

    monkeypatch.setattr(bug_report, "part_lines", fail)

    assert fingerprint(b"Subject: a\n\nbody") == (
        "Fingerprint unavailable: RuntimeError."
    )


def test_bytes_recovered_from_surrogates():
    """The surrogate parsing leaves for a non-ASCII byte turns back into that byte.

    A surrogate from no byte shows as the invalid UTF-8 it is.
    """
    assert bug_report.to_bytes(f"touch{chr(0xDCC3)}{chr(0xDCA9)}") == b"touch\xc3\xa9"
    assert bug_report.to_bytes(chr(0xD800)) == b"\xed\xa0\x80"


def test_fingerprint_length_is_capped():
    """A mail with hundreds of headers does not flood the report."""
    raw = b"".join(b"X-Kiwi-%d: %d\n" % (index, index) for index in range(500))
    lines = fingerprint(raw + b"\nbody").splitlines()
    assert len(lines) == bug_report.MAX_FINGERPRINT_LINES + 1
    assert lines[-1].endswith(" more lines")


@pytest.mark.once
def test_issues_url_matches_package_metadata():
    """The URL the report gives is the `Issues` URL of the package."""
    urls = metadata("mail-deduplicate").get_all("Project-URL") or []
    assert f"Issues, {ISSUES_URL}" in urls


def test_traceback_holds_no_path():
    """The traceback of a report names modules and lines, and no file."""
    try:
        raise ValueError("Unexpected melon.")
    except ValueError as expt:
        failure = capture(expt, "hashing")
    assert failure.error == "ValueError: Unexpected melon."
    assert len(failure.frames) == 1
    assert re.fullmatch(
        r"tests\.test_bug_report:\d+ in test_traceback_holds_no_path",
        failure.frames[0],
    )


def test_traceback_starts_in_the_blamed_block():
    """The frame of `blame()` that catches the error stays out of the traceback.

    The traceback names a method with its class.
    """
    with (
        pytest.raises(ValueError) as exc_info,
        blame(MaildirDedupMail(), "copying"),
    ):
        Fraction("pear")

    frames = getattr(exc_info.value, FAILURE_ATTRIBUTE).frames
    assert re.fullmatch(
        r"tests\.test_bug_report:\d+ in test_traceback_starts_in_the_blamed_block",
        frames[0],
    )
    assert re.fullmatch(r"fractions:\d+ in Fraction\.__new__", frames[-1])


def dive(depth: int) -> None:
    """Raise an error from `depth` calls further down."""
    if depth:
        dive(depth - 1)
    raise ValueError("Deep melon.")


def test_traceback_keeps_the_innermost_frames():
    """A deep traceback keeps the frames closest to the error, and counts the rest."""
    depth = 20
    try:
        dive(depth)
    except ValueError as expt:
        frames = capture(expt, "hashing").frames

    # This test, then each of the calls to `dive()`.
    outer = 1 + depth + 1 - MAX_FRAMES
    assert frames[0] == f"... {outer} outer frames"
    assert len(frames) == MAX_FRAMES + 1
    assert re.fullmatch(r"tests\.test_bug_report:\d+ in dive", frames[-1])


@pytest.mark.parametrize(
    ("error", "expected"),
    (
        pytest.param(
            ValueError("Unexpected melon."),
            "ValueError: Unexpected melon.",
            id="builtin",
        ),
        pytest.param(
            sqlite3.OperationalError("database is locked"),
            "sqlite3.OperationalError: database is locked",
            id="other-module",
        ),
        pytest.param(
            ValueError("melon " * 100),
            f"ValueError: {('melon ' * 100)[:MAX_MESSAGE_LENGTH]}...",
            id="long-message",
        ),
        pytest.param(KeyError(), "KeyError", id="no-message"),
    ),
)
def test_failure_describes_its_error(error, expected):
    """A failure names the class of its error, then its message, on one capped line.

    The module of the class shows, outside the builtins.
    """
    assert capture(error, "hashing").error == expected


def test_unknown_box_format_shows_its_class():
    """A mail from no known box format shows in the report by its class name."""
    assert bug_report.box_format_of(DedupMailMixin()) == "DedupMailMixin"


def test_failure_log_keeps_a_few_samples():
    """Every failure is counted, but only the first ones of a kind are kept.

    The kept ones carry their traceback.
    """
    log = FailureLog()
    failures = []
    for _ in range(5):
        try:
            raise RuntimeError("Unexpected kiwi.")
        except RuntimeError as expt:
            failure = log.capture(expt, "hashing")
        log.add(failure)
        failures.append(failure)

    assert log.counts == Counter({failures[0].kind: 5})
    assert log.samples[failures[0].kind] == failures[:SAMPLES]
    assert all(failure.trace for failure in failures[:SAMPLES])
    assert not any(failure.trace for failure in failures[SAMPLES:])
    assert log.headline() == (
        "mdedup set aside 5 mails after unexpected errors, and acted on none of "
        "their mails. The run continued with the other mails."
    )
    assert log.title() == "RuntimeError while hashing"
    assert len(list(log.traces())) == SAMPLES
    lines = list(log.report_lines())
    assert "Failure 1 of 1, while hashing: 5 mails" in lines
    assert "RuntimeError: Unexpected kiwi." in lines


@pytest.mark.parametrize(
    ("owner", "name", "function"),
    (
        # A stand-in for the function of the email library that raised in issue 1117.
        pytest.param(email.utils, "parsedate_tz", "parsed_date", id="library"),
        # The generator expression of `canonical_headers` calls it.
        pytest.param(
            DedupMailMixin,
            "normalized_header_values",
            "canonical_headers",
            id="generator-expression",
        ),
    ),
)
def test_title_names_the_innermost_function_of_mdedup(
    monkeypatch, config, owner, name, function
):
    """The title names the innermost function of mdedup the error went through.

    The frames of Python, of a library and of a generator expression do not count,
    as in the traceback of https://github.com/kdeldycke/mail-deduplicate/issues/1117
    """

    def fail(*args, **kwargs):
        raise AttributeError("Unexpected quince.")

    monkeypatch.setattr(owner, name, fail)
    mail = DedupMailMixin()
    mail["Date"] = "Sat, 10 Sep 2005 08:44:22 +0200"
    mail.conf = config

    with pytest.raises(AttributeError) as info:
        mail.serialized_headers()

    assert capture(info.value, "hashing").title == (
        f"AttributeError in {function} while hashing"
    )


KINDS_OF_ERROR = (
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    ZeroDivisionError,
    OverflowError,
    AttributeError,
)
"""Error classes raised from one line, each of which makes a kind of failure."""


@pytest.mark.parametrize(
    ("kinds", "summary"),
    (
        pytest.param(
            bug_report.MAX_KINDS + 1, "1 more kind of failure: ", id="one-more"
        ),
        pytest.param(
            bug_report.MAX_KINDS + 2, "2 more kinds of failure: ", id="two-more"
        ),
    ),
)
def test_failure_log_details_a_few_kinds(kinds, summary):
    """The report details the most frequent kinds of failure and counts the rest."""
    log = FailureLog()
    for error in KINDS_OF_ERROR[:kinds]:
        try:
            raise error("Unexpected kiwi.")
        except KINDS_OF_ERROR as expt:
            log.add(log.capture(expt, "hashing"))

    lines = list(log.report_lines())
    assert sum(line.startswith("Failure ") for line in lines) == bug_report.MAX_KINDS
    assert lines[-1].startswith(summary)


def test_report_version_matches_version_option():
    """The report gives the version `mdedup --version` prints.

    That version names the commit of a development build.

    A real run, as `--version` resolves the CLI from the stack, which a
    `CliRunner` invoking the command from another module misleads.
    """
    result = subprocess.run(
        (sys.executable, "-m", "mail_deduplicate", "--no-color", "--version"),
        capture_output=True,
        text=True,
        encoding="UTF-8",
        timeout=120,
        check=True,
    )

    with click.Context(mdedup, info_name="mdedup") as ctx:
        assert result.stdout == f"mdedup, version {cli_version(ctx)}\n"


def test_report_links_the_form_and_names_the_sources(caplog):
    """A report links to the bug report form, with its title filled in.

    Its block names mdedup and its version, then gives the formats of the sources
    before the details.
    """
    with (
        click.Context(mdedup, info_name="mdedup") as ctx,
        caplog.at_level(logging.ERROR),
    ):
        sources = Counter({"mbox": 2})
        log_report(logging.ERROR, "Headline.", "Title.", ("Detail.",), sources)
        version = cli_version(ctx)

    assert f"\n{ISSUES_URL}/new?template=bug-report.yml&title=Title.\n" in caplog.text
    block = report_block(caplog.text)
    assert f"mdedup {version}, Python " in block
    assert "Options: none\nSources: 2 mbox\nDetail." in block
    assert block in saved_report(caplog.text)


@ALL_FORMATS
def test_hashing_error_sets_the_mail_aside(invoke, make_box, monkeypatch, box_format):
    """A mail that fails hashing is set aside and left untouched.

    The others are deduplicated, and the run ends with a bug report.
    """
    box_type = box_format.base_class
    dup = MailFactory(message_id="<plum@orchard.example>")
    doomed = MailFactory(message_id=DOOMED_ID)
    box_path, _, _ = make_box(box_type, [dup, dup, doomed])
    fail_on_doomed(monkeypatch, "hash_key", RuntimeError("Unexpected tomato."))

    result = invoke(
        f"--input-format={box_format}",
        "--strategy=select-one",
        "--action=delete-discarded",
        box_path,
    )

    assert result.exit_code == 1
    assert "Set aside <" in result.stderr
    assert (
        "after an unexpected error: RuntimeError: Unexpected tomato." in result.stderr
    )
    found = metrics(result.stdout)
    assert found["Failed"] == "1"
    assert found["Retained"] == "2"
    assert "Metrics appear inconsistent" not in result.stderr
    # One copy of the duplicate is deleted, and the failed mail is left alone.
    check_box(box_path, box_type, content=[dup, doomed])

    # The patched `hash_key()` is no code of mdedup, so the title names its caller.
    assert report_url("RuntimeError in compute while hashing") in result.stderr
    block = report_block(result.stderr)
    assert f"Failure 1 of 1, while hashing: 1 mail ({box_format})" in block
    assert "RuntimeError: Unexpected tomato." in block
    assert "Fingerprint of a mail involved:" in block
    # Neither the paths nor the content of the mails reach the block.
    assert box_path not in block
    assert [text for text in MAIL_FACTORY_CONTENT if text in block] == []
    assert box_path not in saved_report(result.stderr)


@pytest.mark.parametrize(
    ("failing", "error", "outcome", "exit_code", "counted"),
    (
        # A file the system refuses to read is a problem the user can fix.
        pytest.param(
            "read",
            PermissionError(13, "Permission denied"),
            "Rejecting <",
            0,
            "Rejected",
            id="unreadable",
        ),
        pytest.param(
            "read",
            RuntimeError("Unexpected tomato."),
            "Set aside <",
            1,
            "Failed",
            id="unexpected-on-read",
        ),
        pytest.param(
            "hash",
            PermissionError(13, "Permission denied"),
            "Rejecting <",
            0,
            "Rejected",
            id="unreadable-mid-hash",
        ),
    ),
)
def test_mail_failing_to_read_is_rejected_or_set_aside(
    invoke, make_box, monkeypatch, failing, error, outcome, exit_code, counted
):
    """A mail that cannot be read is rejected on a system error, or else set aside.

    Either way, it is left untouched while the others are deduplicated.
    """
    dup = MailFactory(message_id="<plum@orchard.example>")
    doomed = MailFactory(message_id=DOOMED_ID)
    box_path, box_type, _ = make_box(Maildir, [dup, dup, doomed])
    if failing == "read":
        box = Maildir(box_path, create=False)
        (doomed_key,) = (
            key for key, mail in box.iteritems() if mail["Message-ID"] == DOOMED_ID
        )
        box.close()
        get_file = Maildir.get_file

        def read(self, key):
            if key == doomed_key:
                raise error
            return get_file(self, key)

        monkeypatch.setattr(Maildir, "get_file", read)
    else:
        fail_on_doomed(monkeypatch, "hash_key", error)

    result = invoke("--strategy=select-one", "--action=delete-discarded", box_path)

    assert result.exit_code == exit_code
    assert outcome in result.stderr
    assert str(error) in result.stderr
    found = metrics(result.stdout)
    assert found[counted] == "1"
    assert found["Retained"] == "2"
    assert "Metrics appear inconsistent" not in result.stderr
    check_box(box_path, box_type, content=[dup, doomed])


def test_hash_only_reports_failures(invoke, make_box, monkeypatch):
    """`--hash-only` prints the hashes it computed, then reports the failed mails."""
    box_path, _, _ = make_box(
        Maildir, [MailFactory(), MailFactory(message_id=DOOMED_ID)]
    )
    fail_on_doomed(monkeypatch, "hash_key", RuntimeError("Unexpected tomato."))

    result = invoke("--hash-only", box_path)

    assert result.exit_code == 1
    assert result.stdout.count("Hash: ") == 1
    assert "while hashing: 1 mail" in report_block(result.stderr)


def test_debug_log_holds_traceback_of_samples(invoke, make_box, monkeypatch):
    """At the debug level, the log holds the full traceback of each failure.

    These are the failures the report details.
    """
    box_path, _, _ = make_box(Maildir, [MailFactory(message_id=DOOMED_ID)])
    fail_on_doomed(monkeypatch, "hash_key", RuntimeError("Unexpected tomato."))

    result = invoke("--verbosity=DEBUG", "--hash-only", box_path)

    assert result.exit_code == 1
    assert "Traceback of a failure the report details:" in result.stderr
    # The source line of the raise in `fail_on_doomed()`.
    assert "raise error" in result.stderr


def test_report_masks_paths_and_regexps(invoke, make_box, monkeypatch):
    """The options of a report show the values that drive the run.

    Paths and regular expressions, which can name folders and people, are replaced.
    """
    dup = MailFactory(message_id="<plum@orchard.example>")
    box_path, _, _ = make_box(Maildir, [dup, dup, MailFactory(message_id=DOOMED_ID)])
    fail_on_doomed(monkeypatch, "hash_key", RuntimeError("Unexpected tomato."))

    result = invoke(
        "--size-threshold=0",
        "--strategy=select-matching-path",
        "--regexp=Orchard[0-9]+",
        "--action=delete-discarded",
        "--dry-run",
        "--no-cache",
        "--jobs=1",
        box_path,
    )

    assert result.exit_code == 1
    block = report_block(result.stderr)
    options = next(line for line in block.splitlines() if line.startswith("Options:"))
    assert "--size-threshold 0" in options
    assert "--strategy select-matching-path" in options
    assert "--regexp <regexp>" in options
    assert "--action delete-discarded" in options
    assert "--dry-run" in options
    # A flag turned off on the command line shows by its negative spelling.
    assert "--no-cache" in options
    assert "--jobs 1" in options
    assert " <path>" in options
    assert "Orchard" not in block
    assert "Sources: 1 maildir" in block


@pytest.mark.parametrize("box_type", (Maildir, mbox), ids=lambda t: t.__name__)
def test_selection_error_skips_the_set(invoke, make_box, monkeypatch, box_type):
    """A set that fails selection is skipped, and none of its mails is acted upon."""
    dup = MailFactory(message_id="<plum@orchard.example>")
    unique = MailFactory(message_id="<apricot@orchard.example>")
    box_path, _, _ = make_box(box_type, [dup, dup, unique])
    original = DuplicateSet.select

    def select(self):
        if self.size > 1:
            raise RuntimeError("Unexpected pear.")
        return original(self)

    monkeypatch.setattr(DuplicateSet, "select", select)

    result = invoke("--strategy=select-one", "--action=delete-discarded", box_path)

    assert result.exit_code == 1
    assert "Skip set: unexpected error RuntimeError: Unexpected pear." in result.stderr
    found = metrics(result.stdout)
    assert found["Skipped - Error"] == "1"
    assert found["Deleted"] == "0"
    assert "Metrics appear inconsistent" not in result.stderr
    check_box(box_path, box_type, content=[dup, dup, unique])

    block = report_block(result.stderr)
    assert "Failure 1 of 1, while selecting: 1 set of duplicates" in block
    # The set does not tell which of its mails raised the error: both get described.
    assert block.count("Fingerprint of a mail involved:") == 2


@pytest.mark.parametrize(
    ("action", "patched", "step", "function"),
    (
        ("copy-selected", "mailbox.mbox.add", "copying", "add_mail"),
        ("move-discarded", "mailbox.Maildir.remove", "moving", "move_mails"),
        ("delete-discarded", "mailbox.Maildir.remove", "deleting", "delete_mails"),
        ("hardlink-discarded", "filecmp.cmp", "hardlinking", "hardlink_blocker"),
    ),
)
def test_action_error_names_its_mail(
    invoke, make_box, monkeypatch, tmp_path, action, patched, step, function
):
    """An unexpected error in an action stops the run with a bug report.

    The report names and describes the mail the action was working on.
    """
    dup = MailFactory(message_id="<plum@orchard.example>")
    box_path, _, _ = make_box(Maildir, [dup, dup])

    def fail(*args, **kwargs):
        raise RuntimeError("Unexpected fig.")

    monkeypatch.setattr(patched, fail)
    args = ["--strategy=select-one", f"--action={action}", box_path]
    if action.startswith(("copy", "move")):
        args.append(f"--export={tmp_path / 'export.mbox'}")

    result = invoke(*args)

    assert result.exit_code == 1
    assert f"Unexpected error while {step} <MaildirDedupMail " in result.stderr
    assert "Traceback (most recent call last):" in result.stderr
    assert report_url(f"RuntimeError in {function} while {step}") in result.stderr
    block = report_block(result.stderr)
    assert f"Failure while {step} (maildir)" in block
    assert "RuntimeError: Unexpected fig." in block
    assert "mail_deduplicate.bug_report:" not in block
    assert "Fingerprint of a mail involved:" in block
    assert box_path not in block
    assert [text for text in MAIL_FACTORY_CONTENT if text in block] == []
    assert box_path not in saved_report(result.stderr)


def test_error_before_the_steps_ends_with_a_report(invoke, make_box, monkeypatch):
    """An unexpected error raised before the steps also ends with a bug report.

    No step is running, so the report names the function of the command, and neither
    a step nor a source format.
    """
    box_path, _, _ = make_box(Maildir, [MailFactory()])

    def fail(conf):
        raise RuntimeError("Unexpected kiwi.")

    monkeypatch.setattr("mail_deduplicate.cli.Deduplicate", fail)

    result = invoke("--action=delete-discarded", "--dry-run", box_path)

    assert result.exit_code == 1
    assert report_url("RuntimeError in mdedup") in result.stderr
    block = report_block(result.stderr)
    assert "RuntimeError: Unexpected kiwi." in block
    assert "Sources:" not in block
    assert box_path not in block
    assert [text for text in MAIL_FACTORY_CONTENT if text in block] == []
    assert box_path not in saved_report(result.stderr)


def test_action_system_error_is_one_line(invoke, make_box, monkeypatch):
    """An `OSError` in an action is a system problem, which the user can fix.

    The run ends with a one-line error naming the mail, and no bug report.
    """
    dup = MailFactory(message_id="<plum@orchard.example>")
    box_path, box_type, _ = make_box(Maildir, [dup, dup])

    def remove(self, key):
        raise PermissionError(13, "Permission denied", "/pantry/jam")

    monkeypatch.setattr(Maildir, "remove", remove)

    result = invoke("--strategy=select-one", "--action=delete-discarded", box_path)

    assert result.exit_code == 1
    assert_one_line_error(
        result,
        "Error: [Errno 13] Permission denied: '/pantry/jam' (while deleting "
        "<MaildirDedupMail ",
    )
    check_box(box_path, box_type, content=[dup, dup])


@pytest.mark.parametrize(
    ("failing", "error", "rejection"),
    (
        pytest.param(
            "parse", RuntimeError("Unexpected tomato."), None, id="unexpected-on-parse"
        ),
        pytest.param(
            "hash", RuntimeError("Unexpected tomato."), None, id="unexpected-on-hash"
        ),
        pytest.param(
            "parse",
            PermissionError(13, "Permission denied"),
            "unreadable file: [Errno 13] Permission denied",
            id="unreadable",
        ),
        pytest.param(
            "hash",
            PermissionError(13, "Permission denied"),
            "unreadable file: [Errno 13] Permission denied",
            id="unreadable-mid-hash",
        ),
    ),
)
def test_hashing_worker_rejects_or_sets_aside_its_mail(
    config, make_box, monkeypatch, worker_state, failing, error, rejection
):
    """A worker process answers with strings, so one failing mail spares the pool.

    It rejects a mail it cannot read or hash for a reason the user can fix, as this
    process does, and sends any other error back as a failure.
    """
    box_path, _, _ = make_box(Maildir, [MailFactory(message_id=DOOMED_ID)])
    box = BoxFormat.MAILDIR.constructor(box_path, create=False)
    mail_id = next(iter(box.keys()))
    path = resolve_mail_path(box, mail_id)
    if failing == "parse":

        def load(*args):
            raise error

        monkeypatch.setattr(deduplicate, "_load_worker_mail", load)
    else:
        fail_on_doomed(monkeypatch, "hash_key", error)

    _init_hash_worker(config, MaildirDedupMail)
    result = _hash_in_worker((box._path, mail_id, path))

    assert (result.mail_hash, result.rejection) == (None, rejection)
    failure = result.failure
    if rejection is None:
        assert failure is not None
        assert failure.step == "hashing"
        assert failure.error == "RuntimeError: Unexpected tomato."
        assert failure.culprits == (f"<MaildirDedupMail {path}>",)
        assert failure.formats == ("maildir",)
        assert failure.fingerprints[0].startswith("size: ")
    else:
        assert failure is None

    # The parent turns the answer into a stub, set aside or rejected the same way.
    outcome = Deduplicate(config).adopt_hashed(box, mail_id, result)
    assert (outcome.mail_hash, outcome.rejection, outcome.failure) == (
        None,
        rejection,
        failure,
    )


def test_hashing_worker_leaves_a_mail_with_too_few_headers_unhashed(
    config, make_box, monkeypatch, worker_state
):
    """A worker sends back why a mail has no hash, and the parent keeps the mail.

    The verdict travels in a field of its own, apart from a rejection, as the parent
    keeps this mail in the selection where it drops a rejected one.
    """
    box_path, _, _ = make_box(Maildir, [MailFactory(message_id=DOOMED_ID)])
    box = BoxFormat.MAILDIR.constructor(box_path, create=False)
    mail_id = next(iter(box.keys()))
    path = resolve_mail_path(box, mail_id)
    fail_on_doomed(monkeypatch, "hash_key", TooFewHeaders("1 headers found out of 4."))

    _init_hash_worker(config, MaildirDedupMail)
    result = _hash_in_worker((box._path, mail_id, path))

    assert result == HashedMail(
        None, None, None, None, unhashed="1 headers found out of 4."
    )
    outcome = Deduplicate(config).adopt_hashed(box, mail_id, result)
    assert (
        outcome.mail_hash,
        outcome.rejection,
        outcome.failure,
        outcome.unhashed,
    ) == (None, None, None, "1 headers found out of 4.")
    assert outcome.mail.mail_id == mail_id


@pytest.mark.parametrize("failing", ("select", "read"))
def test_selection_worker_skips_its_set(
    config, make_box, monkeypatch, worker_state, failing
):
    """A worker skips a set it cannot settle, and accounts for all of its mails.

    The parent merges that verdict back, and keeps the failure of a bug for the report.
    """
    dup = MailFactory(message_id="<plum@orchard.example>")
    box_path, _, _ = make_box(Maildir, [dup, dup])
    box = BoxFormat.MAILDIR.constructor(box_path, create=False)
    metas = tuple(
        MailMeta(box._path, key, resolve_mail_path(box, key), None, None)
        for key in sorted(box.keys())
    )
    dedup = Deduplicate(config)
    mail_set = [dedup.blank_stub(box, meta.mail_id) for meta in metas]
    if failing == "read":
        mail_files(box_path)[0].unlink()
    else:

        def select(self):
            raise RuntimeError("Unexpected pear.")

        monkeypatch.setattr(DuplicateSet, "select", select)
    config["strategies"] = (Strategy.SELECT_ONE,)

    _init_select_worker(config, MaildirDedupMail, logging.WARNING)
    result = _select_in_worker(("a-hash", metas))

    assert result.stats == {
        Stat.MAIL_DUPLICATES: 2,
        Stat.MAIL_SKIPPED: 2,
        Stat.SET_SKIPPED_ERROR: 1,
    }
    assert result.selected == result.unique == result.discarded == ()
    messages = [message for _, message in result.records]
    if failing == "read":
        # A file gone is no bug: the set is skipped, with no report.
        assert result.failure is None
        assert any("cannot read its mails again" in m for m in messages)
    else:
        assert result.failure is not None
        assert result.failure.step == "selecting"
        assert len(result.failure.fingerprints) == 2
        assert any(
            "unexpected error RuntimeError: Unexpected pear." in m for m in messages
        )

    dedup.adopt_selection("a-hash", mail_set, result)
    assert dedup.stats[Stat.SET_SKIPPED_ERROR] == 1
    assert bool(dedup.failures) is (failing == "select")


@pytest.mark.parametrize(
    ("operator", "found", "retained"),
    (
        pytest.param(">=", 3, 5, id="ge-violated"),
        pytest.param("==", 3, 5, id="eq-violated"),
        pytest.param("bogus", 5, 5, id="unknown-operator"),
    ),
)
def test_statistics_self_check_reports_a_bug(config, caplog, operator, found, retained):
    """Statistics that do not add up, or that the check cannot compare, end the run.

    The run exits with code 115 and a bug report.
    """
    dedup = Deduplicate(config)
    dedup.stats[Stat.MAIL_FOUND] = found
    dedup.stats[Stat.MAIL_RETAINED] = retained

    with (
        click.Context(mdedup, info_name="mdedup"),
        pytest.raises(SystemExit) as exc,
    ):
        dedup.assert_stats(Stat.MAIL_FOUND, operator, Stat.MAIL_RETAINED)

    assert exc.value.code == 115
    check = f"mail_found {operator} mail_retained"
    assert report_url(f"Statistics do not add up: {check}") in caplog.text
    block = report_block(caplog.text)
    assert f"Failed check: {check}, {found} {operator} {retained}" in block
    assert f"Statistics: mail_found={found}, mail_retained={retained}" in block
    assert block in saved_report(caplog.text)


def test_saved_reports_never_overwrite():
    """Each report gets a file of its own, even two saved within the same second."""
    with click.Context(mdedup, info_name="mdedup") as ctx:
        first = save_report("First report.", ctx)
        second = save_report("Second report.", ctx)

    assert first is not None
    assert second is not None
    assert first != second
    assert first.parent == second.parent == default_cache_dir() / REPORTS_FOLDER
    assert first.read_text(encoding="UTF-8") == "First report.\n"
    assert second.read_text(encoding="UTF-8") == "Second report.\n"


def test_report_stands_alone_when_it_cannot_be_saved(caplog):
    """A report the cache directory cannot hold is printed all the same."""
    folder = default_cache_dir()
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_text("A file where the cache folder goes.", encoding="UTF-8")

    with (
        click.Context(mdedup, info_name="mdedup") as ctx,
        caplog.at_level(logging.ERROR),
    ):
        assert save_report("Report.", ctx) is None
        log_report(logging.ERROR, "Headline.", "Title.", ("Detail.",), Counter())

    assert "Headline." in caplog.text
    assert REPORT_END in caplog.text
    assert "saved in this file" not in caplog.text
