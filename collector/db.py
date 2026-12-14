"""Supabase reads/writes through PostgREST with the service key (bypasses RLS). Collector only."""
import time
import uuid

import httpx

from . import config, logger

PAGE = 1000  # Supabase's default max rows per request
RETRY_WAITS = (0.5, 1.5, 3.0)


def chunks(items, size: int = 100):
    """Keep PostgREST URL filters well below URI length limits."""
    seq = list(items)
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def pg_in(values, *, uuid_only: bool = False) -> str:
    """Quote & escape PostgREST in.() values so scraped IDs cannot inject filter syntax."""
    encoded = []
    for v in values:
        if uuid_only:
            encoded.append(f'"{uuid.UUID(str(v))}"')
        elif isinstance(v, int) and not isinstance(v, bool):
            encoded.append(str(v))
        else:
            s = str(v).replace("\\", "\\\\").replace('"', '\\"')
            encoded.append(f'"{s}"')
    return f"in.({','.join(encoded)})"


class Db:
    def __init__(self):
        config.validate_runtime_env()
        key = config.SUPABASE_SERVICE_ROLE_KEY
        self.http = httpx.Client(
            base_url=config.SUPABASE_URL.rstrip("/") + "/rest/v1",
            timeout=30,
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self.http.close()

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Retry transient PostgREST 5xx/429/network errors; never retry 4xx client errors."""
        for attempt in range(len(RETRY_WAITS) + 1):
            try:
                r = self.http.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                if attempt == len(RETRY_WAITS):
                    logger.exception("postgrest_transport_failed", exc, method=method, path=path)
                    raise
                time.sleep(RETRY_WAITS[attempt])
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == len(RETRY_WAITS):
                    return r
                time.sleep(RETRY_WAITS[attempt])
                continue
            return r
        raise RuntimeError("unreachable")

    def select_all(self, table: str, **params) -> list[dict]:
        rows, start = [], 0
        while True:
            r = self._request(
                "GET",
                f"/{table}",
                params=params,
                headers={"Range-Unit": "items", "Range": f"{start}-{start + PAGE - 1}"},
            )
            r.raise_for_status()
            batch = r.json()
            rows += batch
            if len(batch) < PAGE:
                return rows
            start += PAGE

    def post(self, table: str, rows: list[dict], on_conflict: str | None = None):
        if not rows:
            return
        prefer = "return=minimal" + (",resolution=merge-duplicates" if on_conflict else "")
        params = {"on_conflict": on_conflict} if on_conflict else None
        r = self._request("POST", f"/{table}", params=params, json=rows, headers={"Prefer": prefer})
        if r.status_code >= 300:
            raise RuntimeError(f"{table} write failed: {r.status_code} {r.text[:300]}")

    def patch(self, table: str, params: dict, json_body: dict):
        r = self._request("PATCH", f"/{table}", params=params, json=json_body)
        if r.status_code >= 300:
            raise RuntimeError(f"{table} patch failed: {r.status_code} {r.text[:300]}")
        return r

    def delete(self, table: str, params: dict):
        r = self._request("DELETE", f"/{table}", params=params)
        if r.status_code >= 300:
            raise RuntimeError(f"{table} delete failed: {r.status_code} {r.text[:300]}")
        return r

    def rpc(self, fn: str, **args):
        r = self._request("POST", f"/rpc/{fn}", json=args)
        if r.status_code >= 300:
            raise RuntimeError(f"rpc {fn} failed: {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    def acquire_lock(self, name: str, holder_id: str, ttl_seconds: int = 900) -> bool:
        return bool(self.rpc("acquire_collector_lock", p_name=name, p_holder=holder_id, p_ttl_seconds=ttl_seconds))

    def release_lock(self, name: str, holder_id: str) -> None:
        self.rpc("release_collector_lock", p_name=name, p_holder=holder_id)

    def log_run(self, source: str, found: int, new: int, duration_ms: int, error: str | None):
        self.post("source_runs", [{"source": source, "events_found": found, "new_events": new,
                                   "duration_ms": duration_ms, "error_text": error}])
