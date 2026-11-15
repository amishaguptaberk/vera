"""Per-specialist tool gateway: scope is enforced here and every call is recorded."""

import time
from typing import Any

from vera_domain.specialists import ReadField, SpecialistSpec

DOCUMENT_TOOLS = frozenset(
    {"search_case_documents", "read_document_passage", "get_document_metadata"}
)
PASSAGE_FIELD = "passage:"


class ScopeViolation(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class ToolGateway:
    """`documents` is the step's document backend (vera_api.retrieval.DocumentTools), bound to
    the specialist's case and document records; None when the step has no documents."""

    def __init__(
        self,
        spec: SpecialistSpec,
        case_id: str,
        read_field: ReadField,
        documents: Any | None = None,
    ) -> None:
        self.spec = spec
        self.case_id = case_id
        self._read_field = read_field
        self._documents = documents
        self.calls: list[dict[str, Any]] = []  # recorded on the step, violations included

    def _check(self, tool: str, record_id: str | None) -> None:
        if tool not in self.spec.allowed_tools:
            self._violate(tool, record_id, f"tool {tool!r} is not allowed for {self.spec.name}")
        if record_id is not None and record_id not in self.spec.allowed_record_ids(self.case_id):
            self._violate(
                tool, record_id, f"record {record_id!r} is outside the scope of {self.spec.name}"
            )

    def _violate(self, tool: str, record_id: str | None, message: str) -> None:
        self.calls.append(
            {"tool": tool, "record_id": record_id, "outcome": "scope_violation", "message": message}
        )
        raise ScopeViolation(message)

    def read_field(self, record_id: str, field: str) -> tuple[Any, int]:
        """Scoped read; also the reader the grounding validator uses. A passage field resolves
        only for a passage this step retrieved, of this record, on its current version."""
        self._check("read_field", record_id)
        if field.startswith(PASSAGE_FIELD):
            if self._documents is None:
                raise LookupError(f"{record_id} has no retrievable passages")
            try:
                value, version = self._documents.resolve(record_id, field)
            except LookupError as exc:
                self.calls.append(
                    {
                        "tool": "cite_passage",
                        "record_id": record_id,
                        "field": field,
                        "outcome": "citation_rejected",
                        "message": str(exc),
                    }
                )
                raise
        else:
            value, version = self._read_field(record_id, field)
        self.calls.append(
            {"tool": "read_field", "record_id": record_id, "field": field, "outcome": "ok"}
        )
        return value, version

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute a model-requested tool call; the result goes back to the model as data."""
        rid = arguments.get("record_id")
        self._check(tool, str(rid) if rid is not None else None)
        if tool in DOCUMENT_TOOLS:
            return self._document_call(tool, arguments)
        if tool != "read_field":
            raise ScopeViolation(f"unknown tool {tool!r}")
        try:
            value, version = self.read_field(arguments["record_id"], arguments["field"])
        except (KeyError, LookupError):
            return {"error": "not_found"}
        return {"value": value, "version": version}

    def _document_call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._documents is None:
            return {"error": "no_documents"}
        started = time.perf_counter()
        out: dict[str, Any] = self._documents.call(tool, arguments)
        # Recorded without document text: ids, counts, status and latency only.
        self.calls.append(
            {
                "tool": tool,
                "record_id": arguments.get("record_id"),
                "outcome": out.get("error") or out.get("status") or "ok",
                "results": len(out.get("results", [])),
                "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            }
        )
        return out
