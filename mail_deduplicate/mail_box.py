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
"""Utilities to read and write mail boxes in various formats.

Based on [Python's standard library mailbox module](https://docs.python.org/3.11/library/mailbox.html).
"""

from __future__ import annotations

import errno
import logging
import mailbox
import os
import re
import sys
from email.generator import BytesGenerator
from enum import Enum, auto
from functools import partial
from mailbox import MH, MMDF, Babyl, ExternalClashError, Mailbox, Maildir, mbox
from pathlib import Path
from typing import cast
from uuid import uuid4

from click_extra import ClickException, get_current_theme

from .mail import DedupMailMixin

if sys.platform != "win32":
    import fcntl

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


class MailSourceError(ClickException):
    """A mail source that cannot be used as given.

    Raised for a problem the user can fix: a folder with no structure mdedup
    recognizes, a box another program locked, a source given twice. Click prints it
    as a one-line `Error:`, with no traceback and no invitation to report a bug.
    """


def maildir_subpath(box: Mailbox, key: str) -> str:
    """Path of a `maildir` mail below its box, read from the table of contents.

    A maildir key drops the `:2,<flags>` suffix the file name carries, so the name
    cannot be rebuilt from the key alone. The box refreshed its table of contents to
    hand out the mail in the first place, so it is only re-validated on a miss.
    """
    try:
        return cast("str", box._toc[key])  # ty: ignore[missing-attribute]
    except KeyError:
        return cast("str", box._lookup(key))  # ty: ignore[missing-attribute]


def maildir_mail_path(box: Mailbox, key: str) -> str:
    """Location of a `maildir` mail, read from the box's table of contents."""
    return os.path.join(box._path, maildir_subpath(box, key))


def keyed_mail_path(box: Mailbox, key: str) -> str:
    """Location of an `MH` mail, whose file is named after its key."""
    return os.path.join(box._path, str(key))


def eml_mail_path(box: Mailbox, key: str) -> str:
    """Location of an `eml` mail: a file below its box, or the file its box is.

    An `eml` box opened on a single mail file holds that file alone.
    """
    return cast("str", box._full_path(key))  # ty: ignore[missing-attribute]


def box_file_path(box: Mailbox, key: str) -> str:
    """Location of a mail from a file-based box: the box's own single file.

    Every mail of an `mbox`, `babyl` or `mmdf` box is packed into it, so they all
    share this path and are told apart by their mail ID.
    """
    return box._path


def iter_mail_ids(box: Mailbox) -> Iterator[str]:
    """Yields the key of every mail held by a box.

    `Maildir.iterkeys()` confirms that each key still resolves to a file, one `stat`
    per mail, on top of the directory listing it has just built. Every caller here
    goes on to stat or open that same file anyway, and copes with its disappearance,
    so the check is paid for twice and needed once: reading the refreshed table of
    contents directly skips it.

    The other formats list their mails without that extra round, and are left to
    their own iterator.
    """
    if isinstance(box, Maildir):
        box._refresh()  # ty: ignore[missing-attribute]
        # Iterate a copy: any later refresh rebuilds the table in place.
        yield from list(box._toc)  # ty: ignore[missing-attribute]
    else:
        yield from box.iterkeys()


def resolve_mail_path(box: Mailbox, key: str) -> str:
    """Location of a mail in its box, without instantiating the mail.

    Lets a caller reach a mail's file before deciding to read it, which is how the
    hash cache checks whether a mail changed without paying for its parsing.
    """
    factory = box._factory
    assert factory is not None, "Box opened without a DedupMail factory."
    return cast("str", factory.resolve_path(box, key))  # ty: ignore[missing-attribute]


def make_dedup_mail(
    name: str,
    base: type,
    path_resolver: Callable[[Mailbox, str], str],
) -> type[DedupMailMixin]:
    """Create a DedupMail class for a mailbox message type.

    Deriving a mail's own location from its box is format-specific, so the resolver
    is baked into the class here instead of being branched on at runtime.
    """
    mail_class = type(
        name,
        (DedupMailMixin, base),
        {"resolve_path": staticmethod(path_resolver)},
    )
    return cast("type[DedupMailMixin]", mail_class)


