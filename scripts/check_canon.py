#!/usr/bin/env python3
"""Check a Gauge integration (custom_components/<domain>) against the canon.

Reads the platform files sensor/binary_sensor/number/switch/button (.py),
strings.json and translations/{en,de}.json of an integration repository and
verifies them against canon/entities.schema.json:

  - translation_keys of all canon entities present (canon key or registered
    per-domain alias)
  - translation completeness (code key exists in strings.json + en.json + de.json)
  - attribute names of extra_state_attributes present
  - icon / unit / device_class / state_class consistency
  - unique_id suffix token consistency
  - settings_ranges (min/max/default of the four Number entities)
  - window set and window labels (WINDOW_LABELS in const.py)
  - negative canon rules: unit/device_class/state_class must stay unset
    where the canon declares null
  - no hardcoded _attr_name literals

Deviations registered in the schema's known_deviations for the detected
domain are reported as WARNING (exit stays 0); anything else is an ERROR
(exit 1). Usage:

    python scripts/check_canon.py <repo-root> [--domain go_gauge|command_gauge]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PLATFORMS = ("sensor", "binary_sensor", "number", "switch", "button")
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SCHEMA = SCRIPT_DIR.parent / "canon" / "entities.schema.json"

CLASS_BLOCK_RE = re.compile(r"^(class\s+\w+\([^)]*\):.*?)(?=^class\s|\Z)", re.M | re.S)
CLASS_HEADER_RE = re.compile(r"^class\s+(\w+)\(([^)]*)\)")


class ClassInfo:
    """Statically extracted facts about one entity class."""

    def __init__(self, name: str, body: str, consts: dict[str, str]) -> None:
        self.name = name
        self.body = body
        self.consts = consts
        m = re.search(r'_attr_translation_key\s*=\s*"([^"]+)"', body)
        self.translation_key = m.group(1) if m else None
        self.icons = set(re.findall(r"mdi:[a-z0-9-]+", body))
        m = re.search(r'_attr_native_unit_of_measurement\s*=\s*"([^"]+)"', body)
        self.unit = m.group(1) if m else None
        m = re.search(r"_attr_device_class\s*=\s*\w+DeviceClass\.(\w+)", body)
        self.device_class = m.group(1) if m else None
        m = re.search(r"_attr_state_class\s*=\s*\w+StateClass\.(\w+)", body)
        self.state_class = m.group(1) if m else None
        self.bases = self._extract_bases()
        self.attributes = self._extract_attributes()
        self.min_value = self._int_or_none(
            r"(?:min_value|_minimum)\s*=\s*(\d+)")
        self.max_value = self._int_or_none(
            r"(?:max_value|_maximum)\s*=\s*(\d+)")
        self.step = self._int_or_none(
            r"_attr_native_step\s*=\s*(\d+)") or self._int_or_none(
            r"\bstep\s*=\s*(\d+)")
        m = re.search(r"_attr_mode\s*=\s*(?:NumberMode\.)?(\w+)", body)
        self.mode = m.group(1).lower() if m else None
        m = re.search(r"_attr_entity_category\s*=\s*\w*EntityCategory\.(\w+)",
                      body)
        self.entity_category = m.group(1).lower() if m else None
        self.default_value = self._default_value()
        self.unique_suffix = self._resolve_suffix()

    def _literal_token(self, template: str) -> str | None:
        parts = [p for p in re.split(r"\{[^}]*\}", template) if p.strip("_")]
        if not parts:
            return None
        token = parts[-1].strip("_")
        return token or None

    def _own_suffix(self) -> str | None:
        m = re.search(r'_attr_unique_id\s*=\s*f?"([^"]+)"', self.body)
        if m:
            token = self._literal_token(m.group(1))
            if token:
                return token
        m = re.search(r'unique_suffix\s*=\s*"([^"]+)"', self.body)
        if m:
            return m.group(1)
        m = re.search(r'_option\s*=\s*"([^"]+)"', self.body)
        if m:
            return m.group(1)
        m = re.search(r"_option\s*=\s*([A-Z][A-Z0-9_]*)", self.body)
        if m:
            return self.consts.get(m.group(1))
        return None

    def _resolve_suffix(self) -> str | None:
        return self._own_suffix()

    def _extract_attributes(self) -> set[str]:
        m = re.search(r"def extra_state_attributes\b", self.body)
        if not m:
            return set()
        start = m.end()
        nxt = re.search(r"\n    def \w+\(", self.body[start:])
        segment = self.body[start:start + nxt.start()] if nxt else self.body[start:]
        keys = set(re.findall(r'"([a-zA-Z0-9_]+)"\s*:', segment))
        keys |= set(re.findall(r'\["([a-zA-Z0-9_]+)"\]', segment))
        return keys

    def _extract_bases(self) -> list[str]:
        m = CLASS_HEADER_RE.match(self.body)
        if not m:
            return []
        return [b.strip().split(".")[-1] for b in m.group(2).split(",") if b.strip()]

    def _int_or_none(self, pattern: str) -> int | None:
        m = re.search(pattern, self.body)
        return int(m.group(1)) if m else None

    def _default_value(self) -> int | None:
        m = (re.search(r"_attr_(?:native_)?default_value\s*=\s*(\d+|[A-Z][A-Z0-9_]*)", self.body)
             or re.search(r"def\s+_default_value\s*\([^)]*\)\s*(?:->[^:]+)?:\s*return\s+(\d+|[A-Z][A-Z0-9_]*)", self.body)
             or re.search(r'getattr\([^,]+,\s*"[^"]*"\s*,\s*(\d+|[A-Z][A-Z0-9_]*)\s*\)', self.body))
        if not m:
            return None
        raw = m.group(1)
        if raw.isdigit():
            return int(raw)
        return int(self.consts[raw]) if raw in self.consts else None


def parse_classes(source: str, consts: dict[str, str]) -> dict[str, ClassInfo]:
    classes: dict[str, ClassInfo] = {}
    for block in CLASS_BLOCK_RE.finditer(source):
        header = CLASS_HEADER_RE.match(block.group(1))
        if header:
            classes[header.group(1)] = ClassInfo(header.group(1), block.group(1), consts)
    return classes


def parse_consts(source: str) -> dict[str, str]:
    """Literal string constants (CONF_* = "...") resolvable for _option refs,
    plus numeric constants (DEFAULT_* = 42) for settings defaults."""
    consts = {
        m.group(1): m.group(2)
        for m in re.finditer(r'^([A-Z][A-Z0-9_]*)\s*=\s*"([^"]+)"', source, re.M)
    }
    for m in re.finditer(r"^([A-Z][A-Z0-9_]*)\s*=\s*(\d+)\s*(?:#.*)?$", source, re.M):
        consts[m.group(1)] = m.group(2)
    return consts


def resolve_range(info: ClassInfo, classes: dict[str, ClassInfo],
                  attr: str, seen: set[str] | None = None) -> int | None:
    """Own min/max or inherited from the first known base class."""
    seen = seen or set()
    value = getattr(info, attr)
    if value is not None or info.name in seen:
        return value
    seen.add(info.name)
    for base in info.bases:
        if base in classes:
            found = resolve_range(classes[base], classes, attr, seen)
            if found is not None:
                return found
    return None


def resolve_str(info: ClassInfo, classes: dict[str, ClassInfo],
                attr: str, seen: set[str] | None = None) -> str | None:
    """Own string attribute (unit/device_class/state_class) or inherited."""
    seen = seen or set()
    value = getattr(info, attr)
    if value is not None or info.name in seen:
        return value
    seen.add(info.name)
    for base in info.bases:
        if base in classes:
            found = resolve_str(classes[base], classes, attr, seen)
            if found is not None:
                return found
    return None


def resolve_icons(info: ClassInfo, classes: dict[str, ClassInfo],
                  seen: set[str] | None = None) -> set[str]:
    """Own icons merged with all base-class icons (recursively)."""
    seen = seen or set()
    if info.name in seen:
        return set()
    seen.add(info.name)
    icons = set(info.icons)
    for base in info.bases:
        if base in classes:
            icons |= resolve_icons(classes[base], classes, seen)
    return icons


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as err:
        print(f"ERROR: {path}: invalid JSON: {err}")
        return {}


def entity_name(translations: dict, platform: str, key: str) -> str | None:
    node = translations.get("entity", {}).get(platform, {}).get(key, {})
    return node.get("name")


def detect_domain(repo: Path, schema: dict, forced: str | None) -> str | None:
    known = {schema["master"]["domain"], schema["convergence_target"]["domain"]}
    if forced:
        return forced
    components = repo / "custom_components"
    if not components.is_dir():
        return None
    for manifest in sorted(components.glob("*/manifest.json")):
        try:
            domain = json.loads(manifest.read_text(encoding="utf-8")).get("domain")
        except (json.JSONDecodeError, OSError):
            continue
        if domain in known:
            return domain
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", type=Path, help="integration repo root")
    parser.add_argument("--domain",
                        help="force domain (default: auto-detect from manifest)")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    args = parser.parse_args()

    schema = json.loads(args.schema.read_text(encoding="utf-8"))
    repo: Path = args.repo
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    known_domains = {schema["master"]["domain"],
                     schema["convergence_target"]["domain"]}
    if args.domain and args.domain not in known_domains:
        print(f"ERROR: unknown domain '{args.domain}' "
              f"(known: {sorted(known_domains)})")
        return 1
    domain = detect_domain(repo, schema, args.domain)
    if domain is None:
        print(f"ERROR: cannot detect domain in {repo}/custom_components "
              f"(use --domain)")
        return 1

    components = repo / "custom_components" / domain
    if not components.is_dir():
        print(f"ERROR: {components} not found")
        return 1

    errors: list[str] = []
    warnings: list[str] = []

    def report(entity_id: str, aspect: str, detail: str) -> None:
        entry = (entity_id, aspect)
        if entry in deviations:
            dev = deviations[entry]
            line = (f"⚠️  [{entity_id}/{aspect}] {detail}\n"
                    f"    registered deviation: {dev['reason']}\n"
                    f"    closing condition: {dev['closing']}")
            if line not in warnings:
                warnings.append(line)
        else:
            line = f"[{entity_id}/{aspect}] {detail}"
            if line not in errors:
                errors.append(line)

    def check_mode_step(info: ClassInfo, classes: dict[str, ClassInfo],
                       spec: dict, entity_id: str) -> None:
        """mode/step of a Number entity (D16 hardening)."""
        if "mode" in spec:
            actual_mode = resolve_str(info, classes, "mode")
            if actual_mode != spec["mode"]:
                report(entity_id, "mode",
                       f"mode '{actual_mode}' != canon '{spec['mode']}'")
        if "step" in spec:
            actual_step = resolve_range(info, classes, "step")
            if actual_step != spec["step"]:
                report(entity_id, "step",
                       f"step {actual_step} != canon {spec['step']}")

    def check_default(info: ClassInfo, classes: dict[str, ClassInfo],
                      spec: dict, entity_id: str) -> None:
        """Default value; ``default_required`` rejects an unresolvable one."""
        actual_default = resolve_range(info, classes, "default_value")
        if actual_default is None:
            if spec.get("default_required"):
                report(entity_id, "settings_default",
                       "default not statically resolvable")
        elif "default" in spec and actual_default != spec["default"]:
            report(entity_id, "settings_default",
                   f"default {actual_default} != canon {spec['default']}")

    def check_entity_category(info: ClassInfo, classes: dict[str, ClassInfo],
                              spec: dict, entity_id: str) -> None:
        """Canon value: a string must match, ``None`` forbids any category."""
        if "entity_category" not in spec:
            return
        actual_cat = resolve_str(info, classes, "entity_category")
        canon_cat = spec["entity_category"]
        if canon_cat is None:
            if actual_cat is not None:
                report(entity_id, "entity_category",
                       f"entity_category '{actual_cat}' set but canon says none")
        elif actual_cat != canon_cat:
            report(entity_id, "entity_category",
                   f"entity_category '{actual_cat}' != canon '{canon_cat}'")

    deviations = {
        (d["id"], d["aspect"]): d
        for d in schema.get("known_deviations", {}).get(domain, [])
    }

    # --- parse platform sources -------------------------------------------
    const_py = components / "const.py"
    consts = parse_consts(const_py.read_text(encoding="utf-8")) if const_py.is_file() else {}

    platform_sources: dict[str, str] = {}
    classes_by_platform: dict[str, dict[str, ClassInfo]] = {}
    for platform in PLATFORMS:
        path = components / f"{platform}.py"
        if not path.is_file():
            errors.append(f"[files] missing platform file: {path}")
            continue
        source = path.read_text(encoding="utf-8")
        platform_sources[platform] = source
        classes_by_platform[platform] = parse_classes(source, consts)

    # entity.py: no hardcoded _attr_name literals (canon naming rule)
    entity_py = components / "entity.py"
    if entity_py.is_file():
        platform_sources["entity.py"] = entity_py.read_text(encoding="utf-8")
    for name, source in platform_sources.items():
        if re.search(r"^\s*_attr_name\s*=", source, re.M):
            errors.append(f"[naming] hardcoded _attr_name literal in {name}")

    # --- translations ------------------------------------------------------
    translations: dict[str, dict] = {}
    for rel in schema["naming"]["translation_files"]:
        translations[rel] = load_json(components / rel)

    # --- canon entities ----------------------------------------------------
    key_to_class: dict[tuple[str, str], ClassInfo] = {}
    code_keys: dict[str, set[str]] = {p: set() for p in PLATFORMS}
    for platform, classes in classes_by_platform.items():
        for info in classes.values():
            if info.translation_key:
                code_keys[platform].add(info.translation_key)
                key_to_class[(platform, info.translation_key)] = info

    # Translation keys an integration may legitimately ship. Besides its own
    # domain_extensions, an entry may declare ``domains`` — that is how a key
    # reserved for the canon (phase: reserved) is accepted in *both* consumer
    # trees before it is activated in entities[].
    extensions: set[str] = set()
    for ext_domain, entries in schema.get("domain_extensions", {}).items():
        for entry in entries:
            if ext_domain == domain or domain in entry.get("domains", []):
                extensions.add(entry["translation_key"])

    for entity in schema["entities"]:
        eid = entity["id"]
        platform = entity["platform"]
        canon_key = entity["translation_key"]
        wanted = canon_key
        if domain != schema["master"]["domain"]:
            wanted = entity.get("aliases", {}).get(domain, canon_key)
        info = key_to_class.get((platform, wanted))

        if info is None:
            report(eid, "presence",
                   f"entity not found (canon key '{canon_key}'"
                   + (f", alias '{wanted}')" if wanted != canon_key else ")"))
            continue

        if info.translation_key != canon_key:
            report(eid, "translation_key",
                   f"uses '{info.translation_key}' instead of canon key "
                   f"'{canon_key}'")

        en_name = entity_name(translations["translations/en.json"],
                              platform, info.translation_key)
        for rel in schema["naming"]["translation_files"]:
            name = entity_name(translations[rel], platform, info.translation_key)
            if name is None:
                errors.append(
                    f"[{eid}/translations] '{info.translation_key}' missing in "
                    f"{rel} (entity.{platform})")
        if en_name is not None and "name_en" in entity:
            if en_name != entity["name_en"]:
                report(eid, "name_pattern",
                       f"en name '{en_name}' != canon '{entity['name_en']}'")

        platform_classes = classes_by_platform.get(platform, {})
        if "unit" in entity and entity["unit"] is not None:
            actual_unit = resolve_str(info, platform_classes, "unit")
            if actual_unit != entity["unit"]:
                report(eid, "unit",
                       f"unit '{actual_unit}' != canon '{entity['unit']}'")
        if entity.get("device_class") and info.device_class != entity["device_class"]:
            report(eid, "device_class",
                   f"device_class '{info.device_class}' != canon "
                   f"'{entity['device_class']}'")
        if entity.get("state_class") and info.state_class != entity["state_class"]:
            report(eid, "state_class",
                   f"state_class '{info.state_class}' != canon "
                   f"'{entity['state_class']}'")
        if "unit" in entity and entity["unit"] is None:
            actual_unit = resolve_str(info, platform_classes, "unit")
            if actual_unit is not None:
                report(eid, "unit",
                       f"unit '{actual_unit}' set but canon says none")
        if "device_class" in entity and entity["device_class"] is None:
            actual_dc = resolve_str(info, platform_classes, "device_class")
            if actual_dc is not None:
                report(eid, "device_class",
                       f"device_class '{actual_dc}' set but canon says none")
        if "state_class" in entity and entity["state_class"] is None:
            actual_sc = resolve_str(info, platform_classes, "state_class")
            if actual_sc is not None:
                report(eid, "state_class",
                       f"state_class '{actual_sc}' set but canon says none")
        if entity.get("icons"):
            actual_icons = resolve_icons(info, classes_by_platform.get(platform, {}))
            missing = set(entity["icons"]) - actual_icons
            if missing:
                report(eid, "icons",
                       f"icons missing in class {info.name}: "
                       f"{sorted(missing)}")
        if entity.get("unique_id_suffix"):
            if info.unique_suffix != entity["unique_id_suffix"]:
                report(eid, "unique_id_suffix",
                       f"suffix '{info.unique_suffix}' != canon "
                       f"'{entity['unique_id_suffix']}'")
        missing_attrs = set(entity.get("attributes", [])) - info.attributes
        if missing_attrs:
            report(eid, "attributes",
                   f"extra_state_attributes missing: {sorted(missing_attrs)}")
        if platform == "number":
            check_mode_step(info, platform_classes, entity, eid)
        check_default(info, platform_classes, entity, eid)
        check_entity_category(info, platform_classes, entity, eid)

    # --- settings ranges (numbers) ----------------------------------------
    for key, spec in schema.get("settings_ranges", {}).items():
        canon_key = spec["number"]
        wanted = canon_key
        if domain != schema["master"]["domain"]:
            wanted = next(
                (e.get("aliases", {}).get(domain, canon_key)
                 for e in schema["entities"] if e["id"] == key), canon_key)
        info = key_to_class.get(("number", wanted))
        if info is None:
            continue  # presence already reported above
        classes = classes_by_platform.get("number", {})
        actual_min = resolve_range(info, classes, "min_value")
        actual_max = resolve_range(info, classes, "max_value")
        if actual_min != spec["min"] or actual_max != spec["max"]:
            report(key, "settings_range",
                   f"range {actual_min}..{actual_max} != canon "
                   f"{spec['min']}..{spec['max']}")
        check_mode_step(info, classes, spec, key)
        check_default(info, classes, spec, key)
        check_entity_category(info, classes, spec, key)

    # --- windows ------------------------------------------------------------
    if const_py.is_file():
        source = const_py.read_text(encoding="utf-8")
        m = re.search(r"WINDOW_LABELS\s*=\s*\{([^}]*)\}", source)
        pairs = re.findall(r'"(\w+)"\s*:\s*"([^"]*)"', m.group(1)) if m else []
        actual_windows = [w for w, _ in pairs]
        canon_windows = schema["windows"]["order"]
        if actual_windows != canon_windows:
            report("windows", "windows",
                   f"WINDOW_LABELS {actual_windows} != canon {canon_windows}")
        for window, label in pairs:
            canon_label = schema["windows"]["labels"].get(window)
            if canon_label is not None and label != canon_label:
                report("windows", "window_labels",
                       f"label for '{window}' is '{label}' != canon "
                       f"'{canon_label}'")
        m_keys = re.search(r"WINDOW_API_KEYS\s*=\s*\{([^}]*)\}", source)
        if m_keys:
            api_windows = set(re.findall(r'"(\w+)"\s*:', m_keys.group(1)))
            for window in canon_windows:
                if window not in api_windows:
                    report(window, "window_derivation",
                           f"window '{window}' has no API key "
                           f"(synthetic derivation)")

    # --- unknown translation keys (unregistered divergence) ---------------
    canon_keys = {e["translation_key"] for e in schema["entities"]}
    for platform, keys in code_keys.items():
        for key in sorted(keys):
            known = key in canon_keys or key in extensions
            if not known and domain != schema["master"]["domain"]:
                known = any(e.get("aliases", {}).get(domain) == key
                            for e in schema["entities"])
            if not known:
                errors.append(
                    f"[{platform}] translation_key '{key}' is not in the canon "
                    f"(nor an alias/domain extension)")

    # --- summary -------------------------------------------------------------
    master = schema["master"]
    role = "MASTER" if domain == master["domain"] else "CONVERGENCE TARGET"
    print(f"check_canon v{schema['canon_version']} — {domain} ({role}) @ {repo}")
    print(f"canon master: {master['domain']} {master['version']}")
    for line in warnings:
        print(f"WARN {line}")
    for line in errors:
        print(f"ERROR {line}")
    print(f"result: {len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
