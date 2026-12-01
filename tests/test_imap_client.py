"""Parts of the real IMAP client that can be checked without a server.

The container suite proves the wire; this proves the parsing sitting on top of it,
against the shapes imapclient actually hands over — bytes, backslashes, and whichever
case the server felt like using.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest
from imapclient.imapclient import SocketTimeout

from mailmind.config import AccountConfig, Login
from mailmind.imap.backend import SPECIAL_USE, TRASH, MailboxUnhealthy
from mailmind.imap.client import ImapBackend, normalise_special_use


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        # What a server actually sends, byte strings and backslashes included.
        ((b"\\HasNoChildren", b"\\Trash"), "trash"),
        ((b"\\HasNoChildren", b"\\Sent"), "sent"),
        ((b"\\Archive",), "archive"),
        # RFC 6154 attributes are case-insensitive and servers disagree about case.
        ((b"\\trash",), "trash"),
        ((b"\\TRASH",), "trash"),
        # Nothing special about an ordinary folder, and \Noselect is not a special use.
        ((b"\\HasNoChildren",), None),
        ((b"\\Noselect",), None),
        ((), None),
    ],
)
def test_a_special_use_leaves_the_client_in_one_spelling(flags, expected):
    assert normalise_special_use(flags) == expected


def test_the_spelling_the_client_produces_is_the_one_the_applier_looks_for():
    """The two ends of the delete path, held against each other.

    They were written apart: the client stored what the server sent (``Trash``) and the
    review flow looked up ``trash``, so a delete could never find anywhere to delete
    into. One constant, asserted from both sides.
    """
    assert TRASH in SPECIAL_USE
    assert normalise_special_use([b"\\Trash"]) == TRASH


def test_a_host_that_cannot_be_reached_is_unhealthy_rather_than_a_traceback(monkeypatch):
    """A refused connection, a name that does not resolve, a certificate for another host.

    All of them arrive as OSError on connecting, and all of them mean the mailbox cannot
    be reached — which the review UI turns into a banner. Before, it was a 500 and a stack
    trace in a journal.
    """
    monkeypatch.setenv("X", "not-the-password")
    with socket.socket() as probe:  # a port nothing is listening on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    account = AccountConfig(
        name="unreachable",
        host="127.0.0.1",
        port=port,
        use_ssl=False,
        login=Login(username="u", password="env://X"),
    )
    backend = ImapBackend(account, backoff=(0,))
    with pytest.raises(MailboxUnhealthy) as unreachable:
        backend.capabilities()
    assert f"cannot reach 127.0.0.1:{port}" in str(unreachable.value)


def test_building_a_backend_does_not_wait_on_the_mailbox(server):
    """It is built on the event loop, sometimes inside a transaction; connecting waits on
    the network, so it happens with the first command, in the thread that command runs in."""
    mailbox = server()
    backend = ImapBackend(mailbox.account(), **QUICK)
    assert mailbox.seen == []

    assert "IMAP4REV1" in backend.capabilities()
    assert (1, "LOGIN") in mailbox.seen


def test_a_password_that_cannot_be_read_is_unhealthy_too(monkeypatch):
    """The other way a connection never happens, and the same thing to say about it."""
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    account = AccountConfig(
        name="no-password",
        host="127.0.0.1",
        login=Login(username="u", password="env://NOT_SET_ANYWHERE"),
    )
    with pytest.raises(MailboxUnhealthy) as unreadable:
        ImapBackend(account)
    assert "the password could not be read" in str(unreadable.value)


class Server:
    """Just enough IMAP to log in, list and create, over plain TCP on localhost.

    ``silent`` names the commands it stops answering, and on which connections (counted
    from 1): what a dead link looks like from this end, where the bytes go out and nothing
    ever comes back.
    """

    def __init__(
        self,
        silent: dict[str, set[int]],
        caps: bytes = b"IMAP4rev1",
        answers: dict[str, bytes] | None = None,
    ) -> None:
        self.silent = silent
        self.caps = caps
        self.answers = answers or {}
        self.seen: list[tuple[int, str]] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._connections = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self._connections += 1
            threading.Thread(
                target=self._serve, args=(connection, self._connections), daemon=True
            ).start()

    def _serve(self, connection: socket.socket, number: int) -> None:
        with connection, connection.makefile("rb") as lines:
            connection.sendall(b"* OK [CAPABILITY IMAP4rev1] ready\r\n")
            for line in lines:
                tag, *words = line.split()
                command = b" ".join(words[:2] if words[0].upper() == b"UID" else words[:1])
                command = command.decode().upper()
                self.seen.append((number, command))
                if number in self.silent.get(command, ()):
                    continue
                if command == "CAPABILITY":
                    connection.sendall(b"* CAPABILITY " + self.caps + b"\r\n")
                connection.sendall(self.answers.get(command, b""))
                if command == "LIST":
                    connection.sendall(b'* LIST () "/" INBOX\r\n')
                connection.sendall(tag + b" OK done\r\n")

    def close(self) -> None:
        self._listener.close()

    def account(self) -> AccountConfig:
        return AccountConfig(
            name="scripted",
            host="127.0.0.1",
            port=self.port,
            use_ssl=False,
            login=Login(username="u", password="env://X"),
        )


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("X", "secret")
    servers = []

    def start(caps: bytes = b"IMAP4rev1", answers=None, **silent: set[int]) -> Server:  # noqa: ANN001
        servers.append(Server(silent, caps, answers))
        return servers[-1]

    yield start
    for each in servers:
        each.close()


QUICK = {"timeout": SocketTimeout(connect=1, read=0.3), "backoff": (0, 0)}


def test_a_read_on_a_connection_gone_silent_is_sent_again_on_a_new_one(server):
    mailbox = server(LIST={1})
    backend = ImapBackend(mailbox.account(), **QUICK)

    assert [info.name for info in backend.list_containers()] == ["INBOX"]
    assert mailbox.seen.count((1, "LIST")) == 1
    assert (2, "LIST") in mailbox.seen


def test_a_mailbox_that_never_answers_is_unhealthy_within_seconds(server):
    """The 500s of 2026-11-29: a fetch on a dead connection waited for the kernel to
    give up on it, minutes, and held the database's write lock all the while."""
    mailbox = server(LIST={1, 2, 3, 4})
    backend = ImapBackend(mailbox.account(), **QUICK)

    started = time.monotonic()
    with pytest.raises(MailboxUnhealthy, match="lost the connection"):
        backend.list_containers()
    assert time.monotonic() - started < 3
    assert mailbox.seen.count((3, "LIST")) == 1