MaildirDedupMail = make_dedup_mail(
    "MaildirDedupMail", mailbox.MaildirMessage, maildir_mail_path
)
mboxDedupMail = make_dedup_mail("mboxDedupMail", mailbox.mboxMessage, box_file_path)
MHDedupMail = make_dedup_mail("MHDedupMail", mailbox.MHMessage, keyed_mail_path)
BabylDedupMail = make_dedup_mail("BabylDedupMail", mailbox.BabylMessage, box_file_path)
MMDFDedupMail = make_dedup_mail("MMDFDedupMail", mailbox.MMDFMessage, box_file_path)
EMLDedupMail = make_dedup_mail("EMLDedupMail", mailbox.Message, eml_mail_path)


class EML(Mailbox):
    """A folder of loose `.eml` files, walked recursively, or one mail file alone.

    Supports mail archives exported as individual RFC 5322 files, one mail per
    file, as produced by Outlook PST/OST conversion tools for instance. See:
    https://github.com/kdeldycke/mail-deduplicate/issues/760

    Keys are the paths of the mail files, relative to the folder's root. Files
    without the `.eml` extension (case-insensitive) are ignored, as well as
    hidden files and directories.

    A box opened on a file holds that one mail, whatever the name of the file. Its
    key is the name of the file, and the box takes no other mail.

    Follows the interface of Python's
    [mailbox.Mailbox](https://docs.python.org/3/library/mailbox.html#mailbox.Mailbox).
    Like `maildir`, the one-file-per-mail storage needs no locking.
    """

    def __init__(self, dirname, factory=None, create=True) -> None:
        super().__init__(dirname, factory, create)
        if not os.path.exists(self._path):
            if create:
                os.mkdir(self._path, 0o700)
            else:
                raise mailbox.NoSuchMailboxError(self._path)
        # The file name of a box opened on a single mail file, `None` for a folder.
        self._single = (
            os.path.basename(self._path) if os.path.isfile(self._path) else None
        )

    def _full_path(self, key: str) -> str:
        if self._single is None:
            return os.path.join(self._path, key)
        if key != self._single:
            raise KeyError(key)
        return self._path

    def iterkeys(self):
        if self._single is not None:
            yield self._single
            return
        for dirpath, dirnames, filenames in os.walk(self._path):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for filename in sorted(filenames):
                if not filename.startswith(".") and filename.lower().endswith(".eml"):
                    yield os.path.relpath(os.path.join(dirpath, filename), self._path)

    def __contains__(self, key: str) -> bool:
        if self._single is not None:
            return key == self._single and os.path.isfile(self._path)
        return key.lower().endswith(".eml") and os.path.isfile(self._full_path(key))

    def __len__(self) -> int:
        return sum(1 for _ in self.iterkeys())

    def get_file(self, key):
        try:
            file = open(self._full_path(key), "rb")  # noqa: SIM115
        except FileNotFoundError:
            raise KeyError(key) from None
        # A BufferedReader covers _ProxyFile's runtime needs; typeshed's stricter
        # _GetFileReturn protocol (read1/readlines typed with int | None) rejects it.
        return mailbox._ProxyFile(file)  # ty: ignore[invalid-argument-type]

    def get_bytes(self, key) -> bytes:
        try:
            with open(self._full_path(key), "rb") as file:
                return file.read()
        except FileNotFoundError:
            raise KeyError(key) from None

    def get_message(self, key):
        return mailbox.Message(self.get_bytes(key))

    def add(self, message) -> str:
        if self._single is not None:
            # A file takes no other mail: fail as a write below a file does.
            raise NotADirectoryError(
                errno.ENOTDIR, os.strerror(errno.ENOTDIR), self._path
            )
        key = f"{uuid4().hex}.eml"
        # Bytes are written as they are, with LF line endings. The stdlib
        # `_dump_message` rewrites `\n` to `os.linesep`, which emits CRLF on Windows
        # and makes the same mail serialize (and hash) differently across platforms.
        with open(self._full_path(key), "wb") as file:
            if isinstance(message, (bytes, bytearray)):
                file.write(message)
            else:
                # A message is written as `_dump_message` writes one: `maxheaderlen=0`
                # keeps each header folded as it was parsed, where `as_bytes()` would
                # refold them at the 78 columns of the default policy.
                BytesGenerator(file, mangle_from_=False, maxheaderlen=0).flatten(
                    message
                )
        return key

    def remove(self, key) -> None:
        try:
            os.remove(self._full_path(key))
        except FileNotFoundError:
            raise KeyError(key) from None

    def __setitem__(self, key, message) -> None:
        """Replacing a mail in place is not supported.

        `EML` keys are content paths and new mails get a fresh UUID filename from
        `add()`, so there is no meaningful in-place replacement by key. Overriding
        the abstract `mailbox.Mailbox.__setitem__` (which already raises) keeps the
        class concrete and instantiable, matching `get_folder` below.
        """
        raise NotImplementedError("EML mails are added and removed, not replaced.")

    def list_folders(self) -> list[str]:
        """No subfolder objects: the recursive walk covers nested directories."""
        return []

    def get_folder(self, folder):
        raise NotImplementedError("EML folders are walked recursively instead.")

    def flush(self) -> None:
        """Mails are written straight to the filesystem: nothing to flush."""

    def lock(self) -> None:
        """One-file-per-mail storage needs no locking."""

    def unlock(self) -> None:
        """One-file-per-mail storage needs no locking."""

    def close(self) -> None:
        """No resource is kept open between operations."""


