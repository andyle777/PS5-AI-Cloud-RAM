# Makefile — Triple-PS stack build/install (edge + cloud targets)
# Filed 28 Dec 2026 from Andy's design drafts (edge Makefile + cloud
# snippet merged; install-cloud also ships fec_rs.py, which the
# streamer now requires). VERIFIED on this VM: `make` builds
# libps5_cloud_dmem.so (one harmless warning: -D_GNU_SOURCE duplicates
# the C file's own define) and `make cert` generates the TLS pair.
# NOT verified: install/uninstall (no sudo/systemd on this VM).
# CAUTION: triple-ps-stack.env ships EXTRA_FLAGS=--use-quic, which
# arms the launcher's QUIC branch — that branch still calls the
# pre-correction ticket API (see launch_triple_ps_stack.py header).
# On a host WITHOUT aioquic installed it silently falls back to UDP;
# on a host WITH aioquic it will crash-loop under Restart=on-failure.
# Leave --use-quic off until the 0-RTT wiring is repaired.
#
CC          := gcc
CFLAGS      := -O2 -Wall -Wextra -fPIC -D_GNU_SOURCE
LDFLAGS     := -shared -pthread
SRC_SHIM    := ps5_cloud_dmem.c
LIB_SHIM    := libps5_cloud_dmem.so
INSTALL_DIR := /opt/triple-ps-stack
SERVICE     := triple-ps-stack.service
ENV_FILE    := /etc/default/triple-ps-stack
.PHONY: all cert install uninstall clean status logs
all: $(LIB_SHIM)
$(LIB_SHIM): $(SRC_SHIM)
	$(CC) $(CFLAGS) $(SRC_SHIM) $(LDFLAGS) -o $(LIB_SHIM)
cert:
	@if [ ! -f dmem_cloud.crt ]; then \
		openssl req -x509 -newkey rsa:2048 -nodes \
			-keyout dmem_cloud.key -out dmem_cloud.crt -days 365 \
			-subj "/CN=ps5-dmem-cloud"; \
	fi
install: all cert
	sudo mkdir -p $(INSTALL_DIR)
	sudo cp *.py $(LIB_SHIM) dmem_cloud.crt dmem_cloud.key $(INSTALL_DIR)/
	@if [ ! -f $(ENV_FILE) ]; then \
		sudo cp triple-ps-stack.env $(ENV_FILE); \
	fi
	sudo cp $(SERVICE) /etc/systemd/system/$(SERVICE)
	sudo systemctl daemon-reload
	sudo systemctl enable --now $(SERVICE)
uninstall:
	-sudo systemctl disable --now $(SERVICE)
	sudo rm -f /etc/systemd/system/$(SERVICE)
	sudo systemctl daemon-reload
	sudo rm -rf $(INSTALL_DIR)
status:
	systemctl status $(SERVICE) --no-pager
logs:
	journalctl -u $(SERVICE) -f
clean:
	rm -f $(LIB_SHIM)

# --- Cloud node targets (appended from the cloud deploy draft, 28 Dec 2026) ---
CLOUD_DIR     := /opt/cloud-dmem-server
CLOUD_SERVICE := cloud-dmem-server.service
CLOUD_ENV     := /etc/default/cloud-dmem-server

.PHONY: install-cloud uninstall-cloud logs-cloud

install-cloud: cert
	sudo mkdir -p $(CLOUD_DIR) /var/lib/cloud-dmem
	sudo cp cloud_dmem_streamer.py cloud_dmem_server.py quic_dmem_transport.py quic_0rtt_tickets.py run_cloud_node.py fec_rs.py $(CLOUD_DIR)/
	sudo cp dmem_cloud.crt dmem_cloud.key $(CLOUD_DIR)/
	@if [ ! -f $(CLOUD_ENV) ]; then \
		sudo cp cloud-dmem-server.env $(CLOUD_ENV); \
	fi
	sudo cp $(CLOUD_SERVICE) /etc/systemd/system/$(CLOUD_SERVICE)
	sudo systemctl daemon-reload
	sudo systemctl enable --now $(CLOUD_SERVICE)
	@echo "Remember to open UDP port 9555/udp on your cloud firewall (ufw/security group)."

uninstall-cloud:
	-sudo systemctl disable --now $(CLOUD_SERVICE)
	sudo rm -f /etc/systemd/system/$(CLOUD_SERVICE)
	sudo systemctl daemon-reload
	sudo rm -rf $(CLOUD_DIR)

logs-cloud:
	journalctl -u $(CLOUD_SERVICE) -f

# Linux kernel network tuning for 5G/Starlink uplinks (draft-supplied,
# 28 Dec 2026): fq_codel + BBR, 16 MiB socket buffers, and CAP_NET_RAW
CAP_NET_RAW for SO_BINDTODEVICE is scoped via
# AmbientCapabilities in triple-ps-stack.service (hardened revision,
# 28 Dec 2026) — no global setcap on /usr/bin/python3. NOT run on
# this VM (no sudo); dry-run verified only.
.PHONY: tune-linux-net
tune-linux-net:
	sudo modprobe tcp_bbr sch_fq_codel
	sudo sysctl -w net.core.default_qdisc=fq_codel
	sudo sysctl -w net.ipv4.tcp_congestion_control=bbr
	sudo sysctl -w net.core.rmem_max=16777216
	sudo sysctl -w net.core.wmem_max=16777216
	sudo sysctl -w net.ipv4.ip_no_pmtu_disc=0
