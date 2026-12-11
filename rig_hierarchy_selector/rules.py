# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2025 Ahmet Koca

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True)
class Rule:
    name: str
    triggers: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()


def _bone_names(names):
    if not isinstance(names, list):
        raise ValueError("Triggers and targets must be lists.")
    for name in names:
        if not isinstance(name, str) or not name or "\0" in name:
            raise ValueError("Controller names must be non-empty strings.")
        name.encode("utf-8")
    return tuple(dict.fromkeys(names))


def _decode_rules(contents):
    document = json.loads(contents.decode("utf-8-sig"))
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ValueError("Unsupported rules JSON format.")
    entries = document.get("rules")
    if not isinstance(entries, list):
        raise ValueError("The JSON file must contain a list of rules.")

    rules = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip() or "\0" in name:
            raise ValueError("Every rule must have a name.")
        name.encode("utf-8")
        if "bones" in entry and "triggers" not in entry and "targets" not in entry:
            # Each member of a legacy group can trigger selection of the whole group.
            triggers = targets = _bone_names(entry["bones"])
        else:
            triggers = _bone_names(entry.get("triggers"))
            targets = _bone_names(entry.get("targets"))
        rules.append(Rule(name.strip(), triggers, targets))
    return tuple(rules)


def _encode_rules(rules):
    document = {"version": 1, "rules": [asdict(rule) for rule in rules]}
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_if_present(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_atomic(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".rigsel-", delete=False) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(contents)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


class RuleLibrary:
    def __init__(self, folder):
        folder = folder.resolve()
        self._last_path_file = folder / "last_rules_path.txt"
        self.path = folder / "rules.json"
        for marker in (self._last_path_file, folder / "active_json.txt"):
            try:
                remembered_path = Path(marker.read_text(encoding="utf-8-sig").strip())
            except (OSError, ValueError):
                continue
            if remembered_path.is_absolute() and remembered_path.suffix.lower() == ".json":
                self.path = remembered_path
                break

        self.rules = ()
        self.load_error = ""
        self._contents = None
        try:
            self._contents = _read_if_present(self.path)
            if self._contents is not None:
                self.rules = _decode_rules(self._contents)
        except (OSError, ValueError, RecursionError) as error:
            self.load_error = f"Could not read JSON ({error})."

    def save(self, rules):
        if self.load_error:
            raise ValueError(f"{self.load_error} Open a valid JSON file.")
        if _read_if_present(self.path) != self._contents:
            raise ValueError("The JSON file changed on disk. Reopen it before editing.")
        contents = _encode_rules(rules)
        _write_atomic(self.path, contents)
        self.rules = rules
        self._contents = contents

    def open_file(self, path):
        contents = path.read_bytes()
        rules = _decode_rules(contents)
        _write_atomic(self._last_path_file, str(path).encode("utf-8"))
        self.path = path
        self.rules = rules
        self._contents = contents
        self.load_error = ""

    def export_file(self, path):
        if path == self.path:
            self.save(self.rules)
        else:
            _write_atomic(path, _encode_rules(self.rules))