class BoxStructure(Enum):
    """Box structures can be file-based or folder-based."""

    # We use auto() as we don't care about the actual values here.
    FOLDER = auto()
    FILE = auto()


class BoxFormat(Enum):
    """IDs of all the supported box formats and their metadata.

    Each entry is associated to:

    - their original base class,
    - the structure they implement (file-based or folder-based),
    - the custom message factory class to use.

    From these, we can derive the proper constructor with our own custom `DedupMail`
    factory.

    ```{todo}
    Add support for other mailbox formats and sources, like Gmail accounts, IMAP
    servers, etc.
    ```
    """

    # Same order as in `mailbox` module documentation.
    MAILDIR = (Maildir, BoxStructure.FOLDER, MaildirDedupMail)
    MBOX = (mbox, BoxStructure.FILE, mboxDedupMail)
    MH = (MH, BoxStructure.FOLDER, MHDedupMail)
    BABYL = (Babyl, BoxStructure.FILE, BabylDedupMail)
    MMDF = (MMDF, BoxStructure.FILE, MMDFDedupMail)
    # Custom format, not part of the standard library.
    EML = (EML, BoxStructure.FOLDER, EMLDedupMail)

    def __init__(
        self,
        base_class: type[Mailbox],
        structure: BoxStructure,
        message_class: type[DedupMailMixin],
    ) -> None:
        self.base_class = base_class
        self.structure = structure
        self.message_class = message_class

    def __str__(self):
        """The lowercase name of the format is used as a key in CLI options."""
        return self.name.lower()

    @property
    def constructor(self):
        """Return a constructor for this box format with our custom message factory."""
        return partial(self.base_class, factory=self.message_class)


FOLDER_FORMATS = tuple(box for box in BoxFormat if box.structure == BoxStructure.FOLDER)
"""Box formats implementing a folder-based structure.

Is a tuple to keep natural order defined by `BoxFormat`.
"""


FILE_FORMATS = tuple(box for box in BoxFormat if box.structure == BoxStructure.FILE)
"""Box formats implementing a file-based structure.

Is a tuple to keep natural order defined by `BoxFormat`.
"""


FOLDER_FORMAT_CLASSES = tuple(box.base_class for box in FOLDER_FORMATS)
"""Base classes of folder-based box formats, as a tuple ready for `isinstance`."""


MAILDIR_SUBDIRS = frozenset(("cur", "new", "tmp"))
"""Sub-folders of a maildir, which hold its mails and are never folders of their own."""


MAILDIR_REQUIRED_SUBDIRS = frozenset(("cur", "tmp"))
"""Sub-folders a directory needs to be read as a maildir.

`new` may be missing: Thunderbird creates the maildir of a folder with `cur` and `tmp`
only, as `new` holds the mails that no client saw yet. See
`nsMsgMaildirStore::CreateMaildir()` in
[Thunderbird's source code](https://github.com/mozilla/releases-comm-central/blob/a4152ebda36430ccc2c8e4cfa2b081aa4e14966d/mailnews/local/src/nsMsgMaildirStore.cpp#L327-L361).
"""


