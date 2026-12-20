"""The language-model call ledger in PostgreSQL."""

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.llm_calls import LlmCall


class PostgresLlmCallLog:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def record(self, call: LlmCall) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                "INSERT INTO llm_calls (id, trace_id, purpose, model, prompt_id, prompt_version, "
                "prompt_sha256, started_at, seconds, prompt_tokens, completion_tokens, finish_reason, "
                "status, error, details) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15::jsonb) "
                "ON CONFLICT (id) DO NOTHING",
                call.call_id, call.trace_id[:100], call.purpose[:40], call.model[:200], call.prompt_id,
                call.prompt_version, call.prompt_sha256, call.started_at, call.seconds, call.prompt_tokens,
                call.completion_tokens, call.finish_reason, call.status, call.error[:500], call.details,
            )  # fmt: skip

    async def for_trace(self, trace_id: str) -> list[LlmCall]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT * FROM llm_calls WHERE trace_id = $1 ORDER BY started_at, id", trace_id
            )
        return [
            LlmCall(
                r["id"], r["trace_id"], r["purpose"], r["model"], r["prompt_id"], r["prompt_version"],
                r["prompt_sha256"], r["started_at"], r["seconds"], r["prompt_tokens"], r["completion_tokens"],
                r["finish_reason"], r["status"], r["error"], dict(r["details"]),
            )
            for r in rows
        ]  # fmt: skip
