"""`ModelClient`: the one seam between the agent and an LLM provider (services/README.md).

The agent keeps a provider-neutral transcript:
    {'role': 'user', 'text': str}
    {'role': 'assistant', 'text': str, 'tool_calls': [ToolCall]}
    {'role': 'tool', 'results': [{'id', 'name', 'content'}]}
and each implementation converts it to its provider's wire format. The model only ever sees tool
definitions the agent passes (the read-only MCP catalogue); it cannot reach any network itself.
"""
import abc
import json
import re
from dataclasses import dataclass, field

from errors import AgentError


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ModelTurn:
    text: str = ''
    tool_calls: list = field(default_factory=list)
    stop_reason: str = ''
    usage: dict = field(default_factory=dict)


class ModelClient(abc.ABC):
    provider = 'abstract'

    @abc.abstractmethod
    async def complete(self, system, transcript, tools, force_final=False):
        """One model turn. `tools` = [{'name', 'description', 'input_schema'}]; with `force_final` the tools stay
        declared (the transcript may reference them) but the model is told not to call any. Returns ModelTurn or
        raises AgentError (model_unavailable / model_auth_failed / model_timeout / model_rate_limited /
        model_quota_exceeded / model_not_found / model_request_rejected / model_bad_response)."""


_SAFE_TOKEN = re.compile(r'[A-Za-z0-9_.-]{1,64}')


def provider_detail(exc):
    """`HTTP <code>, type=<t>, code=<c>` from a provider status error. Only the HTTP status and the
    enumerated `type`/`code` fields are kept: the provider's free-text message can echo a fragment of the
    credential, so it is never copied into an error, a log or a response."""
    body = getattr(exc, 'body', None)
    err = body.get('error', body) if isinstance(body, dict) else None
    parts = ['HTTP %s' % getattr(exc, 'status_code', '?')]
    if isinstance(err, dict):
        for key in ('type', 'code'):
            value = err.get(key)
            if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value):
                parts.append('%s=%s' % (key, value))
    if len(parts) == 1:
        parts.append('no provider error body')
    return ', '.join(parts)


def _status_error(exc, rate_limited_cls, not_found_cls, bad_request_cls):
    """Maps a provider status error to a typed AgentError: each category tells the operator what to fix
    (credential, quota/billing, model name, request) instead of one generic "unavailable"."""
    detail = provider_detail(exc)
    if isinstance(exc, rate_limited_cls):
        if 'code=insufficient_quota' in detail or 'type=insufficient_quota' in detail:
            return AgentError('model_quota_exceeded', 'the model provider refused the request: quota or billing limit reached (%s)' % detail)
        return AgentError('model_rate_limited', 'the model provider is rate limiting requests (%s)' % detail)
    if isinstance(exc, not_found_cls):
        return AgentError('model_not_found', 'the model provider does not serve the configured model (%s)' % detail)
    if isinstance(exc, bad_request_cls):
        return AgentError('model_request_rejected', 'the model provider rejected the request (%s)' % detail)
    return AgentError('model_unavailable', 'the model provider returned an error (%s)' % detail)


def _parse_args(raw):
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or '{}')
    except ValueError:
        return {'__invalid_json__': True}
    return value if isinstance(value, dict) else {'__invalid_json__': True}


class OpenAICompatibleClient(ModelClient):
    """Chat Completions with function tools: OpenAI itself or any compatible server (vLLM, Ollama, LM Studio,
    gateways). Provider, model and base URL are independent settings."""
    provider = 'openai-compatible'

    def __init__(self, cfg, sdk_client=None):
        import openai
        self._openai = openai
        self.cfg = cfg
        self.client = sdk_client or openai.AsyncOpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=cfg.timeout_seconds,
                                                      max_retries=1)

    def _messages(self, system, transcript):
        out = [{'role': 'system', 'content': system}]
        for m in transcript:
            if m['role'] == 'user':
                out.append({'role': 'user', 'content': m['text']})
            elif m['role'] == 'assistant':
                msg = {'role': 'assistant', 'content': m.get('text') or None}
                if m.get('tool_calls'):
                    msg['tool_calls'] = [{'id': c.id, 'type': 'function',
                                          'function': {'name': c.name, 'arguments': json.dumps(c.arguments)}} for c in m['tool_calls']]
                out.append(msg)
            else:
                for r in m['results']:
                    out.append({'role': 'tool', 'tool_call_id': r['id'], 'content': r['content']})
        return out

    async def complete(self, system, transcript, tools, force_final=False):
        o = self._openai
        kwargs = {'model': self.cfg.model, 'messages': self._messages(system, transcript),
                  self.cfg.max_tokens_param: self.cfg.max_output_tokens}
        if tools:
            kwargs['tools'] = [{'type': 'function', 'function': {'name': t['name'], 'description': t['description'],
                                                                 'parameters': t['input_schema']}} for t in tools]
            kwargs['tool_choice'] = 'none' if force_final else 'auto'
            if not force_final:
                kwargs['parallel_tool_calls'] = False
        if self.cfg.temperature is not None:
            kwargs['temperature'] = self.cfg.temperature
        if self.cfg.reasoning_effort is not None:
            kwargs['reasoning_effort'] = self.cfg.reasoning_effort
        try:
            resp = await self.client.chat.completions.create(**kwargs)
        except o.APITimeoutError:
            raise AgentError('model_timeout', 'the model provider did not answer in time') from None
        except o.AuthenticationError as exc:
            raise AgentError('model_auth_failed', 'the model provider rejected the configured credentials (%s)' % provider_detail(exc)) from None
        except o.APIConnectionError:
            raise AgentError('model_unavailable', 'the model provider is unreachable') from None
        except o.APIStatusError as exc:
            raise _status_error(exc, o.RateLimitError, o.NotFoundError, o.BadRequestError) from None
        if not getattr(resp, 'choices', None):
            raise AgentError('model_bad_response', 'the model provider returned no choices')
        choice = resp.choices[0]
        msg = choice.message
        calls = [ToolCall(id=c.id, name=c.function.name, arguments=_parse_args(c.function.arguments))
                 for c in (msg.tool_calls or []) if getattr(c, 'function', None) is not None]
        usage = {}
        if getattr(resp, 'usage', None):
            usage = {'input_tokens': resp.usage.prompt_tokens or 0, 'output_tokens': resp.usage.completion_tokens or 0}
        return ModelTurn(text=msg.content or '', tool_calls=calls, stop_reason=choice.finish_reason or '', usage=usage)


