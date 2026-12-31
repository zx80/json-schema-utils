from typing import Any
import re
import copy
import logging
import hashlib
import json

from .utils import TYPED_KEYWORDS, KEYWORD_TYPE, META_KEYS, IGNORE, ALL_TYPES, FORMAT_HINT
from .utils import JsonSchema, SchemaPath, SchemaPathSegment, Jsonable, JSUError
from .utils import decode_url, schemapath_to_urlpath, is_abs_url, jsu_version
from .utils import only, has_none, has_any, has_count, is_none, is_any, has_all
from .inline import mergeProperty, mergeSchemas
from .recurse import recurseSchema, log as rec_log
from .resolver import Resolver

# wrapper may use a simplification step
from .inline import resolveExternalRefs
from .simplify import simplifySchema, scopeDefs
from .types import computeTypes

log = logging.getLogger("convert")
log.setLevel(logging.DEBUG)

MAX_RECURSION: int = 64


def tname(v: type|None) -> str:
    """Type name for display purpose."""
    return (
        "null" if v is None else
        "bool" if isinstance(v, bool) else
        "int" if isinstance(v, int) else
        "number" if isinstance(v, float) else
        "string" if isinstance(v, str) else
        "array" if isinstance(v, list) else
        "object" if isinstance(v, dict) else
        "UNKNOWN"
    )


#
# BEST EFFORT SCHEMA TO MODEL CONVERSION
#

# collection of properties that hint of a cross-version meta schema
_META_PROPS = {
    "type", "$schema", "allOf", "anyOf", "oneOf",
    "properties", "additionalProperties",
    "items", "uniqueItems",
    # NO: $ref
}

def is_probable_meta_schema(properties: dict[str, Any]) -> bool:
    """Detect property list which looks like a meta-schema."""
    for prop in _META_PROPS:
        if prop not in properties:
            return False
    return True

def toconst(val):
    match val:
        case None:
            return None  # or "=null"
        case bool():
            return "=true" if val else "=false"
        case int()|float():
            return "=" + str(val)
        case str():
            return "_" + val
        case list():
            # constant list…
            return {
                "@": [ toconst(v) for v in val ],
                "=": len(val)
            }
        case dict():
            return { f"_{p}": toconst(v) for p, v in val.items() }
        case _:
            raise JSUError(f"unexpected value for a constant: {val}")


def esc(s):
    """Escape a string if necessary."""
    if isinstance(s, str) and (len(s) == 0 or not s[0].isalnum() or s[0] == "_"):
        return "_" + s
    else:
        return s


def opt_quote(s: str|int) -> str:
    if isinstance(s, int):
        return str(s)
    elif re.search(r"^\w+$", s):
        return s
    else:
        return '"' + s.replace('"', r'\"').replace("\n", r'\n') + '"'


def sesc(s: SchemaPathSegment) -> str:
    if isinstance(s, str):
        return opt_quote(s)
    elif isinstance(s, tuple):
        assert len(s) == 2
        return opt_quote(s[0]) + "." + opt_quote(s[1])
    else:
        assert False, f"s={s}"


def jpath(path: SchemaPath):
    return "." + ".".join(sesc(s) for s in path)


def numberConstraints(schema):
    assert "type" in schema and schema["type"] in ("integer", "number")
    constraints = {}
    # draft6 and better
    if "multipleOf" in schema:
        mo = schema["multipleOf"]
        assert type(mo) in (int, float)
        constraints[".mo"] = mo  # extension
        # assert False, "keyword multipleOf is not supported"
    if "minimum" in schema:
        mini = schema["minimum"]
        assert type(mini) in (int, float)
        constraints[">="] = mini
    if "maximum" in schema:
        maxi = schema["maximum"]
        assert type(maxi) in (int, float)
        constraints["<="] = maxi
    if "exclusiveMinimum" in schema:
        mini = schema["exclusiveMinimum"]
        assert type(mini) in (int, float), f"exclusiveMinimum is a number but: {mini}"
        constraints[">"] = mini
    if "exclusiveMaximum" in schema:
        maxi = schema["exclusiveMaximum"]
        assert type(maxi) in (int, float), f"exclusiveMaximum is a number but: {maxi}"
        constraints["<"] = maxi
    return constraints


def buildModel(
        model,
        constraints: dict[str, Any],
        defs: dict[str, Jsonable],
        sharp: dict[str, Jsonable],
        is_root: bool = False):
    """Build a model."""

    if constraints or sharp or is_root and defs:
        # we want to force a JSON object

        if constraints:
            m = {"@": model, **constraints}
        elif isinstance(model, dict):
            m = model
        else:
            m = {"@": model}

        if sharp:
            if "description" in sharp:
                m["#"] = sharp["description"]
            if sharp.get(FORMAT_HINT):  # only forward on true
                m["#.format"] = sharp[FORMAT_HINT]
        if is_root and defs:
            m["$"] = defs
        if is_root and "#" not in m:
            m["#"] = "JSON Model generated from a JSON Schema with json-schema-utils"

        return m

    else:

        if is_root and isinstance(model, dict) and "#" not in model:
            model["#"] = "JSON Model generated from a JSON Schema with json-schema-utils"

        # simplify
        while isinstance(model, dict) and len(model) == 1 and "@" in model:
            model = model["@"]

        return model


