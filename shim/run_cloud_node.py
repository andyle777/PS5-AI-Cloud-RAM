# run_cloud_node.py — cloud responder entrypoint (env-driven UDP/QUIC toggle)
#
# Filed 28 Dec 2026 from Andy's design draft, with ONE correction by
# Samus, marked inline: the draft called
# make_quic_server_config(ticket_store, certfile=..., keyfile=...) —
# the filed builder's first parameter IS certfile, so that call raises
# TypeError, and in aioquic 1.10 the ticket callbacks belong to
# serve(), not the configuration. The corrected call below passes
# the store's add/pop to serve() as session_ticket_handler /
# session_ticket_fetcher. The UDP branch was already correct: the
# server module DOES define run_cloud_dmem_server with exactly the
# signature this wrapper calls.
# NOTE: cloud-dmem-server.env defaults USE_QUIC=1, so the QUIC
# branch is the production default — it has never run anywhere
# (UDP sends are sandbox-denied here; aioquic serve() untested).
import asyncio
import os
from cloud_dmem_server import run_cloud_dmem_server, CloudWeightBackingStore

def main():
    bind_host = os.getenv("BIND_HOST", "0.0.0.0")
    bind_port = int(os.getenv("BIND_PORT", "9555"))
    pacing_us = int(os.getenv("PACING_US", "80"))
    sim_drop = float(os.getenv("SIM_DROP_RATE", "0.0"))
    backing_file = os.getenv("BACKING_FILE") or None
    use_quic = os.getenv("USE_QUIC", "1") == "1"

    if use_quic:
        from aioquic.asyncio import serve
        from quic_dmem_transport import QuicDMEMServerProtocol, make_quic_server_config
        from quic_0rtt_tickets import CloudServerTicketStore

        cert_file = os.getenv("CERT_FILE", "/opt/cloud-dmem-server/dmem_cloud.crt")
        key_file = os.getenv("KEY_FILE", "/opt/cloud-dmem-server/dmem_cloud.key")

        async def _serve_quic():
            store = CloudWeightBackingStore(backing_file=backing_file)
            ticket_store = CloudServerTicketStore()
            # CORRECTED (Samus): builder takes (certfile, keyfile);
            # ticket callbacks are serve() parameters in aioquic 1.10.
            cfg = make_quic_server_config(certfile=cert_file, keyfile=key_file)
            server = await serve(
                bind_host,
                bind_port,
                configuration=cfg,
                create_protocol=lambda *a, **kw: QuicDMEMServerProtocol(
                    *a, store=store, pacing_us=pacing_us, **kw
                ),
                session_ticket_handler=ticket_store.add,
                session_ticket_fetcher=ticket_store.pop,
            )
            print(f"[CloudDMEMServer] 0-RTT QUIC + FEC listening on {bind_host}:{bind_port} (pacing={pacing_us}µs)")
            try:
                await asyncio.Future()
            finally:
                server.close()
                store.close()

        asyncio.run(_serve_quic())
    else:
        asyncio.run(
            run_cloud_dmem_server(
                bind_host=bind_host,
                bind_port=bind_port,
                backing_file=backing_file,
                pacing_us=pacing_us,
                simulated_drop_rate=sim_drop,
            )
        )

if __name__ == "__main__":
    main()
