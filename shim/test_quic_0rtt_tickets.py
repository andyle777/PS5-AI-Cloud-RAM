# test_quic_0rtt_tickets.py — Branch 4 §1.4 suite (added 29 Dec 2026)
import asyncio, datetime, json, os, stat, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aioquic.tls import CipherSuite, SessionTicket
from quic_0rtt_tickets import PersistentClientTicketStore
from quic_dmem_transport import make_quic_client_config

def make_ticket(n=0):
    now = datetime.datetime(2026,1,1,tzinfo=datetime.timezone.utc)
    return SessionTicket(age_add=123+n, cipher_suite=CipherSuite.TLS_AES_128_GCM_SHA256,
        not_valid_before=now, not_valid_after=now+datetime.timedelta(hours=1),
        resumption_secret=b"secret-%d"%n, server_name="example", ticket=b"ticket-%d"%n,
        max_early_data_size=0xFFFFFFFF, other_extensions=[(1,b"ext")])

class T(unittest.TestCase):
    def test1_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path=os.path.join(d,"sub","t.json"); s=PersistentClientTicketStore(path); orig=make_ticket()
            s.save_ticket(orig); data=open(path,"rb").read()
            self.assertFalse(data.startswith(b"\x80")); payload=json.loads(data); self.assertEqual(payload["version"],1)
            s2=PersistentClientTicketStore(path); got=s2.pop_ticket()
            for f in ("age_add","cipher_suite","not_valid_before","not_valid_after","resumption_secret","server_name","ticket","max_early_data_size","other_extensions"):
                self.assertEqual(getattr(got,f), getattr(orig,f), f)
    def test2_permissions(self):
        with tempfile.TemporaryDirectory() as d:
            path=os.path.join(d,"sub","t.json"); s=PersistentClientTicketStore(path); s.save_ticket(make_ticket())
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) & 0o077, 0)
    def test3_hostile(self):
        with tempfile.TemporaryDirectory() as d:
            for blob in (b"garbage", json.dumps({"version":999,"tickets":[]}).encode(), json.dumps({"version":1,"tickets":[{"age_add":1,"cipher_suite":4865,"not_valid_before":"2026-01-01T00:00:00+00:00","not_valid_after":"2026-01-01T01:00:00+00:00","resumption_secret":"!!!","server_name":"x","ticket":"AA==","max_early_data_size":None,"other_extensions":[]}]}).encode()):
                path=os.path.join(d,"t.json"); open(path,"wb").write(blob)
                self.assertEqual(PersistentClientTicketStore(path).tickets, [])
    def test4_queue(self):
        with tempfile.TemporaryDirectory() as d:
            path=os.path.join(d,"t.json"); s=PersistentClientTicketStore(path)
            for i in range(6): s.save_ticket(make_ticket(i))
            self.assertEqual(len(s.tickets),4); self.assertEqual(s.pop_ticket().ticket,b"ticket-2"); self.assertEqual(s.pop_ticket().ticket,b"ticket-3")
            s2=PersistentClientTicketStore(os.path.join(d,"e.json")); self.assertIsNone(s2.pop_ticket())
    def test5_builder(self):
        t=make_ticket(); cfg=make_quic_client_config(cafile="x", session_ticket=t); self.assertIs(cfg.session_ticket,t)
        self.assertIsNone(make_quic_client_config(cafile="x").session_ticket)
    def test6_launcher_mocked(self):
        import launch_triple_ps_stack as L
        # empty-store and stored-ticket cases
        for stored in (False, True):
            with tempfile.TemporaryDirectory() as d:
                store_path=os.path.join(d,"t.json")
                if stored: PersistentClientTicketStore(store_path).save_ticket(make_ticket())
                calls={}
                class Proto:
                    def __init__(self): self.handshake_done=asyncio.Event(); self.handshake_done.set()
                proto=Proto()
                class CM:
                    async def __aenter__(self): return proto
                    async def __aexit__(self,*a): return False
                def fake_connect(host,port,**kw): calls.update(kw); calls["host"]=host; return CM()
                class Sentinel(Exception): pass
                orig_connect, orig_bridge = L.quic_connect, L.CloudDMEMBridge
                L.quic_connect=fake_connect; L.CloudDMEMBridge=lambda *a,**k: (_ for _ in ()).throw(Sentinel())
                try:
                    args=L.parse_args.__wrapped__ if hasattr(L.parse_args,"__wrapped__") else None
                except Exception: args=None
                import argparse
                ns=argparse.Namespace(cloud_host="127.0.0.1",cloud_port=9555,use_quic=True,cert=os.path.join(d,"c.crt"),
                    ticket_store=store_path, shm_bus=os.path.join(d,"bus"), virtual_disc_gb=1, dmem_window_mb=16,
                    nvme_cache=os.path.join(d,"cache"), baseline_iso=None, nbd_sock=os.path.join(d,"nbd.sock"), emulate_2x=False)
                open(ns.cert,"w").write("x")
                try:
                    asyncio.run(L.boot_triple_ps_stack(ns))
                    self.fail("sentinel not reached")
                except Sentinel:
                    pass
                finally:
                    L.quic_connect, L.CloudDMEMBridge = orig_connect, orig_bridge
                self.assertIn("session_ticket_handler", calls)
                self.assertEqual(calls["wait_connected"], not stored)

if __name__=="__main__": unittest.main(verbosity=2)