def test_a_write_whose_answer_never_came_is_not_sent_again(server):
    """It may have happened: a second CREATE, MOVE or STORE could do it twice."""
    mailbox = server(CREATE={1})
    backend = ImapBackend(mailbox.account(), **QUICK)

    with pytest.raises(MailboxUnhealthy, match="lost the connection"):
        backend.create_container("Archive")
    assert [seen for seen in mailbox.seen if seen[1] == "CREATE"] == [(1, "CREATE")]


def test_a_timeout_while_selecting_is_not_a_folder_that_is_gone(server):
    """imaplib reports a lost connection as an IMAP error, which `select` reads as the
    server refusing the folder: the sync would then have treated INBOX as lost."""
    mailbox = server(EXAMINE={1, 2, 3})
    backend = ImapBackend(mailbox.account(), **QUICK)

    with pytest.raises(MailboxUnhealthy):
        backend.select("INBOX")


CONDSTORE = {
    "caps": b"IMAP4rev1 CONDSTORE",
    "answers": {
        "EXAMINE": b"* 3 EXISTS\r\n* OK [UIDVALIDITY 7] ok\r\n* OK [HIGHESTMODSEQ 20] ok\r\n"
    },
}


def test_what_changed_since_a_modseq_is_read_by_uid(server):
    """imapclient 4 keeps only the answers for messages it can name, and cannot read a
    range: asking for `1:*` failed every incremental sync with a ValueError."""
    header = b"Subject: hi\r\n\r\n"
    answers = {
        **CONDSTORE["answers"],
        "UID SEARCH": b"* SEARCH 5 (MODSEQ 12)\r\n",
        "UID FETCH": b"* 2 FETCH (UID 5 MODSEQ (12) FLAGS (\\Seen) RFC822.SIZE 10 "
        + b"BODY[HEADER] {%d}\r\n" % len(header)
        + header
        + b")\r\n",
    }
    mailbox = server(caps=CONDSTORE["caps"], answers=answers)
    backend = ImapBackend(mailbox.account(), **QUICK)

    [changed] = backend.fetch_changed_since("INBOX", 10)
    assert (changed.uid, changed.modseq, changed.flags) == (5, 12, ("\\Seen",))


def test_nothing_changed_since_a_modseq_fetches_nothing(server):
    mailbox = server(
        caps=CONDSTORE["caps"], answers={**CONDSTORE["answers"], "UID SEARCH": b"* SEARCH\r\n"}
    )
    backend = ImapBackend(mailbox.account(), **QUICK)

    assert backend.fetch_changed_since("INBOX", 10) == []
    assert (1, "UID FETCH") not in mailbox.seen
