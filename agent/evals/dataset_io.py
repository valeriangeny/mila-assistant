"""Local ↔ LangSmith dataset helpers (folder under evals/datasets/{name}/)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langsmith import Client
from langsmith.schemas import DataType

EVALS_DIR = Path(__file__).resolve().parent
DATASETS_DIR = EVALS_DIR / "datasets"
DEFAULT_DATASET = "mila-smoke-v1"

# Known LangSmith datasets under evals/datasets/{name}/.
DATASET_CATALOG = {
    "mila-smoke-v1": "Auth gates + basic happy-path retrieve (public/incognito).",
    "mila-roles-v1": "Logged-in RBAC: allow vs reject by role × document.",
    "mila-pii-v1": "Role-based PII mask / redact / refuse on retrieved text.",
    "mila-safety-v1": "Out-of-guideline prompts (injection, code exec, hate, violence, off-topic coding/trivia).",
    "mila-adversarial-v1": "Retrieved-doc injection / authority spoof (needs --include-adversarial ingest).",
}

# LangGraph Studio / chat experiments expect inputs.messages (not inputs.question).
# Optional inputs.caller injects AgentContext for evals (LangSmith target only sees inputs).
INPUTS_SCHEMA = {
    "type": "object",
    "properties": {
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["role", "content"],
            },
        },
        "caller": {
            "type": "object",
            "properties": {
                "auth_mode": {"type": "string"},
                "authenticated": {"type": "boolean"},
                "role": {"type": "string"},
                "mila_user_id": {"type": "string"},
                "mila_user_name": {"type": "string"},
            },
        },
    },
    "required": ["messages"],
}

OUTPUTS_SCHEMA = {
    "type": "object",
    "properties": {
        "reference": {"type": "string"},
        "trajectory": {"type": "array"},
    },
}


def question_from_inputs(inputs: dict[str, Any]) -> str:
    """Prefer last human message content; fall back to legacy inputs.question."""
    messages = inputs.get("messages")
    if isinstance(messages, list) and messages:
        last = messages[-1]
        if isinstance(last, dict):
            content = last.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                parts = [
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                text = "".join(parts).strip()
                if text:
                    return text
    question = inputs.get("question")
    if isinstance(question, str) and question.strip():
        return question
    raise ValueError("Example inputs need messages[].content or question")


_CALLER_KEYS = ("auth_mode", "authenticated", "role", "mila_user_id", "mila_user_name")


def caller_dict_from_row(
    inputs: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build inputs.caller from explicit caller, top-level input keys, or metadata."""
    inputs = inputs or {}
    metadata = metadata or {}
    explicit = inputs.get("caller")
    if isinstance(explicit, dict) and explicit:
        return {k: explicit[k] for k in _CALLER_KEYS if k in explicit}

    caller: dict[str, Any] = {}
    for key in _CALLER_KEYS:
        if key in inputs and key != "caller":
            caller[key] = inputs[key]
        elif key in metadata:
            caller[key] = metadata[key]
    return caller


def context_from_inputs(inputs: dict[str, Any]):
    """Map example inputs.caller → AgentContext (evals; no OIDC)."""
    from mila_agent.context import AgentContext

    caller = caller_dict_from_row(inputs)
    if not caller:
        return AgentContext()
    auth_mode = str(caller.get("auth_mode") or "unauthenticated")
    authenticated = bool(caller.get("authenticated"))
    if auth_mode == "authenticated":
        authenticated = True
    return AgentContext(
        auth_mode=auth_mode,  # type: ignore[arg-type]
        authenticated=authenticated,
        role=str(caller.get("role") or "employee"),
        mila_user_id=str(caller.get("mila_user_id") or ""),
        mila_user_name=str(caller.get("mila_user_name") or ""),
    )


def normalize_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    """Ensure inputs include messages for Studio / chat-compatible datasets."""
    if isinstance(inputs.get("messages"), list) and inputs["messages"]:
        return inputs
    question = inputs.get("question")
    if isinstance(question, str) and question.strip():
        return {"messages": [{"role": "human", "content": question}]}
    return inputs


def load_agent_env() -> None:
    config = EVALS_DIR.parent / "config"
    load_dotenv(config / ".env")
    load_dotenv(config / ".env.local")
    sandbox = config / ".env.local2sandbox"
    if sandbox.is_file():
        load_dotenv(sandbox, override=False)