MH_SEQUENCES = ".mh_sequences"
"""File that holds the sequences of an `MH` folder, like `unseen`.

Autodetection reads a folder as `MH` only when it holds this file. Numbered mail
files are not enough: without this file, `MH.lock()` fails before Python 3.13, and
creates it in the folder from Python 3.13 on.
"""


MBOX_FAMILY = (mbox, MMDF)
"""Formats keeping an envelope `From ` line before each mail.

The standard library reads and writes both with the same code, so the line travels
from one to the other.
"""


PROFILE_LOCK = "parent.lock" if sys.platform == "win32" else ".parentlock"
"""File that Thunderbird locks in its profile directory while it runs.

See `nsProfileLock::Lock()` in
[Firefox's source code](https://github.com/mozilla-firefox/firefox/blob/41db707342feaa6722e4a2076a24ec3d01fe96d2/toolkit/profile/nsProfileLock.cpp#L415-L531),
which Thunderbird shares.
"""


MAIL_START = re.compile(rb"[!-9;-~]+:")
"""The start of a file holding one mail saved alone: the name of its first header.

A header name is printable ASCII but the colon. An `mbox` file starts with the
`From ` line of its first mail instead, an `mmdf` file with {data}`MMDF_START` and a
`babyl` file with {data}`BABYL_START`, none of which matches.
"""


BABYL_START = b"BABYL OPTIONS:"
"""The start of a `babyl` file: the first line of its options header.

Emacs Rmail writes `BABYL OPTIONS: -*- rmail -*-`, and the standard library
`BABYL OPTIONS:` alone.
"""


MMDF_START = b"\x01\x01\x01\x01"
"""The start of an `mmdf` file: the four Control-A characters that open each mail."""


def is_mh(path: Path) -> bool:
    """Returns `True` when the path holds the {data}`MH_SEQUENCES` file of `MH`."""
    return path.joinpath(MH_SEQUENCES).is_file()


def is_maildir(path: Path) -> bool:
    """Returns `True` when the path holds the sub-directories of a maildir."""
    return all(path.joinpath(subdir).is_dir() for subdir in MAILDIR_REQUIRED_SUBDIRS)


def holds_cur(path: Path) -> bool:
    """Returns `True` when the path holds the `cur` sub-directory of a maildir.

    A maildir copied by a tool that skips empty folders, like `git`, keeps its `cur`
    but can lose its `tmp`, which `is_maildir()` requires.
    """
    return path.joinpath("cur").is_dir()


def lacks_new(box: Mailbox) -> bool:
    """Returns `True` for a maildir box with no `new`, like a Thunderbird folder."""
    return isinstance(box, Maildir) and not os.path.isdir(
        os.path.join(box._path, "new")
    )


def contains_maildir(path: Path, test: Callable[[Path], bool] = is_maildir) -> bool:
    """Returns `True` when the path is a maildir or holds one at any depth.

    Allows the discovery of nested maildir folders stored as plain directories, as
    produced by
    [isync/mbsync's Verbatim naming style](https://isync.sourceforge.io/mbsync.html).
    See: https://github.com/kdeldycke/mail-deduplicate/issues/973

    Dot-prefixed directories are ignored, as they are covered by the `Maildir++`
    folder convention. The mail-holding sub-directories of maildirs are not
    explored either.

    `test` tells a maildir apart, with `is_maildir()` by default.
    """
    if test(path):
        return True
    return any(
        contains_maildir(sub, test)
        for sub in path.iterdir()
        if sub.is_dir()
        and not sub.name.startswith(".")
        and sub.name not in MAILDIR_SUBDIRS
    )


def contains_eml(path: Path) -> bool:
    """Returns `True` when the path holds at least one `.eml` file, at any depth.

    Hidden files and directories are ignored, and the extension is matched
    case-insensitively, mirroring the walk of `EML` boxes.
    """
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        if any(not f.startswith(".") and f.lower().endswith(".eml") for f in filenames):
            return True
    return False


