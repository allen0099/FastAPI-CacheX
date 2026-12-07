"""``@cache(key_params=...)``: key on the query parameters a route declares (#695).

The default key holds the whole query string, and FastAPI ignores the
parameters a route does not declare, so every request with a random extra
parameter would get an entry of its own. With ``key_params`` the query part
of the key is built from the declared parameters only, each validated with
the type and constraints of its declaration and written in one canonical
form, so ``?page=04&x=1`` and ``?page=4`` share the entry of ``?page=4``.
"""

import collections.abc
import types
import typing
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from operator import itemgetter
from typing import Annotated
from typing import Any
from typing import Literal
from urllib.parse import urlencode

from fastapi.dependencies.utils import get_dependant
from fastapi.security import APIKeyQuery
from pydantic import BaseModel
from pydantic import TypeAdapter
from starlette.datastructures import QueryParams

from .cache_key import _bounded_query
from .exceptions import CacheXError

KeyParams = Literal["auto", "query"] | Iterable[str] | None
"""What ``@cache(key_params=...)`` accepts."""

# What a route was given, once checked: a mode, the listed names, or None.
_KeyParamsSetting = Literal["auto", "query"] | tuple[str, ...] | None

# Names of undeclared parameters a warning shows, at most.
_MAX_NAMES_SHOWN = 5
# Characters of each name a warning shows, at most.
_MAX_NAME_LENGTH = 40


def _check_key_params(
    key_params: object, *, key_builder_set: bool, sort_query_set: bool
) -> _KeyParamsSetting:
    """Validate ``key_params`` when the decorator is applied.

    Raises:
        CacheXError: If ``key_params`` is a string other than ``"auto"`` or
            ``"query"``, is not an iterable of non-empty strings, is passed
            with a custom ``key_builder``, or is ``"auto"`` or a list passed
            with ``sort_query``.
    """
    if key_params is None:
        return None
    setting: _KeyParamsSetting
    if isinstance(key_params, str):
        if key_params not in {"auto", "query"}:
            msg = (
                f'key_params must be "auto", "query" or a list of query '
                f"parameter names, got {key_params!r}; for one parameter, "
                f"pass [{key_params!r}]"
            )
            raise CacheXError(msg)
        setting = key_params  # type: ignore[assignment]
    else:
        if not isinstance(key_params, Iterable):
            msg = (
                f'key_params must be "auto", "query" or a list of query '
                f"parameter names, got {type(key_params).__name__}"
            )
            raise CacheXError(msg)
        names = tuple(key_params)
        if not all(isinstance(name, str) and name for name in names):
            msg = f"key_params names must be non-empty strings, got {names!r}"
            raise CacheXError(msg)
        setting = tuple(dict.fromkeys(names))
    if key_builder_set:
        msg = (
            "key_params only applies to the default key builder; a custom "
            "key_builder builds the whole key, so pass it one or the other"
        )
        raise CacheXError(msg)
    if sort_query_set and setting != "query":
        msg = (
            'sort_query only applies with key_params="query"; the declared '
            "parameters are always sorted by name"
        )
        raise CacheXError(msg)
    return setting


@dataclass(frozen=True)
class _Param:
    """How the values of one query parameter name enter the key.

    ``multi``: every value of the name counts, as for a ``list`` parameter;
    otherwise only the last, the one FastAPI uses. ``adapter`` validates
    them as the declaration does; without one the values enter the key as
    sent. ``signature`` tells two declarations of one name apart: they are
    validated alike only when it is equal and not None. ``choices``: the
    names of its ``AliasChoices``, of which FastAPI reads the first sent.
    """

    adapter: TypeAdapter[Any] | None
    multi: bool
    signature: object = None
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Plan:
    """The query parameters of one route, read from its dependency tree.

    ``params`` by the name they are read under. ``groups`` holds the names
    of each declaration (an alias and its alternatives), for checking a
    ``key_params`` list. ``fallback`` says why ``"auto"`` cannot key on them
    (a list still can), ``unknown`` why the names read are not all known
    (then neither can): either way the whole query string is keyed instead.
    """

    params: dict[str, _Param]
    groups: tuple[tuple[str, ...], ...]
    fallback: str | None
    unknown: str | None = None

    @property
    def names(self) -> frozenset[str]:
        """Every name a declared parameter is read under."""
        return frozenset(self.params)


