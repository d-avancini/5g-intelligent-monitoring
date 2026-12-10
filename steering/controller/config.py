"""Configuration of the steering controller (steering/README.md, "Configuration and Secrets"). Read once from the environment.
Secrets (the MCP token and the chat-grant key) come only from files mounted from Secrets; they are never logged,
returned or compared without a constant-time comparison."""
import os

VERSION = '2.0.9'


def _flag(env, name, default='0'):
    return str(env.get(name, default)).strip() == '1'


def _read_secret(path):
    try:
        with open(path) as fh:
            value = fh.read().strip()
        return value or None
    except OSError:
        return None


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        g = env.get
        self.catalog_path = g('STEERING_CATALOG_PATH', '/app/steering/catalog.yaml')
        self.db_path = g('STEERING_DB_PATH', '/data/steering-controller.db')
        self.nef_url = g('STEERING_NEF_URL', 'http://free5gc-nef.free5gc.svc.cluster.local:8000').rstrip('/')
        self.analytics_url = g('STEERING_ANALYTICS_URL', 'http://analytics-service.observability.svc.cluster.local:8080').rstrip('/')
        # fixed callback endpoint of this controller (the NEF forwards the SMF UP-path-change notification here)
        self.callback_url = g('STEERING_CALLBACK_URL', 'http://steering-controller.observability.svc.cluster.local:8080/v1/callbacks/nef')
        # administrative switch of the actuation: the rendered profile turns it on (scripts/render-steering-controller.py)
        self.actions_enabled = _flag(env, 'STEERING_ACTIONS_ENABLED')
        self.mcp_token = _read_secret(g('STEERING_MCP_TOKEN_FILE', '/app/secrets/mcp-token'))
        # key of the authorisations the llm-agent issues for a user's chat request (grant.py); MCP never holds it
        self.grant_key = _read_secret(g('STEERING_GRANT_KEY_FILE', '/app/grant/hmac-key'))
        # bearer token of the RTT probes' demand lease (Secret steering-probe-demand): the probes send only while it is held
        self.probe_token = _read_secret(g('STEERING_PROBE_TOKEN_FILE', '/app/probe/token'))
        self.probe_lease_s = int(g('STEERING_PROBE_LEASE_SECONDS', '60'))
        self.probe_renew_s = float(g('STEERING_PROBE_RENEW_SECONDS', '15'))
        self.probe_timeout_s = float(g('STEERING_PROBE_TIMEOUT_SECONDS', '3'))
        self.nef_timeout_s = float(g('STEERING_NEF_TIMEOUT_SECONDS', '10'))
        self.analytics_timeout_s = float(g('STEERING_ANALYTICS_TIMEOUT_SECONDS', '10'))
        # path convergence of one member: the flow seen only on the target branch for N consecutive seconds within the timeout
        self.convergence_timeout_s = float(g('STEERING_CONVERGENCE_TIMEOUT_SECONDS', '30'))
        self.convergence_stable_s = int(g('STEERING_CONVERGENCE_STABLE_SECONDS', '3'))
        # post-change measurement: this many closed slice-level RTT windows after the path change
        self.post_change_windows = int(g('STEERING_POST_CHANGE_WINDOWS', '2'))
        self.worker_poll_s = float(g('STEERING_WORKER_POLL_SECONDS', '1'))
        # an authorisation older than this is refused (the llm-agent issues it during the user's request)
        self.grant_max_age_s = float(g('STEERING_GRANT_MAX_AGE_SECONDS', '300'))
