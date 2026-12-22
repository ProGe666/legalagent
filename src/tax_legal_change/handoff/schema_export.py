"""JSON Schema export and jsonschema validation for TaxRuleChangeSpec."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import jsonschema

from tax_legal_change.models import TaxRuleChangeSpec

SCHEMA_ID = "https://tax-legal-change-agent.local/schemas/tax_rule_change_spec/1.0.0"
SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"


def get_default_schema_path() -> Path:
    """Resolve schemas/tax_rule_change_spec.schema.json relative to the repository root."""
    # src/tax_legal_change/handoff/schema_export.py -> parents[3] is repo root
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / "schemas" / "tax_rule_change_spec.schema.json"


DEFAULT_SCHEMA_PATH = get_default_schema_path()


def build_tax_rule_change_json_schema() -> dict[str, Any]:
    """Generate strict Draft 2020-12 JSON Schema from the Pydantic v2 TaxRuleChangeSpec model."""
    raw_schema = TaxRuleChangeSpec.model_json_schema(mode="serialization")
    schema: dict[str, Any] = {
        "$schema": SCHEMA_DRAFT,
        "$id": SCHEMA_ID,
        "title": "TaxRuleChangeSpec",
        **raw_schema,
    }
    return schema


def export_schema(output_path: Optional[Path | str] = None) -> Path:
    """Write the canonical TaxRuleChangeSpec JSON Schema to disk and return the path."""
    target = Path(output_path) if output_path is not None else get_default_schema_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    schema = build_tax_rule_change_json_schema()
    target.write_text(json.dumps(schema, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def load_schema(schema_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Load the exported JSON Schema from disk (falling back to live generation if absent)."""
    target = Path(schema_path) if schema_path is not None else get_default_schema_path()
    if target.exists():
        return json.loads(target.read_text(encoding="utf-8"))
    return build_tax_rule_change_json_schema()


def validate_payload_against_schema(
    payload: dict[str, Any],
    *,
    schema_path: Optional[Path | str] = None,
) -> None:
    """Strictly validate a JSON-serializable payload dict against tax_rule_change_spec.schema.json."""
    schema = load_schema(schema_path)
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    validator.validate(payload)