def hidden_by_thunderbird(name: str) -> bool:
    """Returns `True` for a file or directory name Thunderbird never shows as a folder.

    A name starting with `.` or `#` or ending with `~` is a hidden, autosave or backup
    file: Thunderbird stores a folder with such a name under a hashed file name. The
    other names are the `.msf` summaries of the folders, and the `.mozmsgs`
    directories where Thunderbird writes files for the search of the operating
    system. See `nsShouldIgnoreFile()` in
    [Thunderbird's source code](https://github.com/mozilla/releases-comm-central/blob/a4152ebda36430ccc2c8e4cfa2b081aa4e14966d/mailnews/local/src/nsMsgLocalStoreUtils.cpp#L32-L88).
    """
    return (
        name.startswith((".", "#"))
        or name.endswith("~")
        or name.lower().endswith((".msf", ".mozmsgs"))
    )


def is_mbox_file(path: Path) -> bool:
    """Returns `True` when the file holds an `mbox` box.

    An `mbox` file starts with the `From ` line of its first mail. An empty folder of
    Thunderbird is an empty file, recognized by the `.msf` summary beside it.
    Thunderbird writes the summary when it creates a folder, and writes it again when
    it opens a folder that lost it.
    """
    if hidden_by_thunderbird(path.name):
        return False
    if path.with_name(f"{path.name}.msf").is_file():
        return True
    try:
        with path.open("rb") as file:
            return file.read(5) == b"From "
    except OSError:
        return False


def iter_mbox_files(path: Path) -> Iterator[Path]:
    """Yields every `mbox` file of a directory tree, in a stable order.

    The walk enters every directory, so the tree can be one Thunderbird account, like
    `Mail/Local Folders`, or the whole `Mail` directory. Thunderbird keeps the
    sub-folders of a folder in its `<folder>.sbd` directory. The walk skips the names
    Thunderbird never shows as folders, with all they hold.
    """
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = sorted(d for d in dirnames if not hidden_by_thunderbird(d))
        for filename in sorted(filenames):
            file = Path(dirpath) / filename
            if is_mbox_file(file):
                yield file


def contains_mbox(path: Path) -> bool:
    """Returns `True` when the path holds at least one `mbox` file, at any depth."""
    return next(iter_mbox_files(path), None) is not None


def file_box_format(path: Path) -> BoxFormat:
    """Returns the format of the box a file holds, from the bytes it starts with.

    A file that starts with {data}`BABYL_START` is a `babyl` box, and one that starts
    with {data}`MMDF_START` an `mmdf` box. A file that starts with
    {data}`MAIL_START` holds one mail saved alone, as an `.eml` does: RFC 5322 puts
    that start within the first 1,000 bytes of the file, as no line of a mail is
    longer. Any other file is an `mbox`, an unreadable one too: opening it then
    reports the error.
    """
    try:
        with path.open("rb") as file:
            start = file.read(1000)
    except OSError:
        return BoxFormat.MBOX
    if start.startswith(BABYL_START):
        return BoxFormat.BABYL
    if start.startswith(MMDF_START):
        return BoxFormat.MMDF
    if MAIL_START.match(start):
        return BoxFormat.EML
    return BoxFormat.MBOX


def profile_lock_held(lock: Path) -> bool:
    """Returns `True` when another process holds the lock file of a profile.

    On Linux and macOS, Thunderbird holds an `fcntl` lock on the file, which ends
    with its process. The lock is tried here without waiting, and released at once.
    On Windows, Thunderbird keeps the file open with no sharing, so opening it fails.

    The file stays in the profile after Thunderbird quits: only the lock tells. A
    lock that cannot be tried, like on a network file system, counts as free.
    """
    if sys.platform == "win32":
        try:
            with lock.open("rb"):
                return False
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        descriptor = os.open(lock, os.O_WRONLY)
    except OSError:
        return False
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as expt:
        return expt.errno in (errno.EACCES, errno.EAGAIN)
    finally:
        # Closing the file also releases the lock, if the try took it.
        os.close(descriptor)
    return False


def thunderbird_profile_in_use(path: Path) -> Path | None:
    """Returns the Thunderbird profile holding *path*, if Thunderbird has it open.

    The profile is the nearest directory above *path* that holds a
    {data}`PROFILE_LOCK` file. A path outside any profile, like an account whose
    directory was moved out of it, returns `None`.
    """
    for directory in (path, *path.parents):
        lock = directory / PROFILE_LOCK
        if lock.is_file():
            return directory if profile_lock_held(lock) else None
    return None