def _unwrap(annotation: Any) -> Any:
    """``annotation`` without ``Annotated`` and without ``None`` in a union."""
    while typing.get_origin(annotation) is Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in {typing.Union, types.UnionType}:
        members = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(members) == 1:
            return _unwrap(members[0])
    return annotation


def _is_sequence(annotation: Any) -> bool:
    """Whether FastAPI may read every value of the name for this annotation.

    A union counts when any member is a sequence, as FastAPI counts it, and
    so does any ``Sequence`` or ``Set`` type (``list``, ``tuple``, ``deque``,
    ``frozenset``, ...) other than ``str`` and ``bytes``. Wrongly answering
    True only keys on more values than needed; wrongly answering False
    would merge requests the handler tells apart.
    """
    while typing.get_origin(annotation) is Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in {typing.Union, types.UnionType}:
        return any(_is_sequence(member) for member in typing.get_args(annotation))
    kind = typing.get_origin(annotation) or annotation
    return (
        isinstance(kind, type)
        and issubclass(kind, collections.abc.Sequence | collections.abc.Set)
        and not issubclass(kind, str | bytes | bytearray)
    )


def _int_only(annotation: Any) -> bool:
    """Whether every value validated from it is a plain ``int``.

    ``int`` itself (constraints and ``Optional`` allowed), and an ``Enum`` or
    ``Literal`` whose values are all plain ``int``. Only such a value has one
    spelling clients agree on (``4``), so only it is written canonically;
    anything else, a type alias, ``Json`` or an ``int`` subclass included,
    is keyed as sent.
    """
    bare = _unwrap(annotation)
    if bare is int:
        return True
    if typing.get_origin(bare) is Literal:
        return all(type(value) is int for value in typing.get_args(bare))
    if isinstance(bare, type) and issubclass(bare, Enum):
        return all(type(member.value) is int for member in bare)
    return False


def _canonical(annotation: Any) -> bool:
    """Whether the values of this annotation are written canonically.

    A plain ``int`` (see ``_int_only``), or a ``list``, ``tuple[..., ...]``
    or ``Sequence`` of them; a ``set`` has lost the order the key keeps.
    """
    bare = _unwrap(annotation)
    origin, args = typing.get_origin(bare), typing.get_args(bare)
    if origin in {list, collections.abc.Sequence} and len(args) == 1:
        return _int_only(args[0])
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:  # noqa: PLR2004
        return _int_only(args[0])
    return _int_only(bare)


def _is_model(annotation: Any) -> bool:
    bare = _unwrap(annotation)
    return isinstance(bare, type) and issubclass(bare, BaseModel)


def _alias_names(alias: object, validation_alias: object) -> tuple[str, ...] | None:
    """The names a parameter is read under, or None for an ``AliasPath``.

    Its ``validation_alias`` (every name of an ``AliasChoices``) if it has
    one, else its ``alias``: FastAPI reads no other, and keying a name it
    ignores would let clients make entries at will.
    """
    names: list[object] = []
    if validation_alias is None:
        names.append(alias)
    choices = getattr(validation_alias, "choices", None)
    for choice in [validation_alias] if choices is None else choices:
        if choice is None or isinstance(choice, str):
            names.append(choice)
        else:
            return None
    return tuple(dict.fromkeys(name for name in names if isinstance(name, str)))


def _adapter(field: Any) -> TypeAdapter[Any] | None:
    """A validator with the field's type and constraints, if one can be built."""
    info = field.field_info
    declared: Any = Annotated[info.annotation, info]
    try:
        return TypeAdapter(declared)
    except Exception:  # noqa: BLE001 - any type pydantic cannot build one for
        return None


def _signature(field: Any) -> object:
    """What a declaration validates: its type and its constraints."""
    info = field.field_info
    return (info.annotation, tuple(getattr(info, "metadata", None) or ()))


