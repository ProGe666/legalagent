"""Persistent incremental monitoring state store (`state/monitor_state.json`)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from tax_legal_change.models import AuthorityTier


class SourceMonitorState(BaseModel):
    """Per-source persistent state for conditional HTTP polling and incremental deduplication."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(..., min_length=1)
    jurisdiction: str = Field(..., pattern=r"^[A-Z]{2}$")
    authority_tier: AuthorityTier
    source_url: str = Field(..., min_length=1)
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    last_snapshot_sha256: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    seen_item_ids: list[str] = Field(default_factory=list)
    last_checked_at: Optional[datetime] = None
    last_changed_at: Optional[datetime] = None


class MonitorStateDocument(BaseModel):
    """Root JSON schema persisted to `state/monitor_state.json`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0.0"] = "1.0.0"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sources: dict[str, SourceMonitorState] = Field(default_factory=dict)


class MonitorStateStore:
    """JSON-backed persistence for incremental polling state (`<state_dir>/monitor_state.json`)."""

    STATE_FILENAME = "monitor_state.json"

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / self.STATE_FILENAME

    def load(self) -> MonitorStateDocument:
        if not self.state_path.exists():
            return MonitorStateDocument()
        return MonitorStateDocument.model_validate_json(self.state_path.read_text(encoding="utf-8"))

    def save(self, doc: MonitorStateDocument) -> Path:
        doc.updated_at = datetime.now(timezone.utc)
        # Sort sources deterministically so git diffs in GitHub Actions stay clean
        ordered_sources = {k: doc.sources[k] for k in sorted(doc.sources.keys())}
        doc.sources = ordered_sources
        payload = json.dumps(doc.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
        tmp_path = self.state_path.with_suffix(".json.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(self.state_path)
        return self.state_path

    def get_source(self, source_id: str) -> Optional[SourceMonitorState]:
        doc = self.load()
        return doc.sources.get(source_id)

    def upsert_source(self, source_state: SourceMonitorState) -> MonitorStateDocument:
        doc = self.load()
        doc.sources[source_state.source_id] = source_state
        self.save(doc)
        return doc