def autodetect_box_type(path: Path) -> BoxFormat:
    """Auto-detect the format of the mailbox located at the provided path.

    A file is a `babyl` box, an `mmdf` box or an `eml` box of one mail saved alone
    when it starts like one, and an `mbox` otherwise: see `file_box_format()`.

    A folder takes the first format that fits:

    1. `MH`, when it holds the {data}`MH_SEQUENCES` file.
    2. `maildir`, when it holds the `MAILDIR_REQUIRED_SUBDIRS` sub-directories, or
       nested maildir folders at any depth, like the folders of a Thunderbird
       account of one file per message.
    3. `eml`, when it holds loose `.eml` files.
    4. A tree of `mbox` boxes, when it holds `mbox` files at any depth, like the
       folders of a Thunderbird account.
    """
    box_format = None

    # An MH folder holds its sequences file at its top: one stat tells it apart.
    # Else validates folder as a maildir, either by its own structure or by the
    # nested maildir folders it contains. Falls back to a folder of loose .eml
    # files, then to a tree of mbox files.
    if path.is_dir():
        if is_mh(path):
            box_format = BoxFormat.MH
        elif contains_maildir(path):
            box_format = BoxFormat.MAILDIR
        elif contains_eml(path):
            box_format = BoxFormat.EML
        elif contains_mbox(path):
            box_format = BoxFormat.MBOX
        else:
            required = "/".join(sorted(MAILDIR_REQUIRED_SUBDIRS))
            raise MailSourceError(
                f"Unrecognized folder: no {MH_SEQUENCES} file, no {required} "
                "maildir structure, no nested maildir folders, no .eml files, and "
                f"no mbox files found in {path}. Force a format with --input-format."
            )

    # A single file is read as an mbox, unless it starts like another format.
    elif path.is_file():
        box_format = file_box_format(path)

    if not box_format:
        raise MailSourceError(f"Unrecognized mail source type: {path}")

    logging.info(f"{get_current_theme().choice(str(box_format))} detected.")
    return box_format


def open_box(
    path: Path,
    box_format: BoxFormat | None = None,
    force_unlock: bool = False,
) -> list[Mailbox]:
    """Open a mail box.

    Returns a list of boxes, one per sub-folder. All are locked, ready for operations.

    If `box_format` is provided, forces the opening of the box in the specified format.
    Else, defaults to autodetection.

    A directory opened as `mbox` gives one box per `mbox` file of its tree.
    """
    logging.info(f"Opening {get_current_theme().choice(str(path))} ...")
    if not box_format:
        box_format = autodetect_box_type(path)
    else:
        logging.warning(f"Forcing {box_format} format.")

    if box_format is BoxFormat.MBOX and path.is_dir():
        return open_mbox_tree(path, force_unlock)

    # Do not allow the constructor to create a new mailbox if not found.
    box = box_format.constructor(path, create=False)

    return open_subfolders(box, force_unlock)


def lock_box(box: Mailbox, force_unlock: bool) -> Mailbox:
    """Lock an opened box and allows for forced unlocking.

    Returns the locked box. Raises `MailSourceError` if another lock holds the box
    and `force_unlock` is not set.
    """
    try:
        logging.debug("Locking box...")
        box.lock()
    except ExternalClashError as expt:
        if not force_unlock:
            # Release the file handle before aborting. On Windows a lingering open
            # handle keeps the box file locked, so a later `--force-unlock` run in the
            # same process cannot rewrite it (WinError 32).
            release_box(box)
            raise MailSourceError(
                f"{box._path} is already locked. If no other program uses it, run "
                "again with --force-unlock."
            ) from expt
        logging.warning("Box already locked! Forcing removal of lock...")
        box._locked = True  # ty: ignore[missing-attribute]
        box.unlock()
        box.lock()
    logging.debug("Box opened.")
    return box


def release_box(box: Mailbox) -> None:
    """Unlock a box and close its file, without writing its pending changes.

    `Mailbox.close()` first writes the pending changes of a single-file box, which
    rewrites the whole file when a mail was removed. A run cut short by an error or
    an interrupt calls this instead: its single-file boxes stay as the run found
    them, and an interrupt does not start a rewrite.

    Unlike `MH.close()`, this also closes the `.mh_sequences` file that a refused
    `MH.lock()` leaves open.
    """
    box.unlock()
    # Single-file boxes hold their file open between operations.
    file = getattr(box, "_file", None)
    if file is not None:
        file.close()


