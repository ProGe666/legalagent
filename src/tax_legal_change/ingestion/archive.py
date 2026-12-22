"""Immutable SHA-256 content-addressed snapshot archive for Layer 1 provenance."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Optional

from tax_legal_change.ingestion.base import RawSnapshot


class SnapshotIntegrityError(RuntimeError):
    """Raised when an archived snapshot fails SHA-256 integrity verification."""


class SnapshotArchive:
    """Content-addressed, write-once filesystem archive keyed by SHA-256 digest."""

    def __init__(self, root_dir: Path | str) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, sha256: str) -> Path:
        return self.root_dir / f"{sha256}.blob"

    def _meta_path(self, sha256: str) -> Path:
        return self.root_dir / f"{sha256}.meta.json"

    def archive(self, snapshot: RawSnapshot) -> Path:
        """Store raw snapshot bytes and metadata immutably; verify digest on write."""
        actual_sha = hashlib.sha256(snapshot.raw_bytes).hexdigest()
        if actual_sha != snapshot.sha256:
            raise SnapshotIntegrityError(
                f"Snapshot SHA-256 mismatch before write: claimed {snapshot.sha256}, actual {actual_sha}"
            )

        blob_path = self._blob_path(snapshot.sha256)
        meta_path = self._meta_path(snapshot.sha256)

        if blob_path.exists():
            existing_sha = hashlib.sha256(blob_path.read_bytes()).hexdigest()
            if existing_sha != snapshot.sha256:
                raise SnapshotIntegrityError(
                    f"Existing archived blob {blob_path} is corrupted (digest {existing_sha})"
                )
        else:
            blob_path.write_bytes(snapshot.raw_bytes)

        if not meta_path.exists():
            meta_payload = snapshot.model_dump(mode="json")
            meta_path.write_text(json.dumps(meta_payload, indent=2, sort_keys=True), encoding="utf-8")

        return blob_path

    def load(self, sha256: str) -> RawSnapshot:
        """Retrieve a snapshot by SHA-256 digest and verify byte integrity."""
        blob_path = self._blob_path(sha256)
        meta_path = self._meta_path(sha256)
        if not blob_path.exists() or not meta_path.exists():
            raise FileNotFoundError(f"Archived snapshot not found for sha256={sha256}")

        raw_bytes = blob_path.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != sha256:
            raise SnapshotIntegrityError(
                f"Corrupted snapshot {sha256}: recomputed digest is {actual_sha}"
            )

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return RawSnapshot(**meta, raw_bytes=raw_bytes)

    def get_raw_bytes(self, sha256: str) -> bytes:
        """Return verified raw bytes for a given snapshot SHA-256."""
        return self.load(sha256).raw_bytes

    def list_digests(self) -> list[str]:
        """List all archived snapshot SHA-256 digests in deterministic sorted order."""
        return sorted(p.stem for p in self.root_dir.glob("*.blob"))

    def has_snapshot(self, sha256: str) -> bool:
        return self._blob_path(sha256).exists() and self._meta_path(sha256).exists()

    def get_metadata(self, sha256: str) -> Optional[dict]:
        meta_path = self._meta_path(sha256)
        if not meta_path.exists():
            return None
        return json.loads(meta_path.read_text(encoding="utf-8"))