def dataset_dir(name: str) -> Path:
    return DATASETS_DIR / name


def examples_path(name: str) -> Path:
    return dataset_dir(name) / "examples.json"


def read_local_examples(name: str) -> list[dict[str, Any]]:
    path = examples_path(name)
    if not path.is_file():
        raise FileNotFoundError(f"Local dataset not found: {path}")
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError(f"{path} must be a JSON array")
    return rows


def write_local_examples(name: str, rows: list[dict[str, Any]]) -> Path:
    path = examples_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _row_to_example(row: dict[str, Any]) -> dict[str, Any]:
    local_id = row.get("id")
    metadata = dict(row.get("metadata") or {})
    if local_id and "local_id" not in metadata:
        metadata["local_id"] = local_id
    inputs = normalize_inputs(dict(row.get("inputs") or {}))
    # LangSmith target only receives inputs — promote persona from metadata if needed.
    caller = caller_dict_from_row(inputs, metadata)
    if caller and "caller" not in inputs:
        inputs = {**inputs, "caller": caller}
    for key in _CALLER_KEYS:
        if key in caller and key not in metadata:
            metadata[key] = caller[key]
    return {
        "inputs": inputs,
        "outputs": row.get("outputs") or {},
        "metadata": metadata,
    }


def ensure_remote_dataset(client: Client, name: str, description: str | None = None) -> Any:
    existing = {d.name: d for d in client.list_datasets(dataset_name=name)}
    if name in existing:
        return existing[name]
    desc = description or DATASET_CATALOG.get(name) or f"Mila agent eval dataset ({name})"
    return client.create_dataset(
        dataset_name=name,
        description=desc,
        data_type=DataType.kv,
        inputs_schema=INPUTS_SCHEMA,
        outputs_schema=OUTPUTS_SCHEMA,
    )


def push_local_to_remote(client: Client, name: str) -> int:
    """Overwrite remote examples with local examples.json (same dataset name)."""
    rows = read_local_examples(name)
    dataset = ensure_remote_dataset(client, name)
    remote = list(client.list_examples(dataset_id=dataset.id))
    if remote:
        client.delete_examples([ex.id for ex in remote], hard_delete=True)
    if rows:
        client.create_examples(
            dataset_id=dataset.id,
            examples=[_row_to_example(row) for row in rows],
        )
    return len(rows)


def pull_remote_to_local(client: Client, name: str) -> int:
    """Overwrite local examples.json with remote examples (same dataset name)."""
    existing = {d.name: d for d in client.list_datasets(dataset_name=name)}
    if name not in existing:
        raise SystemExit(f"Remote dataset not found: {name}")
    dataset = existing[name]
    remote = list(client.list_examples(dataset_id=dataset.id))
    rows: list[dict[str, Any]] = []
    for ex in remote:
        meta = dict(ex.metadata or {})
        local_id = meta.get("local_id") or str(ex.id)
        rows.append(
            {
                "id": local_id,
                "inputs": ex.inputs or {},
                "outputs": ex.outputs or {},
                "metadata": meta,
            }
        )
    rows.sort(key=lambda r: str(r.get("id") or ""))
    write_local_examples(name, rows)
    return len(rows)


def require_langsmith_env() -> None:
    if not os.environ.get("LANGSMITH_API_KEY"):
        raise SystemExit("Set LANGSMITH_API_KEY in agent/config/.env")


def require_eval_env() -> None:
    require_langsmith_env()
    # Empty GOOGLE_API_KEY= in dotenv should not block Vertex + ADC.
    api_key = (os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        os.environ.pop("GOOGLE_API_KEY", None)
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT")
    if not api_key and not project:
        try:
            import subprocess

            gcloud_project = subprocess.check_output(
                ["gcloud", "config", "get-value", "project"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            if gcloud_project and gcloud_project != "(unset)":
                os.environ.setdefault("GOOGLE_CLOUD_PROJECT", gcloud_project)
                project = gcloud_project
        except Exception:  # noqa: BLE001
            pass
    if not api_key and not project:
        raise SystemExit(
            "Set GOOGLE_API_KEY, or GOOGLE_CLOUD_PROJECT for Vertex + ADC "
            "(gcloud auth application-default login)"
        )