def open_subfolders(box: Mailbox, force_unlock: bool) -> list[Mailbox]:
    """Browse recursively the subfolder tree of a box.

    Returns a list of opened and locked boxes, each for one subfolder. If a subfolder
    cannot be locked, because another program holds it for instance, the boxes locked
    before it are unlocked again and the error is raised: the next run then needs no
    `--force-unlock` for them.

    Skips box types not supporting subfolders. For `maildir`, both the
    `Maildir++` convention (dot-prefixed folders) and Verbatim-style layouts
    (nested plain directories, each a maildir of its own) are browsed. A directory
    without the maildir structure only acts as a container of nested folders and
    carries no mail of its own.

    `Maildir` lists the mails of `new` and `cur` each time it refreshes its table of
    contents, and fails on a missing one. A maildir with no `new`, like a Thunderbird
    folder, gets `cur` alone to list. `Maildir.add()` would still file a mail in the
    missing `new`, but mails are only added to the boxes a run creates.

    A directory that holds a `cur` but no `tmp` is a maildir that lost its empty
    `tmp`, like in a `git` copy. Its mails are not read, and a warning names it, at
    any depth of the tree.
    """
    folder_list: list[Mailbox] = []

    try:
        if lacks_new(box):
            box._toc_mtimes.pop("new")  # ty: ignore[missing-attribute]
        if isinstance(box, Maildir) and not is_maildir(Path(box._path)):
            if holds_cur(Path(box._path)):
                logging.warning(
                    f"Skip {box._path}: it holds a cur folder but no tmp folder. "
                    "Create an empty tmp folder in it to read its mails."
                )
            else:
                logging.info("No mails at this level: only browse nested folders.")
        else:
            folder_list.append(lock_box(box, force_unlock))

        if isinstance(box, FOLDER_FORMAT_CLASSES):
            # The type checker cannot narrow on a tuple built at import time.
            box = cast("Maildir | MH | EML", box)
            for folder_id in box.list_folders():
                logging.info(f"Opening subfolder {folder_id} ...")
                folder_list += open_subfolders(box.get_folder(folder_id), force_unlock)

            # Python's mailbox module only lists dot-prefixed Maildir++ folders, so
            # browse the filesystem for Verbatim-style nested maildir folders. A
            # folder that lost its tmp is entered too, for the warning above.
            if isinstance(box, Maildir):
                for sub_path in sorted(Path(box._path).iterdir()):
                    if (
                        sub_path.is_dir()
                        and not sub_path.name.startswith(".")
                        and sub_path.name not in MAILDIR_SUBDIRS
                        and contains_maildir(sub_path, holds_cur)
                    ):
                        logging.info(f"Opening subfolder {sub_path.name} ...")
                        sub_box = Maildir(sub_path, factory=box._factory, create=False)
                        folder_list += open_subfolders(sub_box, force_unlock)
    except BaseException:
        # A nested call that failed unlocked its own boxes already: unlock the ones
        # this call locked before the error.
        for locked in folder_list:
            release_box(locked)
        raise
    return folder_list


def open_mbox_tree(path: Path, force_unlock: bool) -> list[Mailbox]:
    """Open each `mbox` file of a directory tree as a box of its own.

    Returns the list of opened and locked boxes. Like `open_subfolders()`, if a box
    cannot be locked, the boxes locked before it are unlocked again and the error is
    raised. A `.lock` file left behind in a Thunderbird account would show up there
    as a folder.
    """
    boxes: list[Mailbox] = []
    try:
        for file in iter_mbox_files(path):
            logging.info(f"Opening {get_current_theme().choice(str(file))} ...")
            box = BoxFormat.MBOX.constructor(file, create=False)
            boxes.append(lock_box(box, force_unlock))
    except BaseException:
        for locked in boxes:
            release_box(locked)
        raise
    if not boxes:
        raise MailSourceError(f"No mbox file found in {path}.")
    return boxes


