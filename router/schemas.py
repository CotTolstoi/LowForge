"""Optional local-server structured output and canonical REPL tool contracts."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from typing import Any, Literal


FEATURE_FLAG_DEFAULTS: dict[str, str] = {
    'LOWFORGE_LITE': '1',
    'LOWFORGE_PARALLEL_TOOLS': '1',
    'LOWFORGE_COMPACTION': '1',
    'LOWFORGE_FORK_WORKER': '1',
    'LOWFORGE_PATCH_LSP': '0',
    'LOWFORGE_AUDIT_MODEL': '',
    'LOWFORGE_GPT6_CONFIG_UPDATE': '0',
    'LOWFORGE_PATCH_GATE_REASONING': '0',
}


def flag_value(name: str) -> str:
    """Return configured env var value or the documented 1.6 default."""
    if name in os.environ:
        return os.environ[name]
    return FEATURE_FLAG_DEFAULTS.get(name, '')


def flag_enabled(name: str) -> bool:
    """Interpret feature flags consistently ('1', 'true', 'yes', 'on')."""
    raw = flag_value(name).strip().lower()
    return raw in ('1', 'true', 'yes', 'on')


def flag_tokens(name: str) -> int:
    """Read a token limit; empty, negative or malformed values mean off (0)."""
    try:
        return max(0, int(flag_value(name).strip().replace('_', '')))
    except ValueError:
        return 0


@dataclass(frozen=True)
class ExecutionProfile:
    """Immutable session execution mode (LITE vs STANDARD)."""

    mode: Literal['lite', 'standard'] = 'standard'
    reason: str = ''
    escalated_turn: int | None = None


@dataclass(frozen=True)
class ModelCapabilityProfile:
    """Declarative cross-model capability profile (preserves fixed 4-tool surface)."""

    name: Literal['small_local_14_32b', 'fast_low_reasoning', 'frontier_reasoning']
    primary_edit_op: Literal['edit_lines', 'replace']
    batch_soft_limit: int
    parallel_tool_calls: bool
    done_guard_strictness: Literal['mandatory', 'standard', 'soft']
    audit_policy: Literal['always', 'standard', 'selective']
    reasoning_escalation: Literal['external', 'configuration_update', 'fixed']
    t_high: int
    k: int
    keep_recent: int
    line_hashes: bool = False


PROFILES: dict[str, ModelCapabilityProfile] = {
    'small_local_14_32b': ModelCapabilityProfile(
        name='small_local_14_32b',
        primary_edit_op='edit_lines',
        batch_soft_limit=3,
        parallel_tool_calls=False,
        done_guard_strictness='mandatory',
        audit_policy='always',
        reasoning_escalation='external',
        t_high=20_000,
        k=15,
        keep_recent=6,
        line_hashes=True,
    ),
    'fast_low_reasoning': ModelCapabilityProfile(
        name='fast_low_reasoning',
        primary_edit_op='edit_lines',
        batch_soft_limit=4,
        parallel_tool_calls=True,
        done_guard_strictness='mandatory',
        audit_policy='standard',
        reasoning_escalation='configuration_update',
        t_high=95_000,
        k=15,
        keep_recent=6,
        line_hashes=False,
    ),
    'frontier_reasoning': ModelCapabilityProfile(
        name='frontier_reasoning',
        primary_edit_op='replace',
        batch_soft_limit=6,
        parallel_tool_calls=True,
        done_guard_strictness='soft',
        audit_policy='selective',
        reasoning_escalation='fixed',
        t_high=120_000,
        k=20,
        keep_recent=8,
        line_hashes=False,
    ),
}


def resolve_capability_profile(model_name: str, explicit: str = '') -> ModelCapabilityProfile:
    """Resolve a ModelCapabilityProfile from explicit config or model-name heuristic."""
    chosen = (explicit or '').strip()
    if chosen:
        if chosen not in PROFILES:
            raise ValueError(f'Unknown capability_profile: {chosen!r}')
        return PROFILES[chosen]
    lowered = (model_name or '').lower()
    if any(tok in lowered for tok in ('14b', '30b', '32b', 'qwen2.5-coder', 'qwen3-coder', 'devstral', 'ollama')):
        return PROFILES['small_local_14_32b']
    if any(tok in lowered for tok in ('sonnet', 'opus', 'gpt-6.1', 'frontier')):
        return PROFILES['frontier_reasoning']
    return PROFILES['fast_low_reasoning']


def object_schema(properties, required=()):
    return {'type':'object','properties':properties,'required':list(required),'additionalProperties':False}


def _requirements_matrix_schema() -> dict[str, Any]:
    string = {'type': 'string'}
    entry = object_schema(
        {
            'id': string,
            'clause': string,
            'symbol': string,
            'edge_case': string,
            'expected_outcome': string,
        },
        ['id', 'clause', 'symbol', 'edge_case', 'expected_outcome'],
    )
    return {'anyOf': [{'type': 'array', 'items': entry, 'maxItems': 12}, {'type': 'null'}]}


def response_schema(role):
    string={'type':'string'}
    strings={'type':'array','items':string}
    nullable_string={'anyOf':[string,{'type':'null'}]}
    nullable_integer={'anyOf':[{'type':'integer'},{'type':'null'}]}
    if role=='plan':
        schema=object_schema({'plan':dict(strings,minItems=1,maxItems=12)},['plan'])
    elif role=='supervisor':
        citation=object_schema({'type':{'type':'string','enum':['check']},'name':string,'detail':string},['type','name','detail'])
        schema=object_schema({'diagnosis':string,'instruction':string,'evidence':{'type':'array','items':citation,'minItems':1,'maxItems':5}},
                             ['diagnosis','instruction','evidence'])
    elif role=='review':
        check_citation=object_schema({'type':{'type':'string','enum':['check']},'name':string,'detail':string},['type','name','detail'])
        file_citation=object_schema({'type':{'type':'string','enum':['file']},'path':string,'detail':string},['type','path','detail'])
        assessment=object_schema({'id':string,'met':{'type':'boolean'},
            'evidence':{'type':'array','items':{'anyOf':[check_citation,file_citation]},'minItems':1,'maxItems':8}},['id','met','evidence'])
        schema={'anyOf':[
            object_schema({'read_files':dict(strings,maxItems=8)},['read_files']),
            object_schema({'approved':{'type':'boolean'},'issues':strings,'criteria':{'type':'array','items':assessment}},['approved','issues','criteria'])]}
    elif role=='audit':
        finding=object_schema({
            'severity':{'type':'string','enum':['blocker','note']},
            'spec_quote':string,
            'diff_file_line':string,
            'counterexample_assert':nullable_string,
        },['severity','spec_quote','diff_file_line','counterexample_assert'])
        schema=object_schema({'findings':{'type':'array','items':finding,'maxItems':16}},['findings'])
    else:
        actions=[]
        edit_line_hunk = object_schema(
            {
                'start_line': {'type': 'integer', 'minimum': 1},
                'end_line': {'type': 'integer', 'minimum': 1},
                'new_lines': string,
                'start_hash': nullable_string,
                'end_hash': nullable_string,
            },
            ['start_line', 'end_line', 'new_lines', 'start_hash', 'end_hash'],
        )
        for kind,extra,required,has_path in (
            ('read',{'start_line':nullable_integer,'end_line':nullable_integer},('start_line','end_line'),True),
            ('search',{'query':string,'paths':{'type':'array','items':string,'maxItems':20}},('query','paths'),False),
            ('symbols',{'query':string,'paths':{'type':'array','items':string,'maxItems':20}},('query','paths'),False),
            ('lsp',{'operation':{'type':'string','enum':['document_symbols','workspace_symbols','definition','references']},
                'line':nullable_integer,'character':nullable_integer,'query':string},('operation','line','character','query'),True),
            ('mcp',{'server':string,'tool':string,'arguments':string},('server','tool','arguments'),False),
            ('write',{'content':string},('content',),True),
            ('write_chunk',{'content':string,'offset_bytes':{'type':'integer','minimum':0}},('content','offset_bytes'),True),
            ('edit',{'old':string,'new':string},('old','new'),True),
            ('edit_lines',{'file_rev':nullable_string,'edits':{'type':'array','items':edit_line_hunk,'minItems':1,'maxItems':64}},('file_rev','edits'),True),
            ('delete',{},(),True)):
            properties={'type':{'type':'string','enum':[kind]},**({'path':string} if has_path else {}),**extra}
            actions.append(object_schema(properties,['type',*(['path'] if has_path else []),*required]))
        schema=object_schema({'summary':string,'actions':{'type':'array','items':{'anyOf':actions},'maxItems':12},
            'finish':{'type':'boolean'},'verify':{'type':'boolean'},
            'check_stage':{'anyOf':[{'type':'string','enum':['all','fast','integration','e2e','acceptance','regression']},{'type':'null'}]},
            'blocked':{**nullable_string, 'description': 'Only report unrecoverable external or infrastructure failures, such as missing credentials or an unwritable host workspace. Continue implementing and verifying unfinished task requirements.'},
            'requirements_matrix': _requirements_matrix_schema()},
            ['summary','actions','finish','verify','check_stage','blocked'])
    return {'type':'json_schema','json_schema':{'name':'lowforge_'+role,'strict':True,'schema':schema}}


def repl_tool_surface() -> list[dict[str, Any]]:
    """Return the canonical, byte-stable 4-tool surface in invariant order."""
    submit_params = deepcopy(response_schema('code')['json_schema']['schema'])
    action_items = submit_params['properties']['actions']['items']
    action_items['anyOf'] = [
        item for item in action_items['anyOf']
        if item['properties']['type']['enum'][0] in ('write', 'write_chunk', 'edit', 'edit_lines', 'delete')
    ]
    return [
        {'type': 'function', 'function': {
            'name': 'read_files',
            'description': 'Primary tool for reading source files. Returns complete line-numbered code up to 32,000 characters per call, with explicit omissions or line ranges. Bypasses the 4,000-character py_repl limit.',
            'parameters': object_schema({
                'paths': {'type': 'array', 'items': {'type': 'string', 'maxLength': 240},
                          'minItems': 0, 'maxItems': 12},
                'start_line': {'type': ['integer', 'null'], 'minimum': 1},
                'end_line': {'type': ['integer', 'null'], 'minimum': 1},
                'force': {'type': 'boolean', 'default': False},
                'symbol_queries': {'type': ['array', 'null'], 'items': {'type': 'string', 'maxLength': 120},
                                   'maxItems': 12},
                'grep_pattern': {'type': ['string', 'null'], 'maxLength': 240},
            }, []),
        }},
        {'type': 'function', 'function': {
            'name': 'submit_actions',
            'description': 'Submit the next batch of project actions and verification flags to the host.',
            'parameters': submit_params,
        }},
        {'type': 'function', 'function': {
            'name': 'py_repl',
            'description': 'Use only for lf.test.run(), behavioral assert checks, and targeted search. NEVER print or dump source files via py_repl. Use read_files for source.',
            'parameters': object_schema({
                'code': {'type': 'string', 'maxLength': 100000},
                'timeout_sec': {'type': 'integer', 'minimum': 1, 'maximum': 120, 'default': 30},
                'background': {'type': 'boolean', 'default': False},
            }, ['code']),
        }},
        {'type': 'function', 'function': {
            'name': 'py_poll',
            'description': 'Poll, wait for, or cancel a background Python job.',
            'parameters': object_schema({
                'job_id': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'},
                'wait_sec': {'type': 'integer', 'minimum': 0, 'maximum': 60, 'default': 15},
                'cancel': {'type': 'boolean', 'default': False},
            }, ['job_id']),
        }},
    ]


def tool_surface_bytes(tools: list[dict[str, Any]] | None = None) -> bytes:
    """Serialize the 4-tool surface deterministically for byte-identity checks."""
    payload = repl_tool_surface() if tools is None else tools
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def tool_surface_digest(tools: list[dict[str, Any]] | None = None) -> str:
    """Return SHA-256 hex digest of the canonical 4-tool surface."""
    return hashlib.sha256(tool_surface_bytes(tools)).hexdigest()
