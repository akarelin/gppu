"""
GPPU - General Purpose Python Utilities

A comprehensive utility library providing configuration loading, logging,
data manipulation, and type safety utilities.
"""

from .gppu import (
    # .. Env, State, Runtime, configuration readers and apps
    Env,
    State,
    Runtime,
    glob,
    glob_int,
    glob_list,
    glob_dict,
    _Base,
    DataObject,
    App,
    _callback_wrapper,
    mixin_Timers,
)

from .core import (
    Activity,
    DataShard,
    Entity,
    Event,
    Flags,
    FsEvent,
    FsFile,
    FsInstance,
    FsLocation,
    Link,
    Message,
    Node,
    Record,
    SchemaShard,
    Session,
    Shard,
    ShardUUID,
    Slug,
    Span,
    Status,
    Table,
    Type,
)

from .gppu import (
    TimeSpan,
    y2list,
    y2path,
    Path,
    y2uri,
    y2topic,
    VER_GPPU,

    # .. Human-readable formatters
    format_size,

    # .. OS detection
    OSType,
    detect_os,

    # .. Async helpers
    sync,

    # .. Configuration loading
    dict_from_yml,
    dict_to_yml,
    dict_sanitize,
    template_populate,
    jinja_template,
    jinja,
    render_template,
    apply_template,

    # .. Dictionary utilities
    deepget,
    deepget_list,

    # .. Type safety and coercion
    safe_int,
    safe_float,
    safe_list,
    safe_timedelta,

    # .. Time utilities
    now_str,
    now_ts,
    pretty_timedelta,
    prepend_datestamp,
    append_timestamp,

    # .. String utilities
    pfy,

    # .. Colored printing
    pcp,
    TColor,

    # .. Logging
    Debug,
    Info,
    Warn,
    Error,

    # .. Mixins
    _mixin,
    mixin_Logger,
)


__version__ = VER_GPPU
# .. what programs import from gppu, and nothing else: a name no program uses stays where it is defined, unexported
__all__ = [
    '__version__',
    # .. OS detection
    'OSType', 'detect_os',

    # .. Async helpers
    'sync',

    # .. Configuration
    'dict_from_yml', 'dict_to_yml', 'dict_sanitize',
    'template_populate', 'jinja_template', 'jinja', 'render_template', 'apply_template',

    # .. Dictionary utilities
    'deepget', 'deepget_list',

    # .. Type utilities
    'safe_int', 'safe_float', 'safe_list', 'safe_timedelta',

    # .. Time utilities
    'now_str', 'now_ts', 'pretty_timedelta', 'prepend_datestamp', 'append_timestamp',

    # .. String utilities
    'pfy',

    # .. Colored printing
    'pcp', 'TColor',

    # .. Logging
    'Debug', 'Info', 'Warn', 'Error',

    # .. Mixins
    '_mixin', 'mixin_Logger',

    # .. Vault / Secrets
    'Vault', 'VaultProviderAzure',

    # .. Human-readable formatters
    'format_size',

    # .. Env, State, Runtime
    'Env', 'State', 'Runtime',

    # .. Config access
    'glob', 'glob_int', 'glob_list', 'glob_dict',

    # .. Foundation classes
    '_Base', 'DataObject', 'App', '_callback_wrapper', 'AsyncApp', 'mixin_Rest',

    # .. y2xxx classes
    'y2list', 'y2path', 'Path', 'y2uri', 'y2topic',

    # .. Core shared Linked Data / Lake types (UUID.md, Time.md, Linked Data.md)
    'ShardUUID', 'SchemaShard', 'DataShard', 'Shard', 'uuid_create',
    'Span', 'TimeSpan',
    'Flags', 'Status', 'Slug',
    'Record', 'Type', 'Link', 'Node', 'Entity', 'Event', 'Activity', 'Table', 'Session', 'Message',
    'FsLocation', 'FsFile', 'FsInstance', 'FsEvent',

    # .. mqtt library
    'mixin_Timers', 'mixin_Mqtt', 'ServiceApp', 'AppService',
]

uuid_create = ShardUUID.create


_LAZY_VAULT = frozenset({'Vault', 'VaultProviderAzure'})
_LAZY_APP = frozenset({'AsyncApp', 'mixin_Rest', 'mixin_Mqtt', 'ServiceApp', 'AppService'})


def __getattr__(name: str):
  """Lazy-load gppu.vault and gppu.app exports on first use."""
  if name in _LAZY_VAULT:
    from . import vault
    val = getattr(vault, name)
    globals()[name] = val
    return val
  if name in _LAZY_APP:
    from . import app
    val = getattr(app, name)
    globals()[name] = val
    return val
  raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def __dir__():
  return sorted(set(globals()) | set(__all__))
