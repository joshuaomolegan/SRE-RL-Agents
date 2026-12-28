#!/usr/bin/env bash
# Isolate packed instances from each other, from this host and from the internet.
# Run as root on the VM after Docker starts; safe to run again.
#
# Instance n uses bridge lab<n> (common/instance.py). Everything an instance
# needs is baked into its node image, so it needs no outbound access. Image
# builds use Docker's default bridge and are not affected.
set -euo pipefail

iptables -N LAB-FORWARD 2>/dev/null || iptables -F LAB-FORWARD
iptables -N LAB-INPUT 2>/dev/null || iptables -F LAB-INPUT

# Cloud metadata: no container may ask for the VM's identity.
iptables -A LAB-FORWARD -d 169.254.169.254 -j DROP
iptables -A LAB-FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
for n in $(seq 1 20); do iptables -A LAB-FORWARD -i "lab$n" -o "lab$n" -j RETURN; done
iptables -A LAB-FORWARD -i lab+ -j DROP

# Services on this host (SSH, anything bound to all addresses).
iptables -A LAB-INPUT -i lab+ -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
iptables -A LAB-INPUT -i lab+ -j DROP

iptables -C DOCKER-USER -j LAB-FORWARD 2>/dev/null || iptables -I DOCKER-USER -j LAB-FORWARD
iptables -C INPUT -j LAB-INPUT 2>/dev/null || iptables -I INPUT -j LAB-INPUT
iptables -S LAB-FORWARD | tail -2
