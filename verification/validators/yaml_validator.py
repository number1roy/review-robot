import yaml
import json
from verification.evidence import compare, unknown


def mapping(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError("duplicate key")
    return d


class Strict(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return mapping(self.construct_pairs(node, deep=True))


def parse(text):
    depth = 0
    for event in yaml.parse(text, Loader=Strict):
        if isinstance(event, yaml.events.AliasEvent):
            raise NotImplementedError("aliases unsupported")
        if isinstance(event, yaml.events.CollectionStartEvent):
            depth += 1
        if isinstance(event, yaml.events.CollectionEndEvent):
            depth -= 1
        if depth > 48:
            raise NotImplementedError("depth limit")
    return yaml.load(text, Loader=Strict)


def validate(r, files):
    p = r["path"]
    try:
        value = (
            json.loads(files[p], object_pairs_hook=mapping) if p.endswith(".json") else parse(files[p])
        )
    except (yaml.YAMLError, ValueError) as e:
        if isinstance(e, yaml.constructor.ConstructorError):
            return unknown("unsupported YAML tag")
        return compare("invalid", "valid")
    if "keys" not in r:
        return compare("valid", "valid")
    for key in r["keys"]:
        value = value[key]
    return compare(type(value).__name__ if r.get("type_only") else value, r["expected"])
