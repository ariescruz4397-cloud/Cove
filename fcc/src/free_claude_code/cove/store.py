"""Atomic persistent store for non-secret Cove routing and test state."""

from copy import deepcopy
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from free_claude_code.config.paths import config_dir_path
from free_claude_code.cove.security import redact_secrets


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _defaults() -> dict[str, Any]:
    return {
        "providers": {},
        "combos": {},
        "free_verified": {},
        "profiles": {},
        "test_results": {},
        "activity": [],
        "jobs": {},
        "rr_cursor": {},
        "selected": {"chat": None, "code": None},
    }


class DuplicateJobError(Exception):
    """Raised when an idempotency key is reused for a different payload."""


class CoveStore:
    """Small JSON state file with atomic replace; never stores provider secrets."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else config_dir_path() / "cove"
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "state.json"
        self._lock = threading.RLock()
        self._state = self._load()
        # A changed setting may still be active in this running FCC generation.
        self.pending_restart: set[str] = set()

    def _load(self) -> dict[str, Any]:
        state = _defaults()
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key in state:
                        if key in loaded and isinstance(loaded[key], type(state[key])):
                            state[key] = loaded[key]
            except (OSError, ValueError):
                # Keep defaults if a previous write was interrupted; never crash startup.
                pass
        return state

    def _save_locked(self) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix="state.", suffix=".tmp", dir=str(self.root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._state, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._state)

    # ----- Providers -----
    def provider_state(self, public_key: str) -> dict[str, Any]:
        with self._lock:
            state = deepcopy(self._state["providers"].get(public_key, {}))
            if public_key in self.pending_restart:
                state.update(disconnected=True, pending_restart=True)
            return state

    def set_provider_state(self, public_key: str, updates: dict[str, Any]) -> dict[str, Any]:
        # Never persist keys here: reject common secret-looking fields.
        forbidden = {"key", "api_key", "api_key_value", "token", "secret", "password"}
        if forbidden & {str(k).casefold() for k in updates}:
            raise ValueError("CoveStore never persists provider secrets")
        with self._lock:
            current = dict(self._state["providers"].get(public_key, {}))
            current.update(deepcopy(updates))
            self._state["providers"][public_key] = current
            self._save_locked()
            return deepcopy(current)

    def reset_approvals(self, public_key: str, fcc_id: str) -> None:
        """Invalidate the previous account without deleting saved combo definitions."""
        with self._lock:
            for bucket in ("profiles", "test_results", "free_verified"):
                for ref in list(self._state[bucket]):
                    if ref.startswith(fcc_id + "/"):
                        del self._state[bucket][ref]
            self._state["providers"][public_key] = {"disconnected": True, "requires_reapproval": True}
            self._save_locked()

    def delete_provider_data(self, public_key: str, fcc_id: str) -> dict[str, int]:
        prefix = fcc_id + "/"
        def belongs(ref: object) -> bool:
            return isinstance(ref, str) and ref.startswith(prefix)
        with self._lock:
            removed = 0
            for bucket in ("profiles", "test_results", "free_verified"):
                for ref in list(self._state[bucket]):
                    if belongs(ref):
                        del self._state[bucket][ref]
                        if bucket == "profiles":
                            removed += 1
            changed_combos = 0
            for cid, combo in self._state["combos"].items():
                old = combo.get("targets", [])
                kept = [t for t in old if not belongs(t.get("model") if isinstance(t, dict) else t)]
                if len(kept) == len(old):
                    continue
                changed_combos += 1
                combo["targets"] = kept
                combo["updated_at"] = utc_now_iso()
                self._state["rr_cursor"].pop(cid, None)
                if not kept:
                    combo["enabled"] = False
                    for mode, selected in self._state["selected"].items():
                        if selected in ("combo:" + cid, "cove:combo:" + cid):
                            self._state["selected"][mode] = None
            for mode, selected in self._state["selected"].items():
                if isinstance(selected, str) and (belongs(selected.removeprefix("model:")) or belongs(selected.removeprefix("cove:model:"))):
                    self._state["selected"][mode] = None
            # Preserve only a non-secret tombstone to block legacy admission on reconnect.
            self._state["providers"][public_key] = {"disconnected": True, "deleted": True, "requires_reapproval": True}
            self._save_locked()
            return {"removedProfiles": removed, "changedCombos": changed_combos}

    # ----- Free verification -----
    def free_verified_entry(self, ref: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._state["free_verified"].get(ref)
            return deepcopy(entry) if isinstance(entry, dict) else None

    def mark_free_verified(self, ref: str, basis: str, source: str) -> None:
        with self._lock:
            self._state["free_verified"][ref] = {
                "basis": basis,
                "source": source,
                "verified_at": utc_now_iso(),
            }
            self._save_locked()

    # ----- Profiles -----
    def profiles(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._state["profiles"])

    def add_profile(self, ref: str, meta: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._state["profiles"][ref] = {
                "added_at": utc_now_iso(),
                **(deepcopy(meta) if meta else {}),
            }
            self._save_locked()

    # ----- Combos -----
    def combos(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._state["combos"])

    def get_combo(self, combo_id: str) -> dict[str, Any] | None:
        with self._lock:
            combo = self._state["combos"].get(combo_id)
            return deepcopy(combo) if isinstance(combo, dict) else None

    def save_combo(self, combo: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            now = utc_now_iso()
            combo_id = str(combo["id"])
            existing = self._state["combos"].get(combo_id, {})
            record = {
                "id": combo_id,
                "name": str(combo.get("name") or combo_id),
                "strategy": combo.get("strategy", "priority"),
                "targets": list(combo.get("targets", [])),
                "fallback": bool(combo.get("fallback", True)),
                "enabled": bool(combo.get("enabled", True)),
                "virtual": bool(combo.get("virtual", False)),
                "master": bool(combo.get("master", False)),
                "created_at": existing.get("created_at", now),
                "updated_at": now,
            }
            self._state["combos"][combo_id] = record
            self._save_locked()
            return deepcopy(record)

    def delete_combo(self, combo_id: str) -> bool:
        with self._lock:
            removed = self._state["combos"].pop(combo_id, None) is not None
            if removed:
                self._save_locked()
            return removed

    def next_rotation(self, combo_id: str, size: int) -> int:
        if size <= 0:
            return 0
        with self._lock:
            current = int(self._state["rr_cursor"].get(combo_id, 0)) % size
            self._state["rr_cursor"][combo_id] = (current + 1) % size
            self._save_locked()
            return current

    def selected(self, mode: str) -> str | None:
        with self._lock:
            value = self._state["selected"].get(mode)
            return str(value) if value else None

    def set_selected(self, mode: str, profile: str | None) -> None:
        if mode not in {"chat", "code"}:
            raise ValueError("mode must be 'chat' or 'code'")
        with self._lock:
            self._state["selected"][mode] = profile
            self._save_locked()

    # ----- Test results -----
    def test_results(self, ref: str | None = None) -> dict[str, Any]:
        with self._lock:
            if ref is not None:
                return deepcopy(self._state["test_results"].get(ref, {}))
            return deepcopy(self._state["test_results"])

    def record_test_result(self, ref: str, capability: str, result: dict[str, Any]) -> None:
        clean = json.loads(redact_secrets(json.dumps(result)))
        with self._lock:
            per_model = dict(self._state["test_results"].get(ref, {}))
            per_model[capability] = clean
            self._state["test_results"][ref] = per_model
            self._save_locked()

    # ----- Activity -----
    def record_activity(self, entry: dict[str, Any]) -> None:
        clean = json.loads(redact_secrets(json.dumps(entry)))
        with self._lock:
            items = list(self._state["activity"])
            items.append({"time": utc_now_iso(), **clean})
            self._state["activity"] = items[-200:]
            self._save_locked()

    def activity(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(list(reversed(self._state["activity"])))

    # ----- Jobs / idempotency -----
    def get_job_by_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            for job in self._state["jobs"].values():
                if job.get("operation_id") == operation_id:
                    return deepcopy(job)
        return None

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            return deepcopy(job) if isinstance(job, dict) else None

    def begin_job(
        self,
        job_id: str,
        operation_id: str,
        kind: str,
        payload_hash: str,
        target: str,
        source: str,
    ) -> tuple[dict[str, Any], bool]:
        with self._lock:
            existing = self.get_job_by_operation(operation_id)
            if existing is not None:
                if existing.get("payload_hash") != payload_hash:
                    raise DuplicateJobError(
                        "operation_id was already used with a different request payload"
                    )
                return existing, False
            job = {
                "job": job_id,
                "operation_id": operation_id,
                "kind": kind,
                "target": target,
                "payload_hash": payload_hash,
                "status": "running",
                "pending": True,
                "ok": None,
                "source": source,
                "created_at": utc_now_iso(),
            }
            jobs = self._state["jobs"]
            jobs[job_id] = job
            if len(jobs) > 200:
                for stale in sorted(jobs, key=lambda k: str(jobs[k].get("created_at")))[: len(jobs) - 200]:
                    jobs.pop(stale, None)
            self._save_locked()
            return deepcopy(job), True

    def update_job(self, job_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        clean = json.loads(redact_secrets(json.dumps(updates)))
        with self._lock:
            if job_id not in self._state["jobs"]:
                return None
            self._state["jobs"][job_id].update(clean)
            self._save_locked()
            return deepcopy(self._state["jobs"][job_id])

    def last_test_job(self) -> dict[str, Any] | None:
        with self._lock:
            tests = [j for j in self._state["jobs"].values() if j.get("kind") == "test"]
            if not tests:
                return None
            latest = max(tests, key=lambda j: str(j.get("created_at")))
            # Return a compact summary matching staging's self-test panel.
            return {
                "pending": latest.get("status") == "running",
                "ok": latest.get("ok"),
                "model": latest.get("served_model"),
                "reply": latest.get("reply"),
                "status": latest.get("http_status"),
                "message": latest.get("message"),
                "attempts": latest.get("attempts") or [],
                "category": latest.get("category"),
                "source": latest.get("source"),
                "job": latest.get("job"),
                "results": latest.get("results") or {},
            }
