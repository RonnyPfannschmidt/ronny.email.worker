"""IMAP, spoken through :mod:`imapclient`.

Everything server-specific lives here.  What leaves this module is containers, uids,
modseqs and — importantly — which guarantee an operation actually obtained.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Iterable
from typing import Any

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError
from imapclient.imapclient import SocketTimeout, join_message_ids, seq_to_parenstr
from imapclient.response_parser import parse_fetch_response

from mailmind.config import AccountConfig, ConfigError
from mailmind.imap.backend import (
    SPECIAL_USE,
    ContainerInfo,
    IdentityLost,
    MailboxUnhealthy,
    MessageInfo,
    SelectInfo,
    StoreResult,
)

#: Enough to identify, group and assess a message without pulling its body.
ENVELOPE_ITEMS = ["UID", "FLAGS", "INTERNALDATE", "RFC822.SIZE", "BODY.PEEK[HEADER]"]
_HEADER_KEY = b"BODY[HEADER]"

#: A healthy server answers a command within a second or two and streams a long FETCH
#: without pausing, so a socket silent for longer belongs to a connection that has died:
#: a laptop that changed networks, a NAT that forgot it.  Left to the kernel, noticing
#: that takes many minutes.
TIMEOUT = SocketTimeout(connect=5.0, read=5.0)
#: The waits before each new connection once one has died under a command.
BACKOFF = (0.5, 2.0)
#: How a dead connection arrives: imaplib turns socket errors into ``abort``, which is
#: also an ``IMAPClientError`` — so it is caught first, or it reads as the server
#: refusing the command.
_LOST = (IMAPClientAbortError, OSError)


def _text(value: Any) -> str:
    return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)


def normalise_special_use(flags: Iterable[Any]) -> str | None:
    """Which special use a LIST response claims, or None.

    RFC 6154 attributes are case-insensitive on the wire and servers differ, so the case
    a server happens to send is not something anything downstream should have to know:
    what leaves here is one of :data:`~mailmind.imap.backend.SPECIAL_USE`.
    """
    for flag in flags:
        name = _text(flag).lstrip("\\").lower()
        if name in SPECIAL_USE:
            return name
    return None


class ImapBackend:
    """One connection to one account.

    Not thread-safe and not meant to be: IMAP is a stateful protocol with a selected
    folder, so a connection is used by one worker at a time.
    """

    def __init__(
        self,
        account: AccountConfig,
        *,
        timeout: SocketTimeout = TIMEOUT,
        backoff: tuple[float, ...] = BACKOFF,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._account = account
        self._timeout = timeout
        self._backoff = backoff
        self._sleep = sleep
        self._selected: str | None = None
        self._readonly = True
        self._client: IMAPClient | None = None
        self._caps: frozenset[str] | None = None
        try:
            self._password = account.login.resolve()
        except ConfigError as exc:
            raise MailboxUnhealthy(f"the password could not be read: {exc}") from exc
        # Not connected here: whoever builds a backend may be on the event loop or holding
        # a transaction, and connecting can take as long as the timeouts allow.  The first
        # command connects, in the thread every command runs in.

    def _connect(self) -> None:
        account = self._account
        client = IMAPClient(
            account.host, port=account.port, ssl=account.use_ssl, timeout=self._timeout
        )
        try:
            client.login(account.login.username, self._password)
        except IMAPClientAbortError:
            raise
        except IMAPClientError as exc:
            raise MailboxUnhealthy(f"login failed: {exc}") from exc
        self._caps = frozenset(_text(c).upper() for c in client.capabilities())
        if "ENABLE" in self._caps and "CONDSTORE" in self._caps:
            # Without this the server is not obliged to report HIGHESTMODSEQ or MODSEQ,
            # and change detection silently degrades to comparing flags.
            try:
                client.enable("CONDSTORE")
            except IMAPClientAbortError:
                raise
            except IMAPClientError:
                pass
        if self._selected is not None:
            # A new connection has nothing selected; the command about to be sent again
            # assumes the folder the old one had.
            try:
                client.select_folder(self._selected, readonly=self._readonly)
            except IMAPClientAbortError:
                raise
            except IMAPClientError as exc:
                raise IdentityLost(f"cannot select {self._selected!r}: {exc}") from exc
        self._client = client

    def _io(self, command: str, *args: Any, resend: bool = True, **kwargs: Any) -> Any:
        """One command, on a new connection if the one it went out on has died.

        Sent again only when ``resend``: a write whose answer never came may still have
        happened on the server, so it is reported and left to whoever reads the mailbox
        next, never repeated.
        """
        for wait in (*self._backoff, None):
            connected = self._client is not None
            try:
                if not connected:
                    self._connect()
                    connected = True
                return getattr(self._client, command)(*args, **kwargs)
            except _LOST as exc:
                self._drop()
                if not resend or wait is None:
                    # A refused connection, a name that does not resolve, a certificate
                    # that does not cover the host: things the person is told, not shown
                    # a traceback of.
                    where = f"{self._account.host}:{self._account.port}"
                    raise MailboxUnhealthy(
                        f"cannot reach {where}: {exc}"
                        if not connected
                        else f"lost the connection to {where} during {command}: {exc}"
                    ) from exc
                self._sleep(wait)
        raise AssertionError("unreachable")

    def _drop(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.shutdown()
            except Exception:  # noqa: BLE001 — it is already dead
                pass

    # ------------------------------------------------------------------ reading

    def capabilities(self) -> frozenset[str]:
        if self._caps is None:
            self._io("noop")  # the cheapest command that connects, which reads them
        assert self._caps is not None
        return self._caps

    def list_containers(self) -> list[ContainerInfo]:
        out = []
        for flags, delimiter, name in self._io("list_folders"):
            flag_names = {_text(f).lower() for f in flags}
            out.append(
                ContainerInfo(
                    name=name if isinstance(name, str) else _text(name),
                    delimiter=_text(delimiter) if delimiter else None,
                    special_use=normalise_special_use(flags),
                    selectable="\\noselect" not in flag_names,
                )
            )
        return out

    def select(self, container: str, *, readonly: bool = True) -> SelectInfo:
        try:
            response = self._io("select_folder", container, readonly=readonly)
        except IMAPClientError as exc:
            raise IdentityLost(f"cannot select {container!r}: {exc}") from exc
        self._selected, self._readonly = container, readonly
        return SelectInfo(
            uidvalidity=int(response[b"UIDVALIDITY"]),
            uidnext=int(response.get(b"UIDNEXT", 0)),
            message_count=int(response.get(b"EXISTS", 0)),
            highestmodseq=(
                int(response[b"HIGHESTMODSEQ"]) if b"HIGHESTMODSEQ" in response else None
            ),
        )

    def fetch_envelopes(
        self, container: str, uids: list[int] | None = None
    ) -> list[MessageInfo]:
        self._ensure_selected(container)
        target = uids if uids is not None else self._io("search", ["ALL"])
        if not target:
            return []
        items = list(ENVELOPE_ITEMS)
        if "CONDSTORE" in self.capabilities():
            items.append("MODSEQ")
        result = self._io("fetch", target, items)
        return [self._info(uid, data) for uid, data in result.items()]

    def fetch_changed_since(self, container: str, modseq: int) -> list[MessageInfo]:
        if "CONDSTORE" not in self.capabilities():
            raise MailboxUnhealthy(
                "fetch_changed_since needs CONDSTORE, which this server does not offer"
            )
        self._ensure_selected(container)
        # Asked for by UID rather than as `1:*`: imapclient keeps only the answers for the
        # messages it can name, and it cannot read a range.
        changed = self._io("search", ["MODSEQ", str(modseq)])
        if not changed:
            return []
        result = self._io(
            "fetch", changed, ENVELOPE_ITEMS + ["MODSEQ"], modifiers=[f"CHANGEDSINCE {modseq}"]
        )
        return [self._info(uid, data) for uid, data in result.items()]

    def message_counts(self, containers: list[str]) -> dict[str, int]:
        """STATUS, which answers without selecting and without disturbing \\Recent.

        One round trip per folder. LIST-STATUS would answer for all of them at once and is
        offered by every server this has met, but imapclient gives no way to read the
        STATUS responses that come back beside the LIST ones, and reaching under it for
        them is more protocol than a progress bar is worth.
        """
        counts = {}
        for name in containers:
            try:
                counts[name] = int(self._io("folder_status", name, ["MESSAGES"])[b"MESSAGES"])
            except IMAPClientError:
                # A folder that will not answer is one the sync is about to have an
                # opinion about. Not here.
                continue
        return counts

    def all_uids(self, container: str) -> list[int]:
        self._ensure_selected(container)
        return sorted(int(uid) for uid in self._io("search", ["ALL"]))

    def fetch_raw(self, container: str, uid: int) -> bytes:
        self._ensure_selected(container)
        result = self._io("fetch", [uid], ["BODY.PEEK[]"])
        if uid not in result:
            raise IdentityLost(f"uid {uid} is no longer in {container!r}")
        return result[uid].get(b"BODY[]", b"")

    # ------------------------------------------------------------------ writing

    def store_flags(
        self,
        container: str,
        uid: int,
        flags: tuple[str, ...],
        *,
        add: bool,
        unchanged_since: int | None = None,
    ) -> StoreResult:
        self._ensure_selected(container, readonly=False)
        conditional = unchanged_since is not None and "CONDSTORE" in self.capabilities()
        try:
            if conditional:
                changed, detail = self._conditional_store(uid, flags, add, unchanged_since)
                if not changed:
                    # The server declined because the message moved on.  That is the
                    # whole point of asking conditionally.
                    return StoreResult(False, "conditional", detail or "message changed")
                return StoreResult(True, "conditional")
            if add:
                self._io("add_flags", [uid], list(flags), resend=False)
            else:
                self._io("remove_flags", [uid], list(flags), resend=False)
        except IMAPClientError as exc:
            return StoreResult(False, "conditional" if conditional else "best_effort", str(exc))
        return StoreResult(True, "best_effort")

    def _conditional_store(
        self, uid: int, flags: tuple[str, ...], add: bool, unchanged_since: int
    ) -> tuple[bool, str | None]:
        """``UID STORE <uid> (UNCHANGEDSINCE n) +FLAGS (...)``.

        imapclient offers no UNCHANGEDSINCE parameter, so the command is issued directly.
        A server that declines sends no untagged FETCH for the message and reports
        ``[MODIFIED ...]``; absence of the FETCH is the reliable half of that, and it
        fails towards refusing rather than towards claiming success.
        """
        command = b"+FLAGS" if add else b"-FLAGS"
        # imaplib's UID STORE takes exactly (message-set, op, flags), so the modifier
        # travels inside the op rather than as a fourth argument.  On the wire this is
        # ``UID STORE <set> (UNCHANGEDSINCE n) +FLAGS (\Seen)``, which is what RFC 7162
        # asks for.
        op = b"(UNCHANGEDSINCE %d) %s" % (unchanged_since, command)
        data = self._io(
            "_command_and_check",
            "store",
            join_message_ids([uid]),
            op,
            seq_to_parenstr(flags),
            uid=True,
            resend=False,
        )
        for code in self._client._imap.untagged_responses.get("OK", []):  # noqa: SLF001
            if b"MODIFIED" in (code if isinstance(code, bytes) else str(code).encode()):
                return False, "MODIFIED: message changed underneath"
        try:
            updated = parse_fetch_response(data)
        except Exception:  # noqa: BLE001
            return False, "could not parse STORE response"
        return uid in updated, None if uid in updated else "no FETCH for uid; declined"

    def move(
        self,
        container: str,
        uid: int,
        destination: str,
        *,
        expected_modseq: int | None = None,
        expected_flags: tuple[str, ...] | None = None,
    ) -> StoreResult:
        self._ensure_selected(container, readonly=False)
        # MOVE has no UNCHANGEDSINCE.  The narrowest window available is to look
        # immediately before moving, and to report that as best effort rather than
        # claiming a guarantee the protocol did not give.
        if expected_modseq is not None or expected_flags is not None:
            current = self.fetch_envelopes(container, [uid])
            if not current:
                return StoreResult(False, "best_effort", "message is gone")
            observed = current[0]
            if expected_modseq is not None and observed.modseq != expected_modseq:
                return StoreResult(False, "best_effort", "modseq moved")
            if expected_flags is not None and tuple(sorted(observed.flags)) != tuple(
                sorted(expected_flags)
            ):
                return StoreResult(False, "best_effort", "flags moved")
        try:
            if "MOVE" in self.capabilities():
                self._io("move", [uid], destination, resend=False)
            else:
                self._io("copy", [uid], destination, resend=False)
                self._io("add_flags", [uid], [r"\Deleted"], resend=False)
        except IMAPClientError as exc:
            return StoreResult(False, "best_effort", str(exc))
        return StoreResult(True, "best_effort")

    def create_container(self, name: str) -> ContainerInfo:
        try:
            self._io("create_folder", name, resend=False)
        except IMAPClientError as exc:
            # A server that already has it says NO, and says so in its own words — every
            # server differently.  Rather than pattern-match prose, ask what is there: if
            # the folder exists now, the call did its job whoever made it.
            existing = self._find(name)
            if existing is None:
                raise MailboxUnhealthy(f"cannot create {name!r}: {exc}") from exc
            return existing
        try:
            # A folder nothing is subscribed to is invisible in clients that honour
            # subscriptions, which would make an accepted move look like it did nothing.
            self._io("subscribe_folder", name, resend=False)
        except IMAPClientError:
            # Subscription is a convenience, and a server that has no opinion about it
            # has still made the folder.
            pass
        found = self._find(name)
        if found is None:
            raise MailboxUnhealthy(
                f"the server accepted CREATE {name!r} and then did not list the folder"
            )
        return found

    def delete_container(self, name: str) -> None:
        try:
            self._io("unsubscribe_folder", name, resend=False)
        except IMAPClientError:
            pass
        try:
            self._io("delete_folder", name, resend=False)
        except IMAPClientError as exc:
            raise MailboxUnhealthy(f"cannot delete {name!r}: {exc}") from exc
        if self._selected == name:
            self._selected = None

    def close(self) -> None:
        if self._client is None:
            return
        try:
            self._client.logout()
        except Exception:  # noqa: BLE001 — closing a broken connection is not an error
            pass

    # ------------------------------------------------------------------ helpers

    def _find(self, name: str) -> ContainerInfo | None:
        """What the server lists under this name, if anything.

        Asked after a CREATE rather than trusted from the name that was sent, because a
        server may normalise it — a hierarchy separator that is not the one we used, a
        namespace prefix it insists on — and the row should record the folder that exists
        rather than the string we hoped for.
        """
        for info in self.list_containers():
            if info.name == name:
                return info
        return None

    def _ensure_selected(self, container: str, *, readonly: bool = True) -> None:
        if self._selected != container or (self._readonly and not readonly):
            self.select(container, readonly=readonly)

    def _info(self, uid: int, data: dict[bytes, Any]) -> MessageInfo:
        internaldate = data.get(b"INTERNALDATE")
        if isinstance(internaldate, dt.datetime) and internaldate.tzinfo is None:
            internaldate = internaldate.replace(tzinfo=dt.UTC)
        modseq = data.get(b"MODSEQ")
        if isinstance(modseq, (tuple, list)) and modseq:
            modseq = modseq[0]
        return MessageInfo(
            uid=int(uid),
            flags=tuple(_text(f) for f in data.get(b"FLAGS", ())),
            internaldate=internaldate,
            size=int(data.get(b"RFC822.SIZE", 0)),
            modseq=int(modseq) if modseq else None,
            headers=data.get(_HEADER_KEY),
            raw=data.get(b"BODY[]"),
        )