def split_schema(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assert isinstance(schema, dict) and "type" in schema
    types = schema["type"]
    assert isinstance(types, (list, tuple))
    # log.info(f"splitting on {types}")
    # per type
    schemas: dict[str, Any] = {t: {"type": t} for t in types}
    schemas[""] = {}
    for prop, val in schema.items():
        if prop in IGNORE:
            schemas[""][prop] = val
        elif prop in META_KEYS or prop == "type":
            pass
        elif prop == "format":
            assert isinstance(val, str), "format is a string"
            if "string" in schemas:
                schemas["string"]["format"] = val
            elif "number" in schemas:
                schemas["number"]["format"] = val
            elif "integer" in schemas:
                schemas["integer"]["format"] = val
            else:
                assert False, f"cannot map format to {types}"
        elif prop == "enum":
            # DEAD CODE… enum does not need any check and is already before?
            assert isinstance(val, list), "enum is a list"
            for t, sh in schemas.items():
                if t != "":
                    sh["enum"] = []
            for v in val:
                if v is None and "null" in schemas:
                    # just drop the enum
                    del schemas["null"]["enum"]
                elif isinstance(v, bool) and "boolean" in schemas:
                    schemas["boolean"]["enum"].append(v)
                elif isinstance(v, int):
                    if "integer" in schemas:
                        schemas["integer"]["enum"].append(v)
                    if "number" in schemas:
                        schemas["number"]["enum"].append(float(v))
                elif isinstance(v, float):
                    if "number" in schemas:
                        schemas["number"]["enum"].append(v)
                    if "integer" in schemas and v - int(v) == 0.0:
                        schemas["integer"]["enum"].append(int(v))
                elif isinstance(v, str) and "string" in schemas:
                    schemas["string"]["enum"].append(v)
                elif isinstance(v, list) and "array" in schemas:
                    schemas["array"]["enum"].append(v)
                elif isinstance(v, dict) and "object" in schemas:
                    schemas["object"]["enum"].append(v)
                # else just ignore incompatible value…
            # if possible remove empty list or switch to const
            for t, tschema in schemas.items():
                if t != "" and "enum" in tschema:
                    enums = tschema["enum"]
                    if len(enums) == 0:
                        schemas[t] = False
                    elif len(enums) == 1:
                        schemas[t] = {"const": enums[0]}
        elif prop in KEYWORD_TYPE:
            ptype = KEYWORD_TYPE[prop]
            assert ptype in types
            schemas[KEYWORD_TYPE[prop]][prop] = val
            # Argh, we may have to duplicated stuff between int/float
            if ptype == "number" and "integer" in types:
                schemas["integer"][prop] = copy.deepcopy(val)
            elif ptype == "integer" and "number" in types:
                schemas["number"][prop] = copy.deepcopy(val)
        else:
            log.debug(f"type split: property {prop} moved to commons")
            schemas[""][prop] = val
    # log.debug(f"splitted: {schemas}")
    return schemas


#
# UNEVALUATED ITEMS
#

_ARRAY_KW = [
    "prefixItems", "items", "contains",
    "minItems", "maxItems", "minContains", "maxContains", "uniqueItems",
]

def handleUnevaluatedItems(schema: JsonSchema, path: SchemaPath) -> JsonSchema:
    """Handle unevaluatedItems.

    [spec](https://json-schema.org/draft/2020-12/draft-bhutton-json-schema-01#name-unevaluateditems)

    The specification breaks with "keyword independence" in a bad way.
    Alone is same as "items".
    FIXME Where there is a true, it must be ignored.
    When used with "items", the behavior is _not_ clearly specified. It seems to suggest
    that when items is at the same level unevaluatedItems takes precedence, whereas if
    it is downwards it is the other way around!?
    """
    assert isinstance(schema, dict) and "unevaluatedItems" in schema
    spath = jpath(path)

    if "type" in schema:
        ts = schema["type"]
        # filter out non arrays
        if (isinstance(ts, str) and ts != "array" or
                isinstance(ts, list) and "array" not in ts):
            # simplify?
            for p in _ARRAY_KW:
                if p in schema:
                    del schema[p]
            del schema["unevaluatedItems"]
            return schema

    # PREPROCESSING?
    # FIXME maybe this generic preprocessing should be elsewhere to simplify convert assumptions
    # FIXME similar to unevaluatedProperties, create a function?
    if (only(schema, "$ref", *_ARRAY_KW, "unevaluatedItems", "type", *IGNORE) and
            "$ref" in schema and has_any(schema, *_ARRAY_KW)):
        # let us try to merge
        try:
            refs = resolve_ref_rec(schema["$ref"])
            if only(refs, *_ARRAY_KW, "unevaluatedItems", "type", *IGNORE):
                # if shadowed, we are done!
                # FIXME it is very unclear which overshadows which, depends on the version?!
                # 2020 11.2 vs 2019 9.3.1.3?
                if has_any(refs, "items", "unevaluatedItems"):
                    # FIXME del schema["items"]
                    del schema["unevaluatedItems"]
                    return schema
                # else merge
                mschema = copy.deepcopy(schema)
                del mschema["$ref"]
                schema = mergeSchemas(refs, mschema)

        except JSUError as e:
            # NOTE merge should work? maybe an infinite ref chain
            log.warning(f"merging of object props failed for unevaluatedItems at {spath}: {e}")
            del schema["unevaluatedItems"]
            return schema

        # TODO else: allOf layer?

    # TODO anyOf + array keywords
    # TODO oneOf + array keywords

    if (only(schema, "allOf", *_ARRAY_KW, "unevaluatedItems", "type", *IGNORE) and
            "allOf" in schema and has_any(schema, *_ARRAY_KW)):
        # try to merge into allof subschemas
        try:
            lof = copy.deepcopy(schema["allOf"])
            for i in range(len(lof)):
                lofi = lof[i]
                for p, v in schema.items():
                    if p not in IGNORE and p != "allOf":
                        lofi = mergeProperty(lofi, p, copy.deepcopy(v))
                lof[i] = lofi
            # success
            schema["allOf"] = lof
            for p in _ARRAY_KW:
                if p in schema:
                    del schema[p]
            # hmmm...
            if len(lof) == 1:
                del schema["allOf"]
                schema.update(lof[0])
            # proceed to later management
        except JSUError as e:
            # else what?
            log.warning(f"merging of object props failed for unevaluatedItems at {spath}: {e}")
            del schema["unevaluatedItems"]
            return schema

    #
    # SANITY
    #

    # NOTE should not get there, to be handled before calling…
    assert has_none(schema, "if", "then", "else", "not")
    if has_count(schema, "anyOf", "oneOf", "allOf", "$ref", "$dynamicRef") > 1:
        log.error(f"FIXME: unexpected multiple structures for unevaluatedItems at {spath}")
        del schema["unevaluatedItems"]
        return schema

    # HANDLING
    # shortcut if array only keywords
    if has_none(schema, "$ref", "allOf", "anyOf", "oneOf", "$dynamicRef"):
        if "items" in schema:  # shadowed
            del schema["unevaluatedItems"]
        else:  # transfer?
            if "contains" in schema:
                # TODO build secondary check with either contains or ui
                log.warning("FIXME unevaluatedItems with contains at {spath}")
            schema["items"] = schema.pop("unevaluatedItems")
        return schema

    # shortcut if one subschema in allOf
    # TODO recursive check?
    if "allOf" in schema:
        allof = schema["allOf"]
        assert isinstance(allof, list)
        for s in allof:
            if has_any(s, "items", "unevaluatedItems"):
                del schema["unevaluatedItems"]
                return schema

    # shortcut if all subschemas of anyOf/oneOf
    # TODO recursive check?
    if has_any(schema, "anyOf", "oneOf"):
        lof = schema["anyOf"] if "anyOf" in schema else schema["oneOf"]
        covered = True
        for s in lof:
            # TODO more cases?
            if not isinstance(s, dict):
                covered = False
                break
            if has_all(s, "prefixItems", "maxItems") and len(s["prefixItems"]) >= s["maxItems"]:
                continue
            if not has_any(s, "items", "unevaluatedItems"):
                covered = False
                break
        if covered:
            del schema["unevaluatedItems"]
            return schema

    # push into oneOf
    if "oneOf" in schema and only(schema, "oneOf", "unevaluatedItems", *IGNORE):
        ui, lof = schema.pop("unevaluatedItems"), schema["oneOf"]
        for i in range(len(lof)):
            si = lof[i]
            if isinstance(si, bool):
                assert si, "false schema should be removed from oneOf"
                lof[i] = {
                    "items": copy.deepcopy(ui)
                }
            else:
                assert isinstance(si, dict)
                si.update("unevaluatedItems", copy.deepcopy(ui))
        return schema

    log.warning(f"no handling of unevaluatedItems for {list(schema.keys())} at {spath}")
    del schema["unevaluatedItems"]
    return schema


#
# UNEVALUATED PROPERTIES
#

def collectProps(schema: JsonSchema, path: SchemaPath) -> dict[str, JsonSchema]:
    """Recursion to collect checked properties."""
    # log.debug(f"collecting props at {path} on {schema}")
    spath: str = jpath(path)
    props: dict[str, JsonSchema] = {}
    if isinstance(schema, bool):
        return props
    assert isinstance(schema, dict)
    if "patternProperties" in schema:
        log.error(f"FIXME possibly ignoring patternProperty for unvaluatedProperties at {spath}")
        # TODO also collect pp
        pass
    if has_any(schema, "$dynamicRef"):
        log.error(f"FIXME possibly ignoring some strutures for unvaluatedProperties at {spath}")
        pass
    if "$ref" in schema:
        refs = resolve_ref_rec(schema["$ref"])
        props.update(collectProps(refs, path + ("$ref",)))
    if "properties" in schema:
        sprops = schema["properties"]
        assert isinstance(sprops, dict)
        for p, v in sprops.items():
            if not is_none(v):  # ah…
                props[p] = copy.deepcopy(v)
            # else: warn? info?
            else:
                log.warning(f"skipping prop {p}")
    if "allOf" in schema:
        for i, s in enumerate(schema["allOf"]):
            props.update(collectProps(s, path + (("allOf", i), )))
    # this one only leads to approximations and is not safe in general?
    # TODO combinatorial handling?
    if "anyOf" in schema:
        log.warning(f"approximated unevaluatedProperties with anyOf at {spath}")
        for i, s in enumerate(schema["anyOf"]):
            props.update(collectProps(s, path + (("anyOf", i), )))
    if "oneOf" in schema:
        log.warning(f"approximated unevaluatedProperties with oneOf at {spath}")
        for i, s in enumerate(schema["oneOf"]):
            props.update(collectProps(s, path + (("oneOf", i), )))
    return props


# usual object keywords WITHOUT unevaluatedProperties
_OBJECT_KW = [
    "properties", "maxProperties", "minProperties", "required", "additionalProperties",
    "patternProperties", "propertyNames"
]

def handleUnevaluatedProp(schema: JsonSchema, path: SchemaPath) -> JsonSchema:
    """Try to remove an unevaluatedProperties from a schema in a safe way.

    NOTE unevaluatedProperties is seldom used, but necessary to implement closed inheritance.
         this suggests a "allOf" of open objects, possibly through references, closed by an
         outside "unevaluatedProperties".
    NOTE thus when actually used, its contents is most of the time "false",
         as it is hard to think of a legitimate case with anything else?
    NOTE the schema is already simplified, see related stuff there.
    NOTE consider that limit case, if any, should be safe, i.e. validate?
    NOTE this would be easier if we could assume this is cleanup to object only?
         ensure this by separating stuff at an earlier stage?
    TODO patternProperties: create a corresponding antipattern in some cases…
    """

    assert isinstance(schema, dict) and "unevaluatedProperties" in schema
    spath: str = jpath(path)

    # log.debug(f"UP in: path={spath} kw={sorted(schema.keys())}")

    # not an object, nothing to do!
    if "type" in schema and has_any(schema, *_OBJECT_KW):
        ts = schema["type"]
        if (isinstance(ts, str) and ts != "object" or
                isinstance(ts, list) and "object" not in ts):
            for p in _OBJECT_KW:
                if p in schema:
                    del schema[p]
            del schema["unevaluatedProperties"]
            return schema

    #
    # PREPROCESSING
    #
    # FIXME is this redundant with a similar propagation in the convertion function?
    # NOTE this is currently executed
    if (only(schema, "anyOf", "oneOf", *_OBJECT_KW, "unevaluatedProperties", "type", *IGNORE) and
            has_any(schema, *_OBJECT_KW) and has_any(schema, "anyOf", "oneOf")):
        # we need to merge the local props into the branches
        lof = schema["anyOf"] if "anyOf" in schema else schema["oneOf"]
        try:
            lofc = copy.deepcopy(lof)
            moved = []
            for prop in _OBJECT_KW:
                if prop not in schema:  # skip
                    continue
                # we merge prop into all subschemas
                for i, s in enumerate(lofc):
                    lofc[i] = mergeProperty(s, prop, copy.deepcopy(schema[prop]))
                moved.append(prop)
            # success, let's cleanup and reintegrate the initial list
            for p in moved:
                del schema[p]
            for i in range(len(lof)):
                lof[i] = lofc[i]
        except Exception as e:
            log.warning(f"FIXME anyOf/oneOf merging unevaluatedProperties at {spath} failed: {e}")
            # what is safe? additionalProperties?
            del schema["unevaluatedProperties"]
            return schema

    # FIXME maybe this generic preprocessing should be elsewhere to simplify convert assumptions
    if (only(schema, "$ref", *_OBJECT_KW, "unevaluatedProperties", "type", *IGNORE) and
            "$ref" in schema and has_any(schema, *_OBJECT_KW)):
        # let us try to merge
        try:
            refs = resolve_ref_rec(schema["$ref"])
            if only(refs, *_OBJECT_KW, "unevaluatedProperties", "type", *IGNORE):
                # if shadowed, we are done!
                if has_any(refs, "additionalProperties", "unevaluatedProperties"):
                    del schema["unevaluatedProperties"]
                    return schema
                # else merge
                mschema = copy.deepcopy(schema)
                del mschema["$ref"]
                for p, s in refs.items():
                    if p not in IGNORE:
                        mergeProperty(mschema, p, s)
                # merge succeeded
                schema = mschema
        except JSUError as e:
            log.warning(f"merging of object props failed for unevaluatedProperties at {spath}: {e}")
            del schema["unevaluatedProperties"]
            return schema

        # FIXME improve handling, possibly with a recursion? create a allOf?

    #
    # SANITY CHECKS
    #

    # NOTE should not get there, to be handled before calling…
    assert has_none(schema, "if", "then", "else", "not"), f"no conditions at {spath}"
    if has_count(schema, "anyOf", "oneOf", "allOf", "$ref", "$dynamicRef") > 1:
        log.error(f"FIXME: unexpected multiple structures for unevaluatedProperties at {spath}")
        del schema["unevaluatedProperties"]
        return schema

    #
    # HANDLING
    #

    # shortcut if no structure (FIXME already in simplify?)
    if has_none(schema, "anyOf", "oneOf", "allOf", "$ref", "$dynamicRef"):
        if "patternProperties" in schema and not is_any(schema["unevaluatedProperties"]):
            # FIXME this does not really work if patternProperties
            log.error(f"FIXME patternProperties with unevaluatedProperties at {spath}")
        if "additionalProperties" not in schema:
            schema["additionalProperties"] = schema["unevaluatedProperties"]
        del schema["unevaluatedProperties"]
        return schema

    # special cases where all props are already covered somehow
    if "allOf" in schema:
        # if ONE of allOf as an "additionalProperties" or "unevaluatedProperties"
        # everything is accounted for already
        assert isinstance(schema["allOf"], list)
        for s in schema["allOf"]:
            if (isinstance(s, dict) and
                    has_any(s, "additionalProperties", "unevaluatedProperties")):
                del schema["unevaluatedProperties"]
                return schema
    if "oneOf" in schema or "anyOf" in schema:
        lof = schema["oneOf"] if "oneOf" in schema else schema["anyOf"]
        assert isinstance(lof, list)
        # if all alternates are completed, it is done
        complete = True
        for s in lof:
            if not (isinstance(s, dict) and
                    has_any(s, "additionalProperties", "unevaluatedProperties")):
                complete = False
                break
        if complete:
            del schema["unevaluatedProperties"]
            return schema

    if "$ref" in schema and only(schema, "$ref", "unevaluatedProperties", "type", *IGNORE):
        # FIXME improve recursion detection
        if len(path) > 64:
            log.warning(f"doubtful depth for unevaluatedProperties at {spath}")
            del schema["unevaluatedProperties"]
            return schema
        # cold copy on $ref for now
        try:
            refs = resolve_ref(schema["$ref"])
        except JSUError as e:
            log.warning(f"$ref resolution failed for unevaluatedProperties at {spath}: {e}")
            del schema["unevaluatedProperties"]
            return schema
        # else we got something, let recurse on it
        del schema["$ref"]
        if "allOf" not in schema:
            schema["allOf"] = []
        schema["allOf"].append(handleUnevaluatedProp(copy.deepcopy(refs), path + ("$ref",)))
        return schema

    # - allOf: collection with $ANY is okay for known props
    #   - unless there are "foo": false
    #   - and NOT patternProperties involved…
    if only(schema, "allOf", "type", "unevaluatedProperties", *IGNORE) and "allOf" in schema:
        # add another check to absorb up
        props = collectProps(schema, path)
        schema["allOf"].append({
            "$comment": "unevaluatedProperties handling",
            "type": copy.deepcopy(schema.get("type", sorted(ALL_TYPES))),
            "properties": { p: True for p in sorted(props.keys()) },
            "additionalProperties": schema.pop("unevaluatedProperties")
        })
        return schema

    # - anyOf: collection of **all** that could have succeeded, which is combinatorial?
    if only(schema, "anyOf", "type", "unevaluatedProperties", *IGNORE) and "anyOf" in schema:
        log.warning(f"FIXME rough approximation of unevaluatedProperties with anyOf at {spath}")
        props = collectProps(schema, path)
        # add an allOf layer
        schema["allOf"] = [
            {
                "type": copy.deepcopy(schema.get("type", sorted(ALL_TYPES))),
                "anyOf": schema.pop("anyOf")
            },
            {
                "$comment": "unevaluatedProperties handling",
                "type": copy.deepcopy(schema.get("type", sorted(ALL_TYPES))),
                "properties": { p: props[p] for p in sorted(props.keys()) },
                "additionalProperties": schema.pop("unevaluatedProperties")
            }
        ]
        # log.info(f"anyOf result {json.dumps(schema)}")
        return schema

    # - oneOf: handling by propagation is okay as only one is expected to match
    if only(schema, "oneOf", "type", "unevaluatedProperties", *IGNORE) and "oneOf" in schema:
        lof = schema["oneOf"]
        # let us propagate by merging
        ups = schema["unevaluatedProperties"]
        try:
            lofcop = copy.deepcopy(lof)
            # add up to subschemas
            for s in lofcop:
                if isinstance(s, dict) and "unevaluatedProperties" not in s:
                    s["unevaluatedProperties"] = copy.deepcopy(ups)
            # then recurse?
            # FIXME should be just do one level and wait for the conversion recursion instead?
            for i in range(len(lofcop)):
                lofcop[i] = handleUnevaluatedProp(lofcop[i], path + (("allOf", i), ))
            # success!
            del schema["unevaluatedProperties"]
            schema["oneOf"] = lofcop
            return schema
        except Exception as e:
            log.warning(f"anyOf handling for unevaluatedProperties at {spath} failed: {e}")
            # what is safe? additionalProperties? NOPE
            del schema["unevaluatedProperties"]
            return schema

    log.warning(f"no handling of unevaluatedProperties at {spath}")
    del schema["unevaluatedProperties"]
    return schema


# global identifiers
# TODO use a cleaner context for that!
CURRENT_SCHEMA: str|None = None
SCHEMA = None
IDS: dict[str, dict[str, Any]] = {}
RENAMES: dict[str, str] = {}
N_RENAMES: int = 0
EXPLICIT_TYPE: bool = False

# "#foo" -> "#/path/to/foo/id"
ID_TO_PATH: dict[str, str] = {}

def reset():
    """Reset global stuff."""
    global CURRENT_SCHEMA, SCHEMA, IDS, RENAMES, N_RENAMES, ID_TO_PATH
    CURRENT_SCHEMA, SCHEMA = None, None
    IDS, ID_TO_PATH, RENAMES, N_RENAMES = {}, {}, {}, 0


# FIXME this is probably quite insufficient
def resolve_ref(ref: str, schema: JsonSchema|None = None) -> JsonSchema:
    """Return the schema at $ref."""
    # log.debug(f"resolving $ref {ref}")
    if schema is None:
        schema = SCHEMA
    if ref.startswith("#/"):
        path = [ decode_url(s) for s in ref[2:].split("/") ]
        for p in path:
            if isinstance(schema, list):
                schema = schema[int(p)]
            elif isinstance(schema, dict):
                schema = schema[p]
            else:
                raise JSUError(f"$ref {ref} not found")
    else:
        raise JSUError(f"FIXME improve $ref {ref} resolution")
    return schema


def resolve_ref_rec(ref: str, schema: JsonSchema|None = None) -> JsonSchema:
    schema = resolve_ref(ref, schema)
    # direct infinite recursion should be detected elsewhere?
    nsteps = 0
    while only(schema, "$ref", *IGNORE):
        nsteps += 1
        if nsteps >= MAX_RECURSION:
            raise JSUError(f"probable direct infinite recursion on $ref {ref}")
        schema = resolve_ref(ref)
    return schema


def get_new_name() -> str:
    """Get an unused name."""
    global N_RENAMES
    while True:
        name = f"_name_{N_RENAMES}_"
        N_RENAMES += 1
        if name not in IDS:
            return name


_FMT2MODEL = {
    "password": "$STRING",  # OpenAPI
    "date": "$DATE",
    "date-time": "$DATETIME",
    "time": "$TIMETZ",
    "duration": "$DURATION",
    "email": "$EMAIL",
    "idn-email": "$EMAIL",
    "hostname": "$HOST",
    "host-name": "$HOST",  # v3
    "idn-hostname": "$HOST",
    "ipv4": "$IP4",
    "ip-address": "$IP4",  # v3
    "ipv6": "$IP6",
    "uri": "$URI",
    "uri-reference": "$URL_REL",
    "uri-template": "$URI",
    # i18n urls
    "iri": "$URI",
    "iri-reference": "$URL_REL",
    "uuid": "$UUID",
    "json-pointer": "$JSONPT",
    "relative-json-pointer": "$__EXTENSION_REL_JSONPT",
    "regex": "$REGEX",
    # hmmm…
    "color": "$__EXTENSION_COLOR",  # v3
    "phone": "$STRING",
}


def format2model(fmt: str):
    if fmt in _FMT2MODEL:
        return _FMT2MODEL[fmt]
    else:
        log.warning(f"unknow format: {fmt}")
        # return f"$UNKNOWN:{fmt}"
        return ""


def doubt(ok: bool, msg: str, strict: bool):
    if not ok:
        if strict:
            assert False, msg
        else:
            log.warning(msg)


def allOfLayer(schema: dict, operator: str):
    # log.debug(f"ao {operator} in: {schema}")
    schemas = copy.deepcopy(schema[operator])
    del schema[operator]
    # extract ignoreables, keep unevaluatedProperties and unevaluatedItems
    nschema = {}
    for k, v in list(schema.items()):
        if k in IGNORE + ["unevaluatedProperties", "unevaluatedItems"]:
            nschema[k] = v
            del schema[k]
    # forward type just in case for *Of
    if "type" in schema and isinstance(schema["type"], str) and isinstance(schemas, list):
        t = schema["type"]
        for s in schemas:
            if isinstance(s, dict) and "type" not in s:
                s["type"] = t
    nschema["allOf"] = [{operator: schemas}, schema]
    # log.debug(f"ao {operator} out: {nschema}")
    return nschema


# (STRANGE) PATTERNS
# manually simplify some patterns for re2 compatibility
# TODO implement some automatic simplification instead, or find some re optimizer
PATTERN: dict[str, str] = {
    # cspell
    "^(?=[^!*,;{}[\\]~\\n]+$)(?=(.*\\w)).+$": "^[^\\[\\]!*,;{}~\\n]*\\w[^\\[\\]!*,;{}~\\n]*$",
    "^(?=!+[^!*,;{}[\\]~\\n]+$)(?=(.*\\w)).+$": "^!+[^\\[\\]!*,;{}~\\n]*\\w[^\\[\\]!*,;{}~\\n]*$",
    # ui5-manifest
    # (?!\.) "the next char is not a dot" is always true when it is a slash
    "^((\\.(?!\\.)\\/)?\\w+\\/?)+$": "^((\\./)?\\w+/?)+$",
}

def schema2model(
        schema,
        url: str = ".",
        path: SchemaPath = (),
        defs: dict[str, Jsonable]|None = None,
        strict: bool = True,
        fix: bool = True,
        is_root: bool = True,
        resilient: bool = False):
    """Convert a JSON schema to a JSON model assuming a more or less a 2020-12 semantics."""

    global CURRENT_SCHEMA, SCHEMA

    spath: str = jpath(path)
    # log.debug(f"s2m: path={spath} schema={json.dumps(schema)}")

    # 4.3.2 Boolean JSON Schemas
    if isinstance(schema, bool):
        return "$ANY" if schema else "$NONE"
    assert isinstance(schema, dict), f"is an object at [{spath}]"

    if "$schema" in schema:
        sname = schema["$schema"]
        if CURRENT_SCHEMA is not None and CURRENT_SCHEMA != sname:
            log.warning(f"distinct nested $schema: {sname} at [{spath}]")
        CURRENT_SCHEMA = sname

    if SCHEMA is None:
        # COPY because schema may be changed… (hmmm…)
        SCHEMA = copy.deepcopy(schema)

    # handle metadata
    sharp = {}
    for prop in META_KEYS:
        if prop in schema:
            sharp[prop] = schema[prop]

    # handle some $id
    lid = schema["$id"] if "$id" in schema else schema.get("id", None)
    if lid:
        # FIXME uniqueness?
        if re.match("#[^/]*$", lid):
            if lid in ID_TO_PATH:
                log.warning(f"overwriting {lid} at {path}")
            ID_TO_PATH[lid] = "#/" + schemapath_to_urlpath(path)
            ID_TO_PATH[url + lid] = ID_TO_PATH[lid]
        if not is_abs_url(lid):
            lid = None
        # TODO compute current url!
        log.debug(f"$id: {lid} {ID_TO_PATH}")

    #
    # Handle local definitions
    #
    # NOTE JS definitions as str, but references are url encoded with further changes for / and ~
    # we need a clear str-for-str correspondance when translating to a model.
    # beware that some chars may or may not be encoded, eg:
    # { "$defs": { "foo\"bla": true }, "allOf": [ { "$ref": "#foo\"bla", "$ref": "#foo%22bla" } ] }
    #
    dname = "$defs" if "$defs" in schema else "definitions"
    if is_root:
        assert defs is None
        defs = {}
    assert isinstance(defs, dict)

    if is_root and dname in schema:

        # FIXME push?
        IDS[dname] = {}
        _defs = schema[dname]
        assert isinstance(_defs, dict)

        # special root handling
        IDS[dname][""] = "$#"

        # first pass to create needed names for all definitions
        for name, val in _defs.items():
            log.info(f"registering {dname}/{name} at [{spath}] ({is_root})")
            # log.debug(f"- schema: {json.dumps(val)}")
            if name == "" or "/" in name or "%" in name or "~" in name or "\"" in name:
                # if name is ugly, $ref are encoded…
                new_name = get_new_name()
            else:  # keep as is
                new_name = name
            # keep track of renamed definitions
            RENAMES[name] = new_name
            # keep json schema for handling $ref with a local path (eg "#/$defs/foo")
            IDS[dname][name] = val

        # second pass to convert with new names in the context
        for name, val in _defs.items():
            new_name = RENAMES[name]
            # provide a local converted version as well? not enough??
            defs[new_name] = schema2model(val, lid or url, path + ((dname, name),),
                                          defs, strict, fix, False, resilient)
            # result
            # log.debug(f"def {new_name}: {json.dumps(defs[new_name])}")

    # FIXME cleanup OpenAPI extentions "x-*", nullable
    for prop in list(schema.keys()):
        if prop.startswith("x-"):
            log.warning(f"deleting {prop} at [{spath}]")
            del schema[prop]
        if "nullable" in schema:
            nullable = schema["nullable"]
            assert isinstance(nullable, bool)
            if nullable:
                if "type" in schema and isinstance(schema["type"], str):
                    schema["type"] = [schema["type"], "null"]
                log.warning(f"ignoring nullable directive at [{spath}]")
            del schema["nullable"]

    # set type explicitely for typical cases of forgotten types
    # $ref?
    # TODO do not overwrite initial type?
    if fix and ("type" not in schema or
                isinstance(schema["type"], list) and len(schema["type"]) > 5):
        # only(schema, *TYPED_KEYWORDS["object"], *IGNORE):
        if "properties" in schema or "required" in schema or "additionalProperties" in schema:
            schema["type"] = "object"
        # only(schema, *TYPED_KEYWORDS["string"], *IGNORE):
        elif "pattern" in schema or "maxLength" in schema or "minLength" in schema:
            schema["type"] = "string"
        # only(schema, *TYPED_KEYWORDS["array"], *IGNORE):
        elif "items" in schema or "minItems" in schema or "maxItems" in schema:
            schema["type"] = "array"
        # else: schema["type"] = sorted(ALL_TYPES)

    # if resilient and "type" not in schema:
    #     schema["type"] = ["null", "boolean", "number", "string", "array", "object"]
    #     if strict:
    #         schema["type"].append("integer")

    # translate if/then/else to and/xor/not
    # TODO move/replicate in simplify?
    # NOTE this induces some code expansion
    # NOTE generated structures may be simplified later
    if "then" in schema or "else" in schema:
        if "if" not in schema:
            # no if => then/else are ignored (10.2.2)
            # FIXME maybe it is not ignored for unevaluatedPropertieS?
            log.warning(f"ignoring then/else without if at [{spath}]")
            if "else" in schema:
                del schema["else"]
            if "then" in schema:
                del schema["then"]
        else:  # if in schema
            sif = schema["if"]
            del schema["if"]
            # possibly add type to help convertion
            if isinstance(sif, dict) and "type" not in sif:
                for t in TYPED_KEYWORDS:
                    if only(sif, *TYPED_KEYWORDS[t], *IGNORE):
                        sif["type"] = t
                        break
            if isinstance(sif, dict) and "type" in sif and isinstance(sif["type"], str):
                type_sif = sif["type"]
            else:
                type_sif = None
            if "then" in schema:
                sthen = schema["then"]
                del schema["then"]
                if type_sif and isinstance(sthen, dict) and "type" not in sthen:
                    sthen["type"] = type_sif
            else:
                sthen = True
            if "else" in schema:
                selse = schema["else"]
                del schema["else"]
                if type_sif and isinstance(selse, dict) and "type" not in selse:
                    selse["type"] = type_sif
            else:
                selse = True
            # W, if: X, then: Y, else: Z => (W and ((X and Y) x?or (not X and Z))
            # separate meta keywords from significant keywords
            subschema = {}
            for k in list(schema.keys()):
                if k not in IGNORE:
                    subschema[k] = schema[k]
                    del schema[k]
            if "allOf" not in schema:
                schema["allOf"] = []
            schema["allOf"].append(subschema)
            # try to help later handling of unevaluatedProperties
            altern = "oneOf" if "unevaluatedProperties" in schema else "anyOf"
            schema["allOf"].append(
                {
                    altern: [
                        { "allOf": [ sif, sthen ] },
                        { "allOf": [ { "not": copy.deepcopy(sif) }, selse ] }
                    ]
                }
            )
    elif "if" in schema:
        log.warning(f"ignoring lone if at [{spath}]")
        del schema["if"]

    # TODO explore special cases, eg {"not": {"required": ["X", "Y"]}}
    if "not" in schema:
        #
        # { **props, not { **props_not  } -> { **props, oneOf (any, props_not } }
        #
        snot = schema.pop("not")
        # shortcuts
        # if is_any(snot):
        #     return "$NONE"
        # elif is_none(snot):
        #     return "$ANY"
        # generate a "oneOf" to be handled by the next pass
        oneof = [ {}, snot ]
        if "oneOf" not in schema:
            schema["oneOf"] = oneof
        else:
            if "allOf" not in schema:
                schema["allOf"] = []
            schema["allOf"].append({"oneOf": oneof})

        log.debug(f"not: schema={schema}")

    # FIXME adhoc handling for table-schema.json and ADEME and others
    if "type" in schema and schema["type"] == "object" and ("anyOf" in schema or "oneOf" in schema):
        # FIXME this is some reimplementation of mergeProperty?
        log.info(f"distributing object on anyOf/oneOf at [{spath}]")
        # special case for Ademe
        if "anyOf" in schema:
            assert "oneOf" not in schema
            lof = schema["anyOf"]
        elif "oneOf" in schema:
            assert "anyOf" not in schema
            lof = schema["oneOf"]
        else:
            assert False  # dead code
        # transfer type in list
        del schema["type"]
        for s in lof:
            assert isinstance(s, dict)
            s["type"] = "object"
        if "required" in schema:
            required = schema["required"]
            del schema["required"]
            for s in lof:
                if "required" in s:
                    s["required"].extend(required)
                else:
                    s["required"] = required
        if "properties" in schema:
            props = schema["properties"]
            del schema["properties"]
            for s in lof:
                if "properties" not in s:
                    s["properties"] = copy.deepcopy(props)
                else:
                    eprops = s["properties"]
                    assert isinstance(eprops, dict)
                    for p, v in props.items():
                        if p not in eprops:
                            eprops[p] = v
                        elif eprops[p] == v:
                            pass
                        else:
                            eprops[p] = {"allOf": [ eprops[p], v]}
        if "additionalProperties" in schema:
            addprop = schema["additionalProperties"]
            del schema["additionalProperties"]
            for s in lof:
                # cold overwrite, should warn
                s["additionalProperties"] = addprop
        if "patternProperties" in schema:
            pp = schema["patternProperties"]
            del schema["patternProperties"]
            for s in lof:
                # FIXME cold overwrite, should warn
                s["patternProperties"] = pp
        # NOTE unevaluatedProperties is not handled here

    # if "type" in schema and ("allOf" in schema or "anyOf" in schema or "oneOf" in schema or
    #                          "enum" in schema or "$ref" in schema):
    #     log.warning("removing type from constructed schema?")
    #     del schema["type"]

    # split m*Items/m*Contains before model conversion
    if (("minItems" in schema or "maxItems" in schema) and
            ("minContains" in schema or "maxContains" in schema)):
        # split
        arrs, cons = {"type": "array"}, {"type": "array"}
        for p, v in list(schema.items()):
            if p in ("minContains", "maxContains", "contains"):
                cons[p] = schema.pop(p)
            elif p in ("minItems", "maxItems", "items", "prefixItems",
                       "uniqueItems", "additionalItems", "unevaluatedItems"):
                arrs[p] = schema.pop(p)
        # combine this into schema
        if "type" in schema:
            ts = schema["type"]
            if ts == "array":
                if "allOf" in schema:
                    schema["allOf"] += [ arrs, cons ]
                else:
                    schema["allOf"] = [ arrs, cons ]
                del schema["type"]  # not needed
            elif isinstance(ts, list):
                if "array" not in ts:
                    # we just removed props incompatible with the type
                    pass
                else:
                    assert False, "FIXME not implemented yet"
            else:
                # we just removed props incompatible with the type
                pass
        else:
            if "anyOf" not in schema:
                schema["anyOf"] = [
                    { "type": ["null", "integer", "number", "string", "object"] },
                    { "allOf": [ arrs, cons ] }
                ]
            else:
                assert False, "FIXME not implemented yet"

    # remove unevaluatedProperties here, or it might be done in the struct recursion
    # FIXME $dynamicRef?
    if ("unevaluatedProperties" in schema and
            has_count(schema, "allOf", "anyOf", "oneOf") <= 1):
        # log.debug(f"UP in: {json.dumps(schema)}")
        schema = handleUnevaluatedProp(schema, path)
        # log.debug(f"UP out: {json.dumps(schema)}")

    # change <= 8 syntax to >= 9 to streamline translations
    # up to 7:
    # - items: schema = array of schema
    #   - additionalItems = MUST BE IGNORED
    # - items: list[schema] = tuple of schemas
    #   - additionalItems: schema = remainder
    # from 8:
    # - prefixItems: array[schema] = tuple
    # - items: schema = remainder
    # - unevaluatedItems: schema = try again if it fails
    if "additionalItems" in schema:
        assert "prefixItems" not in schema  # <= 8 vs > 8
        if "items" in schema:
            items = schema["items"]
            if isinstance(items, list):
                schema["prefixItems"] = items
                schema["items"] = schema["additionalItems"]
            else:
                # TODO add to simplify
                log.warning("ignoring additionalItems because items is a schema")
                assert isinstance(items, (bool, dict))
        else:
            log.warning("ignoring additionalItems with empty items")
            # draft2019-09 9.3.1.2 §3
        del schema["additionalItems"]
    elif "items" in schema and isinstance(schema["items"], list):
        assert "prefixItems" not in schema
        schema["prefixItems"] = schema["items"]
        del schema["items"]

    if ("unevaluatedItems" in schema and
            has_count(schema, "allOf", "anyOf", "oneOf") <= 1):
        schema = handleUnevaluatedItems(schema, path)
        log.debug(f"UI out: {json.dumps(schema)}")

    # structures
    if "oneOf" in schema:
        choices = schema["oneOf"]
        assert isinstance(choices, list), f"oneOf list at [{spath}]"
        if only(schema, "oneOf", *IGNORE):
            model = {
                "^": [
                    schema2model(s, lid or url, path + (("oneOf", i), ),
                                 defs, strict, fix, False, resilient)
                         for i, s in enumerate(choices)
                ]
            }
            # cleanup
            match len(model["^"]):
                case 0:
                    model = "$NONE"
                case 1:
                    model = model["^"][0]
                case _:
                    pass
            return buildModel(model, {}, defs, sharp, is_root)
        else:  # try building an "allOf" layer
            log.info(f"keyword oneOf intermixed with other keywords at [{spath}]")
            ao = allOfLayer(schema, "oneOf")
            model = schema2model(ao, lid or url, path + ("oneOf",),
                                 defs, strict, fix, False, resilient)
            return buildModel(model, {}, defs, sharp, is_root)
    elif "anyOf" in schema:
        choices = schema["anyOf"]
        assert isinstance(choices, (list, tuple)), f"anyOf list at [{spath}]"
        if only(schema, "anyOf", *IGNORE):
            model = {
                "|": [
                    schema2model(s, lid or url, path + (("anyOf", i), ),
                                 defs, strict, fix, False, resilient)
                        for i, s in enumerate(choices)
                ]
            }
            # some cleanup
            model["|"] = list(filter(lambda m: m != "$NONE", model["|"]))
            match len(model["|"]):
                case 0:
                    model = "$NONE"
                case 1:
                    model = model["|"][0]
                case _:
                    pass
            return buildModel(model, {}, defs, sharp, is_root)
        else:
            log.info(f"keyword anyOf intermixed with other keywords at [{spath}]")
            ao = allOfLayer(schema, "anyOf")
            model = schema2model(ao, lid or url, path + ("anyOf",),
                                 defs, strict, fix, False, resilient)
            return buildModel(model, {}, defs, sharp, is_root)
    elif "allOf" in schema:
        # NOTE types should be compatible to avoid an empty match
        choices = schema["allOf"]
        assert isinstance(choices, (list, tuple)), f"allOf list at [{spath}]"
        if only(schema, "allOf", *IGNORE):
            model = {
                "&": [
                    schema2model(s, lid or url, path + (("allOf", i), ),
                                 defs, strict, fix, False, resilient)
                        for i, s in enumerate(choices)
                ]
            }
            model["&"] = list(filter(lambda m: m != "$ANY", model["&"]))
            match len(model["&"]):
                case 0:
                    model = "$ANY"
                case 1:
                    model = model["&"][0]
                case _:
                    pass
            return buildModel(model, {}, defs, sharp, is_root)
        else:  # build another allOf layer
            log.info(f"keyword allOf intermixed with other keywords at [{spath}]")
            ao = allOfLayer(schema, "allOf")
            model = schema2model(ao, lid or url, path + ("allOf", ),
                                 defs, strict, fix, False, resilient)
            return buildModel(model, {}, defs, sharp, is_root)
    elif "not" in schema:
        val = schema["not"]
        if isinstance(val, bool):
            if val:  # not true shortcut
                return buildModel("$NONE", {}, defs, sharp, is_root)
            else:  # ignore not false and proceed
                del schema["not"]
        elif only(schema, "not", *IGNORE):
            if len(val) == 0:
                model = "$NONE"
            else:
                model = {
                    "^": [
                        "$ANY",
                        schema2model(val, lid or url, path + ("not", ),
                                     defs, strict, fix, False, resilient)
                    ]
                }
            return buildModel(model, {}, defs, sharp, is_root)
        else:  # add a allOf layer
            log.info(f"keyword not intermixed with other keywords at [{spath}]")
            ao = allOfLayer(schema, "not")
            model = schema2model(ao, lid or url, path + ("not", ),
                                 defs, strict, fix, False, resilient)
            return buildModel(model, {}, defs, sharp, is_root)

    # handle simpler schemas
    # TODO "ref" for older versions?
    # TODO ref combined with unevaluatedProperties
    if "$ref" in schema:
        if only(schema, "$ref", *IGNORE):
            ref = schema["$ref"]
            assert isinstance(ref, str) and len(ref) > 0
            log.debug(f"$ref: {ref}")
            if ref in ("#/", "#"):
                return buildModel("$#", {}, defs, sharp, is_root)

            # found a reference to an $id
            if ref in ID_TO_PATH:
                ref = ID_TO_PATH[ref]

            name = None
            if ref.startswith("#/$defs/") and only(schema, "$ref", *IGNORE):
                # keep a reference if simple
                name = ref[8:]
            elif ref.startswith("#/definitions/") and only(schema, "$ref", *IGNORE):
                name = ref[14:]

            # shortcut for simple names which match an existing definition
            if name is not None and "/" not in name:
                uname = decode_url(name)
                if uname not in RENAMES:
                    log.warning(f"reference to {name} seems hidden")
                else:
                    uname = RENAMES[uname]
                return buildModel("$" + uname, {}, defs, sharp, is_root)

            # else we have to navigate…
            # FIXME should be useless? should have been simplified?
            if ref.startswith("#/"):
                names = ref[2:].split("/")
                # standard /$def/foo
                if names and names[0] in ("$defs", "definitions"):
                    val = IDS
                    for name in names:
                        uname = decode_url(name)
                        assert uname in val, \
                            f"following path in {ref}: missing {name} ({IDS}) at [{spath}]"
                        val = val[uname]
                else:  # handle arbitrary path
                    val = SCHEMA
                    for name in names:
                        uname = decode_url(name)
                        if isinstance(val, dict):
                            assert uname in val, \
                                f"following path in {ref}: expecting property {name} at [{spath}]"
                            val = val[uname]
                        elif isinstance(val, list):
                            assert re.match(r"\d+$", uname), \
                                "following path in {ref}: no array index for {name} at [{spath}]"
                            val = val[int(uname)]
                model = schema2model(val, lid or url, path + ("$ref", ),
                                     defs, strict, fix, False, resilient)
                return buildModel(model, {}, defs, sharp, is_root)
            else:
                assert False, f"$ref handling not implemented: {ref}"
        else:
            log.info(f"keyword $ref intermixed with other keywords at [{spath}]")
            ao = allOfLayer(schema, "$ref")
            model = schema2model(ao, lid or url, path, defs, strict, fix, False, resilient)
            return buildModel(model, {}, defs, sharp, is_root)

    if "type" in schema:
        ts = schema["type"]
        if isinstance(ts, (list, tuple)):

            # recognize $ANY
            all_types = set(ts) == ALL_TYPES
            if only(schema, "type", *IGNORE) and all_types:
                return buildModel("$ANY", {}, defs, sharp, is_root)

            # else split schema per type
            schemas = split_schema(schema)
            # log.warning(f"schemas = {schemas}")
            del schemas[""]  # remove ignored stuff
            model = {
                "|": [
                    schema2model(v, lid or url, path + (("|", i), ),
                                 defs, strict, fix, False, resilient)
                        for i, v in enumerate(schemas.values())
                ]
            }
            # minimal cleanup
            model["|"] = list(filter(lambda m: m != "$NONE", model["|"]))
            match len(model["|"]):
                case 0:
                    model = "$NONE"
                case 1:
                    model = model["|"][0]
                case _:
                    pass
            return buildModel(model, {}, defs, sharp, is_root)
        elif ts == "string" and "const" in schema:
            doubt(only(schema, "type", "const", *IGNORE), f"string const at [{spath}]", strict)
            const = schema["const"]
            return buildModel(f"_{const}", {}, defs, sharp, is_root)
        elif ts == "string":
            doubt(only(schema, "enum", "type", "format", "pattern", "minLength", "maxLength",
                      "contentMediaType", "contentEncoding", *IGNORE),
                  f"string at [{spath}]", strict)
            model = "$STRING" if EXPLICIT_TYPE else ""
            if "format" in schema:
                fmt = schema["format"]
                if fmt is not None:
                    model = format2model(fmt)
                else:
                    log.warning(f"ignoring null format at [{spath}]")
            constraints = {}
            if "enum" in schema:
                ve = schema["enum"]
                assert isinstance(ve, list), path
                # TODO check stat *all* items are strings
                if len(ve) == 1:
                    assert isinstance(ve[0], str), path
                    model = esc(ve[0])
                else:
                    model = {"|": [esc(v) for v in ve]}
            if "pattern" in schema:
                pattern = schema["pattern"]
                pattern = PATTERN.get(pattern, pattern)  # simplify in some cases
                assert isinstance(pattern, str), f"string pattern at [{spath}]"
                assert model in ("", "$STRING"), f"string pattern for string at [{spath}]"
                if fix:  # common errors, regex mangling
                    # [x|X] -> [xX]
                    pat, i, bracket = "", 0, False
                    while i < len(pattern):
                        char = pattern[i]
                        if bracket and char == "]":
                            bracket = False
                            pat += "]"
                        elif not bracket and char == "[":
                            bracket = True
                            if pattern[i + 1] == "]":
                                pat += "[]"
                                i += 1
                            else:
                                x = pattern[i + 1] if i + 1 < len(pattern) else ""
                                p = pattern[i + 2] if i + 2 < len(pattern) else ""
                                X = pattern[i + 3] if i + 3 < len(pattern) else ""
                                C = pattern[i + 4] if i + 4 < len(pattern) else ""
                                if x.isalpha() and X.isalpha() and x != X and \
                                        x.lower() == X.lower() and C == "]":
                                    log.warning(f"fixing pattern {pattern[i:i + 5]}")
                                    pat += f"[{x}{X}]"
                                    bracket = False
                                    i += 4
                                else:
                                    pat += "["
                        elif char == "\\":
                            pat += pattern[i:i + 2]
                            i += 1
                        else:
                            pat += char
                        i += 1
                    pattern = pat
                    # FIXME should consider unicode and [.-.] which contains letters?
                    # [aA]... -> /a/i (maybe)
                    pat, i, bracket = "", 0, False
                    while i < len(pattern):
                        char = pattern[i]
                        if bracket and char == "]":
                            bracket = False
                            pat += "]"
                        elif not bracket and char == "[":
                            bracket = True
                            if pattern[i + 1] == "]":
                                pat += "[]"
                                i += 1
                            elif pattern[i:].startswith("[AaUu]"):  # TODO generalize
                                pat += "[au"
                                i += 4
                            else:  # [xX]
                                x = pattern[i + 1] if i + 1 < len(pattern) else ""
                                X = pattern[i + 2] if i + 2 < len(pattern) else ""
                                C = pattern[i + 3] if i + 3 < len(pattern) else ""
                                if x.isalpha() and X.isalpha() and x != X and \
                                        x.lower() == X.lower() and C == "]":
                                    pat += x.lower()
                                    bracket = False
                                    i += 3
                                else:
                                    pat += "["
                        elif char == "\\":
                            pat += pattern[i:i + 2]
                            i += 1
                        else:
                            if char.isalpha():  # lone letter
                                pat = None
                                break
                            pat += char
                        i += 1
                    if pat is not None and pattern != pat:
                        opts = "i"
                        pattern = pat
                    else:
                        opts = ""
                    # remove useless parentheses, add missing "^a|b$" -> "^(a|b)$"
                    # needs to take care of [], (|), (?...), (...)* \\
                    i, bracket, stack, candidates, keep = 0, False, [], [], set()
                    missing_par = False
                    while i < len(pattern):
                        # current and next characters
                        cp = pattern[i - 1] if i >= 1 else ""
                        ci = pattern[i]
                        cn = pattern[i + 1] if i + 1 < len(pattern) else ""
                        # parser state
                        if bracket and ci == "]":
                            bracket = False
                        elif not bracket and ci == "[":
                            bracket = True
                            if cn == "]":  # skip []...]
                                i += 1
                        elif ci == "\\":  # escape
                            i += 1
                        elif not bracket and ci == "(":
                            candidates.append(i)
                            stack.append(i)
                            if cn == "?":  # (?...
                                keep.add(i)
                        elif not bracket and ci == ")":
                            candidates.append(i)
                            iopen = stack.pop()
                            if cn in "?*+{":  # ) followed by a repeat
                                keep.add(i)
                                keep.add(iopen)
                            if iopen in keep:  # keep ) if corresponding ( is kept
                                keep.add(i)
                        elif not bracket and ci == "|":
                            if stack:
                                keep.add(stack[-1])
                            elif cp != "$" and cn != "^" and \
                                    pattern[0] == "^" and pattern[-1] == "$":
                                # probable… should improve the decision
                                missing_par = True
                        i += 1
                    for i in reversed(candidates):
                        if i not in keep:
                            pattern = pattern[:i] + pattern[i + 1:]
                    if missing_par:
                        # probably missing ()
                        log.warning(f"anchored pattern with alt: {pattern}")
                        if pattern[0] == "^":
                            pattern = f"^({pattern[1:]}"
                        else:
                            pattern = "(" + pattern
                        if pattern[-1] == "$":
                            pattern = f"{pattern[:-1]})$"
                        else:
                            pattern = ")"
                else:
                    opts = ""
                model = f"/{pattern}/{opts}"
            if "minLength" in schema and "maxLength" in schema and \
                    schema["minLength"] == schema["maxLength"]:
                ival = schema["minLength"]
                if isinstance(ival, float):
                    assert ival == int(ival), f"int length spec at [{spath}]"
                    ival = int(ival)
                assert type(ival) is int and ival >= 0, f"pos int length at [{spath}]"
                constraints["="] = ival
            else:
                if "minLength" in schema:
                    minlen = schema["minLength"]
                    if isinstance(minlen, float):
                        assert minlen == int(minlen), f"int min length spec at [{spath}]"
                        minlen = int(minlen)
                    assert type(minlen) is int and minlen >= 0, f"pos int min length at [{spath}]"
                    if minlen > 0:
                        constraints[">="] = minlen
                    # else ignore
                if "maxLength" in schema:
                    maxlen = schema["maxLength"]
                    if isinstance(maxlen, float):
                        assert maxlen == int(maxlen), f"int max length spec at [{spath}]"
                        maxlen = int(maxlen)
                    assert type(maxlen) is int and maxlen >= 0, f"int max length at [{spath}]"
                    if maxlen > 0:
                        constraints["<="] = maxlen
                    else:
                        constraints["="] = maxlen
            # if "contentMediaType" in schema:  # TODO detect $JSON
            #     val = schema["contentMediaType"]
            #     assert isinstance(val, str), path
            #     constraints["mime"] = val
            # if "contentEncoding" in schema:
            #     val = schema["contentEncoding"]
            #     assert isinstance(val, str), path
            #     constraints["encoding"] = val
            return buildModel(model, constraints, defs, sharp, is_root)
        elif ts == "number" and "const" in schema:
            fval = schema["const"]
            if isinstance(fval, (int, float)):
                model = f"={float(fval)}"
            else:
                model = "$NONE"
            return buildModel(model, {}, defs, sharp, is_root)
        elif ts == "number" and "enum" in schema:
            enums = schema["enum"]
            assert isinstance(enums, list)
            enums = list(filter(lambda f: isinstance(f, (int, float)), enums))
            # TODO filter with numerical constraints if any
            models = sorted({ f"={float(f)}" for f in enums })
            match len(models):
                case 0:
                    model = "$NONE"
                case 1:
                    model = models[0]
                case _:
                    model = {"|": models}
            return buildModel(model, {}, defs, sharp, is_root)
        elif ts == "number":
            doubt(only(schema, "type", "format", "multipleOf", "minimum", "maximum",
                       "exclusiveMinimum", "exclusiveMaximum", *IGNORE),
                  f"number properties at [{spath}]", strict)
            model = "$NUMBER" if EXPLICIT_TYPE else -1.0
            if "format" in schema:
                fmt = schema["format"]
                assert fmt in ("double", "float"), f"bad format {fmt} at [{spath}]"
                if fmt == "double":
                    model = "$DOUBLE"
                elif fmt == "float":
                    model = "$FLOAT"
                else:
                    assert False, f"unexpected number format {fmt} at [{spath}]"
            constraints = numberConstraints(schema)
            return buildModel(model, constraints, defs, sharp, is_root)
        elif ts == "integer" and "const" in schema:
            ival = schema["const"]
            if isinstance(ival, (int, float)) and ival == int(ival):
                model = f"={int(ival)}"
            else:
                model = "$NONE"
            return buildModel(model, {}, defs, sharp, is_root)
        elif ts == "integer" and "enum" in schema:
            enums = schema["enum"]
            assert isinstance(enums, list)
            # keep (loose) ints
            ivals = list(filter(lambda i: isinstance(i, (int, float)) and i == int(i), enums))
            # cast to int
            ivals = [ int(i) for i in ivals ]
            # additional filtering
            if "minimum" in schema:
                mini = schema["minimum"]
                assert isinstance(mini, (int, float))
                ivals = list(filter(lambda i: i >= mini, ivals))
            if "exclusiveMinimum" in schema:
                mini = schema["exclusiveMinimum"]
                assert isinstance(mini, (int, float))
                ivals = list(filter(lambda i: i > mini, ivals))
            if "maximum" in schema:
                maxi = schema["maximum"]
                assert isinstance(maxi, (int, float))
                ivals = list(filter(lambda i: i <= maxi, ivals))
            if "exclusiveMaximum" in schema:
                maxi = schema["exclusiveMaximum"]
                assert isinstance(maxi, (int, float))
                ivals = list(filter(lambda i: i < maxi, ivals))
            if "multipleOf" in schema:
                mo = schema["multipleOf"]
                assert isinstance(mo, (int, float))
                # FIXME numerically unsound
                ivals = list(filter(lambda i: i % mo == 0, ivals))
            # generate model
            models = sorted({ f"={i}" for i in ivals })
            match len(ivals):
                case 0:
                    model = "$NONE"
                case 1:
                    model = models[0]
                case _:
                    model = {"|": models}
            return buildModel(model, {}, defs, sharp, is_root)
        elif ts == "integer":
            doubt(only(schema, "type", "format", "multipleOf", "minimum", "maximum",
                       "exclusiveMinimum", "exclusiveMaximum", *IGNORE),
                  f"integer properties at [{spath}]", strict)
            model = "$INTEGER" if EXPLICIT_TYPE else -1
            # OpenAPI
            if "format" in schema:
                fmt = schema["format"]
                log.warning(f"ignoring format {fmt} at [{spath}]")
                assert fmt in ("int32", "int64"), f"bad format {fmt} at [{spath}]"
                if fmt == "int32":
                    model = "$I32"
                elif fmt == "int64":
                    model = "$I64"
                else:
                    assert False, f"unexpected integer format: {fmt} at [{spath}]"
            constraints = numberConstraints(schema)
            # log.warning(f"constraints = {constraints}")
            return buildModel(model, constraints, defs, sharp, is_root)
        elif ts == "boolean":
            if "required" in schema:
                log.warning(f"'required' ignored for boolean at [{spath}]")
            doubt(only(schema, "type", "required", *IGNORE),
                  f"boolean properties at [{spath}]", strict)
            model = "$BOOL" if EXPLICIT_TYPE else True
            return buildModel(model, {}, defs, sharp, is_root)
        elif ts == "null":
            model = "$NULL" if EXPLICIT_TYPE else None
            doubt(only(schema, "type", *IGNORE), f"null with props at [{spath}]", strict)
            return buildModel(model, {}, defs, sharp, is_root)

        elif ts == "array":
            if fix:
                # common misplacements
                if not strict and "items" in schema and isinstance(schema["items"], dict):
                    subschema = schema["items"]
                    for kw in ("uniqueItems", "minItems", "maxItems"):
                        # possible move misplaced keyword
                        if kw not in schema and kw in subschema and "type" in subschema and \
                                isinstance(subschema["type"], str) and subschema["type"] != "array":
                            log.warning(f"moving misplaced {kw} at [{spath}.items]")
                            schema[kw] = subschema[kw]
                            del subschema[kw]
                # common misnamings
                rename = { "minLength": "minItems", "maxLength": "maxItems" }
                for kw, nkw in rename.items():
                    if kw in schema:
                        if nkw not in schema:
                            log.warning(f"renaming {kw} to {nkw} at [{spath}]")
                            schema[nkw] = schema[kw]
                        else:
                            log.warning(f"removing useless {kw} at [{spath}]")
                        del schema[kw]

            # sanity check
            doubt(only(schema, "type", "prefixItems", "items", "additionalItems",
                       "contains", "minContains", "maxContains", "unexpectedItems",
                       "minItems", "maxItems", "uniqueItems", *IGNORE),
                  f"array properties at [{spath}]", strict)

            # build model
            constraints = {}
            if "minItems" in schema and "maxItems" in schema and \
                    schema["minItems"] == schema["maxItems"]:
                ival = schema["minItems"]
                if type(ival) is float:
                    assert ival == int(ival), "int array length spec at [{spath}]"
                    ival = int(ival)
                assert isinstance(ival, int)
                if ival > 0:
                    constraints["="] = ival
                elif ival == 0:
                    return buildModel([], {}, defs, sharp, is_root)
                else:
                    return buildModel("$NONE", {}, defs, sharp, is_root)
            else:
                if "minItems" in schema:
                    mini = schema["minItems"]
                    if type(mini) is float:
                        assert mini == int(mini), "int array length spec at [{spath}]"
                        mini = int(mini)
                    assert type(mini) is int, f"int min items at [{spath}]"
                    assert mini >= 0, "positive min items as [{spath}]"
                    if mini > 0:
                        constraints[">="] = mini
                    # otherwise nothing to check
                if "maxItems" in schema:
                    maxi = schema["maxItems"]
                    if type(maxi) is float:
                        assert maxi == int(maxi), "int array length spec at [{spath}]"
                        maxi = int(maxi)
                    assert type(maxi) is int, f"int max items at [{spath}]"
                    assert maxi >= 0, "positive max items as [{spath}]"
                    if maxi == 0:
                        constraints["="] = maxi
                        if ">=" in constraints:
                            del constraints[">="]
                    else:
                        constraints["<="] = maxi
            if "uniqueItems" in schema:
                unique = schema["uniqueItems"]
                assert isinstance(unique, bool), f"boolean unique at [{spath}]"
                if unique:
                    constraints["!"] = True

            if "prefixItems" in schema:
                doubt(only(schema, "type", "prefixItems", "items", "minItems", "maxItems",
                           "uniqueItems", *IGNORE),
                      f"array props with prefixItems at [{spath}]", strict)
                # var-tuple
                vpi = schema["prefixItems"]
                assert isinstance(vpi, list), f"list prefixItems at [{spath}]"
                model = [
                    schema2model(s, lid or url, path + (("prefixItems", i), ),
                                 defs, strict, fix, False, resilient)
                        for i, s in enumerate(vpi)
                ]
                if "items" in schema:
                    # prefixItems + items means extensions
                    if isinstance(schema["items"], bool):
                        if schema["items"]:
                            if ">=" not in constraints:
                                constraints[">="] = 0
                            model.append("$ANY")
                        else:  # no extensions allowed
                            if ">=" not in schema:
                                constraints[">="] = 0
                            if "<=" not in schema or constraints["<="] > len(model):
                                constraints["<="] = len(model)
                            return buildModel(model, constraints, defs, sharp, is_root)
                    # items is a schema
                    if ">=" not in constraints:
                        constraints[">="] = 0
                    model.append(schema2model(schema["items"], lid or url, path + ("items", ),
                                              defs, strict, fix, False, resilient))
                    return buildModel(model, constraints, defs, sharp, is_root)
                else:
                    if ">=" not in constraints:
                        constraints[">="] = 0
                    model.append("$ANY")
                    return buildModel(model, constraints, defs, sharp, is_root)
            elif "items" in schema:
                # items without prefixItems
                # TODO try merging with contains next?
                doubt(only(schema, "type", "items", "minItems", "maxItems", "uniqueItems",
                           "contains", *IGNORE), f"array props with items at [{spath}]", strict)
                model = [
                    schema2model(schema["items"], lid or url, path + ("items", ),
                                 defs, strict, fix, False, resilient)
                ]
                if "contains" in schema:
                    model = {
                        "@": model,
                        ".in": schema2model(
                            schema["contains"], lid or url, path + ("contains", ),
                            defs, strict, fix, False, resilient
                        )
                    }
                return buildModel(model, constraints, defs, sharp, is_root)
            elif "contains" in schema:
                assert only(schema, "type", "contains", "minContains", "maxContains",
                            "uniqueItems", *IGNORE), f"array props for containts[{spath}]"
                # NOTE contains is not really supported in jm v2, or rather as an extension
                model = {
                    "@": ["$ANY"],
                    ".in": schema2model(schema["contains"], lid or url, path + ("contains", ),
                                        defs, strict, fix, False, resilient)
                }
                # the semantics is quite special
                if "minContains" in schema:
                    mini = schema["minContains"]
                    assert type(mini) is int, f"int min contains at [{spath}]"
                    model[">="] = mini
                elif "maxContains" in schema:
                    # ensure that there is at least one
                    model[">="] = 1
                # else neither minContains nor maxContains
                if "maxContains" in schema:
                    maxi = schema["maxContains"]
                    assert type(maxi) is int, f"int max contains at [{spath}]"
                    # NOTE 0 may be used to for "not"
                    model["<="] = maxi
                # post cleanup
                if "<=" in model and ">=" in model:
                    maxi, mini = model["<="], model[">="]
                    if maxi < mini:
                        model = "$NONE"
                    elif maxi == mini:
                        del model["<="]
                        del model[">="]
                        model["="] = mini
                return buildModel(model, constraints, defs, sharp, is_root)
            else:
                return buildModel(["$ANY"], constraints, defs, sharp, is_root)

        elif ts == "object":

            # ignore OpenAPI extension
            if "discriminator" in schema:
                log.warning(f"ignoring discriminator at [{spath}]")
                del schema["discriminator"]

            if fix and not strict and "properties" in schema and \
                    isinstance(schema["properties"], dict):
                # common misplacements, but not on a meta-schema!
                properties = schema["properties"]
                if not is_probable_meta_schema(properties):
                    for kw in ["additionalProperties", "unevaluatedProperties",
                               "minProperties", "maxProperties"]:
                        if kw in properties and kw not in schema:
                            log.warning(f"moving misplaced {kw} at [{spath}.properties]")
                            schema[kw] = properties[kw]
                            del properties[kw]

            # sanity check
            doubt(only(schema, "type", "properties", "additionalProperties", "required",
                       "minProperties", "maxProperties", "patternProperties", "propertyNames",
                       "unevaluatedProperties", *IGNORE),
                  f"object properties at [{spath}]", strict)

            # build model
            constraints = {}
            model = {}
            ands = []

            if "minProperties" in schema and "maxProperties" in schema and \
                    schema["minProperties"] == schema["maxProperties"]:
                ival = schema["maxProperties"]
                assert isinstance(ival, int), f"int # props at [{spath}] ({tname(ival)})"
            else:
                if "minProperties" in schema:
                    mini = schema["minProperties"]
                    if type(mini) is float:
                        assert mini == int(mini), f"int prop length at [{spath}]"
                        mini = int(mini)
                    assert type(mini) is int, f"int min props at [{spath}] ({tname(mini)})"
                    if mini > 0:
                        constraints[">="] = mini
                    # else ignore
                if "maxProperties" in schema:
                    maxi = schema["maxProperties"]
                    if type(maxi) is float:
                        assert maxi == int(maxi), f"int prop length at [{spath}]"
                        maxi = int(maxi)
                    assert type(maxi) is int, f"int max props at [{spath}] ({tname(maxi)})"
                    if maxi > 0:
                        constraints["<="] = maxi
                    else:  # maxi == 0
                        constraints["="] = maxi
                        if ">=" in constraints:
                            del constraints[">="]

            # just remove empty patternProperties
            if "patternProperties" in schema and not schema["patternProperties"]:
                del schema["patternProperties"]

            # pre-compiled patterns, to be combined later with properties and additionalProperties
            pattern_props = {}

            if "patternProperties" in schema:

                # schema pattern:
                # S = { props: { x: X }, patprops: { p: P, … }, aprops: A }
                #
                # explicit multipass model:
                # m(S) = { &: [ { x: m(X), /p/: any, "": A }, { /p/: m(P), "": any }, … ] }
                #
                # the point is to check aprops only if props and patterns did not match
                # and to cumulate patterns

                pats = schema["patternProperties"]
                assert isinstance(pats, dict), f"dict pattern props at [{spath}]"

                pattern_props = {
                    f"/{pp}/": schema2model(ps, lid or url, path + (("patternProperties", pp), ),
                                            defs, strict, fix, False, resilient)
                        for pp, ps in pats.items()
                }

                assert len(pattern_props) == len(pats)

            # default property name filter is any string
            pnames = ""

            if "propertyNames" in schema:
                pn = schema["propertyNames"]

                if isinstance(pn, bool):
                    if pn:
                        pn = {"type": "string"}
                    else:  # not feasible
                        pn = {"type": []}
                assert isinstance(pn, dict)

                # TODO for other cases, we could create a new reference
                if not only(pn, "pattern", "type", "format", "minLength", "maxLength",
                        "const", "enum", *IGNORE):
                    log.warning(f"props for prop names at [{spath}]")

                # if given a type, it must be string
                if "type" in pn:
                    if pn["type"] == []:
                        pnames = "$NONE"
                    else:
                        assert pn["type"] == "string", \
                            f"unexpected prop name type {pn['type']} at [{spath}]"
                else:
                    pnames = ""

                if only(pn, "type", *IGNORE):
                    pass
                elif only(pn, "const", "type", *IGNORE) and "const" in pn:
                    cst = pn["const"]
                    if isinstance(cst, str):
                        pnames = f"?{cst}"
                    else:  # resilient
                        pnames = "$NONE"
                elif only(pn, "enum", "type", *IGNORE) and "enum" in pn:
                    enums = list(filter(lambda s: isinstance(s, str), pn["enum"]))
                    if enums:
                        pnames = f"/^({'|'.join(re.escape(s) for s in enums)})$/"
                    else:  # empty list
                        pn = "$NONE"
                elif only(pn, "pattern", "type", *IGNORE) and "pattern" in pn:
                    pat = pn["pattern"]
                    assert isinstance(pat, str), f"pattern is string at [{spath}]"
                    pnames = f"/{pat}/"
                elif only(pn, "format", "type", *IGNORE) and "format" in pn:
                    fmt = pn["format"]
                    assert isinstance(fmt, str)  # pyright
                    pnames = format2model(fmt)
                else:  # general case with a reference
                    fname: str
                    count = 0
                    while (fname := f"_pname_{count}_") in defs:
                        count += 1
                    defs[fname] = schema2model(pn, lid or url, path + ("propertyNames",),
                                               defs, strict, fix, False, resilient)
                    pnames = "$" + fname

            # build expected properties
            if "properties" in schema:
                props = schema["properties"]
                required = schema.get("required", [])
                assert isinstance(props, dict), f"dict properties [{spath}]"
                for k, v in props.items():
                    if k in required:
                        model[f"_{k}"] = \
                            schema2model(v, lid or url, path + (("properties", f"_{k}"), ),
                                         defs, strict, fix, False, resilient)
                    else:
                        model[f"?{k}"] = \
                            schema2model(v, lid or url, path + (("properties", f"?{k}"), ),
                                         defs, strict, fix, False, resilient)
            elif "required" in schema:
                # required without properties
                doubt(only(schema, "type", "required", "maxProperties", "minProperties",
                           "patternProperties", *IGNORE), f"object props at [{spath}]", strict)
                required = schema["required"]
                assert isinstance(required, list) and all(isinstance(s, str) for s in required), \
                    f"well-formed required: {required}"
                model[""] = "$ANY"
                model.update({ f"_{k}": "$ANY" for k in required })
                # what about other props?

            # append misc props
            if "additionalProperties" in schema:
                ap = schema["additionalProperties"]
                if isinstance(ap, bool):
                    if ap:
                        model[""] = "$ANY"
                    # else nothing else is allowed
                    # model[""] = "$NONE"
                elif isinstance(ap, dict):
                    model[""] = schema2model(ap, lid or url, path + ("additionalProperties", ),
                                             defs, strict, fix, False, resilient)
                else:
                    assert False, f"not implemented yet at [{spath}]"
            elif "" not in model:  # JS default is open
                model[""] = "$ANY"

            # combine pattern props and prop names to mimic the expected semantics, at a cost…
            if pattern_props or pnames not in ("", "$ANY", "$STRING"):
                ands = []

                for pp in sorted(pattern_props.keys()):
                    # add to main model to mask additionalProperties
                    # FIXME not needed in some cases?
                    model[pp] = "$ANY"
                    # and check the pattern independently
                    ands.append({ pp: pattern_props[pp], "": "$ANY" })

                # property names must be checked independently
                if pnames not in ("", "$ANY", "$STRING"):
                    if pnames == "$NONE":
                        ands.append({})
                    else:
                        ands.append({ pnames: "$ANY" })

                model = { "&": [ model ] + ands }

            # handle constraints
            return buildModel(model, constraints, defs, sharp, is_root)
        else:
            assert False, f"unexpected type: {ts} at [{spath}]"
    elif "enum" in schema:
        # FIXME check type value compatibility with other keywords, eg type?!
        for prop in ("maxLength", "minLength"):
            if prop in schema:
                log.warning(f"ignoring doubtful {prop} from enum at [{spath}]")
                del schema[prop]
        doubt(only(schema, "enum", *IGNORE),
              f"keyword enum intermixed with other keywords at [{spath}]", strict)
        ve = schema["enum"]
        assert isinstance(ve, list), f"enum list at [{spath}]"
        if len(ve) == 1:
            model = toconst(ve[0])
        else:
            model = {"|": [toconst(v) for v in ve]}
        # vérifier les valeurs?
        return buildModel(model, {}, defs, sharp, is_root)
    elif "const" in schema:
        assert only(schema, "const", *IGNORE), \
            f"keyword const intermixed with other keywords at [{spath}]"
        const = schema["const"]
        # what is the type of the constant? assume a string for NOW, could be anything?
        return buildModel(toconst(const), {}, defs, sharp, is_root)
    else:
        # empty schema
        return buildModel("$ANY", {}, defs, sharp, is_root)


# where to find schemas and models
GH = "https://raw.githubusercontent.com"
SS = "https://json.schemastore.org"
# JM = f"{GH}/clairey-zx81/json-model/main/models"
JM = "https://json-model.org/models"

# Schema $id/id to native model URL
#
# Up-to 2 models per schema:
# - best available model, including bug fixes and stricter checks
# - official-schema compatible model, excluding fixes and additional checks,
#   and/or more permissive models
#
ID2MODEL: dict[str, tuple[str|None, str|None]] = {
    # JSON Schema drafts
    "http://json-schema.org/draft-04/schema": (
        f"{JM}/json-schema-draft-04.model.json",
        f"{JM}/json-schema-draft-04-fuzzy.model.json",
    ),
    "http://json-schema.org/draft-06/schema": (
        f"{JM}/json-schema-draft-06.model.json",
        f"{JM}/json-schema-draft-06-fuzzy.model.json",
    ),
    "http://json-schema.org/draft-07/schema": (
        f"{JM}/json-schema-draft-07.model.json",
        f"{JM}/json-schema-draft-07-fuzzy.model.json",
    ),
    "https://json-schema.org/draft/2019-09/schema": (
        f"{JM}/json-schema-draft-2019-09.model.json",
        f"{JM}/json-schema-draft-2019-09-fuzzy.model.json",
    ),
    "https://json-schema.org/draft/2020-12/schema": (
        f"{JM}/json-schema-draft-2020-12.model.json",
        f"{JM}/json-schema-draft-2020-12-fuzzy.model.json",
    ),
    # Miscellaneous models
    f"{GH}/ansible/ansible-lint/main/src/ansiblelint/schemas/meta.json": (
        f"{JM}/ansiblelint-meta.model.json",
        f"{JM}/ansiblelint-meta-compat.model.json",
    ),
    "https://geojson.org/schema/GeoJSON.json": (
        f"{JM}/geo.model.json",
        f"{JM}/geo-compat.model.json",
    ),
    f"{SS}/lazygit.json": (
        f"{JM}/lazygit.model.json",
        f"{JM}/lazygit.model.json",
    ),
    "https://json.schemastore.org/yamllint.json": (
        None,
        f"{JM}/yamllint-compat.model.json",  # compatible with JSB tweaked schema/tests
    ),
    "sha3:58df1e36909f3f8033f4da3e9a6179f3d3e53c51501d7f14a557e34ecef988e1": (
        f"{JM}/cypress.model.json",
        f"{JM}/cypress-compat.model.json",
    ),
    "sha3:753e55673a2954fe0132a2bc69b103feedd30fa763445b20a10f2c1aef40e9ee": (
        f"{JM}/ui5.model.json",
        f"{JM}/ui5.model.json",
    )
}

# https://spec.openapis.org/oas/#schema-iterations
# OpenAPI 3.1 schema iterations
_OPENAPI_31: list[str] = [
    "2021-03-02", "2021-04-15", "2021-05-20", "2021-09-28", "2022-02-27", "2022-10-07",
    "2024-11-14", "2025-02-13", "2025-08-31", "2025-09-15", "2025-11-23", "2026-08-03",
    "2026-11-05"
]
for pubdate in _OPENAPI_31:
    ID2MODEL[f"https://spec.openapis.org/oas/3.1/schema/{pubdate}"] = (
        f"{JM}/openapi-31.model.json",
        f"{JM}/openapi-31-compat.model.json",
    )

# TODO OpenAPI 3.0 and 3.2 iterations?

# add ~# versions
for k in list(ID2MODEL.keys()):
    if k.endswith("/schema"):
        ID2MODEL[k + "#"] = ID2MODEL[k]

def schema2id(schema: JsonSchema, keep_format: bool = True) -> str:
    """Generate a (probably) unique Id for a schema structure."""

    # copy
    schema = copy.deepcopy(schema)

    # cleanup non essential stuff
    def nocomment(schema: JsonSchema, _: SchemaPath) -> bool:
        if isinstance(schema, dict):
            for p in ("$comment", "title", "description", "default",
                      "examples", "readOnly", "writeOnly", "deprecated",
                      "markdownDescription"):
                if p in schema:
                    del schema[p]
            if not keep_format and "format" in schema:
                del schema["format"]
            return True
        return False

    recurseSchema(schema, "", flt=nocomment)

    # hash serialized json
    serial = json.dumps(schema, sort_keys=True)
    shid = "sha3:" + hashlib.sha3_256(serial.encode("UTF-8")).hexdigest()

    log.info(f"schema id: {shid}")
    return shid

def schema_to_model(
        schema: JsonSchema, schema_name: str, resolver: Resolver,
        # conversion options
        vocabularize: bool = True, modernize: bool = True,
        typer: bool = False, simpler: bool = False, fix: bool = True,
        use_id: bool = False, strict: bool = True, resolve: bool = True,
        resilient: bool = False, version: int = 0, download: bool = False,
        # verbosity
        options: bool = True, testing: bool = False, level: int = logging.INFO):
    """Convert a JSON Schema to a JSON Model."""

    log.setLevel(level)
    rec_log.setLevel(level)
    reset()

    model, sid, surl = None, None, None
    if use_id and isinstance(schema, dict):
        sid = (schema["$id"] if "$id" in schema else
               schema["id"] if "id" in schema else
               schema2id(schema))
        if sid in ID2MODEL:
            surl = ID2MODEL[sid][0 if fix else 1]
            if surl is not None:
                model = resolver.get(surl) if download else f"${surl}"
                log.info(f"using predefined model for {sid}: {model}")
        else:
            log.debug(f"no predefined model for {sid}")
    else:
        # unknown id, proceed
        log.debug("no id for schema")

    if model is None:
        try:
            # schema identifier
            url = schema.get("$id", ".") if isinstance(schema, dict) else "."
            assert isinstance(url, str)
            # run all passes
            if resolve and isinstance(schema, dict):
                log.debug("resolving external refs")
                schema = resolveExternalRefs(
                    schema, url=url, version=version, resolver=resolver,
                    vocabularize=vocabularize, modernize=modernize, level=level,
                )
            if typer and isinstance(schema, dict):
                log.debug("typing schema")
                schema = computeTypes(schema)
            if simpler and isinstance(schema, dict):
                log.debug("simplifying schema")
                scopeDefs(schema, version=version, level=level)
                schema = simplifySchema(schema, url, sversion=version, level=level)
            # then actually convert to model
            if level == logging.DEBUG:
                log.debug(f"convert in: {json.dumps(schema, indent=2)}")
            model = schema2model(schema, url, strict=strict, fix=fix, resilient=resilient)
            if level == logging.DEBUG:
                log.debug(f"model: {json.dumps(model, indent=2)}")
        except BaseException as e:
            log.error(f"schema to model conversion for {schema_name} failed: {e}")
            if resilient:
                model = "$ANY"
            raise

    if options and isinstance(model, dict):
        model["#.jsu"] = {
            "vocabularize": vocabularize,
            "modernize": modernize,
            "typer": typer,
            "simpler": simpler,
            "fix": fix,
            "use_id": use_id,
            "strict": strict,
            "resolve": resolve,
            "resilient": resilient,
            "version": version,
            "download": download,
        }
        if not testing:
            model["#.jsu"]["jsu"] = jsu_version(False)
        if sid is not None:
            model["#.jsu"]["id"] = sid
            if surl is not None:
                model["#.jsu"]["url"] = surl

    return model