def _same(one: object, other: object) -> bool:
    """Whether two signatures are equal; one whose ``==`` raises is not."""
    try:
        return bool(one == other)
    except Exception:  # noqa: BLE001 - whatever a constraint's `==` raises
        return False


# One field's declarations, why "auto" cannot key on them, and why the names
# it reads are not all known.
_Declarations = tuple[list[tuple[tuple[str, ...], _Param]], str | None, str | None]


def _declarations(field: Any) -> _Declarations:
    """The names one query field is read under, and how its values are keyed.

    A query parameter model gives one raw declaration per model field, and
    ``"auto"`` does not key on them; with ``extra="allow"`` it reads names
    no one declared. An ``AliasPath`` gives no names that could be keyed.
    """
    info = field.field_info
    if _is_model(info.annotation):
        return _model_declarations(field.name, _unwrap(info.annotation))
    validation_alias = getattr(info, "validation_alias", None)
    names = _alias_names(field.alias, validation_alias)
    if names is None:
        reason = f"the AliasPath of {field.name!r}"
        return [], reason, reason
    adapter = _adapter(field) if _canonical(info.annotation) else None
    choices = names if hasattr(validation_alias, "choices") else ()
    param = _Param(adapter, _is_sequence(info.annotation), _signature(field), choices)
    return [(names, param)], None, None


def _model_declarations(name: str, model: Any) -> _Declarations:
    """A query parameter model's fields, keyed as sent; see ``_declarations``."""
    declarations: list[tuple[tuple[str, ...], _Param]] = []
    reason = f"the query parameter model {name!r}"
    unknown = (
        reason + " with extra fields"
        if model.model_config.get("extra") == "allow"
        else None
    )
    for field_name, each in model.model_fields.items():
        names = _alias_names(each.alias or field_name, each.validation_alias)
        if names is None:
            unknown = f"the AliasPath of {field_name!r} in {reason}"
            names = ()
        declarations.append(((field_name, *names), _Param(None, multi=True)))
    return declarations, reason, unknown


def _overridden(dependant: Any, overrides: Mapping[Any, Any] | None) -> Any:
    """``dependant`` as FastAPI runs it: its override's, if it has one."""
    if not overrides or dependant.call not in overrides:
        return dependant
    return get_dependant(
        path=dependant.path,
        call=overrides[dependant.call],
        name=dependant.name,
        scope=dependant.scope,
    )


def _route_plan(route: object, overrides: Mapping[Any, Any] | None = None) -> _Plan:
    """The query parameters declared anywhere in ``route``'s dependency tree.

    The handler's own, those of every dependency (also the router's and the
    app's ``dependencies=``), and the name an ``APIKeyQuery`` reads, whose
    value tells callers apart. A name declared twice with different types
    or constraints is keyed on its values as sent, all of them if either
    declaration reads all: one declaration's canonical form could merge
    values the other tells apart.

    A dependency in ``overrides`` (``dependency_overrides``) is replaced by
    its override's parameters, as FastAPI's ``solve_dependencies`` does.
    """
    root = getattr(route, "dependant", None)
    if root is None:
        reason = "the parameters of a route without a dependant"
        return _Plan({}, (), reason, reason)
    params: dict[str, _Param] = {}
    groups: list[tuple[str, ...]] = []
    fallback: str | None = None
    unknown: str | None = None

    def declare(names: tuple[str, ...], param: _Param) -> None:
        groups.append(names)
        for name in names:
            known = params.get(name)
            if known is None:
                params[name] = param
            elif known.signature is None or not _same(known.signature, param.signature):
                params[name] = _Param(None, multi=known.multi or param.multi)

    pending = [root]
    while pending:
        dependant = pending.pop(0)
        if isinstance(dependant.call, APIKeyQuery):
            declare((dependant.call.model.name,), _Param(None, multi=False))
        for field in dependant.query_params:
            declarations, cannot, unknown_names = _declarations(field)
            fallback = fallback or cannot
            unknown = unknown or unknown_names
            for names, param in declarations:
                declare(names, param)
        pending.extend(_overridden(sub, overrides) for sub in dependant.dependencies)
    return _Plan(params, tuple(groups), fallback, unknown)


