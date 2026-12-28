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
# 0-RTT replay note: early data is replayable by design at the TLS
# layer. Here the early payload is REQ! page fetches — idempotent
# reads — so a replay costs bandwidth, not correctness. That property
# is load-bearing; do not put non-idempotent requests in 0-RTT.
import os
import pickle
from typing import Dict, Optional
from aioquic.tls import SessionTicket

class PersistentClientTicketStore:
    """
    Persists TLS 1.3 / QUIC session tickets to disk (or /dev/shm) so reconnects
    after Starlink beam drops or 5G handoffs resume in 0-RTT with zero handshake delay.
    """
    def __init__(self, ticket_path: str = "/dev/shm/ps5_dmem_0rtt.ticket"):
        self.ticket_path = ticket_path
        self.tickets: list[SessionTicket] = []
        self._load()

    def _load(self):
        if os.path.exists(self.ticket_path):
            try:
                with open(self.ticket_path, "rb") as f:
                    loaded = pickle.load(f)
                    if isinstance(loaded, list):
                        self.tickets = loaded
            except Exception:
                self.tickets = []

    def _flush(self):
        tmp_path = f"{self.ticket_path}.tmp"
        with open(tmp_path, "wb") as f:
            pickle.dump(self.tickets, f)
        os.replace(tmp_path, self.ticket_path)

    def save_ticket(self, ticket: SessionTicket):
        """Callback passed to QuicConfiguration(session_ticket_handler=...)."""
        self.tickets.append(ticket)
        # Keep up to 4 single-use tickets queued for rapid reconnect bursts
        if len(self.tickets) > 4:
            self.tickets = self.tickets[-4:]
        self._flush()

    def pop_ticket(self) -> Optional[SessionTicket]:
        """Callback passed to QuicConfiguration(session_ticket_fetcher=...)."""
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