class AnthropicClient(ModelClient):
    """Anthropic Messages API with tool use."""
    provider = 'anthropic'

    def __init__(self, cfg, sdk_client=None):
        import anthropic
        self._anthropic = anthropic
        self.cfg = cfg
        self.client = sdk_client or anthropic.AsyncAnthropic(api_key=cfg.api_key, base_url=cfg.base_url, timeout=cfg.timeout_seconds,
                                                            max_retries=1)

    def _messages(self, transcript):
        out = []
        for m in transcript:
            if m['role'] == 'user':
                out.append({'role': 'user', 'content': m['text']})
            elif m['role'] == 'assistant':
                blocks = [{'type': 'text', 'text': m['text']}] if m.get('text') else []
                blocks += [{'type': 'tool_use', 'id': c.id, 'name': c.name, 'input': c.arguments} for c in m.get('tool_calls') or []]
                out.append({'role': 'assistant', 'content': blocks})
            else:
                out.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': r['id'], 'content': r['content']}
                                                        for r in m['results']]})
        return out

    async def complete(self, system, transcript, tools, force_final=False):
        a = self._anthropic
        kwargs = {'model': self.cfg.model, 'system': system, 'messages': self._messages(transcript),
                  'max_tokens': self.cfg.max_output_tokens}
        if tools:
            kwargs['tools'] = [{'name': t['name'], 'description': t['description'], 'input_schema': t['input_schema']} for t in tools]
            kwargs['tool_choice'] = {'type': 'none'} if force_final else {'type': 'auto', 'disable_parallel_tool_use': True}
        if self.cfg.temperature is not None:
            kwargs['temperature'] = self.cfg.temperature
        try:
            resp = await self.client.messages.create(**kwargs)
        except a.APITimeoutError:
            raise AgentError('model_timeout', 'the model provider did not answer in time') from None
        except a.AuthenticationError as exc:
            raise AgentError('model_auth_failed', 'the model provider rejected the configured credentials (%s)' % provider_detail(exc)) from None
        except a.APIConnectionError:
            raise AgentError('model_unavailable', 'the model provider is unreachable') from None
        except a.APIStatusError as exc:
            raise _status_error(exc, a.RateLimitError, a.NotFoundError, a.BadRequestError) from None
        text = ''.join(b.text for b in resp.content if getattr(b, 'type', '') == 'text')
        calls = [ToolCall(id=b.id, name=b.name, arguments=_parse_args(b.input)) for b in resp.content if getattr(b, 'type', '') == 'tool_use']
        usage = {}
        if getattr(resp, 'usage', None):
            usage = {'input_tokens': resp.usage.input_tokens or 0, 'output_tokens': resp.usage.output_tokens or 0}
        return ModelTurn(text=text, tool_calls=calls, stop_reason=resp.stop_reason or '', usage=usage)


class FakeModelClient(ModelClient):
    """Deterministic model for tests only (never selectable through configuration): `script` is a list of
    ModelTurn, or a callable(system, transcript, tools) -> ModelTurn. Every request is recorded."""
    provider = 'fake'

    def __init__(self, script):
        self.script = script
        self.requests = []

    async def complete(self, system, transcript, tools, force_final=False):
        self.requests.append({'system': system, 'transcript': [dict(m) for m in transcript], 'tools': [t['name'] for t in tools],
                              'force_final': force_final})
        if callable(self.script):
            return self.script(system, transcript, tools)
        if not self.script:
            raise AgentError('model_bad_response', 'fake model script exhausted')
        turn = self.script.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn


def build_model_client(cfg):
    if not cfg.model_configured:
        raise AgentError('model_not_configured', 'no LLM provider is configured (LLM_PROVIDER, LLM_MODEL and the API key '
                                                 'Secret are all required)')
    if cfg.provider == 'openai-compatible':
        return OpenAICompatibleClient(cfg)
    return AnthropicClient(cfg)
