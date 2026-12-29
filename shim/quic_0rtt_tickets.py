# quic_0rtt_tickets.py — 0-RTT session ticket stores for the QUIC transport
#
# Filed 28 Dec 2026 from Andy's design draft, as supplied — with two
# adjudication findings recorded by Samus (aioquic 1.10.0, introspected
# and source-checked on this VM):
#
# 1. API CORRECTION — the draft wires session_ticket_handler /
#    session_ticket_fetcher / max_early_data into QuicConfiguration.
#    In aioquic 1.10.0 NONE of those are QuicConfiguration fields —
#    building the draft's configs raises TypeError. The real wiring:
#    handler/fetcher are parameters of aioquic.asyncio.serve() (and
#    QuicConnection), and a client resumes by placing a SessionTicket
#    in QuicConfiguration.session_ticket. Early-data size is not a
#    config knob either; it rides on the ticket itself
#    (SessionTicket.max_early_data_size, checked server-side in
#    connection.py). The store classes below are sound; the config
#    builders in the draft's §2 are not, and are NOT folded into
#    quic_dmem_transport.py — wire the callbacks at serve()/connect()
#    call sites instead.
# 2. SECURITY — PersistentClientTicketStore persists tickets with
#    pickle to a default path in /dev/shm, which is world-writable.
#    pickle.load() of a file any local user can replace is an
#    arbitrary-code-execution surface at next connect. Before any real
#    use: serialize the SessionTicket dataclass fields explicitly
#    (ticket, resumption_secret, max_early_data_size, validity window
#    — all plain bytes/ints), keep the store in a private directory,
#    and create it 0600. Tickets are bearer credentials for session
#    resumption; treat the file like a key.
# FIXED (29 Dec 2026, Branch 4 §1): findings 1-2 above are now
# resolved — callbacks are wired at serve()/connect() call sites,
# the client resumes via QuicConfiguration.session_ticket, and
# persistence is explicit JSON in a private directory, created 0600.
# 0-RTT replay note: early data is replayable by design at the TLS
# layer. Here the early payload is REQ! page fetches — idempotent
# reads — so a replay costs bandwidth, not correctness. That property
# is load-bearing; do not put non-idempotent requests in 0-RTT.
import base64
import datetime
import json
import os
from typing import Dict, Optional
from aioquic.tls import CipherSuite, SessionTicket

_FORMAT_VERSION = 1

def _default_ticket_path() -> str:
    # Private per-user state dir — never /dev/shm (world-writable).
    # Under the systemd unit, StateDirectory=triple-ps-stack makes
    # STATE_DIRECTORY point at /var/lib/triple-ps-stack (0700).
    state = os.environ.get("STATE_DIRECTORY") or os.path.join(
        os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
        "ps5-dmem",
    )
    return os.path.join(state, "0rtt-tickets.json")

def _ticket_to_record(t: SessionTicket) -> dict:
    return {
        "age_add": t.age_add,
        "cipher_suite": int(t.cipher_suite),
        "not_valid_before": t.not_valid_before.astimezone(datetime.timezone.utc).isoformat(),
        "not_valid_after": t.not_valid_after.astimezone(datetime.timezone.utc).isoformat(),
        "resumption_secret": base64.b64encode(t.resumption_secret).decode("ascii"),
        "server_name": t.server_name,
        "ticket": base64.b64encode(t.ticket).decode("ascii"),
        "max_early_data_size": t.max_early_data_size,
        "other_extensions": [[int(k), base64.b64encode(v).decode("ascii")]
                             for k, v in t.other_extensions],
    }

def _record_to_ticket(r: dict) -> SessionTicket:
    return SessionTicket(
        age_add=int(r["age_add"]),
        cipher_suite=CipherSuite(int(r["cipher_suite"])),
        not_valid_before=datetime.datetime.fromisoformat(r["not_valid_before"]),
        not_valid_after=datetime.datetime.fromisoformat(r["not_valid_after"]),
        resumption_secret=base64.b64decode(r["resumption_secret"], validate=True),
        server_name=str(r["server_name"]),
        ticket=base64.b64decode(r["ticket"], validate=True),
        max_early_data_size=r["max_early_data_size"],
        other_extensions=[(int(k), base64.b64decode(v, validate=True))
                          for k, v in r["other_extensions"]],
    )

class PersistentClientTicketStore:
    """
    Persists TLS 1.3 / QUIC session tickets so reconnects after link
    drops resume in 0-RTT. Tickets are bearer credentials for session
    resumption: the store is explicit JSON (never pickle), lives in a
    private directory, and is created 0600.
    """
    def __init__(self, ticket_path: Optional[str] = None):
        self.ticket_path = ticket_path or _default_ticket_path()
        self.tickets: list[SessionTicket] = []
        self._load()

    def _load(self):
        # Any defect — missing file, bad JSON, wrong version, malformed
        # record — yields an empty store (full handshake), never a crash
        # and never a partially trusted ticket.
        try:
            with open(self.ticket_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if payload.get("version") != _FORMAT_VERSION:
                return
            self.tickets = [_record_to_ticket(r) for r in payload["tickets"]]
        except Exception:
            self.tickets = []

    def _flush(self):
        parent = os.path.dirname(self.ticket_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        payload = {"version": _FORMAT_VERSION,
                   "tickets": [_ticket_to_record(t) for t in self.tickets]}
        tmp_path = f"{self.ticket_path}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        os.replace(tmp_path, self.ticket_path)
        os.chmod(self.ticket_path, 0o600)  # replace() keeps tmp's mode; enforce anyway

    def save_ticket(self, ticket: SessionTicket):
        """session_ticket_handler for aioquic.asyncio.connect()."""
        self.tickets.append(ticket)
        # Keep up to 4 single-use tickets queued for rapid reconnect bursts
        if len(self.tickets) > 4:
            self.tickets = self.tickets[-4:]
        self._flush()

    def pop_ticket(self) -> Optional[SessionTicket]:
        """Returns the oldest stored ticket for QuicConfiguration.session_ticket,
        removing it (tickets are single-use)."""
        if not self.tickets:
            return None
        ticket = self.tickets.pop(0)
        self._flush()
        return ticket


class CloudServerTicketStore:
    """Server-side in-memory store validating 0-RTT session tickets from edge clients."""
    def __init__(self):
        self.tickets: Dict[bytes, SessionTicket] = {}

    def add(self, ticket: SessionTicket):
        self.tickets[ticket.ticket] = ticket

    def pop(self, label: bytes) -> Optional[SessionTicket]:
        return self.tickets.pop(label, None)
