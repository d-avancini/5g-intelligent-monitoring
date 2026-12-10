# Traffic-steering lab image (steering/README.md): DN test server agent (namespace free5gc), UE-side RTT probe
# (sidecar of the RAN UE simulators) and the controlled fault injector of the edge-1 branch.
# Base image pinned by digest (python:3.12-slim, 2026-09-01), as the other lab services.
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends iperf3 iproute2 iptables iputils-ping tcpdump \
 && rm -rf /var/lib/apt/lists/* \
 && dpkg-query -W -f='${Package}=${Version}\n' iperf3 iproute2 iptables iputils-ping tcpdump > /app-packages.txt
WORKDIR /app
COPY labnet.py dn_agent.py fault.py ue_probe.py ./
# The DN agent and the fault CLI need NET_ADMIN in the DN test pod only; the UE probe needs NET_RAW.
CMD ["python", "dn_agent.py"]
