"""Read-only MCP resources (services/README.md).

Static resources are versioned files under `resources/`, written from the repository documentation and
reviewed like code; `5g://capabilities` is read live from analytics-service. Nothing is generated at run
time from model output or caller input.
"""
import json
import uuid

from errors import McpServerError
from tools import RESOURCE_DIR

STATIC = {
    '5g://architecture/overview': ('architecture-overview.txt', 'text/markdown', 'Overview of the architecture of the observed laboratory'),
    '5g://semantics/status-values': ('status-values.json', 'application/json', 'Status vocabularies: NF, KPI, telemetry, NWDAF, anomalies, correlation'),
    '5g://semantics/kpis': ('kpis.json', 'application/json', 'KPI catalogue per core and NF: units, origin, unsupported KPIs and reason'),
    '5g://semantics/nwdaf': ('nwdaf.json', 'application/json', 'Real semantics of the five NWDAF analytics and their limitations'),
    '5g://limitations': ('limitations.txt', 'text/markdown', 'Known limitations of the exposed data'),
}


def _static(text):
    def read():
        return text
    return read


def register(mcp, svc):
    for uri, (filename, mime, description) in STATIC.items():
        text = (RESOURCE_DIR / filename).read_text(encoding='utf-8')
        if mime == 'application/json':
            json.loads(text)   # a malformed versioned resource must fail at startup, never at read time

        mcp.resource(uri, name=uri.split('://', 1)[1].replace('/', '-'), description=description, mime_type=mime)(_static(text))
        svc.resource_uris.append(uri)

    @mcp.resource('5g://capabilities', name='capabilities', mime_type='application/json',
                  description='Live capabilities (analytics-service /v1/capabilities) and description of the MCP server')
    async def capabilities_resource():
        try:
            result = await svc.capabilities(uuid.uuid4().hex)
        except McpServerError as err:
            return json.dumps(err.payload(), sort_keys=True)
        return result.model_dump_json()

    svc.resource_uris.append('5g://capabilities')