def _text(value: Any) -> str | None:
    """The canonical text of one validated value, or None to key it as sent.

    A plain ``int`` in decimal (``04`` is ``4``), also as an ``Enum``'s
    value; ``_canonical`` lets nothing else be validated for the key.
    """
    if isinstance(value, Enum):
        value = value.value
    return str(value) if type(value) is int else None


def _texts(param: _Param, values: list[str]) -> list[str]:
    """The texts ``values`` of ``param`` enter the key as.

    Validated and canonical where the declaration allows it. Otherwise (no
    validator, a value that does not validate, or a type with no canonical
    text) the values as sent: every one for a sequence, the last for a
    scalar, as the handler sees them. Never merged with another request's.
    """
    sent = values if param.multi else values[-1:]
    if param.adapter is None:
        return sent
    try:
        result = param.adapter.validate_python(sent if param.multi else sent[0])
    except Exception:  # noqa: BLE001 - whatever the declared type raises
        return sent
    if not param.multi:
        results = [result]
    elif isinstance(result, list | tuple):
        results = list(result)
    else:
        # A set has lost the order sent, which the key keeps.
        return sent
    texts = [text for text in map(_text, results) if text is not None]
    if len(texts) != len(results):
        return sent
    return texts


def _declared_query(
    query: QueryParams, plan: _Plan, listed: tuple[str, ...] = ()
) -> str:
    """The query part of the key: the declared parameters the request sent.

    Each in canonical form, plus every value of a ``listed`` name the route
    does not declare, sorted by name as ``sort_query`` sorts. A parameter the
    request does not send is left out, so a request that sends only declared
    parameters in canonical form gets the key the default builder gives it.
    """
    pairs: list[tuple[str, str]] = []
    for name, param in plan.params.items():
        if name in query and not _read_instead(name, param, query):
            pairs.extend((name, text) for text in _texts(param, query.getlist(name)))
    for name in listed:
        if name not in plan.params and name in query:
            pairs.extend((name, value) for value in query.getlist(name))
    pairs.sort(key=itemgetter(0))
    return _bounded_query(urlencode(pairs))


def _read_instead(name: str, param: _Param, query: QueryParams) -> bool:
    """Whether FastAPI reads an earlier ``AliasChoices`` name than ``name``."""
    earlier = (
        param.choices[: param.choices.index(name)] if name in param.choices else ()
    )
    return any(choice in query for choice in earlier)


def _missing_from_list(plan: _Plan, listed: tuple[str, ...]) -> list[str]:
    """The declarations none of whose names ``listed`` holds."""
    chosen = set(listed)
    return [
        names[0] for names in plan.groups if names and not chosen.intersection(names)
    ]


def _undeclared(query: QueryParams, plan: _Plan) -> list[str]:
    """The names in ``query`` that no declared parameter is read under."""
    known = plan.names
    return [name for name in dict.fromkeys(query.keys()) if name not in known]


def _shown(names: list[str]) -> str:
    """``names`` for a warning: quoted, at most five of at most 40 characters.

    They are chosen by the client.
    """
    shown = ", ".join(
        repr(name if len(name) <= _MAX_NAME_LENGTH else name[:_MAX_NAME_LENGTH] + "...")
        for name in names[:_MAX_NAMES_SHOWN]
    )
    more = len(names) - _MAX_NAMES_SHOWN
    return f"{shown} and {more} more" if more > 0 else shown


_DEFAULT_CHANGE_WARNING = (
    "fastapi-cachex 0.8.0 will key @cache routes on the query parameters they "
    'declare (key_params="auto"). {route} was sent {names}, which it does not '
    "declare: from 0.8.0, requests differing only in them share an entry. If "
    "the handler or a dependency reads them (request.query_params, "
    "request.url), declare "
    'them or pass key_params="query" to keep the current key; pass '
    'key_params="auto" to use the 0.8.0 key now.'
)