def carry_maildir_metadata(
    source: Maildir, key: str, target: Maildir, new_key: str
) -> None:
    """Give a copied `maildir` mail the folder, flags and time of its original.

    A maildir keeps the state of a mail outside of its content: the `new` or `cur`
    folder says whether a client saw it, the `:2,` suffix of its file name holds its
    flags, and the modification time of the file is its delivery time, which IMAP
    servers like Dovecot serve as the internal date of the mail. `Maildir.add()`
    takes them from a `MaildirMessage` alone, so a mail added as bytes lands in `new`
    with no flags and the time of the run: it is renamed and re-dated afterwards.
    """
    subdir, name = os.path.split(maildir_subpath(source, key))
    info = name.split(source.colon)[-1] if source.colon in name else ""
    stat = os.stat(os.path.join(source._path, subdir, name))

    suffix = f"{target.colon}{info}" if info else ""
    dest = os.path.join(target._path, subdir, new_key + suffix)
    # `Maildir.add()` files a mail given as bytes in `new`, under its key alone.
    os.rename(os.path.join(target._path, "new", new_key), dest)
    os.utime(dest, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def carry_mh_sequences(source: MH, key: str, target: MH, new_key: str) -> None:
    """Enroll a copied `MH` mail in the sequences of its original.

    MH keeps the state of a mail (`unseen`, `replied`, `flagged`) in the
    `.mh_sequences` file of its folder, by the number of the mail. `MH.add()` takes
    them from an `MHMessage` alone, so they are written here for a mail added as
    bytes, the way `MH.add()` writes them.
    """
    names = [name for name, keys in source.get_sequences().items() if int(key) in keys]
    if not names:
        return
    sequences = target.get_sequences()
    for name in names:
        sequences.setdefault(name, []).append(int(new_key))
    target.set_sequences(sequences)


def add_mail(box: Mailbox, mail: DedupMailMixin) -> None:
    r"""Add a mail to a box, as the bytes its source box holds.

    Every box format writes a mail handed over as a message with `BytesGenerator`,
    from the message parsed out of it. The generator does not write the mail back:
    it rebuilds it. It redraws each multipart boundary, closes one left open, turns
    a bare `\r` into a line break, and cannot write at all a multipart part parsed
    with no subpart, which
    [python/cpython#136686](https://github.com/python/cpython/issues/136686) tracks.
    Deduplicating a mail is no reason to repair it, so every mail goes in as bytes,
    which each format writes as they are. See:
    https://github.com/kdeldycke/mail-deduplicate/issues/1090

    Line endings are the one conversion left. They are reduced to LF before the
    write, as every box format but `eml` writes `\n` as the line separator of the
    platform, and would double the CR of a CRLF ending on Windows. An mbox or MMDF
    box also quotes the body lines starting with `From `, as its format requires.

    The bytes do not include what a format keeps beside each mail: the envelope
    `From ` line of an mbox or MMDF mail, the folder, flags and modification time of
    a maildir mail, the sequences of an MH mail, the labels of a Babyl mail. The
    first three travel with the mail into a box of the same format, and the
    envelope line also travels between mbox and MMDF, which keep it alike. A box of
    another format has no place for them, and nothing is translated: a maildir mail
    copied into an mbox gets no `Status` header. Babyl labels are not carried, as
    the standard library takes them from a `BabylMessage` alone.
    """
    source = mail.box
    key = mail.mail_id
    # Asserts to please the type checker: every mail reaching an action was read
    # from its box.
    assert source is not None
    assert key is not None

    if isinstance(source, MBOX_FAMILY) and isinstance(box, MBOX_FAMILY):
        raw = source.get_bytes(key, from_=True)
    else:
        raw = source.get_bytes(key)
    new_key = box.add(raw.replace(b"\r\n", b"\n"))

    if isinstance(source, Maildir) and isinstance(box, Maildir):
        carry_maildir_metadata(source, key, box, new_key)
    elif isinstance(source, MH) and isinstance(box, MH):
        carry_mh_sequences(source, key, box, new_key)


def create_box(
    path: Path,
    box_format: BoxFormat,
    export_append: bool = False,
) -> Mailbox:
    """Creates a brand new box from scratch."""
    theme = get_current_theme()
    logging.info(
        f"Creating new {theme.choice(str(box_format))} box "
        f"at {theme.choice(str(path))} ..."
    )

    if path.exists() and export_append is not True:
        raise FileExistsError(path)

    # Allow the constructor to create a new mail box as we already double-checked
    # beforehand it does not exist.
    box: Mailbox = box_format.constructor(path, create=True)

    logging.debug("Locking box...")
    box.lock()
    return box
