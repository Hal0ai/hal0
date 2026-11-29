"""``hal0 memory migrate fold-in`` end to end against a fake engine (ADR-0058 decision 7a).

Modelled on the embedder switch's fake (``test_embedder_switch.py``): the
engine is an ``httpx.MockTransport`` behind the real ``HindsightRestClient``,
it keeps banks in memory, and it answers the routes the fold-in uses the way
hindsight-api 1.2.0 does. Its export writes the real archive layout, and its
merge import follows ``engine/transfer/importer.py``: ``skip`` leaves a
document id the bank has, an observation lands only when every source fact
landed in the same call, a mental model whose id the bank has is dropped
(``ON CONFLICT DO NOTHING``), and no directive is taken. The host (drop-ins,
restarts, the engine's environment) is injected, and every step lands in one
ordered event list. A run is stopped at an exact point through its ``hook``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import re
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from hal0.memory import bank_layout, write_gate
from hal0.memory import embedder_switch as es
from hal0.memory import engine_maintenance as em
from hal0.memory import fold_in as fi
from hal0.memory import knowledge_pages as kp_ids
from hal0.memory.embedder_record import Embedder
from hal0.memory.hindsight_client import HindsightRestClient

NORMAL_PORT = 9177
PRIVATE_PORT = 45124
BGE = Embedder("local", "BAAI/bge-small-en-v1.5")
SHIPPED_UNIT = "# /etc/systemd/system/hindsight-api.service\n" + (
    Path(__file__).resolve().parents[2] / "installer/systemd/hindsight-api.service"
).read_text(encoding="utf-8")

#: The ``mental_models`` columns hindsight-api 1.2.0 declares NOT NULL on
#: Postgres: alembic ``n9i0j1k2l3m4`` (name, source_query, content,
#: last_refreshed_at, created_at; the table was ``pinned_reflections``) and
#: ``v7q8r9s0t1u2`` (max_tokens, trigger). Written from the engine's
#: migrations, not from the fold-in's own list.
MM_NOT_NULL = frozenset(
    {"name", "source_query", "content", "last_refreshed_at", "created_at", "max_tokens", "trigger"}
)

FAST = em.Timeouts(
    poll_s=0.0,
    export_s=5.0,
    settle_s=3.0,
    health_s=3.0,
    restore_floor_s=6.0,
    restore_factor=1.0,
    quiet_s=3.0,
    engine_ops_s=6.0,
    delete_s=5.0,
    http_s=5.0,
)


class Killed(BaseException):
    """A ``kill -9``: nothing runs after it."""


def fact(text: str, *tags: str) -> dict[str, Any]:
    return {"text": text, "fact_type": "world", "tags": list(tags), "metadata": {}}


def doc(doc_id: str, *facts: dict[str, Any], tags: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "id": doc_id,
        "original_text": doc_id,
        "tags": list(tags),
        "chunks": [],
        "facts": list(facts),
    }


def empty_bank() -> dict[str, Any]:
    return {"docs": {}, "obs": [], "models": {}, "pages": [], "directives": []}


class FakeEngine:
    """hindsight-api 1.2.0, as far as the fold-in can tell."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.banks: dict[str, dict[str, Any]] = {}
        self.port = NORMAL_PORT
        self.reachable = True
        self.ops: dict[str, dict[str, Any]] = {}
        self.files: dict[str, bytes] = {}
        self.restarts = 0
        #: Banks whose next import fails part-way: the first document lands.
        self.fail_import: set[str] = set()
        #: Banks whose next import fails after its mental models, before its pages
        #: (hindsight-api 1.2.0 writes them with no transaction around them).
        self.fail_pages: set[str] = set()
        #: Banks whose next import fails at its first mental model, as a NOT NULL
        #: violation does, after its documents landed.
        self.fail_models: set[str] = set()
        #: Banks whose import stays ``processing`` until :meth:`finish`.
        self.hold_import: set[str] = set()
        #: Per bank: queued retains (``pending``), counted and listed.
        self.queue: dict[str, int] = {}
        #: Per bank: the engine's own live operations (a refresh that never ends).
        self.own_ops: dict[str, list[dict[str, Any]]] = {}
        #: Facts the export leaves out (they belong to no document).
        self.orphans: dict[str, int] = {}
        self.imports: list[tuple[str, dict[str, Any]]] = []
        #: Per bank: manifest fields the export adds (attachment_count, ...).
        self.manifest_extra: dict[str, dict[str, Any]] = {}
        #: Per bank: the next import lands this many facts more (or, negative,
        #: fewer) than its archive carries, every id present all the same.
        self.skew_import: dict[str, int] = {}
        #: Banks whose next import puts every page at the root, as an engine
        #: that dropped ``parent_id`` would.
        self.pages_at_root: set[str] = set()
        #: Called just before a folder POST is served: a writer racing the fold-in.
        self.before_folder_post: Any = None
        #: Per bank: mental_model_history rows the export carries.
        self.model_history: dict[str, list[dict[str, Any]]] = {}
        #: Per bank: its config overrides (``PATCH .../config`` merges top-level keys).
        self.config: dict[str, dict[str, Any]] = {}
        #: ``features.bank_config_api`` on ``/version``.
        self.bank_config_api = True

    # ── state ──

    def counts(self, bank: str) -> dict[str, int]:
        b = self.banks[bank]
        return {
            "facts": sum(len(d["facts"]) for d in b["docs"].values()) + self.orphans.get(bank, 0),
            "observations": len(b["obs"]),
            "mental_models": len(b["models"]),
            "directives": len(b["directives"]),
            "documents": len(b["docs"]),
        }

    def all_tags(self, bank: str) -> list[str]:
        b = self.banks[bank]
        out = [t for d in b["docs"].values() for t in d["tags"]]
        out += [t for d in b["docs"].values() for f in d["facts"] for t in f["tags"]]
        out += [t for o in b["obs"] for t in o["tags"]]
        out += [t for m in b["models"].values() for t in m.get("tags") or []]
        return out

    # ── export and merge ──

    def _export(self, bank: str) -> bytes:
        b = self.banks[bank]
        docs = list(b["docs"].values())
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "archive_type": "bank",
                        "source_bank_id": bank,
                        "document_count": len(docs),
                        "fact_count": sum(len(d["facts"]) for d in docs),
                        "observation_count": len(b["obs"]),
                        "directive_count": len(b["directives"]),
                        "mental_model_count": len(b["models"]),
                        "knowledge_page_count": 0,
                        **self.manifest_extra.get(bank, {}),
                    }
                ),
            )
            if bank in self.model_history:
                zf.writestr("mental_model_history.json", json.dumps(self.model_history[bank]))
            for i, d in enumerate(docs):
                zf.writestr(f"documents/{i:06d}.json", json.dumps(d))
            zf.writestr("observations.json", json.dumps(b["obs"]))
            zf.writestr("mental_models.json", json.dumps(list(b["models"].values())))
            zf.writestr("knowledge_pages.json", json.dumps(b["pages"]))
            zf.writestr("directives.json", json.dumps(b["directives"]))
        return buf.getvalue()

    def _merge(self, bank: str, data: bytes, conflict: str) -> dict[str, Any]:
        assert conflict == "skip", "the fold-in only ever merges with skip"
        target = self.banks[bank]
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            docs = [
                json.loads(zf.read(n))
                for n in sorted(n for n in names if n.startswith("documents/"))
            ]
            obs = json.loads(zf.read("observations.json")) if "observations.json" in names else []
            models = (
                json.loads(zf.read("mental_models.json")) if "mental_models.json" in names else []
            )
            pages = (
                json.loads(zf.read("knowledge_pages.json"))
                if "knowledge_pages.json" in names
                else []
            )
            assert "directives.json" not in names
        landed: set[str] = set()
        fail = bank in self.fail_import
        for i, d in enumerate(docs):
            if fail and i >= 1:
                self.fail_import.discard(bank)
                return {"status": "failed", "error_message": "worker died"}
            if d["id"] in target["docs"]:
                continue
            target["docs"][d["id"]] = d
            landed.add(d["id"])
        skew = self.skew_import.pop(bank, 0)
        if skew and landed:
            facts = target["docs"][sorted(landed)[0]]["facts"]
            if skew > 0:
                facts.extend(fact(f"extra {i}") for i in range(skew))
            else:
                del facts[skew:]
        # ``_import_observations``: an observation lands only when every source
        # document landed in this very call; its source facts are then stamped
        # ``consolidated_at = COALESCE(consolidated_at, now())``. The facts keep
        # the stamps the archive carries (``restore_fact_lifecycle``).
        for o in obs:
            if all(s["document_id"] in landed for s in o["sources"]):
                target["obs"].append(o)
                for s in o["sources"]:
                    stamped = target["docs"][s["document_id"]]["facts"][s["fact_index"]]
                    stamped["consolidated_at"] = stamped.get("consolidated_at") or "imported"
        # hindsight-api writes model rows verbatim with no transaction around
        # them, after the documents: a NULL in a NOT NULL column fails the
        # insert and leaves the documents landed.
        for m in models:
            nulls = sorted(k for k in MM_NOT_NULL if k in m and m[k] is None)
            if bank in self.fail_models:
                self.fail_models.discard(bank)
                nulls = ["last_refreshed_at"]
            if nulls:
                return {
                    "status": "failed",
                    "error_message": "NotNullViolationError: null value in column "
                    f'"{nulls[0]}" of relation "mental_models" violates not-null constraint',
                }
        for m in models:
            target["models"].setdefault(m["id"], m)
        if bank in self.fail_pages and pages:
            self.fail_pages.discard(bank)
            return {"status": "failed", "error_message": "died before the pages"}
        return self._restore_pages(bank, pages)

    def _restore_pages(self, bank: str, pages: list[dict[str, Any]]) -> dict[str, Any]:
        """``_restore_knowledge_pages`` in ``engine/transfer/importer.py``.

        A node id another bank holds gets a fresh id; a ``parent_id`` is kept
        only when the parent is in the archive; parents go first; a row whose
        id the bank has, or a page whose name its folder has for a page
        (``uq_kp_folder_pagename``, ``WHERE kind = 'page'``), is dropped
        (``ON CONFLICT DO NOTHING``);
        a parent that is not there fails the insert (``fk_kp_parent``).
        """
        target = self.banks[bank]
        elsewhere = {str(p["id"]) for b, v in self.banks.items() if b != bank for p in v["pages"]}
        id_map = {
            str(p["id"]): (f"kp-fresh{len(self.ops)}{i}" if str(p["id"]) in elsewhere else p["id"])
            for i, p in enumerate(pages)
        }
        placed = {str(p.get("id")) for p in target["pages"]}
        ordered: list[dict[str, Any]] = []
        remaining = list(pages)
        while remaining:
            ready = [
                p
                for p in remaining
                if not p.get("parent_id")
                or p["parent_id"] not in id_map
                or any(o["id"] == p["parent_id"] for o in ordered)
            ]
            if not ready:
                ready = remaining
            ordered.extend(ready)
            remaining = [p for p in remaining if p not in ready]
        for page in ordered:
            row = dict(page)
            row["id"] = id_map[str(page["id"])]
            parent = page.get("parent_id")
            row["parent_id"] = id_map.get(parent) if parent else None
            if bank in self.pages_at_root and row.get("kind") == "page":
                row["parent_id"] = None
            if row["id"] in placed:
                continue
            if row["parent_id"] and row["parent_id"] not in placed:
                return {"status": "failed", "error_message": "ForeignKeyViolation fk_kp_parent"}
            if row.get("kind") == "page" and any(
                o.get("kind") == "page"
                and (o.get("parent_id") or "") == (row["parent_id"] or "")
                and str(o.get("name")).lower() == str(row.get("name")).lower()
                for o in target["pages"]
            ):
                continue
            target["pages"].append(row)
            placed.add(row["id"])
        return {"status": "completed"}

    def tree(self, bank: str) -> list[dict[str, Any]]:
        """The engine's tree: nodes nested, a page with its model's tags and trigger."""
        b = self.banks[bank]
        nodes: dict[str, dict[str, Any]] = {}
        for p in b["pages"]:
            node = {**p, "children": []}
            if p.get("kind") == "page":
                model = b["models"].get(p.get("mental_model_id")) or {}
                trigger = model.get("trigger")
                node["tags"] = list(model.get("tags") or [])
                node["trigger"] = json.loads(trigger) if isinstance(trigger, str) else trigger
            nodes[str(p["id"])] = node
        roots = []
        for p in b["pages"]:
            parent = p.get("parent_id")
            if parent and parent in nodes:
                nodes[parent]["children"].append(nodes[str(p["id"])])
            else:
                roots.append(nodes[str(p["id"])])
        return roots

    def delete_document(self, bank: str, doc_id: str) -> None:
        """``MemoryEngine.delete_document``: the document, its facts and their observations.

        Every observation resting on one of its facts goes with it
        (``delete_stale_observations`` in ``engine/memories/pg/writes.py``), and
        the surviving co-source facts of those observations, in other
        documents, get ``consolidated_at = NULL`` so consolidation takes them
        up again.
        """
        b = self.banks[bank]
        del b["docs"][doc_id]
        gone = [o for o in b["obs"] if any(s["document_id"] == doc_id for s in o["sources"])]
        b["obs"] = [o for o in b["obs"] if o not in gone]
        for o in gone:
            for s in o["sources"]:
                if s["document_id"] != doc_id and s["document_id"] in b["docs"]:
                    b["docs"][s["document_id"]]["facts"][s["fact_index"]]["consolidated_at"] = None

    def unconsolidated(self, bank: str) -> set[tuple[str, int]]:
        """``(document, fact index)`` of every fact consolidation would take up."""
        return {
            (d["id"], i)
            for d in self.banks[bank]["docs"].values()
            for i, f in enumerate(d["facts"])
            if f.get("consolidated_at") is None and f.get("consolidation_failed_at") is None
        }

    def finish(self, op_id: str) -> None:
        op = self.ops[op_id]
        op.update(op.pop("land")())

    # ── the transport ──

    def _page(self, key: str, rows: list[Any], params: dict[str, str]) -> httpx.Response:
        offset, limit = int(params.get("offset", 0)), int(params.get("limit", 100))
        return httpx.Response(200, json={key: rows[offset : offset + limit], "total": len(rows)})

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if not self.reachable or request.url.port != self.port:
            raise httpx.ConnectError("connection refused", request=request)
        method, path, params = request.method, request.url.path, dict(request.url.params)
        if path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        if path == "/version":
            return httpx.Response(
                200,
                json={
                    "api_version": "1.2.0",
                    "features": {
                        "document_export_api": True,
                        "document_import_api": True,
                        "bank_config_api": self.bank_config_api,
                    },
                },
            )
        if path == "/v1/default/banks":
            q = params.get("q", "").lower()
            rows = [
                {"bank_id": b, "last_document_at": "doc-" + "|".join(sorted(v["docs"]))}
                for b, v in self.banks.items()
                if q in b.lower()
            ]
            return self._page("banks", rows, params)
        if path.startswith("/v1/default/files/download/"):
            return httpx.Response(200, content=self.files[path.rsplit("/", 1)[-1]])
        m = re.fullmatch(r"/v1/default/banks/([^/]+)(/.*)?", path)
        assert m, f"unexpected {method} {path}"
        bank, rest = m.group(1), m.group(2) or ""
        if method == "PUT" and rest == "":
            self.events.append(f"create:{bank}")
            self.banks.setdefault(bank, empty_bank())
            return httpx.Response(200, json={"bank_id": bank})
        if rest.startswith("/operations/"):
            op = self.ops.get(rest.rsplit("/", 1)[-1])
            public = {k: v for k, v in (op or {}).items() if k != "land"}
            return httpx.Response(200, json=public or {"status": "not_found"})
        if bank not in self.banks:
            return httpx.Response(404, json={"detail": "bank not found"})
        b = self.banks[bank]
        if rest == "/transfer/export" and method == "POST":
            self.events.append(f"export:{bank}")
            key = f"exp{len(self.files)}"
            self.files[key] = self._export(bank)
            self.ops[key] = {
                "status": "completed",
                "result_metadata": {"download_url": f"/v1/default/files/download/{key}"},
            }
            return httpx.Response(202, json={"operation_id": key})
        if rest == "/transfer/import" and method == "POST":
            assert params == {"mode": "merge", "document_conflict": "skip"}, params
            body = request.content
            start = body.index(b"PK\x03\x04")
            end = body.rindex(b"PK\x05\x06") + 22
            data = body[start:end]
            op_id = f"imp{len(self.ops)}"
            self.events.append(f"import:{bank}")
            self.imports.append((bank, fi._read_archive(data)))
            if bank in self.hold_import:
                self.ops[op_id] = {
                    "status": "processing",
                    "land": lambda: self._merge(bank, data, params["document_conflict"]),
                }
            else:
                self.ops[op_id] = self._merge(bank, data, params["document_conflict"])
            return httpx.Response(202, json={"operation_id": op_id})
        if rest == "/stats":
            c = self.counts(bank)
            return httpx.Response(
                200,
                json={
                    "total_documents": c["documents"],
                    "nodes_by_fact_type": {"world": c["facts"], "observation": c["observations"]},
                    "total_observations": c["observations"],
                    "total_nodes": c["facts"] + c["observations"],
                    "operations_by_status": {
                        "pending": self.queue.get(bank, 0)
                        + sum(o["status"] == "pending" for o in self.own_ops.get(bank, [])),
                        "processing": sum(
                            o["status"] == "processing" for o in self.own_ops.get(bank, [])
                        ),
                    },
                    "pending_consolidation": 0,
                },
            )
        if rest == "/mental-models":
            return self._page("items", list(b["models"].values()), params)
        if rest == "/directives":
            return self._page("items", b["directives"], params)
        if rest == "/config":
            overrides = self.config.setdefault(bank, {})
            if method == "PATCH":
                updates = json.loads(request.content)["updates"]
                self.events.append(f"config:{bank}:{','.join(sorted(updates))}")
                overrides.update(updates)
            defaults = {"retain_chunk_size": 3000, "mental_model_min_refresh_interval_seconds": 0}
            return httpx.Response(
                200,
                json={"bank_id": bank, "config": {**defaults, **overrides}, "overrides": overrides},
            )
        if rest == "/knowledge-base/tree":
            return httpx.Response(200, json={"roots": self.tree(bank)})
        if rest == "/knowledge-base/folders" and method == "POST":
            body = json.loads(request.content)
            folder = {
                "id": f"kf-made{len(b['pages'])}",
                "kind": "folder",
                "name": body["name"],
                "parent_id": body.get("parent_id"),
            }
            # ``create_knowledge_folder`` checks no name: a second folder of
            # one name is created like the first.
            if self.before_folder_post is not None:
                self.before_folder_post(bank)
            self.events.append(f"folder:{bank}:{body['name']}")
            b["pages"].append(folder)
            return httpx.Response(201, json={**folder, "children": []})
        if rest.startswith("/documents/") and method == "DELETE":
            doc_id = unquote(rest[len("/documents/") :])
            if doc_id not in b["docs"]:
                return httpx.Response(404, json={"detail": "document not found"})
            self.events.append(f"delete:{bank}:{doc_id}")
            self.delete_document(bank, doc_id)
            return httpx.Response(200, json={"success": True})
        if rest == "/documents":
            rows = [{"id": d["id"], "tags": d["tags"]} for d in b["docs"].values()]
            return self._page("items", rows, params)
        if rest == "/memories/list":
            rows = [
                {
                    "id": f"{d['id']}#{i}",
                    "document_id": d["id"],
                    "tags": f["tags"],
                    "text": f["text"],
                }
                for d in b["docs"].values()
                for i, f in enumerate(d["facts"])
            ]
            if params.get("type") == "observation":
                obs = [
                    {
                        "id": f"o{i}",
                        "text": o["text"],
                        "tags": o["tags"],
                        "source_memory_ids": [
                            f"{s['document_id']}#{s['fact_index']}" for s in o["sources"]
                        ],
                    }
                    for i, o in enumerate(b["obs"])
                ]
                return self._page("items", obs, params)
            return self._page("items", rows if params.get("type") == "world" else [], params)
        if rest == "/operations":
            rows = [
                {"id": f"r{i}", "operation_type": "retain", "status": "pending"}
                for i in range(self.queue.get(bank, 0))
            ] + [dict(o) for o in self.own_ops.get(bank, [])]
            if "status" in params:
                rows = [r for r in rows if r["status"] == params["status"]]
            return self._page("operations", rows, params)
        raise AssertionError(f"unexpected {method} {path}")


class Host:
    """The box: drop-ins, restarts, the engine's environment."""

    def __init__(self, events: list[str], engine: FakeEngine) -> None:
        self.events, self.engine = events, engine
        self.dropin_port: int | None = None
        self.api_restarts = 0
        self.api_error: str | None = None

    def listener(self, port: int) -> dict[str, Any]:
        if self.engine.reachable and self.engine.port == port:
            return {"owner": "unit", "holder": "hindsight-api", "pid": 100 + self.engine.restarts}
        return {"owner": "none", "holder": None, "pid": None}

    def isolate(self, port: int, _run: str) -> dict[str, Any]:
        self.events.append("isolate")
        self.dropin_port = port
        return {"error": None}

    def release(self) -> dict[str, Any]:
        self.events.append("release")
        self.dropin_port = None
        return {"error": None}

    def apply_dropin(self, embedder: Embedder) -> dict[str, Any]:
        self.events.append(f"engine:{embedder.model}")
        self.engine.restarts += 1
        self.engine.port = self.dropin_port or NORMAL_PORT
        return {"error": None, "restarted": True}

    def evidence(self) -> dict[str, Any]:
        return {"live": BGE._asdict()}

    def restart_api(self) -> dict[str, Any]:
        self.events.append("restart-api")
        self.api_restarts += 1
        return {"error": self.api_error} if self.api_error else {}


def memory_config(**kw: Any) -> SimpleNamespace:
    return SimpleNamespace(
        bank=kw.get("bank", "hal0:shared"),
        private_bank="hal0:private",
        compat=SimpleNamespace(shared_document_prefixes=["git:"]),
        projects=None,
        model_fields_set=set(),
        model_extra={},
    )


class Box:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HAL0_HOME", str(tmp_path))
        self.events: list[str] = []
        self.engine = FakeEngine(self.events)
        self.host = Host(self.events, self.engine)
        self.hs = tmp_path / "hs"
        (self.hs / ".pg0").mkdir(parents=True)
        (self.hs / ".pg0" / "data").write_bytes(b"x" * 1024)
        self.cfg = memory_config()
        self.configs: list[tuple[str, dict[str, Any]]] = []
        self.client_configs: Any = lambda: list(self.configs)
        self.clients: set[str] = set()
        self.privileged = True
        self.unit_text = SHIPPED_UNIT
        bank_layout.save_layout_record(
            bank_layout.BankLayout(
                layout=bank_layout.LAYOUT_LEGACY,
                legacy_platform_bank="shared",
                legacy_unified=True,
                source=bank_layout.SOURCE_STORE_EXISTS,
            )
        )
        self.seed()
        real_engage, real_lift = write_gate.engage_gate, write_gate.lift_gate

        def engage(**kw: Any) -> dict[str, Any]:
            self.events.append("gate:on")
            return real_engage(**kw)

        def lift(*a: Any, **kw: Any) -> bool:
            self.events.append("gate:off")
            return real_lift(*a, **kw)

        monkeypatch.setattr(write_gate, "engage_gate", engage)
        monkeypatch.setattr(write_gate, "lift_gate", lift)

    def seed(self) -> None:
        e = self.engine
        e.banks["shared"] = empty_bank()
        e.banks["shared"]["docs"] = {
            "n1": doc("n1", fact("sky is blue", "agent:hermes"), fact("grass", "agent:hermes")),
            "private:hermes:s1": doc(
                "private:hermes:s1",
                fact("my secret", "agent:hermes", "visibility:private"),
                tags=("visibility:private",),
            ),
        }
        e.banks["shared"]["obs"] = [
            {"text": "nature", "tags": [], "sources": [{"document_id": "n1", "fact_index": 0}]},
            {
                "text": "secret obs",
                "tags": [],
                "sources": [{"document_id": "private:hermes:s1", "fact_index": 0}],
            },
        ]
        e.banks["shared"]["models"] = {
            "overview": {
                "id": "overview",
                "name": "O",
                "tags": [],
                "content": "x",
                "last_refreshed_at": "2026-11-01T10:00:00+00:00",
                "last_memory_seen_at": "2026-11-01T10:00:00+00:00",
                "created_at": "2026-10-01T10:00:00+00:00",
            }
        }
        e.banks["shared"]["directives"] = [{"id": "d1", "name": "Terse", "content": "be terse"}]
        e.banks["coding-agent::web"] = empty_bank()
        e.banks["coding-agent::web"]["docs"] = {
            "conversation:a": doc("conversation:a", fact("we use vite", "agent:claude-code")),
            "git:123": doc("git:123", fact("commit 123")),
        }
        e.banks["coding-agent::web"]["models"] = {
            "overview": {"id": "overview", "name": "Web", "tags": [], "content": "y"}
        }
        e.banks["pi-coder"] = empty_bank()
        e.banks["pi-coder"]["docs"] = {"p1": doc("p1", fact("pi note", "project:web"))}
        e.banks["private__brain"] = empty_bank()
        e.banks["private__brain"]["docs"] = {"b1": doc("b1", fact("brain private"))}
        e.banks["agents"] = empty_bank()

    def http(self, base_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.engine.handler), base_url=base_url
        )

    def client(self, base_url: str) -> HindsightRestClient:
        return HindsightRestClient(
            base_url=base_url, http_client=self.http(base_url), api_key="hal0-local-noauth"
        )

    def fold(self, **kw: Any) -> fi.FoldIn:
        now = [0.0]

        def clock() -> float:
            now[0] += 1
            return now[0]

        async def no_sleep(_s: float) -> None:
            await asyncio.sleep(0)

        kw.setdefault("timeouts", FAST)
        return fi.FoldIn(
            self.client(f"http://127.0.0.1:{NORMAL_PORT}"),
            memory_config=lambda: self.cfg,
            known_clients=lambda: set(self.clients),
            client_configs=lambda: self.client_configs(),
            restart_api=self.host.restart_api,
            privileged=lambda: self.privileged,
            pick_port=lambda: PRIVATE_PORT,
            hs_dir=self.hs,
            apply_dropin=self.host.apply_dropin,
            evidence=self.host.evidence,
            isolate=self.host.isolate,
            release=self.host.release,
            stop_unit=lambda: {},
            isolated_port=lambda: self.host.dropin_port,
            client_for=self.client,
            listener=self.host.listener,
            unit_text=lambda: self.unit_text,
            unit_invocation=lambda: f"inv-{self.engine.restarts}",
            sleep=no_sleep,
            clock=clock,
            **kw,
        )

    async def kill_at(self, point: str, **kw: Any) -> fi.Journal:
        def hook(reached: str) -> None:
            if reached == point:
                raise Killed

        run = self.fold(hook=hook, **kw)

        async def no_abandon(*_a: Any) -> None:
            raise Killed

        # A kill -9 runs nothing on its way out, not even the undo of an early stop.
        run._abandon = no_abandon  # type: ignore[method-assign]
        with pytest.raises(Killed):
            await run.run()
        journal = fi.load_journal()
        assert journal is not None
        return journal

    def layout(self) -> bank_layout.BankLayout | None:
        return bank_layout.load_layout_record()


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    return Box(tmp_path, monkeypatch)


def _codes(plan: dict[str, Any]) -> list[str]:
    return [r["code"] for r in plan["refusals"]]


def _assert_on_the_old_layout(box: Box) -> None:
    """A run that did not cut over: writes open on the old banks, nothing blocking."""
    assert box.layout().layout == bank_layout.LAYOUT_LEGACY
    assert write_gate.read_gate() is None
    assert fi.load_journal() is None
    assert fi.blocking_reason() is None
    assert box.host.dropin_port is None
    assert box.engine.port == NORMAL_PORT
    assert box.host.api_restarts == 0


def _assert_folded(box: Box) -> None:
    e = box.engine
    shared, private = e.banks["hal0:shared"], e.banks["hal0:private"]
    assert set(shared["docs"]) == {
        "n1",
        "web::hal0-legacy-claude-code::conversation:a",
        "web::shared::git:123",
        "web::pi-coder::p1",
    }
    assert set(private["docs"]) == {"private:hermes:s1", "private:brain:b1"}
    assert "visibility:private" not in e.all_tags("hal0:shared")
    assert all(not d.startswith("private:") for d in shared["docs"])
    assert set(shared["models"]) == {"overview", "web-overview"}
    assert shared["directives"] == []
    layout = box.layout()
    assert layout is not None and layout.two_bank
    assert write_gate.read_gate() is None
    assert fi.load_journal() is None
    assert box.host.dropin_port is None
    assert e.port == NORMAL_PORT


# ── the dry run ─────────────────────────────────────────────────────────


async def test_a_dry_run_reports_every_bank_and_writes_nothing(box: Box) -> None:
    plan = await box.fold().preflight()
    assert plan["refusals"] == []
    rows = {r["bank"]: r for r in plan["banks"]}
    assert rows["shared"]["class"] == "platform"
    assert rows["agents"]["action"] == "none"
    fold = rows["shared"]["fold"]
    assert fold["private_facts"] == 1
    assert fold["documents"] == {"shared": 1, "private": 1}
    assert rows["coding-agent::web"]["fold"]["owners"]["claude-code"]["owner"] == (
        "hal0-legacy-claude-code"
    )
    assert rows["pi-coder"]["fold"]["owners"]["pi"]["owner"] == "pi-coder"
    assert rows["pi-coder"]["fold"]["projects"] == {"web": 1}
    assert rows["shared"]["counts"]["directives"] == 1
    assert any("directive" in w for w in plan["warnings"])
    assert box.events == []
    assert box.engine.imports == []
    assert not em.archive_root().exists()
    assert write_gate.read_gate() is None
    assert box.layout().layout == bank_layout.LAYOUT_LEGACY


async def test_a_dry_run_refuses_a_bank_it_does_not_know(box: Box) -> None:
    box.engine.banks["hal0-mono"] = empty_bank()
    plan = await box.fold().preflight()
    assert "unclassified_bank" in _codes(plan)
    mapped = await box.fold(maps={"hal0-mono": "claude-code"}).preflight()
    assert "unclassified_bank" not in _codes(mapped)


async def test_refuses_while_pi_still_writes_to_the_engines_own_port(box: Box) -> None:
    box.configs = [
        (
            "/root/.hindsight/coding-agent.json",
            {"harnesses": {"pi": {"apiUrl": "http://127.0.0.1:9177"}}},
        )
    ]
    plan = await box.fold().preflight()
    assert "pi_direct_engine" in _codes(plan)
    box.configs = [
        (
            "/root/.hindsight/coding-agent.json",
            {"harnesses": {"codex": {"apiUrl": "http://127.0.0.1:9177"}}},
        )
    ]
    plan = await box.fold().preflight()
    assert "pi_direct_engine" not in _codes(plan)
    assert any("codex" in w for w in plan["warnings"])


async def test_an_engine_listening_beyond_loopback_warns_and_needs_a_flag_to_apply(
    box: Box,
) -> None:
    """Third review, item 4: a remote client on the engine's port is invisible otherwise."""
    plan = await box.fold().preflight()
    listen = plan["engine_listen"]
    assert listen["host"] == "127.0.0.1" and listen["exposed"] is False
    assert listen["source"].startswith("--host in the unit's ExecStart")
    assert not any("loopback" in w for w in plan["warnings"])
    box.unit_text = SHIPPED_UNIT.replace("--host 127.0.0.1", "--host 0.0.0.0")
    dry = await box.fold().preflight()
    assert "engine_exposed" not in _codes(dry)
    (warning,) = [w for w in dry["warnings"] if "not on loopback only" in w]
    assert "http://<box>:9177" in warning and "nothing reads them" in warning
    assert "--bridge-key-file" in warning and "--allow-exposed-engine" in warning
    applied = await box.fold().preflight(apply=True)
    assert "engine_exposed" in _codes(applied)
    with pytest.raises(fi.FoldInRefused, match="not on loopback only"):
        await box.fold().run()
    assert box.engine.imports == [] and write_gate.read_gate() is None
    allowed = await box.fold(allow_exposed_engine=True).preflight(apply=True)
    assert allowed["refusals"] == []
    assert (await box.fold(allow_exposed_engine=True).run())["status"] == "folded"


@pytest.mark.parametrize(
    ("command", "environment", "exposed"),
    [
        ("--port 9177", "", True),
        ("--port 9177", "Environment=HINDSIGHT_API_HOST=127.0.0.1\n", False),
        ("--port 9177", 'Environment="HINDSIGHT_API_HOST=0.0.0.0" OTHER=1\n', True),
        ("--host=localhost --port 9177", "Environment=HINDSIGHT_API_HOST=0.0.0.0\n", False),
        ("--host ::1 --port 9177", "", False),
        ("--host 10.0.0.5 --port 9177", "", True),
    ],
)
def test_the_listen_address_is_read_as_the_engine_reads_it(
    command: str, environment: str, exposed: bool
) -> None:
    unit = (
        "# /etc/systemd/system/hindsight-api.service\n[Service]\n"
        + environment
        + f"ExecStart=/opt/hs/bin/hindsight-api {command}\n"
    )
    host, _where = em.listen_host(fi.NAMES, unit)
    assert host is not None
    assert (not em.is_loopback_host(host)) is exposed


@pytest.mark.parametrize(
    ("command", "host"),
    [
        ("--host 127.0.0.1 --port 9177 --host 0.0.0.0", "0.0.0.0"),
        ("--host 0.0.0.0 --port 9177 --host=127.0.0.1", "127.0.0.1"),
        ("--host=10.0.0.5 --host 127.0.0.1", "127.0.0.1"),
    ],
)
def test_a_host_given_twice_binds_the_last_as_argparse_does(command: str, host: str) -> None:
    """Fourth review, item 7."""
    unit = (
        "# /etc/systemd/system/hindsight-api.service\n[Service]\n"
        f"ExecStart=/opt/hs/bin/hindsight-api {command}\n"
    )
    assert em.listen_host(fi.NAMES, unit)[0] == host


def test_the_listen_address_reads_the_units_environment_file(tmp_path: Path) -> None:
    """Fourth review, item 8: an EnvironmentFile beats Environment=, and unreadable is exposed."""
    env = tmp_path / "engine.env"
    env.write_text("# a comment\nOTHER=1\nHINDSIGHT_API_HOST='0.0.0.0'\n", encoding="utf-8")

    def unit(lines: str, command: str = "--port 9177") -> str:
        return (
            "# /etc/systemd/system/hindsight-api.service\n[Service]\n"
            + lines
            + f"ExecStart=/opt/hs/bin/hindsight-api {command}\n"
        )

    # The file overrides Environment=, even when Environment= comes after it.
    host, where = em.listen_host(
        fi.NAMES, unit(f"EnvironmentFile={env}\nEnvironment=HINDSIGHT_API_HOST=127.0.0.1\n")
    )
    assert host == "0.0.0.0" and str(env) in where
    # A file that does not set it leaves Environment= in charge.
    env.write_text("OTHER=1\n", encoding="utf-8")
    host, _ = em.listen_host(
        fi.NAMES, unit(f"EnvironmentFile={env}\nEnvironment=HINDSIGHT_API_HOST=127.0.0.1\n")
    )
    assert host == "127.0.0.1"
    # An explicit --host on the command line wins over both.
    env.write_text("HINDSIGHT_API_HOST=0.0.0.0\n", encoding="utf-8")
    host, _ = em.listen_host(fi.NAMES, unit(f"EnvironmentFile={env}\n", "--host 127.0.0.1"))
    assert host == "127.0.0.1"
    # A missing optional file is skipped, as systemd skips it.
    host, _ = em.listen_host(
        fi.NAMES,
        unit(f"EnvironmentFile=-{tmp_path}/absent.env\nEnvironment=HINDSIGHT_API_HOST=::1\n"),
    )
    assert host == "::1"
    # A file that cannot be read makes the host unknown, which is exposed.
    for lines in (f"EnvironmentFile={tmp_path}/absent.env\n", f"EnvironmentFile={tmp_path}\n"):
        host, where = em.listen_host(fi.NAMES, unit(lines))
        assert host == em.UNKNOWN_HOST and "cannot be read" in where
        assert not em.is_loopback_host(host)
    # A wildcard path, optional or not, cannot be followed: unknown, so exposed.
    for lines in (
        f"EnvironmentFile=-{tmp_path}/*.env\nEnvironment=HINDSIGHT_API_HOST=127.0.0.1\n",
        f"EnvironmentFile={tmp_path}/engine?.env\n",
    ):
        host, where = em.listen_host(fi.NAMES, unit(lines))
        assert host == em.UNKNOWN_HOST and "cannot follow" in where


async def test_an_unreadable_environment_file_refuses_apply_without_the_flag(
    box: Box, tmp_path: Path
) -> None:
    """Fourth review, item 8: an engine whose host cannot be read is treated as exposed."""
    unreadable = tmp_path / "secret.env"
    unreadable.mkdir()
    box.unit_text = SHIPPED_UNIT.replace("--host 127.0.0.1 ", "").replace(
        "EnvironmentFile=-/etc/hal0/hindsight-llm.env",
        f"EnvironmentFile={unreadable}",
    )
    dry = await box.fold().preflight()
    assert dry["engine_listen"]["exposed"] is True
    assert any("cannot be read" in w for w in dry["warnings"])
    assert "engine_exposed" in _codes(await box.fold().preflight(apply=True))
    allowed = await box.fold(allow_exposed_engine=True).preflight(apply=True)
    assert "engine_exposed" not in _codes(allowed)


async def test_refuses_apply_without_root_and_a_target_that_is_the_old_bank(box: Box) -> None:
    box.privileged = False
    assert "not_privileged" in _codes(await box.fold().preflight(apply=True))
    box.privileged = True
    box.cfg = memory_config(bank="shared")
    assert "target_is_old_bank" in _codes(await box.fold().preflight())


async def test_an_upgraded_boxs_bank_shared_gets_the_exact_edit_and_stays_the_platform_bank(
    box: Box,
) -> None:
    # CT143: every upgraded box carries [memory] bank = "shared". The run
    # refuses, names the edit, and the dry run still shows shared as the
    # platform bank to fold, not as a target.
    box.cfg = memory_config(bank="shared")
    plan = await box.fold().preflight()
    (message,) = [r["message"] for r in plan["refusals"] if r["code"] == "target_is_old_bank"]
    assert '[memory] bank = "hal0:shared"' in message
    assert "hal0.toml" in message
    assert "layout record" in message
    rows = {row["bank"]: row for row in plan["banks"]}
    assert rows["shared"]["class"] == "platform"
    assert rows["shared"]["action"] == "fold"


def test_the_old_bank_edit_is_safe_while_the_layout_is_old() -> None:
    # The message's promise: with the old layout recorded, the edited value is
    # never read as the platform bank; the record's bank is.
    from hal0.memory import bank_layout

    layout = bank_layout.BankLayout(
        layout=bank_layout.LAYOUT_LEGACY, legacy_platform_bank="shared", legacy_unified=True
    )
    cfg = SimpleNamespace(bank="hal0:shared", model_fields_set={"bank"})
    assert bank_layout.legacy_platform_bank(layout, cfg) == "shared"


async def test_refuses_an_owner_no_client_could_hold(box: Box) -> None:
    plan = await box.fold(owners={"claude-code": "hal0-mine"}).preflight()
    assert "invalid_owner" in _codes(plan)


async def test_apply_says_what_engine_work_it_waits_for_and_how_to_cancel_it(box: Box) -> None:
    # CT143: --apply waited up to 900 s for the engine's own work and said nothing.
    box.engine.own_ops["shared"] = [
        {"id": "op-r1", "operation_type": "refresh_mental_model", "status": "processing"}
    ]
    said: list[str] = []
    fold = box.fold(
        progress=said.append,
        timeouts=dataclasses.replace(FAST, engine_ops_s=12.0, engine_ops_note_s=4.0),
    )
    with pytest.raises(fi.FoldInRefused) as err:
        await fold.run()
    waits = [m for m in said if m.startswith("waiting for the engine's own")]
    assert len(waits) >= 2, said
    assert all("refresh_mental_model on shared (operation op-r1, processing)" in m for m in waits)
    assert all(re.search(r"; \d+s left before", m) for m in waits)
    message = err.value.message
    assert "Either let it finish" in message
    assert "DELETE /api/memory/banks/shared/operations/op-r1" in message


def test_the_engine_operations_refusal_names_each_cancel_request() -> None:
    message = fi.engine_operations_message(
        {
            "coding-agent::web": [
                {"operation_id": "a/1", "operation_type": "consolidation", "status": "pending"}
            ]
        }
    )
    assert "consolidation on coding-agent::web (operation a/1, pending)" in message
    assert "DELETE /api/memory/banks/coding-agent::web/operations/a%2F1" in message


async def test_refuses_queued_retains(box: Box) -> None:
    box.engine.queue["pi-coder"] = 2
    assert "pending_operations" in _codes(await box.fold().preflight())


async def test_refuses_a_store_already_on_the_two_banks(box: Box) -> None:
    bank_layout.save_layout_record(bank_layout.BankLayout(layout=bank_layout.LAYOUT_TWO_BANK))
    assert "already_two_bank" in _codes(await box.fold().preflight())


# ── the run ─────────────────────────────────────────────────────────────


async def test_apply_folds_every_bank_and_cuts_over(box: Box) -> None:
    result = await box.fold().run()
    assert result["status"] == "folded"
    assert sorted(result["folded"]) == sorted(
        ["shared", "coding-agent::web", "pi-coder", "private__brain"]
    )
    _assert_folded(box)
    e = box.engine
    # The private observation went private, the shared one shared.
    assert [o["text"] for o in e.banks["hal0:shared"]["obs"]] == ["nature"]
    assert [o["text"] for o in e.banks["hal0:private"]["obs"]] == ["secret obs"]
    # Old banks untouched.
    assert set(e.banks["shared"]["docs"]) == {"n1", "private:hermes:s1"}
    assert box.host.api_restarts == 1
    order = [
        ev
        for ev in box.events
        if ev in ("gate:on", "isolate", "release", "restart-api", "gate:off")
    ]
    assert order == ["gate:on", "isolate", "release", "restart-api", "gate:off"]
    record = bank_layout.load_fold_in_record()
    assert {b["bank"] for b in record["folded"]} == set(result["folded"])
    # Every shared archive the engine received was clean.
    for target, archive in e.imports:
        if target == "hal0:shared":
            assert "visibility:private" not in json.dumps(archive)


def _parked_refresh(op_id: str, *, created: datetime | None = None) -> dict[str, Any]:
    """An automatic refresh the engine parked for the rest of a four-hour floor."""
    now = datetime.now(UTC)
    return {
        "id": op_id,
        "operation_id": op_id,
        "operation_type": "refresh_mental_model",
        "status": "pending",
        "created_at": (created or now).isoformat(),
        "updated_at": now.isoformat(),
        "next_retry_at": (now + timedelta(seconds=14400)).isoformat(),
    }


async def test_a_refresh_the_engine_parks_on_a_target_after_an_import_does_not_stop_the_run(
    box: Box,
) -> None:
    # #3722: the import's facts are consolidated, the engine then refreshes
    # the target's mental models by itself, and parks the refresh for the
    # rest of the target's floor. It has not started; the check goes on.
    def hook(point: str) -> None:
        if point == "imported:coding-agent::web:shared":
            box.engine.own_ops.setdefault("hal0:shared", []).append(_parked_refresh("op-own"))

    result = await box.fold(hook=hook).run()

    assert result["status"] == "folded"
    assert [r["id"] for r in result["parked_operations"]] == ["op-own"]
    assert box.engine.own_ops["hal0:shared"][0]["status"] == "pending", "never cancelled"
    _assert_folded(box)


async def test_a_refresh_parked_on_a_target_since_before_the_run_still_stops_it(box: Box) -> None:
    def hook(point: str) -> None:
        if point == "imported:coding-agent::web:shared":
            old = datetime.now(UTC) - timedelta(hours=1)
            box.engine.own_ops.setdefault("hal0:shared", []).append(
                _parked_refresh("op-old", created=old)
            )

    with pytest.raises(fi.FoldInError, match=r"parked its own refresh_mental_model on hal0:shared"):
        await box.fold(hook=hook).run()
    assert box.engine.own_ops["hal0:shared"][0]["status"] == "pending", "never cancelled"


async def test_a_bank_whose_ids_are_taken_leaves_the_run_with_nothing_imported(box: Box) -> None:
    box.engine.banks["hal0:shared"] = empty_bank()
    box.engine.banks["hal0:shared"]["docs"]["n1"] = doc("n1", fact("someone else's"))
    result = await box.fold().run()
    assert result["status"] == "incomplete"
    assert result["cut_over"] is False
    # The pre-check found the clash before any import: no bank was imported,
    # so no bank is left half-sent and the next run starts clean.
    assert box.engine.imports == []
    assert result["folded"] == []
    assert sorted(result["left"]) == sorted(FOLDABLE_BANKS)
    notes = {b["bank"]: b["note"] for b in result["banks"]}
    assert "already holds 1 of its document id(s)" in notes["shared"]
    assert "not imported" in notes["pi-coder"] and "(shared)" in notes["pi-coder"]
    _assert_on_the_old_layout(box)
    ledger = fi.load_ledger()
    assert {row["state"] for row in ledger["banks"].values()} == {"left"}
    assert all("sent_files" not in row for row in ledger["banks"].values())
    # The clashing id is in the 0600 sidecar the note names, not in the note.
    sidecar = Path(result["archive_dir"]) / fi.LEFT_IDS_NAME
    assert str(sidecar) in notes["shared"] and "n1" not in notes["shared"].split(". ")[0]
    assert sidecar.stat().st_mode & 0o777 == 0o600
    assert json.loads(sidecar.read_text())["shared"]["documents"] == ["n1"]
    # Once the target's copy is gone, every bank folds and the store cuts over.
    del box.engine.banks["hal0:shared"]["docs"]["n1"]
    assert (await box.fold().run())["status"] == "folded"
    _assert_folded(box)


async def test_a_bank_the_export_cannot_carry_whole_is_left(box: Box) -> None:
    box.engine.orphans["pi-coder"] = 1
    result = await box.fold().run()
    assert sorted(result["left"]) == sorted(FOLDABLE_BANKS)
    assert box.engine.imports == []
    assert "belongs to no document" in next(
        b["note"] for b in result["banks"] if b["bank"] == "pi-coder"
    )


async def test_a_failed_import_leaves_the_bank_and_a_retry_completes_it(box: Box) -> None:
    # The coding bank's import dies after its first document landed.
    box.engine.fail_import.add("hal0:shared")
    result = await box.fold().run()
    assert result["left"] == ["coding-agent::web"]
    assert "worker died" in next(b["note"] for b in result["banks"] if b["step"] == "left")
    _assert_on_the_old_layout(box)
    ledger = fi.load_ledger()
    assert list(ledger["banks"]["coding-agent::web"]["sent_files"]) == ["shared"]
    before, mark = len(box.engine.imports), len(box.events)
    retry = await box.fold(only=["coding-agent::web"]).run()
    assert retry["status"] == "folded"
    assert "coding-agent::web" in retry["folded"]
    _assert_folded(box)
    # The retry sent only what was missing of the left bank; the banks folded
    # before were exported and checked again, and nothing of them was sent.
    sent = box.engine.imports[before:]
    assert [t for t, _ in sent] == ["hal0:shared"]
    assert [d["id"] for d in sent[0][1]["documents"]] == ["web::shared::git:123"]
    rechecked = {b["bank"]: b for b in retry["banks"] if b["refold"]}
    assert set(rechecked) == {"shared", "pi-coder", "private__brain"}
    assert all(b["step"] == "folded" for b in rechecked.values())
    exported = [ev for ev in box.events[mark:] if ev.startswith("export:")]
    assert set(exported) >= {"export:shared", "export:pi-coder", "export:private__brain"}
    record = bank_layout.load_fold_in_record()
    assert record["left"] == []
    assert {b["bank"] for b in record["folded"]} == {
        "shared",
        "coding-agent::web",
        "pi-coder",
        "private__brain",
    }
    assert box.host.api_restarts == 1


async def test_a_retry_refuses_a_bank_already_folded(box: Box) -> None:
    box.engine.fail_import.add("hal0:shared")
    await box.fold().run()
    plan = await box.fold(only=["pi-coder"]).preflight()
    assert "not_foldable" in _codes(plan)
    await box.fold(only=["coding-agent::web"]).run()
    plan = await box.fold(only=["pi-coder"]).preflight()
    assert "already_two_bank" in _codes(plan)


# ── no cutover while any bank is left (review item 2) ───────────────────


async def test_a_left_bank_keeps_the_old_layout_then_a_later_run_folds_it_and_cuts_over(
    box: Box,
) -> None:
    e = box.engine
    e.fail_import.add("hal0:shared")
    first = await box.fold().run()
    assert first["status"] == "incomplete" and first["left"] == ["coding-agent::web"]
    _assert_on_the_old_layout(box)
    # Writes resumed on the old layout: the old banks take new memory.
    e.banks["shared"]["docs"]["n2"] = doc("n2", fact("written after", "agent:hermes"))
    e.banks["coding-agent::web"]["docs"]["conversation:b"] = doc(
        "conversation:b", fact("later", "agent:claude-code")
    )
    before = len(e.imports)
    second = await box.fold().run()
    assert second["status"] == "folded"
    sent = e.imports[before:]
    by_target = [(t, sorted(d["id"] for d in a["documents"])) for t, a in sent]
    # The changed platform bank sends only its new document; its private part
    # is all there already, so nothing is sent for it. The left bank sends what
    # is missing. pi-coder and private__brain are unchanged: nothing.
    assert by_target == [
        ("hal0:shared", ["n2"]),
        ("hal0:shared", ["web::hal0-legacy-claude-code::conversation:b", "web::shared::git:123"]),
    ]
    shared = e.banks["hal0:shared"]["docs"]
    assert {"n2", "web::hal0-legacy-claude-code::conversation:b"} <= set(shared)
    assert box.layout().two_bank
    assert box.host.api_restarts == 1
    assert write_gate.read_gate() is None


async def test_an_observation_the_old_bank_built_since_does_not_hold_a_refold_back(
    box: Box,
) -> None:
    e = box.engine
    first = await box.fold(only=["shared"]).run()
    assert first["status"] == "incomplete" and first["folded"] == ["shared"]
    assert [o["text"] for o in e.banks["hal0:shared"]["obs"]] == ["nature"]
    # Consolidation in the old bank, after writes resumed, built a new
    # observation over a document already folded, and a new document arrived.
    e.banks["shared"]["obs"].append(
        {"text": "built since", "tags": [], "sources": [{"document_id": "n1", "fact_index": 1}]}
    )
    e.banks["shared"]["docs"]["n2"] = doc("n2", fact("new", "agent:hermes"))
    result = await box.fold().run()
    assert result["status"] == "folded"
    shared = next(b for b in result["banks"] if b["bank"] == "shared")
    assert shared["report"]["observations"]["not_carried_built_since"] == 1
    assert "n2" in e.banks["hal0:shared"]["docs"]


async def test_a_bank_named_alone_does_not_cut_over_while_others_are_pending(box: Box) -> None:
    result = await box.fold(only=["pi-coder"]).run()
    assert result["status"] == "incomplete"
    assert result["left"] == []
    assert sorted(result["pending"]) == ["coding-agent::web", "private__brain", "shared"]
    _assert_on_the_old_layout(box)
    plan = await box.fold(only=["pi-coder"]).preflight()
    assert "not_foldable" in _codes(plan)
    done = await box.fold().run()
    assert done["status"] == "folded"
    _assert_folded(box)


FOLDABLE_BANKS = ["shared", "coding-agent::web", "pi-coder", "private__brain"]


async def test_an_unclassified_bank_holds_the_cutover_back_even_when_not_named(box: Box) -> None:
    # The second review's case: hal0-mono holds a fact, and --bank names only
    # the four foldable banks. Every named bank folds, and still no cutover.
    box.engine.banks["hal0-mono"] = empty_bank()
    box.engine.banks["hal0-mono"]["docs"] = {"m1": doc("m1", fact("devops note"))}
    plan = await box.fold(only=FOLDABLE_BANKS).preflight(apply=True)
    assert plan["refusals"] == []
    assert plan["cuts_over"] is False
    assert [b["bank"] for b in plan["blocking"]] == ["hal0-mono"]
    result = await box.fold(only=FOLDABLE_BANKS).run()
    assert result["status"] == "incomplete"
    assert result["cut_over"] is False
    assert sorted(result["folded"]) == sorted(FOLDABLE_BANKS)
    (blocker,) = result["blocking"]
    assert blocker["bank"] == "hal0-mono"
    assert "--map hal0-mono=HARNESS" in blocker["fix"] and "--skip hal0-mono" in blocker["fix"]
    _assert_on_the_old_layout(box)
    # Acknowledged with --skip, the next run cuts over and leaves it where it is.
    done = await box.fold(skips=["hal0-mono"]).run()
    assert done["status"] == "folded"
    assert "m1" in box.engine.banks["hal0-mono"]["docs"]
    assert box.layout().two_bank


async def test_the_retired_agents_bank_holds_the_cutover_back_until_empty_or_skipped(
    box: Box,
) -> None:
    box.engine.banks["agents"]["docs"] = {"a1": doc("a1", fact("old agent memory"))}
    result = await box.fold().run()
    assert result["status"] == "incomplete"
    assert [b["bank"] for b in result["blocking"]] == ["agents"]
    assert "hal0 memory migrate platform" in result["blocking"][0]["fix"]
    _assert_on_the_old_layout(box)
    box.engine.banks["agents"]["docs"] = {}
    assert (await box.fold().run())["status"] == "folded"


async def test_a_map_is_remembered_and_a_later_run_reuses_it(box: Box) -> None:
    """Third review, item 2: the retry must not drop the --map the run used."""
    e = box.engine
    e.banks["hal0-mono"] = empty_bank()
    e.banks["hal0-mono"]["docs"] = {"m1": doc("m1", fact("devops note", "project:web"))}
    first = await box.fold(maps={"hal0-mono": "claude-code"}, only=["hal0-mono"]).run()
    assert first["status"] == "incomplete" and first["folded"] == ["hal0-mono"]
    assert "--map hal0-mono=claude-code" in first["retry"]
    assert fi.load_ledger()["maps"] == {"hal0-mono": "claude-code"}
    # A later run without the flag still knows the bank.
    plan = await box.fold().preflight()
    assert plan["maps"] == {"hal0-mono": "claude-code"}
    assert plan["refusals"] == [] and plan["blocking"] == []
    # A changed --map, or a --skip, for the folded bank is refused.
    assert "map_frozen" in _codes(await box.fold(maps={"hal0-mono": "codex"}).preflight())
    assert "skip_folded" in _codes(await box.fold(skips=["hal0-mono"]).preflight())
    done = await box.fold().run()
    assert done["status"] == "folded"
    assert box.layout().two_bank


async def test_a_skip_is_remembered_and_named_in_the_retry(box: Box) -> None:
    e = box.engine
    e.banks["hal0-other"] = empty_bank()
    e.banks["hal0-other"]["docs"] = {"x1": doc("x1", fact("kept out"))}
    first = await box.fold(skips=["hal0-other"], only=["shared"]).run()
    assert first["status"] == "incomplete"
    assert first["retry"].endswith("--skip hal0-other")
    assert fi.load_ledger()["skips"] == ["hal0-other"]
    plan = await box.fold().preflight()
    assert plan["skips"] == ["hal0-other"] and plan["blocking"] == []
    done = await box.fold().run()
    assert done["status"] == "folded"
    assert "x1" in e.banks["hal0-other"]["docs"]
    # Third review, item 3: the cutover names what it leaves unread.
    assert done["skipped"] == [
        {"bank": "hal0-other", "class": "unclassified", "facts": 1, "documents": 1}
    ]
    assert "nothing reads them after the cutover" in done["skipped_note"]


async def test_a_first_map_for_a_bank_folded_without_one_is_refused(box: Box) -> None:
    """Fourth review, item 5: the freeze covers every folded bank, not only mapped ones."""
    first = await box.fold(only=["pi-coder"]).run()
    assert first["folded"] == ["pi-coder"]
    plan = await box.fold(maps={"pi-coder": "codex"}).preflight()
    (message,) = [r["message"] for r in plan["refusals"] if r["code"] == "map_frozen"]
    assert "without --map" in message and "Run without --map for pi-coder" in message
    # A bank only partly sent is frozen as well.
    box.engine.fail_import.add("hal0:shared")
    left = await box.fold(only=["coding-agent::web"]).run()
    web = fi.load_ledger()["banks"]["coding-agent::web"]
    assert left["left"] == ["coding-agent::web"] and web["state"] == fi.LEDGER_LEFT
    assert web.get("sent_files")
    frozen = await box.fold(maps={"coding-agent::web": "codex"}).preflight()
    assert "map_frozen" in _codes(frozen)
    # A bank no run has sent anything of may still be mapped.
    box.engine.banks["hal0-mono"] = empty_bank()
    plan = await box.fold(maps={"hal0-mono": "claude-code"}).preflight()
    assert "map_frozen" not in _codes(plan)


async def test_a_recorded_skip_for_a_bank_that_is_gone_is_dropped_from_the_ledger(
    box: Box,
) -> None:
    """Fourth review, item 6: a bank that comes back after its skip was dropped starts afresh."""
    e = box.engine
    e.banks["hal0-other"] = empty_bank()
    e.banks["hal0-other"]["docs"] = {"x1": doc("x1", fact("kept out"))}
    await box.fold(skips=["hal0-other"], only=["shared"]).run()
    assert fi.load_ledger()["skips"] == ["hal0-other"]
    del e.banks["hal0-other"]
    again = await box.fold(only=["pi-coder"]).run()
    assert again["status"] == "incomplete"
    assert fi.load_ledger()["skips"] == []
    # It comes back: unclassified again, so it needs --skip or --map anew.
    e.banks["hal0-other"] = empty_bank()
    e.banks["hal0-other"]["docs"] = {"x2": doc("x2", fact("back again"))}
    plan = await box.fold().preflight()
    assert plan["skips"] == [] and "unclassified_bank" in _codes(plan)


async def test_forget_skip_drops_a_recorded_skip(box: Box) -> None:
    """Fourth review, item 6: --forget-skip BANK."""
    e = box.engine
    e.banks["hal0-other"] = empty_bank()
    await box.fold(skips=["hal0-other"], only=["shared"]).run()
    assert fi.load_ledger()["skips"] == ["hal0-other"]
    plan = await box.fold(forget_skips=["hal0-other"]).preflight()
    assert plan["skips"] == [] and plan["forgotten_skips"] == ["hal0-other"]
    # The empty unclassified bank is unaccounted for again.
    assert "unclassified_bank" in _codes(plan)
    assert fi.load_ledger()["skips"] == ["hal0-other"], "a dry run writes nothing"
    both = await box.fold(skips=["hal0-other"], forget_skips=["hal0-other"]).preflight()
    assert "forget_skip_conflict" in _codes(both)
    unknown = await box.fold(forget_skips=["never-skipped"]).preflight()
    assert any("--forget-skip never-skipped" in w for w in unknown["warnings"])
    # A run that ends writes the ledger without it.
    e.banks["hal0-other"]["docs"] = {}
    del e.banks["hal0-other"]
    await box.fold(forget_skips=["hal0-other"], only=["pi-coder"]).run()
    assert fi.load_ledger()["skips"] == []


async def test_skip_is_only_for_a_bank_the_fold_in_does_not_move(box: Box) -> None:
    plan = await box.fold(skips=["pi-coder"]).preflight()
    assert "skip_not_allowed" in _codes(plan)
    plan = await box.fold(skips=["nope"]).preflight()
    assert "no_such_bank" in _codes(plan)
    box.engine.banks["hal0-mono"] = empty_bank()
    plan = await box.fold(skips=["hal0-mono"]).preflight()
    assert "unclassified_bank" not in _codes(plan)
    assert plan["blocking"] == [] and plan["cuts_over"] is True


async def test_a_folded_document_changed_in_the_old_bank_refuses_until_its_copy_is_deleted(
    box: Box,
) -> None:
    e = box.engine
    e.fail_import.add("hal0:shared")
    await box.fold().run()
    # A document folded into hal0:shared is appended to in the old bank.
    e.banks["pi-coder"]["docs"]["p1"]["facts"].append(fact("appended", "project:web"))
    second = await box.fold().run()
    assert second["status"] == "incomplete"
    note = next(b["note"] for b in second["banks"] if b["bank"] == "pi-coder")
    assert "changed in the old bank" in note and "web::pi-coder::p1" not in note
    sidecar = json.loads((Path(second["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["pi-coder"]["changed"] == ["web::pi-coder::p1"]
    assert len(e.banks["hal0:shared"]["docs"]["web::pi-coder::p1"]["facts"]) == 1
    _assert_on_the_old_layout(box)
    # The operator deletes the stale copy; the next run sends the document as it is now.
    del e.banks["hal0:shared"]["docs"]["web::pi-coder::p1"]
    third = await box.fold().run()
    assert third["status"] == "folded"
    assert len(e.banks["hal0:shared"]["docs"]["web::pi-coder::p1"]["facts"]) == 2


async def test_a_folded_document_retagged_private_refuses_the_cutover(box: Box) -> None:
    """Third review, item 1: a re-tag moves neither the counts nor the last write time."""
    e = box.engine
    first = await box.fold(only=["shared"]).run()
    assert first["folded"] == ["shared"] and "n1" in e.banks["hal0:shared"]["docs"]
    # PATCH /banks/shared/documents/n1 {"tags": [..., "visibility:private"]}:
    # the engine replaces the document's tags and every fact's under it.
    n1 = e.banks["shared"]["docs"]["n1"]
    n1["tags"] = [*n1["tags"], "visibility:private"]
    for f in n1["facts"]:
        f["tags"] = [*f["tags"], "visibility:private"]
    sent = len(e.imports)
    second = await box.fold().run()
    assert second["status"] == "incomplete" and second["cut_over"] is False
    assert e.imports[sent:] == []
    note = next(b["note"] for b in second["banks"] if b["bank"] == "shared")
    assert "no longer go to hal0:shared" in note and "n1" not in note.split(". ")[0]
    sidecar = json.loads((Path(second["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["shared"]["gone"] == ["n1"]
    _assert_on_the_old_layout(box)
    # Once the operator deletes the shared copy, the document folds private.
    del e.banks["hal0:shared"]["docs"]["n1"]
    third = await box.fold().run()
    assert third["status"] == "folded"
    assert "n1" not in e.banks["hal0:shared"]["docs"]
    assert "private:hermes:n1" in e.banks["hal0:private"]["docs"]
    assert "visibility:private" not in e.all_tags("hal0:shared")
    assert all(not d.startswith("private:") for d in e.banks["hal0:shared"]["docs"])


async def test_a_folded_mental_model_retagged_private_refuses(box: Box) -> None:
    e = box.engine
    await box.fold(only=["shared"]).run()
    assert "overview" in e.banks["hal0:shared"]["models"]
    e.banks["shared"]["models"]["overview"]["tags"] = ["visibility:private"]
    second = await box.fold().run()
    assert second["status"] == "incomplete" and second["cut_over"] is False
    note = next(b["note"] for b in second["banks"] if b["bank"] == "shared")
    assert "1 mental model(s)" in note and "no longer go to hal0:shared" in note
    sidecar = json.loads((Path(second["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["shared"]["gone_mental_models"] == ["overview"]
    _assert_on_the_old_layout(box)


async def test_a_folded_mental_model_refreshed_in_the_old_bank_keeps_the_target_copy(
    box: Box,
) -> None:
    """Fourth review, item 1: a content-only refresh converges, with a warning and a count."""
    e = box.engine
    await box.fold(only=["coding-agent::web"]).run()
    model = e.banks["coding-agent::web"]["models"]["overview"]
    model["content"] = "refreshed since"
    model["history"] = [{"content": "y"}]
    said: list[str] = []
    second = await box.fold(progress=said.append).run()
    assert second["status"] == "folded" and second["cut_over"] is True
    report = next(b["report"] for b in second["banks"] if b["bank"] == "coding-agent::web")
    assert report["model_content_refreshed_kept_target"] == 1
    assert any("refreshed in the old bank" in m and "kept as they are" in m for m in said)
    # The older content stays: the target refreshes it from its own memory.
    assert e.banks["hal0:shared"]["models"]["web-overview"]["content"] == "y"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tags", ["topic:build"]),
        ("trigger", {"tag_groups": [{"tags": ["topic:build"], "match": "any"}]}),
        ("name", "Renamed"),
        ("source_query", "what changed?"),
    ],
)
async def test_a_folded_mental_model_whose_spec_changed_refuses(
    box: Box, field: str, value: Any
) -> None:
    e = box.engine
    await box.fold(only=["coding-agent::web"]).run()
    e.banks["coding-agent::web"]["models"]["overview"][field] = value
    second = await box.fold().run()
    assert second["status"] == "incomplete"
    note = next(b["note"] for b in second["banks"] if b["bank"] == "coding-agent::web")
    assert "0 document(s) and 1 mental model(s)" in note and "changed in the old bank" in note
    left_ids = str(Path(second["archive_dir"]) / fi.LEFT_IDS_NAME)
    assert f"The full list of ids is in {left_ids}" in note
    assert "DELETE /v1/default/banks/hal0:shared/mental-models/<id>" in note
    assert "There is no option to keep a copy" in note
    sidecar = json.loads(Path(left_ids).read_text())
    assert sidecar["coding-agent::web"]["changed_mental_models"] == ["web-overview"]
    assert e.banks["hal0:shared"]["models"]["web-overview"]["content"] == "y"
    _assert_on_the_old_layout(box)
    # The stale copy deleted, the model is sent as it is now.
    del e.banks["hal0:shared"]["models"]["web-overview"]
    done = await box.fold().run()
    assert done["status"] == "folded"
    assert e.banks["hal0:shared"]["models"]["web-overview"][field] == (
        [*value, "project:web"] if field == "tags" else value
    )


async def test_a_model_whose_content_is_now_cleared_refuses(box: Box) -> None:
    """A copy generated before the bank held private facts may draw on them: not kept."""
    e = box.engine
    await box.fold(only=["coding-agent::web"]).run()
    assert e.banks["hal0:shared"]["models"]["web-overview"]["content"] == "y"
    e.banks["coding-agent::web"]["docs"]["secret"] = doc(
        "secret", fact("mine alone", "visibility:private", "agent:claude-code")
    )
    second = await box.fold().run()
    assert second["status"] == "incomplete"
    sidecar = json.loads((Path(second["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["coding-agent::web"]["changed_mental_models"] == ["web-overview"]


@pytest.mark.parametrize("legacy", ["none", "combined"])
async def test_a_model_recorded_by_an_earlier_build_gets_its_own_message(
    box: Box, legacy: str
) -> None:
    """Fourth review, item 3: an .ids.json without the split digest is not called "changed"."""
    first = await box.fold(only=["coding-agent::web"]).run()
    for path in Path(first["archive_dir"]).glob("*.ids.json"):
        data = json.loads(path.read_text())
        data.pop("model_spec_digests", None)
        data.pop("model_content_digests", None)
        if legacy == "none":
            data.pop("model_digests", None)
        path.write_text(json.dumps(data))
    if legacy == "combined":
        # Unchanged since: the combined digest still matches, so it is the fold-in's own copy.
        again = await box.fold().run()
        assert again["status"] == "folded"
        return
    second = await box.fold().run()
    assert second["status"] == "incomplete"
    note = next(b["note"] for b in second["banks"] if b["bank"] == "coding-agent::web")
    assert "recorded by an earlier build" in note and "Delete the copies and re-send" in note
    assert "changed in the old bank" not in note
    assert str(Path(second["archive_dir"]) / fi.LEFT_IDS_NAME) in note


async def test_a_combined_digest_from_an_earlier_build_that_moved_refuses(box: Box) -> None:
    e = box.engine
    first = await box.fold(only=["coding-agent::web"]).run()
    for path in Path(first["archive_dir"]).glob("*.ids.json"):
        data = json.loads(path.read_text())
        data.pop("model_spec_digests", None)
        data.pop("model_content_digests", None)
        path.write_text(json.dumps(data))
    e.banks["coding-agent::web"]["models"]["overview"]["content"] = "refreshed since"
    second = await box.fold().run()
    note = next(b["note"] for b in second["banks"] if b["bank"] == "coding-agent::web")
    assert second["status"] == "incomplete" and "recorded by an earlier build" in note


async def test_a_folded_documents_text_edit_refuses_rather_than_keeping_it_stale(
    box: Box,
) -> None:
    e = box.engine
    await box.fold(only=["pi-coder"]).run()
    e.banks["pi-coder"]["docs"]["p1"]["original_text"] = "edited"
    second = await box.fold().run()
    assert second["status"] == "incomplete"
    note = next(b["note"] for b in second["banks"] if b["bank"] == "pi-coder")
    assert "changed in the old bank" in note
    sidecar = json.loads((Path(second["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["pi-coder"]["changed"] == ["web::pi-coder::p1"]
    _assert_on_the_old_layout(box)
    del e.banks["hal0:shared"]["docs"]["web::pi-coder::p1"]
    assert (await box.fold().run())["status"] == "folded"
    assert e.banks["hal0:shared"]["docs"]["web::pi-coder::p1"]["original_text"] == "edited"


async def test_a_folded_document_deleted_from_the_old_bank_refuses(box: Box) -> None:
    e = box.engine
    e.fail_import.add("hal0:shared")
    await box.fold().run()
    e.banks["pi-coder"]["docs"]["p2"] = doc("p2", fact("new", "project:web"))
    del e.banks["pi-coder"]["docs"]["p1"]
    second = await box.fold().run()
    note = next(b["note"] for b in second["banks"] if b["bank"] == "pi-coder")
    assert "no longer in the old bank" in note
    assert second["status"] == "incomplete"


async def test_a_platform_bank_with_private_facts_and_a_model_folds_end_to_end(box: Box) -> None:
    """CT143: a cleared model must not send NULL into a NOT NULL column.

    The platform bank holds a private fact, so its model is carried with its
    generated content cleared; the fake engine enforces the NOT NULL columns
    hindsight-api declares on mental_models.
    """
    e = box.engine
    source = e.banks["shared"]["models"]["overview"]
    assert source["last_refreshed_at"] and "private:hermes:s1" in e.banks["shared"]["docs"]
    result = await box.fold().run()
    assert result["status"] == "folded" and result["cut_over"] is True
    model = e.banks["hal0:shared"]["models"]["overview"]
    assert model["content"] == ""
    assert model["last_refreshed_at"] == fi.NEVER_REFRESHED_AT
    assert model["last_memory_seen_at"] is None
    assert not any(model.get(k) is None for k in MM_NOT_NULL if k in model)
    assert "n1" in e.banks["hal0:shared"]["docs"]
    assert "private:hermes:s1" in e.banks["hal0:private"]["docs"]


async def test_a_model_the_rewrite_would_null_is_refused_before_anything_is_sent(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard behind the clearing: a NULL in a NOT NULL column leaves the bank unsent."""
    monkeypatch.setitem(fi._CLEARED_MODEL_VALUES, "last_refreshed_at", None)
    result = await box.fold().run()
    assert result["status"] == "incomplete" and box.engine.imports == []
    note = next(b["note"] for b in result["banks"] if b["bank"] == "shared")
    assert "failed their safety check" in note
    sidecar = json.loads((Path(result["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert any("last_refreshed_at would be NULL" in p for p in sidecar["shared"]["problems"])


async def test_a_part_half_landed_by_a_failed_model_insert_is_completed_by_the_next_run(
    box: Box,
) -> None:
    """The engine runs no transaction around models: documents in, models not."""
    e = box.engine
    e.fail_models.add("hal0:shared")
    first = await box.fold(only=["shared"]).run()
    assert first["left"] == ["shared"] and first["cut_over"] is False
    assert "n1" in e.banks["hal0:shared"]["docs"]
    assert "overview" not in e.banks["hal0:shared"]["models"]
    row = fi.load_ledger()["banks"]["shared"]
    assert row["state"] == fi.LEDGER_LEFT and row["sent_files"]["shared"]
    _assert_on_the_old_layout(box)
    sent = len(e.imports)
    second = await box.fold().run()
    assert second["status"] == "folded" and second["cut_over"] is True
    assert "overview" in e.banks["hal0:shared"]["models"]
    # The resend carried what was missing: the model, not the document again.
    resent = [archive for bank, archive in e.imports[sent:] if bank == "hal0:shared"]
    assert resent
    assert all(d["id"] != "n1" for archive in resent for d in archive["documents"])
    assert any(m["id"] == "overview" for archive in resent for m in archive["mental_models"])


async def test_a_folded_bank_deleted_from_the_engine_refuses_the_cutover(box: Box) -> None:
    """Fourth review, item 2: a deleted old bank's copies must not stay readable unseen."""
    e = box.engine
    first = await box.fold(only=["pi-coder"]).run()
    assert first["folded"] == ["pi-coder"]
    assert "web::pi-coder::p1" in e.banks["hal0:shared"]["docs"]
    del e.banks["pi-coder"]
    dry = await box.fold().preflight()
    assert dry["gone_banks"] == ["pi-coder"]
    assert any("no longer on the engine (pi-coder)" in w for w in dry["warnings"])
    second = await box.fold().run()
    assert second["status"] == "incomplete" and second["cut_over"] is False
    (blocker,) = [b for b in second["blocking"] if b["bank"] == "pi-coder"]
    assert "deleted from the engine" in blocker["reason"]
    assert "no longer in the old bank" in blocker["reason"]
    assert ".ids.json" in blocker["fix"]
    left_ids = Path(second["archive_dir"]) / fi.LEFT_IDS_NAME
    assert str(left_ids) in blocker["reason"]
    assert json.loads(left_ids.read_text())["pi-coder"]["gone"] == ["web::pi-coder::p1"]
    _assert_on_the_old_layout(box)
    # Once the operator deletes the copy, nothing of the bank is left behind.
    del e.banks["hal0:shared"]["docs"]["web::pi-coder::p1"]
    third = await box.fold().run()
    assert third["status"] == "folded" and third["cut_over"] is True


async def test_status_names_the_archive_directories_a_later_run_still_needs(box: Box) -> None:
    box.engine.fail_import.add("hal0:shared")
    first = await box.fold().run()
    assert box.fold().status()["archives_needed"] == [first["archive_dir"]]
    await box.fold().run()
    assert box.fold().status()["archives_needed"] == []


async def test_a_missing_record_of_what_was_sent_refuses_the_bank(box: Box) -> None:
    box.engine.fail_import.add("hal0:shared")
    await box.fold().run()
    for path in fi.load_ledger()["banks"]["coding-agent::web"]["sent_files"]["shared"]:
        Path(path).unlink()
    result = await box.fold().run()
    note = next(b["note"] for b in result["banks"] if b["bank"] == "coding-agent::web")
    assert "cannot be read" in note
    assert result["status"] == "incomplete"


@pytest.mark.parametrize("point", ["before_release", "released"])
async def test_a_run_killed_while_releasing_completes_with_resume(box: Box, point: str) -> None:
    box.engine.banks["hal0:shared"] = empty_bank()
    box.engine.banks["hal0:shared"]["docs"]["n1"] = doc("n1", fact("someone else's"))
    await box.kill_at(point)
    assert write_gate.read_gate() is not None
    result = await box.fold().resume()
    assert result["status"] == "incomplete"
    _assert_on_the_old_layout(box)


# ── the pre-check (second review, items 2, 4, 6, 7) ────────────────────


async def test_the_ledger_and_the_notes_hold_no_memory_id(box: Box) -> None:
    e = box.engine
    # A private document with two owners (left by the rewrite), and a coding
    # document whose id the target already holds (left by the clash check).
    e.banks["shared"]["docs"]["private:hermes:s2"] = doc(
        "private:hermes:s2",
        fact("a", "agent:hermes", "visibility:private"),
        fact("b", "agent:brain", "visibility:private"),
    )
    e.banks["hal0:shared"] = empty_bank()
    taken = "web::shared::git:123"
    e.banks["hal0:shared"]["docs"][taken] = doc(taken, fact("someone else's"))
    result = await box.fold().run()
    assert result["status"] == "incomplete" and e.imports == []
    # The run id is random hex and the notes name left-ids.json by its path;
    # either may spell "b1", so both are masked before the search.
    text = (
        fi.ledger_path()
        .read_text()
        .replace(result["archive_dir"], "<archive dir>")
        .replace(result["run_id"], "<run>")
    )
    for memory_id in ("private:", "s2", "git:123", "conversation:a", "n1", "p1", "b1"):
        assert memory_id not in text, memory_id
    sidecar = json.loads((Path(result["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["shared"]["mixed_owner_documents"][0]["document"] == "private:hermes:s2"
    assert sidecar["coding-agent::web"]["documents"] == [taken]


async def test_a_bank_with_attachments_or_invalidated_facts_is_left_before_any_import(
    box: Box,
) -> None:
    box.engine.manifest_extra["pi-coder"] = {"attachment_count": 2}
    box.engine.manifest_extra["private__brain"] = {"invalidated_memory_count": 1}
    box.engine.model_history["coding-agent::web"] = [{"id": 1}, {"id": 2}]
    result = await box.fold().run()
    assert box.engine.imports == []
    notes = {b["bank"]: b["note"] for b in result["banks"]}
    assert "2 attachment(s), which a merge import does not carry" in notes["pi-coder"]
    assert "1 invalidated fact(s)" in notes["private__brain"]
    box.engine.manifest_extra.clear()
    done = await box.fold().run()
    assert done["status"] == "folded"
    web = next(b for b in done["banks"] if b["bank"] == "coding-agent::web")
    assert web["report"]["mental_model_history_not_carried"] == 2


async def test_two_banks_with_one_document_id_are_both_left_and_named(box: Box) -> None:
    e = box.engine
    e.banks["project__docs"] = empty_bank()
    e.banks["project__docs"]["docs"] = {"n1": doc("n1", fact("same id, other bank"))}
    result = await box.fold().run()
    assert e.imports == []
    notes = {b["bank"]: b["note"] for b in result["banks"]}
    assert "also in project__docs" in notes["shared"]
    assert "also in shared" in notes["project__docs"]
    sidecar = json.loads((Path(result["archive_dir"]) / fi.LEFT_IDS_NAME).read_text())
    assert sidecar["shared"]["ids"] == {"hal0:shared": {"documents": ["n1"]}}


async def test_an_id_an_earlier_run_sent_for_another_bank_is_named_in_the_clash(
    box: Box,
) -> None:
    e = box.engine
    first = await box.fold(only=["shared"]).run()
    assert first["folded"] == ["shared"]
    sent = len(e.imports)
    e.banks["project__docs"] = empty_bank()
    e.banks["project__docs"]["docs"] = {"n1": doc("n1", fact("same id, other bank"))}
    result = await box.fold().run()
    note = next(b["note"] for b in result["banks"] if b["bank"] == "project__docs")
    assert "sent there by an earlier run of shared" in note
    assert len(e.imports) == sent and result["status"] == "incomplete"


@pytest.mark.parametrize("skew", [1, -1])
async def test_an_import_that_lands_more_or_fewer_facts_than_sent_leaves_the_bank(
    box: Box, skew: int
) -> None:
    # Every recorded id is in the target; only the exact growth check sees it.
    box.engine.skew_import["hal0:shared"] = skew
    result = await box.fold().run()
    assert result["status"] == "incomplete"
    assert result["left"] == ["shared"]
    note = next(b["note"] for b in result["banks"] if b["bank"] == "shared")
    assert "hal0:shared grew by" in note
    _assert_on_the_old_layout(box)


async def test_a_refold_rechecks_models_of_a_part_that_sent_no_documents(box: Box) -> None:
    e = box.engine
    e.banks["private__brain"]["docs"] = {}
    e.banks["private__brain"]["models"] = {
        "habits": {"id": "habits", "name": "Habits", "tags": [], "content": "mine"}
    }
    await box.fold(only=["private__brain"]).run()
    assert "brain-habits" in e.banks["hal0:private"]["models"]
    del e.banks["hal0:private"]["models"]["brain-habits"]
    result = await box.fold().run()
    assert result["status"] == "folded"
    brain = next(b for b in result["banks"] if b["bank"] == "private__brain")
    assert "unchanged" not in (brain["note"] or "")
    assert "brain-habits" in e.banks["hal0:private"]["models"]


# ── review items 3, 5, 6, 10 ─────────────────────────────────────────────


async def test_an_observation_lost_on_a_resend_is_left_to_consolidation_not_the_bank(
    box: Box,
) -> None:
    e = box.engine
    e.banks["coding-agent::web"]["obs"] = [
        {
            "text": "vite",
            "tags": [],
            "sources": [{"document_id": "conversation:a", "fact_index": 0}],
        }
    ]
    # The first document lands, the import dies before its observation.
    e.fail_import.add("hal0:shared")
    await box.fold().run()
    assert "vite" not in [o["text"] for o in e.banks["hal0:shared"]["obs"]]
    retry = await box.fold(only=["coding-agent::web"]).run()
    # No merge can carry it now (its document is in hal0:shared): it is
    # counted for the target's consolidation, and the bank folds.
    assert retry["status"] == "folded"
    web = next(b for b in retry["banks"] if b["bank"] == "coding-agent::web")
    assert web["step"] == "folded"
    assert web["report"]["observations_to_rebuild"] == 1
    assert web["report"]["observations_to_rebuild_by_part"] == {"shared": 1}
    # Its fact landed in the earlier send; nothing of it is sent again.
    assert web["report"]["facts_requeued_for_rebuild"] == 0
    assert "vite" not in [o["text"] for o in e.banks["hal0:shared"]["obs"]]
    _assert_folded(box)


async def test_a_changed_document_whose_copy_is_deleted_folds_and_leaves_spanning_observations(
    box: Box,
) -> None:
    """The real box: fold, change, refusal, delete the copy, cascade, rerun, cutover."""
    e = box.engine
    stamp = "2026-11-01T10:00:00+00:00"
    pi = e.banks["pi-coder"]
    pi["docs"] = {
        "p1": doc(
            "p1",
            {**fact("pi note", "project:web"), "consolidated_at": stamp},
            {**fact("pi two", "project:web"), "consolidated_at": stamp},
        ),
        "p2": doc("p2", {**fact("pi other", "project:web"), "consolidated_at": stamp}),
    }
    pi["obs"] = [
        {"text": "p1 alone", "tags": [], "sources": [{"document_id": "p1", "fact_index": 0}]},
        {
            "text": "spans p1 and p2",
            "tags": [],
            "sources": [
                {"document_id": "p1", "fact_index": 1},
                {"document_id": "p2", "fact_index": 0},
            ],
        },
    ]
    p1, p2 = "web::pi-coder::p1", "web::pi-coder::p2"
    # 1. A run folds the bank, with both its observations.
    first = await box.fold(only=["pi-coder"]).run()
    assert first["folded"] == ["pi-coder"]
    shared = e.banks["hal0:shared"]
    assert sorted(o["text"] for o in shared["obs"]) == ["p1 alone", "spans p1 and p2"]
    # 2. A folded document changes in the old bank.
    pi["docs"]["p1"]["facts"].append(fact("appended", "project:web"))
    # 3. The next run refuses it as changed (and so imports nothing).
    second = await box.fold().run()
    assert second["status"] == "incomplete" and "pi-coder" in second["left"]
    note = next(b["note"] for b in second["banks"] if b["bank"] == "pi-coder")
    assert "changed in the old bank" in note and "observations_to_rebuild" in note
    _assert_on_the_old_layout(box)
    # 4. The operator deletes the target's copy through the engine. The engine
    # deletes every observation resting on it, the one that also rests on p2
    # (still in the target) too, and requeues p2's co-source fact.
    async with box.http(f"http://127.0.0.1:{NORMAL_PORT}") as http:
        resp = await http.delete(f"/v1/default/banks/hal0:shared/documents/{p1}")
        assert resp.status_code == 200
    assert shared["obs"] == []
    assert (p2, 0) in e.unconsolidated("hal0:shared")
    # The dry run says how many observations will be left to consolidation.
    plan = await box.fold().preflight()
    assert plan["refusals"] == []
    row = next(r for r in plan["banks"] if r["bank"] == "pi-coder")
    assert row["fold"]["observations_to_rebuild"] == 1
    # 5. The rerun folds every bank and cuts over.
    mark = len(e.imports)
    third = await box.fold().run()
    assert third["status"] == "folded"
    assert box.layout().two_bank
    assert write_gate.read_gate() is None and fi.load_journal() is None
    # 6. The observation that spans the resent p1 and the landed p2 is not
    # carried (the engine imports one only with all its source documents in
    # one call): counted, and p1's fact is sent marked for consolidation.
    report = next(b for b in third["banks"] if b["bank"] == "pi-coder")["report"]
    assert report["observations_to_rebuild"] == 1 > 0
    assert report["facts_requeued_for_rebuild"] == 1
    sent = [a for t, a in e.imports[mark:] if any(d["id"] == p1 for d in a["documents"])]
    assert len(sent) == 1
    assert [d["id"] for d in sent[0]["documents"]] == [p1]
    assert [o["text"] for o in sent[0]["observations"]] == ["p1 alone"]
    assert sent[0]["documents"][0]["facts"][1]["consolidated_at"] is None
    assert len(shared["docs"][p1]["facts"]) == 3
    assert sorted(o["text"] for o in shared["obs"]) == ["nature", "p1 alone"]
    # Consolidation takes up both facts of the dropped observation: p1's as
    # sent, p2's as the delete requeued it. p1's first fact is the carried
    # observation's and stays stamped.
    waiting = e.unconsolidated("hal0:shared")
    assert {(p1, 1), (p2, 0)} <= waiting
    assert (p1, 0) not in waiting
    # 7. Nothing private reached the shared bank.
    assert "visibility:private" not in e.all_tags("hal0:shared")
    assert all(not d.startswith("private:") for d in shared["docs"])
    assert "private:hermes:s1" in e.banks["hal0:private"]["docs"]
    assert "secret obs" not in [o["text"] for o in shared["obs"]]
    for target, archive in e.imports:
        if target == "hal0:shared":
            assert "visibility:private" not in json.dumps(archive)


async def test_owners_are_frozen_for_every_later_run_of_a_bank(box: Box) -> None:
    box.engine.fail_import.add("hal0:shared")
    await box.fold(owners={"pi": "pi-coder"}).run()
    frozen = fi.load_ledger()["banks"]["coding-agent::web"]
    assert frozen["owners"] == {"pi": "pi-coder"}
    assert frozen["known_clients"] == []
    plan = await box.fold(owners={"claude-code": "laptop"}).preflight()
    assert "owners_frozen" in _codes(plan)
    # A client named after the harness appears between runs: the frozen list
    # still files the bank's documents under the ids the first run gave them.
    box.clients = {"claude-code"}
    result = await box.fold().run()
    assert result["status"] == "folded"
    assert "web::hal0-legacy-claude-code::conversation:a" in box.engine.banks["hal0:shared"]["docs"]
    assert "web::claude-code::conversation:a" not in box.engine.banks["hal0:shared"]["docs"]


async def test_resume_refuses_a_changed_owner_map(box: Box) -> None:
    await box.kill_at("rewritten:shared")
    with pytest.raises(fi.FoldInRefused, match="keeps the owners"):
        await box.fold(owners={"claude-code": "laptop"}).resume()
    await box.fold().resume()
    _assert_folded(box)


async def test_a_private_banks_mental_model_goes_private_for_its_agent(box: Box) -> None:
    box.engine.banks["private__brain"]["models"] = {
        "habits": {"id": "habits", "name": "Habits", "tags": [], "content": "mine"}
    }
    await box.fold().run()
    models = box.engine.banks["hal0:private"]["models"]
    assert set(models) == {"brain-habits"}
    assert {"agent:brain", "visibility:private"} <= set(models["brain-habits"]["tags"])
    assert "brain-habits" not in box.engine.banks["hal0:shared"]["models"]


async def test_a_page_that_did_not_land_with_its_model_is_sent_again(box: Box) -> None:
    e = box.engine
    e.banks["coding-agent::web"]["pages"] = [
        {"id": "kf", "kind": "folder", "name": "Web", "parent_id": None},
        {
            "id": "kp",
            "kind": "page",
            "name": "Overview",
            "parent_id": "kf",
            "mental_model_id": "overview",
        },
    ]
    e.fail_pages.add("hal0:shared")
    first = await box.fold().run()
    assert first["left"] == ["coding-agent::web"]
    assert "web-overview" in e.banks["hal0:shared"]["models"]
    # The project folder was made before the send, as compat makes it; nothing is in it.
    (folder,) = e.banks["hal0:shared"]["pages"]
    assert (folder["kind"], folder["name"]) == ("folder", "project:web")
    before = len(e.imports)
    second = await box.fold(only=["coding-agent::web"]).run()
    assert second["status"] == "folded"
    (resend,) = [a for t, a in e.imports[before:] if t == "hal0:shared"]
    assert resend["documents"] == []
    new_kf = kp_ids.folded_node_id("coding-agent::web", "kf", "folder")
    new_kp = kp_ids.folded_node_id("coding-agent::web", "kp", "page")
    assert [p["id"] for p in resend["knowledge_pages"]] == [folder["id"], new_kf, new_kp]
    pages = {p["id"]: p for p in e.banks["hal0:shared"]["pages"]}
    assert set(pages) == {folder["id"], new_kf, new_kp}
    assert pages[new_kf]["parent_id"] == folder["id"]
    assert pages[new_kp]["parent_id"] == new_kf
    assert pages[new_kp]["mental_model_id"] == "web-overview"


async def test_the_routing_check_on_disk_refuses_a_tampered_archive(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = await box.kill_at("rewritten:shared")
    entry = next(b for b in journal.banks if b.bank == "shared")
    # Rebuild the platform bank's parts with the private split broken, as a
    # bug in the rewrite would, and put them where the run will read them.
    archive_dir = Path(journal.archive_dir)
    source = (archive_dir / entry.archive).read_bytes()
    with monkeypatch.context() as m:
        m.setattr(fi, "_document_private", lambda _plan, _doc: False)
        m.setattr(fi, "routing_problems", lambda *_a, **_k: [])
        m.setattr(fi, "shared_archive_problems", lambda _d: [])
        m.setattr(fi, "private_archive_problems", lambda _d: [])
        bad = fi.rewrite_archive(source, box.fold()._rewrite_plan(entry, journal))
    shared_part = entry.part("shared")
    assert shared_part is not None
    (archive_dir / shared_part.archive).write_bytes(bad.shared)
    (archive_dir / (entry.archive[: -len(".zip")] + ".provenance.json")).write_text(
        json.dumps(bad.provenance)
    )
    result = await box.fold().resume()
    note = next(b["note"] for b in result["banks"] if b["bank"] == "shared")
    assert "do not keep its private memory on the private side" in note
    # Caught by the pre-check, so no bank of the run was imported at all.
    assert box.engine.imports == []
    assert not any(
        "private:hermes:s1" in json.dumps(a) or "my secret" in json.dumps(a)
        for t, a in box.engine.imports
        if t == "hal0:shared"
    )


async def test_a_failure_before_any_import_is_undone(box: Box) -> None:
    def hook(point: str) -> None:
        if point == "isolated":
            raise fi.FoldInError("boom")

    with pytest.raises(fi.FoldInError, match="boom"):
        await box.fold(hook=hook).run()
    assert write_gate.read_gate() is None
    assert fi.load_journal() is None
    assert box.host.dropin_port is None
    assert box.layout().layout == bank_layout.LAYOUT_LEGACY
    assert box.engine.imports == []


# ── resume at every step ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "point",
    [
        "exported:coding-agent::web",
        "rewritten:coding-agent::web",
        "importing:coding-agent::web:shared",
        "imported:coding-agent::web:shared",
        "folded:coding-agent::web",
        "importing:shared:private",
        "before_cutover",
        "released",
        "recorded",
    ],
)
async def test_a_run_killed_at_any_step_completes_with_resume(box: Box, point: str) -> None:
    await box.kill_at(point)
    assert write_gate.read_gate() is not None
    assert fi.blocking_reason() is not None
    result = await box.fold().resume()
    assert result["left"] == []
    _assert_folded(box)


async def test_resume_waits_for_an_import_still_running_and_never_resends_it(box: Box) -> None:
    box.engine.hold_import.add("hal0:shared")
    with pytest.raises(fi.FoldInError, match="still processing") as caught:
        await box.fold().run()
    assert caught.value.resumable
    assert write_gate.read_gate() is not None
    (held,) = [k for k, v in box.engine.ops.items() if v.get("status") == "processing"]
    # Still running: a resume waits for it rather than send it again.
    with pytest.raises(fi.FoldInError, match="still processing"):
        await box.fold().resume()
    box.engine.hold_import.clear()
    box.engine.finish(held)
    await box.fold().resume()
    _assert_folded(box)
    sent = [t for t, _ in box.engine.imports if t == "hal0:shared"]
    # One shared part per bank that has one (shared, coding-agent::web, pi-coder): none twice.
    assert len(sent) == 3


async def test_resume_after_a_kill_between_send_and_record_resends_with_skip(box: Box) -> None:
    await box.kill_at("importing:pi-coder:shared")
    # The kill came before the request: nothing landed, the resend lands it all.
    await box.fold().resume()
    _assert_folded(box)


async def test_resume_without_root_is_refused(box: Box) -> None:
    await box.kill_at("rewritten:shared")
    box.privileged = False
    with pytest.raises(fi.FoldInRefused):
        await box.fold().resume()


async def test_a_lost_hal0_api_restart_is_resumable(box: Box) -> None:
    box.host.api_error = "unit not found"
    with pytest.raises(fi.FoldInError) as caught:
        await box.fold().run()
    assert caught.value.resumable
    assert write_gate.read_gate() is not None
    assert box.layout().two_bank
    box.host.api_error = None
    await box.fold().resume()
    _assert_folded(box)


# ── a pause left behind (second review, item 3) ────────────────────────


@pytest.mark.parametrize("cut_over", [True, False])
async def test_a_kill_between_retiring_the_journal_and_lifting_the_gate_is_cleared(
    box: Box, cut_over: bool
) -> None:
    if not cut_over:
        box.engine.orphans["pi-coder"] = 1

    def hook(reached: str) -> None:
        if reached == "retired":
            raise Killed

    with pytest.raises(Killed):
        await box.fold(hook=hook).run()
    # The journal is retired and the pause is still set: stuck, before the fix.
    assert fi.load_journal() is None
    assert write_gate.read_gate()["reason"] == write_gate.REASON_FOLD_IN
    assert "gate_set" in _codes(await box.fold().preflight())
    assert "--clear-gate" in (fi.blocking_reason() or "")
    box.privileged = False
    with pytest.raises(fi.FoldInRefused, match="root"):
        box.fold().clear_gate()
    box.privileged = True
    cleared = await box.fold().resume()
    assert cleared["status"] == "gate_cleared" and cleared["cut_over"] is cut_over
    assert write_gate.read_gate() is None
    assert fi.blocking_reason() is None
    assert box.layout().two_bank is cut_over


async def test_clear_gate_refuses_a_pause_no_finished_run_accounts_for(box: Box) -> None:
    with pytest.raises(fi.FoldInRefused, match="not paused by a fold-in"):
        box.fold().clear_gate()
    await box.kill_at("rewritten:shared")
    with pytest.raises(fi.FoldInRefused, match="--resume"):
        box.fold().clear_gate()
    await box.fold().resume()
    write_gate.engage_gate(reason=write_gate.REASON_FOLD_IN, run_id="someone-else")
    with pytest.raises(fi.FoldInRefused, match="the pause stays"):
        box.fold().clear_gate()
    assert write_gate.read_gate() is not None


# ── status ──────────────────────────────────────────────────────────────


async def test_status_reads_the_journal_and_the_record(box: Box) -> None:
    assert box.fold().status()["summary"] == "no fold-in is in progress"
    await box.kill_at("rewritten:shared")
    status = box.fold().status()
    assert status["journal"]["phase"] == fi.PHASE_FOLDING
    assert status["gate"]["reason"] == write_gate.REASON_FOLD_IN
    await box.fold().resume()
    assert "4 old bank(s) folded in" in box.fold().status()["summary"]


# ── interlocks ──────────────────────────────────────────────────────────


async def test_an_unfinished_fold_in_blocks_the_switch_both_ways(box: Box) -> None:
    await box.kill_at("rewritten:shared")
    reason = fi.blocking_reason()
    assert reason and "fold-in" in reason
    switch = es.EmbedderSwitch(
        box.client(f"http://127.0.0.1:{NORMAL_PORT}"),
        target=Embedder("local", "hindsight-ai/hs-embed-1"),
        configured=BGE,
        evidence=box.host.evidence,
        isolated_port=lambda: None,
        unit_text=lambda: SHIPPED_UNIT,
        hs_dir=box.hs,
        timeouts=FAST,
    )
    plan = await switch.preflight()
    assert "fold_in" in _codes(plan)
    with pytest.raises(es.SwitchRefused, match="fold-in"):
        await switch.clear_gate()


async def test_an_unfinished_switch_blocks_the_fold_in(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(es, "blocking_reason", lambda: "an embedder switch did not finish")
    plan = await box.fold().preflight()
    assert "embedder_switch" in _codes(plan)


async def test_the_switch_keeps_its_own_on_disk_names(box: Box) -> None:
    assert es.NAMES.journal == "memory-embedder-switch.json"
    assert es.NAMES.lock == "memory-embedder-switch.lock"
    assert es.NAMES.drop_in == "zzzz-hal0-embedder-switch.conf"
    for key in ("journal", "lock", "archive_prefix", "drop_in", "mirror", "gate_reason"):
        assert getattr(fi.NAMES, key) != getattr(es.NAMES, key), key


async def test_the_switch_does_not_read_the_fold_ins_journal_through_the_gate(box: Box) -> None:
    await box.kill_at("rewritten:shared")
    assert es.interrupted_switch() is None
    assert es.blocking_reason() is None
    assert fi.interrupted_fold_in() is not None


async def test_an_unfinished_fold_in_blocks_update_engine_upgrade_and_seeding(
    box: Box,
) -> None:
    from hal0.memory import bank_seed
    from hal0.updater import updater

    await box.kill_at("rewritten:shared")
    with pytest.raises(updater.UpdateBlockedByFoldIn):
        updater._raise_if_embedder_switch()
    assert "fold-in" in (bank_seed.switch_in_progress() or "")


def test_the_gate_message_names_the_fold_in() -> None:
    error = write_gate.MemoryWritesPaused({"reason": write_gate.REASON_FOLD_IN})
    assert "hal0 memory migrate fold-in --status" in str(error)


# ── knowledge pages of a coding bank (#3635) ────────────────────────────


#: The coding-agents plugin's page trigger (dist/mcp-server.js ``buildPageTrigger``).
PLUGIN_TRIGGER = {
    "fact_types": ["world", "experience", "observation"],
    "tags_match": "all",
    "refresh_after_consolidation": True,
}


def seed_pages(box: Box, bank: str = "coding-agent::web", *, prefix: str = "") -> None:
    """The plugin's tree in an old coding bank: a standard page at the root and an
    ``Initiatives`` folder with one initiative page that links to the first.

    The standard page has the plugin's own trigger, which reads no project, so
    the fold-in carries it with its content cleared. The initiative page's
    trigger already reads the bank's project as compat scopes a page, so it
    keeps its content and its links are rewritten.
    """
    b = box.engine.banks.setdefault(bank, empty_bank())
    slug = bank.split("::", 1)[1]
    scoped = kp_ids.page_trigger(PLUGIN_TRIGGER, ["knowledge:feature-work"], slug)
    b["models"].update(
        {
            f"{prefix}mm-map": {
                "id": f"{prefix}mm-map",
                "name": "Component map",
                "source_query": "How is this codebase put together?",
                "tags": ["knowledge:component"],
                "trigger": json.dumps(PLUGIN_TRIGGER),
                "content": "The map.",
                "last_refreshed_at": "2026-11-11T00:00:00+00:00",
                "max_tokens": 4096,
            },
            f"{prefix}mm-init": {
                "id": f"{prefix}mm-init",
                "name": "Bank layout",
                "source_query": 'Summarize the "Bank layout" initiative',
                "tags": ["knowledge:feature-work"],
                "trigger": scoped,
                "content": f"See [[page:{prefix}kp-map]] and [[page:elsewhere]].",
                "max_tokens": 4096,
            },
        }
    )
    b["pages"].extend(
        [
            {
                "id": f"{prefix}kp-map",
                "kind": "page",
                "name": "Component map",
                "parent_id": None,
                "mental_model_id": f"{prefix}mm-map",
            },
            {"id": f"{prefix}kf-init", "kind": "folder", "name": "Initiatives", "parent_id": None},
            {
                "id": f"{prefix}kp-init",
                "kind": "page",
                "name": "Bank layout",
                "parent_id": f"{prefix}kf-init",
                "mental_model_id": f"{prefix}mm-init",
            },
        ]
    )


def shared_nodes(box: Box) -> dict[str, dict[str, Any]]:
    return {str(p["id"]): p for p in box.engine.banks["hal0:shared"]["pages"]}


def project_folder(box: Box, slug: str) -> dict[str, Any]:
    (folder,) = [
        p
        for p in box.engine.banks["hal0:shared"]["pages"]
        if p["kind"] == "folder" and p["name"] == f"project:{slug}" and not p.get("parent_id")
    ]
    return folder


def _new(bank: str, old: str, kind: str = "page") -> str:
    return kp_ids.folded_node_id(bank, old, kind)


def _assert_pages_placed(box: Box, bank: str = "coding-agent::web", slug: str = "web") -> None:
    nodes = shared_nodes(box)
    folder = project_folder(box, slug)
    kp_map, kf_init, kp_init = (
        _new(bank, "kp-map"),
        _new(bank, "kf-init", "folder"),
        _new(bank, "kp-init"),
    )
    assert nodes[kp_map]["parent_id"] == folder["id"]
    assert nodes[kf_init]["parent_id"] == folder["id"]
    assert nodes[kp_init]["parent_id"] == kf_init
    models = box.engine.banks["hal0:shared"]["models"]
    page_model = models[nodes[kp_init]["mental_model_id"]]
    assert page_model["name"] == "Bank layout"
    assert page_model["source_query"] == 'Summarize the "Bank layout" initiative'
    assert kp_ids.trigger_scope_held(page_model["trigger"], slug)
    assert page_model["trigger"]["tags_match"] == "all"
    assert "visibility:private" not in page_model["tags"]
    # The link names the page's new id; one to a page the bank never had stays.
    assert page_model["content"] == f"See [[page:{kp_map}]] and [[page:elsewhere]]."
    # The standard page's old trigger read no project: it is rebuilt from nothing.
    map_model = models[nodes[kp_map]["mental_model_id"]]
    assert map_model["content"] == ""
    assert map_model["last_refreshed_at"] == fi.NEVER_REFRESHED_AT
    assert kp_ids.trigger_scope_held(map_model["trigger"], slug)
    rows = kp_ids.load_page_map()["targets"]["hal0:shared"]
    for old, kind in (("kp-map", "page"), ("kf-init", "folder"), ("kp-init", "page")):
        assert rows[old] == {
            "id": _new(bank, old, kind),
            "kind": kind,
            "folder": folder["id"],
            "project": slug,
            "bank": bank,
        }


async def test_a_coding_banks_pages_land_in_its_project_folder_stamped_and_mapped(
    box: Box,
) -> None:
    box.clients.add("cc")
    seed_pages(box)
    result = await box.fold(owners={"coding-agent": "cc"}).run()
    assert result["cut_over"] is True
    _assert_pages_placed(box)
    models = box.engine.banks["hal0:shared"]["models"]
    page_model = models[shared_nodes(box)[_new("coding-agent::web", "kp-init")]["mental_model_id"]]
    # Through the envelope with the owner the bank's documents get.
    assert [t for t in page_model["tags"] if t.startswith("agent:")] == ["agent:cc"]
    assert "project:web" in page_model["tags"]
    assert "knowledge:feature-work" in page_model["tags"]
    assert {"tags": ["knowledge:feature-work"], "match": "all"} in page_model["trigger"][
        "tag_groups"
    ]
    entry = next(b for b in result["banks"] if b["bank"] == "coding-agent::web")
    assert entry["report"]["knowledge_pages"]["placed"] == 2
    # The folder was made once, through the engine's own route, as compat makes it.
    assert box.events.count("folder:hal0:shared:project:web") == 1


async def test_pages_join_a_project_folder_the_target_already_has(box: Box) -> None:
    seed_pages(box)
    box.engine.banks["hal0:shared"] = empty_bank()
    box.engine.banks["hal0:shared"]["pages"] = [
        {"id": "kf-zzz", "kind": "folder", "name": "project:web", "parent_id": None},
        {"id": "kf-aaa", "kind": "folder", "name": "project:atlas", "parent_id": None},
    ]
    await box.fold().run()
    assert project_folder(box, "web")["id"] == "kf-zzz"
    assert not any(e.startswith("folder:") for e in box.events)
    _assert_pages_placed(box)


@pytest.mark.parametrize("raced", ["kf-0raced", "kf-zraced"])
async def test_a_project_folder_another_writer_creates_meanwhile_is_shared(
    box: Box, raced: str
) -> None:
    """Between the fold-in's tree read and its POST, another writer creates
    ``project:web``. The fold-in reads the tree again and puts the pages in the
    first folder in id order, the one compat reads and writes, whichever made it."""
    seed_pages(box)
    box.engine.banks["hal0:shared"] = empty_bank()

    def race(bank: str) -> None:
        if bank == "hal0:shared":
            box.engine.banks[bank]["pages"].append(
                {"id": raced, "kind": "folder", "name": "project:web", "parent_id": None}
            )

    box.engine.before_folder_post = race
    result = await box.fold().run()
    assert result["cut_over"] is True, result["left"]
    roots = box.engine.tree("hal0:shared")
    folders = kp_ids.project_folders(roots, "web")
    assert len(folders) == 2
    first = str(folders[0]["id"])
    assert first == min(raced, next(str(f["id"]) for f in folders if f["id"] != raced))
    nodes = shared_nodes(box)
    for old, kind in (("kp-map", "page"), ("kf-init", "folder")):
        assert nodes[_new("coding-agent::web", old, kind)]["parent_id"] == first
    # The other folder is left empty, and the page map names the shared one.
    other = next(f for f in folders if f["id"] != first)
    assert not any(
        p.get("parent_id") == other["id"] for p in box.engine.banks["hal0:shared"]["pages"]
    )
    rows = kp_ids.load_page_map()["targets"]["hal0:shared"]
    assert rows["kp-map"]["folder"] == first


async def test_a_name_the_target_folder_already_holds_keeps_it_and_the_folded_one_is_renamed(
    box: Box,
) -> None:
    """A page the plugin wrote through compat before the run keeps its name. A
    folder of a name the target has is not renamed: folder names are not unique."""
    seed_pages(box)
    box.engine.banks["hal0:shared"] = empty_bank()
    box.engine.banks["hal0:shared"]["models"]["mm-own"] = {
        "id": "mm-own",
        "name": "component map",
        "tags": [],
        "trigger": kp_ids.page_trigger(PLUGIN_TRIGGER, [], "web"),
        "content": "",
    }
    box.engine.banks["hal0:shared"]["pages"] = [
        {"id": "kf-web", "kind": "folder", "name": "project:web", "parent_id": None},
        {"id": "kf-own", "kind": "folder", "name": "initiatives", "parent_id": "kf-web"},
        {
            "id": "kp-own",
            "kind": "page",
            "name": "component map",
            "parent_id": "kf-web",
            "mental_model_id": "mm-own",
        },
    ]
    result = await box.fold().run()
    assert result["cut_over"] is True
    nodes = shared_nodes(box)
    assert nodes["kp-own"]["name"] == "component map"
    assert nodes[_new("coding-agent::web", "kp-map")]["name"] == (
        "Component map (coding-agent::web)"
    )
    # Two sibling folders of one name, the folded one under its own name.
    assert nodes["kf-own"]["name"] == "initiatives"
    folded = nodes[_new("coding-agent::web", "kf-init", "folder")]
    assert (folded["name"], folded["parent_id"]) == ("Initiatives", "kf-web")
    keepers = fi.load_ledger()["page_keepers"]["hal0:shared"]
    assert keepers["web/component map"] == "target"
    assert "web/initiatives" not in keepers


async def test_a_rename_that_still_collides_leaves_the_bank_before_any_import(box: Box) -> None:
    seed_pages(box)
    box.engine.banks["hal0:shared"] = empty_bank()
    box.engine.banks["hal0:shared"]["pages"] = [
        {"id": "kf-web", "kind": "folder", "name": "project:web", "parent_id": None},
        {"id": "kp-a", "kind": "page", "name": "Component map", "parent_id": "kf-web"},
        {
            "id": "kp-b",
            "kind": "page",
            "name": "Component map (coding-agent::web)",
            "parent_id": "kf-web",
        },
    ]
    result = await box.fold().run()
    assert "coding-agent::web" in result["left"]
    note = next(b["note"] for b in result["banks"] if b["bank"] == "coding-agent::web")
    assert "the renamed name is taken too" in note
    assert box.engine.imports == []
    left_ids = json.loads(Path(note.rsplit(" ", 1)[-1]).read_text())
    assert left_ids["coding-agent::web"]["page_names"] == [
        "project:web/component map (coding-agent::web)"
    ]


async def test_two_banks_with_one_page_name_keep_one_plain_and_rename_the_other(box: Box) -> None:
    seed_pages(box)
    seed_pages(box, "claude-code::web", prefix="cc-")
    # Both name the project directly: the latest refresh keeps the plain name.
    box.engine.banks["coding-agent::web"]["models"]["mm-map"]["last_refreshed_at"] = (
        "2026-11-10T00:00:00+00:00"
    )
    box.engine.banks["claude-code::web"]["models"]["cc-mm-map"]["last_refreshed_at"] = (
        "2026-11-01T00:00:00+00:00"
    )
    result = await box.fold().run()
    assert result["cut_over"] is True
    nodes = shared_nodes(box)
    assert nodes[_new("coding-agent::web", "kp-map")]["name"] == "Component map"
    assert (
        nodes[_new("claude-code::web", "cc-kp-map")]["name"] == "Component map (claude-code::web)"
    )
    # Folder names are not unique: both banks' Initiatives folders keep the
    # name, side by side in the project folder, each with its own pages.
    folder = project_folder(box, "web")["id"]
    for bank, old in (("claude-code::web", "cc-kf-init"), ("coding-agent::web", "kf-init")):
        node = nodes[_new(bank, old, "folder")]
        assert (node["name"], node["parent_id"]) == ("Initiatives", folder)
    assert nodes[_new("claude-code::web", "cc-kp-init")]["parent_id"] == _new(
        "claude-code::web", "cc-kf-init", "folder"
    )
    model = box.engine.banks["hal0:shared"]["models"][
        nodes[_new("claude-code::web", "cc-kp-map")]["mental_model_id"]
    ]
    assert model["name"] == "Component map (claude-code::web)"


async def test_a_page_of_another_project_stays_out_of_this_projects_folder(box: Box) -> None:
    seed_pages(box)
    seed_pages(box, "coding-agent::atlas", prefix="a-")
    await box.fold().run()
    nodes = shared_nodes(box)
    web, atlas = project_folder(box, "web"), project_folder(box, "atlas")
    assert nodes[_new("coding-agent::atlas", "a-kp-map")]["parent_id"] == atlas["id"]
    assert nodes[_new("coding-agent::web", "kp-map")]["parent_id"] == web["id"]
    rows = kp_ids.load_page_map()["targets"]["hal0:shared"]
    assert rows["a-kp-map"]["project"] == "atlas"
    assert rows["a-kp-map"]["folder"] == atlas["id"]


@pytest.mark.parametrize(
    "point",
    [
        "rewritten:coding-agent::web",
        "placed:coding-agent::web",
        "importing:coding-agent::web:shared",
        "imported:coding-agent::web:shared",
        "folded:coding-agent::web",
    ],
)
async def test_a_run_killed_around_the_page_step_completes_with_resume(
    box: Box, point: str
) -> None:
    seed_pages(box)
    await box.kill_at(point)
    result = await box.fold().resume()
    assert result["left"] == []
    _assert_pages_placed(box)
    # Never a second project folder, never a page twice.
    folders = [p for p in box.engine.banks["hal0:shared"]["pages"] if p["name"] == "project:web"]
    assert len(folders) == 1
    assert len(shared_nodes(box)) == 4


async def test_a_resend_after_the_pages_failed_lands_them_in_the_folder(box: Box) -> None:
    seed_pages(box)
    box.engine.fail_pages.add("hal0:shared")
    first = await box.fold().run()
    assert "coding-agent::web" in first["left"]
    assert "hal0:shared" not in kp_ids.load_page_map()["targets"]
    await box.fold().run()
    _assert_pages_placed(box)


async def test_a_page_an_earlier_build_sent_unstamped_refuses_until_its_copy_is_deleted(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier build of the fold-in carried the page with its old trigger,
    at the root, under an id the engine chose. The page landed; its re-stamp
    never did. The model's spec changed, so the bank is refused, not merged."""
    seed_pages(box)

    def unplaced(plan: Any, pages: list[dict[str, Any]], *_rest: Any) -> Any:
        return fi._Placement(
            rows=[{**p} for p in pages],
            provenance={str(p["id"]): str(p["id"]) for p in pages},
            folders={},
            nodes={},
            names=[],
        )

    with monkeypatch.context() as m:
        m.setattr(fi, "_place_pages", unplaced)
        first = await box.fold(only=["coding-agent::web"]).run()
    assert first["left"] == []
    second = await box.fold().run()
    assert "coding-agent::web" in second["left"]
    note = next(b["note"] for b in second["banks"] if b["bank"] == "coding-agent::web")
    assert "have changed in the old bank since" in note
    assert second["cut_over"] is False


async def test_a_page_of_a_bank_that_held_private_facts_lands_with_nothing_generated(
    box: Box,
) -> None:
    seed_pages(box)
    box.engine.banks["coding-agent::web"]["docs"]["secret"] = doc(
        "secret", fact("token is hunter2", "visibility:private", "agent:claude-code")
    )
    await box.fold().run()
    nodes = shared_nodes(box)
    model = box.engine.banks["hal0:shared"]["models"][
        nodes[_new("coding-agent::web", "kp-init")]["mental_model_id"]
    ]
    assert model["content"] == ""
    assert kp_ids.trigger_scope_held(model["trigger"], "web")
    assert "hunter2" not in json.dumps(box.engine.banks["hal0:shared"])


async def test_the_platform_banks_pages_keep_their_tree(box: Box) -> None:
    """Pages of a bank that is not a coding bank are carried as before: same
    folders, the engine's own fresh ids, scope untouched, nothing in the map."""
    shared = box.engine.banks["shared"]
    shared["models"]["mm-hal0"] = {"id": "mm-hal0", "name": "Overview", "tags": [], "content": "o"}
    shared["pages"] = [
        {"id": "kf-hal0", "kind": "folder", "name": "Hal0", "parent_id": None},
        {
            "id": "kp-hal0",
            "kind": "page",
            "name": "Overview",
            "parent_id": "kf-hal0",
            "mental_model_id": "mm-hal0",
        },
    ]
    await box.fold().run()
    pages = box.engine.banks["hal0:shared"]["pages"]
    (folder,) = [p for p in pages if p["name"] == "Hal0"]
    (page,) = [p for p in pages if p["name"] == "Overview"]
    assert folder["id"] != "kf-hal0" and page["parent_id"] == folder["id"]
    assert box.engine.banks["hal0:shared"]["models"]["mm-hal0"]["tags"] == []
    assert "hal0:shared" not in kp_ids.load_page_map()["targets"]


async def test_pages_that_land_outside_their_folder_leave_the_bank(box: Box) -> None:
    seed_pages(box)
    box.engine.pages_at_root.add("hal0:shared")
    result = await box.fold().run()
    assert "coding-agent::web" in result["left"]
    note = next(b["note"] for b in result["banks"] if b["bank"] == "coding-agent::web")
    assert "not in their project folder or without its scope" in note
    assert result["cut_over"] is False
    assert "hal0:shared" not in kp_ids.load_page_map()["targets"]


#: The five pages every coding-agents plugin seeds (dist/mcp-server.js ``seedPages``).
STANDARD_PAGES = (
    "Component map",
    "Conventions and patterns",
    "Core concepts",
    "Initiatives and enhancements",
    "Key decisions and rationale",
)
#: The reference box: three coding banks of one project.
CT105_BANKS = ("coding-agent::hal0-mono", "Hal0::Agents", "pi-coder")


def _std_id(bank: str, index: int) -> str:
    return f"kp-{fi._slug_of(bank)}-{index}"


def seed_ct105(box: Box) -> None:
    """Three coding banks whose project is hal0, each with the five standard pages.

    ``coding-agent::hal0-mono`` names its repository (the registry maps
    ``hal0-mono`` to ``hal0``); ``Hal0::Agents`` and ``pi-coder`` take the
    project from their pages' own tags. Each page links to the bank's first.
    """
    box.cfg.projects = SimpleNamespace(aliases={"hal0-mono": "hal0"}, deny=None, registered=())
    box.clients.add("cc")
    for bank in CT105_BANKS:
        b = box.engine.banks.setdefault(bank, empty_bank())
        tags = [] if bank == "coding-agent::hal0-mono" else ["project:hal0"]
        for index, name in enumerate(STANDARD_PAGES):
            mm = f"mm-{fi._slug_of(bank)}-{index}"
            # hal0-mono's pages already read their project as compat scopes a
            # page, so they keep their content; the tag-project banks' pages
            # are rebuilt whatever their trigger.
            trigger = (
                kp_ids.page_trigger(PLUGIN_TRIGGER, [f"knowledge:std-{index}"], "hal0")
                if bank == "coding-agent::hal0-mono"
                else PLUGIN_TRIGGER
            )
            b["models"][mm] = {
                "id": mm,
                "name": name,
                "source_query": f"What are the {name.lower()}?",
                "tags": [f"knowledge:std-{index}", *tags],
                "trigger": trigger,
                "content": f"{name} of {bank}; see [[page:{_std_id(bank, 0)}]]",
                "last_refreshed_at": "2026-11-12T00:00:00+00:00",
            }
            b["pages"].append(
                {
                    "id": _std_id(bank, index),
                    "kind": "page",
                    "name": name,
                    "parent_id": None,
                    "mental_model_id": mm,
                }
            )


async def test_three_coding_banks_of_one_project_fold_with_one_plain_set_and_cut_over(
    box: Box,
) -> None:
    seed_ct105(box)
    result = await box.fold(owners={"coding-agent": "cc"}).run()
    assert result["left"] == []
    assert result["cut_over"] is True
    folder = project_folder(box, "hal0")
    under = [p for p in box.engine.banks["hal0:shared"]["pages"] if p["parent_id"] == folder["id"]]
    names = sorted(p["name"] for p in under)
    expected = sorted(
        [*STANDARD_PAGES]
        + [f"{n} (Hal0::Agents)" for n in STANDARD_PAGES]
        + [f"{n} (pi-coder)" for n in STANDARD_PAGES]
    )
    assert names == expected
    # The bank whose id names the project keeps the plain names.
    nodes = shared_nodes(box)
    for index, name in enumerate(STANDARD_PAGES):
        assert (
            nodes[_new("coding-agent::hal0-mono", _std_id("coding-agent::hal0-mono", index))][
                "name"
            ]
            == name
        )
    # Every page, renamed or not, is mapped from its old id.
    rows = kp_ids.load_page_map()["targets"]["hal0:shared"]
    for bank in CT105_BANKS:
        for index in range(len(STANDARD_PAGES)):
            assert rows[_std_id(bank, index)]["id"] == _new(bank, _std_id(bank, index))
            assert rows[_std_id(bank, index)]["folder"] == folder["id"]
    keepers = fi.load_ledger()["page_keepers"]["hal0:shared"]
    assert {keepers[f"hal0/{n.lower()}"] for n in STANDARD_PAGES} == {"coding-agent::hal0-mono"}


async def test_the_keeper_of_a_name_is_the_ledgers_on_every_later_run(box: Box) -> None:
    """Stable across runs: a later run follows the recorded keeper, not a fresh ranking."""
    seed_ct105(box)
    first = await box.fold(owners={"coding-agent": "cc"}, only=["pi-coder"]).run()
    assert first["left"] == []
    keepers = fi.load_ledger()["page_keepers"]["hal0:shared"]
    assert keepers["hal0/component map"] == "pi-coder"
    second = await box.fold(owners={"coding-agent": "cc"}).run()
    assert second["left"] == [] and second["cut_over"] is True
    nodes = shared_nodes(box)
    assert nodes[_new("pi-coder", _std_id("pi-coder", 0))]["name"] == "Component map"
    assert (
        nodes[_new("coding-agent::hal0-mono", _std_id("coding-agent::hal0-mono", 0))]["name"]
        == "Component map (coding-agent::hal0-mono)"
    )


@pytest.mark.parametrize("point", ["rewritten:pi-coder", "placed:Hal0::Agents", "folded:pi-coder"])
async def test_a_ct105_run_killed_around_the_renames_completes_with_resume(
    box: Box, point: str
) -> None:
    seed_ct105(box)
    await box.kill_at(point, owners={"coding-agent": "cc"})
    result = await box.fold().resume()
    assert result["left"] == [] and result["cut_over"] is True
    folder = project_folder(box, "hal0")
    under = [p for p in box.engine.banks["hal0:shared"]["pages"] if p["parent_id"] == folder["id"]]
    assert len(under) == 15
    assert len({p["name"].lower() for p in under}) == 15


def _root_pages(box: Box) -> dict[str, dict[str, Any]]:
    return {
        str(p["id"]): p
        for p in box.engine.banks["hal0:shared"]["pages"]
        if p["kind"] == "page" and not p.get("parent_id")
    }


async def test_an_unplaced_banks_page_named_as_a_platform_root_page_is_renamed_not_dropped(
    box: Box,
) -> None:
    """#3670: ``coding-agent::tmp`` resolves to no project, so its pages stay at
    the target's root, where the platform bank's own root pages land too. A
    page's name is unique per parent at the root as well
    (``uq_kp_folder_pagename``): the platform page keeps its name and the
    folded one is renamed, instead of being dropped by the import and leaving
    the bank on every run."""
    seed_pages(box, "coding-agent::tmp")
    shared = box.engine.banks["shared"]
    shared["models"]["mm-plat"] = {
        "id": "mm-plat",
        "name": "Component map",
        "tags": [],
        "content": "the platform's",
    }
    shared["pages"] = [
        {
            "id": "kp-plat",
            "kind": "page",
            "name": "Component map",
            "parent_id": None,
            "mental_model_id": "mm-plat",
        }
    ]
    result = await box.fold().run()
    assert result["left"] == [], result["banks"]
    assert result["cut_over"] is True
    roots = sorted(p["name"] for p in _root_pages(box).values())
    assert roots == ["Component map", "Component map (coding-agent::tmp)"]
    folded = shared_nodes(box)[_new("coding-agent::tmp", "kp-map")]
    assert folded["parent_id"] is None
    assert folded["name"] == "Component map (coding-agent::tmp)"
    model = box.engine.banks["hal0:shared"]["models"][folded["mental_model_id"]]
    assert model["name"] == "Component map (coding-agent::tmp)"
    entry = next(b for b in result["banks"] if b["bank"] == "coding-agent::tmp")
    assert entry["report"]["knowledge_pages"]["unplaced"] == 2
    assert entry["report"]["knowledge_pages"]["renamed"] == 1
    keepers = fi.load_ledger()["page_keepers"]["hal0:shared"]
    assert keepers[f"{fi.ROOT_PAGE_FOLDER}/component map"] == "shared"


async def test_two_unplaced_banks_with_one_root_page_name_keep_one_plain(box: Box) -> None:
    """The reference box: ``coding-agent::tmp`` and ``coding-agent::workdir``
    both resolve to no project and both bring the plugin's standard pages to the
    root, next to a root page the target already holds."""
    seed_pages(box, "coding-agent::tmp")
    seed_pages(box, "coding-agent::workdir", prefix="w-")
    box.engine.banks["coding-agent::workdir"]["models"]["w-mm-map"]["last_refreshed_at"] = (
        "2026-11-01T00:00:00+00:00"
    )
    target = box.engine.banks.setdefault("hal0:shared", empty_bank())
    target["models"]["mm-there"] = {
        "id": "mm-there",
        "name": "Bank layout",
        "tags": [],
        "content": "already at the root",
    }
    target["pages"] += [
        {
            "id": "kp-there",
            "kind": "page",
            "name": "bank layout",
            "parent_id": None,
            "mental_model_id": "mm-there",
        }
    ]
    result = await box.fold().run()
    assert result["left"] == [], result["banks"]
    assert result["cut_over"] is True
    nodes = shared_nodes(box)
    assert nodes[_new("coding-agent::tmp", "kp-map")]["name"] == "Component map"
    assert (
        nodes[_new("coding-agent::workdir", "w-kp-map")]["name"]
        == "Component map (coding-agent::workdir)"
    )
    roots = [p["name"].lower() for p in _root_pages(box).values()]
    assert len(roots) == len(set(roots))
    # A page inside a bank's own folder is unique under that folder already.
    assert nodes[_new("coding-agent::tmp", "kp-init")]["name"] == "Bank layout"
    assert nodes[_new("coding-agent::workdir", "w-kp-init")]["name"] == "Bank layout"
    assert nodes["kp-there"]["name"] == "bank layout"


async def test_a_root_page_folded_before_the_root_rule_keeps_its_name_against_a_newer_bank(
    box: Box,
) -> None:
    """A run before #3670 put an unplaced bank's pages at the root under their
    plain names and recorded no keeper for them. A later run that brings a
    second unplaced bank with a newer page of that name must leave the name
    with the page the target already holds: the import never renames an
    existing node, so renaming the first bank's page would read as a changed
    model and hold back every bank of the run."""
    seed_pages(box, "coding-agent::tmp")
    first = await box.fold(only=["coding-agent::tmp"]).run()
    assert first["left"] == [], first["banks"]
    key = f"{fi.ROOT_PAGE_FOLDER}/component map"
    ledger = fi.load_ledger()
    assert ledger["page_keepers"]["hal0:shared"].pop(key) == "coding-agent::tmp"
    fi.ledger_path().write_text(json.dumps(ledger), encoding="utf-8")
    seed_pages(box, "coding-agent::workdir", prefix="w-")
    box.engine.banks["coding-agent::workdir"]["models"]["w-mm-map"]["last_refreshed_at"] = (
        "2026-11-15T00:00:00+00:00"
    )
    second = await box.fold().run()
    assert second["left"] == [], second["banks"]
    nodes = shared_nodes(box)
    assert nodes[_new("coding-agent::tmp", "kp-map")]["name"] == "Component map"
    assert (
        nodes[_new("coding-agent::workdir", "w-kp-map")]["name"]
        == "Component map (coding-agent::workdir)"
    )
    roots = [p["name"].lower() for p in _root_pages(box).values()]
    assert len(roots) == len(set(roots))
    assert fi.load_ledger()["page_keepers"]["hal0:shared"][key] == "coding-agent::tmp"


async def test_an_unplaced_bank_whose_renamed_root_name_is_taken_too_is_left_before_import(
    box: Box,
) -> None:
    seed_pages(box, "coding-agent::tmp")
    target = box.engine.banks.setdefault("hal0:shared", empty_bank())
    target["pages"] += [
        {"id": "kp-a", "kind": "page", "name": "Component map", "parent_id": None},
        {
            "id": "kp-b",
            "kind": "page",
            "name": "Component map (coding-agent::tmp)",
            "parent_id": None,
        },
    ]
    result = await box.fold().run()
    assert "coding-agent::tmp" in result["left"]
    note = next(b["note"] for b in result["banks"] if b["bank"] == "coding-agent::tmp")
    assert "the renamed name is taken too" in note
    assert box.engine.imports == []
    left_ids = json.loads(Path(note.rsplit(" ", 1)[-1]).read_text())
    assert left_ids["coding-agent::tmp"]["page_names"] == ["root/component map (coding-agent::tmp)"]


def test_a_renamed_name_fits_the_engines_column() -> None:
    assert fi.renamed_page_name("Component map", "pi-coder") == "Component map (pi-coder)"
    long = fi.renamed_page_name("x" * 300, "coding-agent::hal0-mono")
    assert len(long) == fi.PAGE_NAME_MAX
    assert long.endswith(" (coding-agent::hal0-mono)")


async def test_the_dry_run_counts_each_banks_pages_by_owner(box: Box) -> None:
    seed_ct105(box)
    plan = await box.fold().preflight()
    rows = {b["bank"]: b for b in plan["banks"]}
    mono = rows["coding-agent::hal0-mono"]["fold"]["knowledge_pages"]
    assert mono["owners"] == {"hal0-legacy-coding-agent": 5}
    assert sorted(mono["pseudo_owned"]) == sorted(STANDARD_PAGES)
    # Pi's harness has a known owner; nothing of it goes under a pseudo-owner.
    pi = rows["pi-coder"]["fold"]["knowledge_pages"]
    assert pi["owners"] == {"pi-coder": 5} and "pseudo_owned" not in pi
    mapped = await box.fold(owners={"coding-agent": "cc"}).preflight()
    rows = {b["bank"]: b for b in mapped["banks"]}
    assert rows["coding-agent::hal0-mono"]["fold"]["knowledge_pages"]["owners"] == {"cc": 5}


async def test_the_reference_box_with_a_page_compat_already_wrote_keeps_that_page(
    box: Box,
) -> None:
    """Three coding banks of one project, five standard names each, and one of
    the names already in the target's folder, written through compat: that
    page keeps its name, every folded copy of it is renamed, and the rest keep
    one plain set."""
    seed_ct105(box)
    target = box.engine.banks.setdefault("hal0:shared", empty_bank())
    target["models"]["mm-compat"] = {
        "id": "mm-compat",
        "name": "Core concepts",
        "tags": ["agent:cc", "kind:durable", "project:hal0"],
        "content": "written through compat",
    }
    target["pages"] += [
        {"id": "kf-compat", "kind": "folder", "name": "project:hal0", "parent_id": None},
        {
            "id": "kp-compat",
            "kind": "page",
            "name": "Core concepts",
            "parent_id": "kf-compat",
            "mental_model_id": "mm-compat",
        },
    ]
    result = await box.fold(owners={"coding-agent": "cc"}).run()
    assert result["left"] == [] and result["cut_over"] is True
    folder = project_folder(box, "hal0")
    assert folder["id"] == "kf-compat"
    under = [p for p in box.engine.banks["hal0:shared"]["pages"] if p["parent_id"] == folder["id"]]
    names = sorted(p["name"] for p in under)
    others = [n for n in STANDARD_PAGES if n != "Core concepts"]
    assert names == sorted(
        [*STANDARD_PAGES]
        + [f"Core concepts ({bank})" for bank in CT105_BANKS]
        + [f"{n} ({bank})" for n in others for bank in ("Hal0::Agents", "pi-coder")]
    )
    assert shared_nodes(box)["kp-compat"]["name"] == "Core concepts"
    keepers = fi.load_ledger()["page_keepers"]["hal0:shared"]
    assert keepers["hal0/core concepts"] == "target"
    rows = kp_ids.load_page_map()["targets"]["hal0:shared"]
    for bank in CT105_BANKS:
        for index in range(len(STANDARD_PAGES)):
            assert rows[_std_id(bank, index)]["id"] == _new(bank, _std_id(bank, index))


async def test_folders_of_one_name_are_no_conflict(box: Box) -> None:
    """``uq_kp_folder_pagename`` is ``WHERE kind = 'page'``: two folders of one
    name, and a folder named as a page, land side by side, none renamed."""
    seed_pages(box)
    b = box.engine.banks["coding-agent::web"]
    for parent in ("kf-two", "kf-map"):
        b["models"][f"mm-{parent}"] = {
            "id": f"mm-{parent}",
            "name": "Notes",
            "tags": ["knowledge:notes"],
            "trigger": PLUGIN_TRIGGER,
            "content": "",
        }
    b["pages"].extend(
        [
            {"id": "kf-two", "kind": "folder", "name": "initiatives", "parent_id": None},
            {"id": "kf-map", "kind": "folder", "name": "Component map", "parent_id": None},
            *(
                {
                    "id": f"kp-{parent}",
                    "kind": "page",
                    "name": "Notes",
                    "parent_id": parent,
                    "mental_model_id": f"mm-{parent}",
                }
                for parent in ("kf-two", "kf-map")
            ),
        ]
    )
    result = await box.fold().run()
    assert result["cut_over"] is True, result["left"]
    nodes = shared_nodes(box)
    folder = project_folder(box, "web")["id"]
    for old, name in (
        ("kf-init", "Initiatives"),
        ("kf-two", "initiatives"),
        ("kf-map", "Component map"),
    ):
        node = nodes[_new("coding-agent::web", old, "folder")]
        assert (node["name"], node["parent_id"]) == (name, folder)
    assert nodes[_new("coding-agent::web", "kp-map")]["name"] == "Component map"


async def test_two_of_one_banks_own_pages_with_one_name_leave_it(box: Box) -> None:
    """A true conflict: two of one bank's own root pages with one name. The
    engine's own index forbids that in a real bank (names are compared lower
    case), so the fake bank is given them directly."""
    b = box.engine.banks["pi-coder"]
    for i in range(2):
        b["models"][f"m{i}"] = {"id": f"m{i}", "name": "P", "tags": ["project:web"], "content": ""}
    b["pages"] = [
        {"id": "kp-a", "kind": "page", "name": "Notes", "parent_id": None, "mental_model_id": "m0"},
        {"id": "kp-b", "kind": "page", "name": "NOTES", "parent_id": None, "mental_model_id": "m1"},
    ]
    result = await box.fold().run()
    assert "pi-coder" in result["left"]
    note = next(r["note"] for r in result["banks"] if r["bank"] == "pi-coder")
    assert "two of the bank's own pages share a name there" in note
    assert box.engine.imports == []


async def test_an_unsent_observation_the_target_already_holds_is_not_counted_or_requeued(
    box: Box,
) -> None:
    e = box.engine
    first = await box.fold(only=["shared"]).run()
    assert first["folded"] == ["shared"]
    assert "nature" in [o["text"] for o in e.banks["hal0:shared"]["obs"]]
    stamp = "2026-11-01T10:00:00+00:00"
    # A new document arrives, with an observation over it and a landed
    # document whose text the target holds already: no merge can carry it
    # (n1 is in the target), and none has to.
    e.banks["shared"]["docs"]["n2"] = doc(
        "n2", {**fact("new", "agent:hermes"), "consolidated_at": stamp}
    )
    e.banks["shared"]["obs"].append(
        {
            "text": "nature",
            "tags": [],
            "sources": [
                {"document_id": "n1", "fact_index": 1},
                {"document_id": "n2", "fact_index": 0},
            ],
        }
    )
    result = await box.fold().run()
    assert result["status"] == "folded"
    report = next(b for b in result["banks"] if b["bank"] == "shared")["report"]
    assert report["observations_to_rebuild"] == 0
    assert report["observations_to_rebuild_by_part"].get("shared") == 0
    assert report["facts_requeued_for_rebuild"] == 0
    assert report["observations"].get("not_carried_built_since", 0) == 0
    # The sent fact keeps the stamp the old bank gave it.
    assert e.banks["hal0:shared"]["docs"]["n2"]["facts"][0]["consolidated_at"] == stamp


async def test_a_built_since_observation_is_counted_once_not_as_a_rebuild_too(box: Box) -> None:
    e = box.engine
    await box.fold(only=["shared"]).run()
    e.banks["shared"]["obs"].append(
        {"text": "built since", "tags": [], "sources": [{"document_id": "n1", "fact_index": 1}]}
    )
    e.banks["shared"]["docs"]["n2"] = doc("n2", fact("new", "agent:hermes"))
    result = await box.fold().run()
    report = next(b for b in result["banks"] if b["bank"] == "shared")["report"]
    assert report["observations"]["not_carried_built_since"] == 1
    assert report["observations_to_rebuild"] == 0


# ── the targets' bank config ────────────────────────────────────────────


GITLOG_12K = {"gitlog": {"retain_chunk_size": 12000}, "git": {"retain_extraction_mode": "verbose"}}


def seed_configs(box: Box) -> None:
    """The coding bank and Pi set config; the platform bank sets one thing too.

    ``coding-agent::web`` and ``shared`` hold two documents each, so the tie
    goes to the bank id: ``coding-agent::web`` ranks first. ``pi-coder`` holds one.
    """
    e = box.engine
    e.config["coding-agent::web"] = {
        "retain_strategies": GITLOG_12K,
        "retain_default_strategy": "conversation",
        "mental_model_min_refresh_interval_seconds": 14400,
        "default_observation_scopes": [["project:*"]],
        "observations_mission": "what the projects do",
        # Never carried: the run manages consolidation itself.
        "enable_auto_consolidation": False,
        "reflect_mission": "not carried",
    }
    e.config["pi-coder"] = {
        "retain_strategies": {
            "gitlog": {"retain_chunk_size": 6000},
            "survey": {"retain_chunk_size": 12000},
        },
        "mental_model_min_refresh_interval_seconds": 600,
    }
    e.config["shared"] = {"retain_extraction_mode": "concise"}


WANTED = {
    "retain_strategies": {**GITLOG_12K, "survey": {"retain_chunk_size": 12000}},
    "retain_default_strategy": "conversation",
    "retain_extraction_mode": "concise",
    "mental_model_min_refresh_interval_seconds": 14400,
    "observations_mission": "what the projects do",
    "default_observation_scopes": [["project:*"]],
}


def test_the_target_config_ranks_banks_by_documents_and_merges_strategies() -> None:
    sources = [
        {"bank": "small", "documents": 1, "overrides": {"retain_strategies": {"a": 1, "b": 2}}},
        {
            "bank": "big",
            "documents": 9,
            "overrides": {
                "retain_strategies": {"a": 9},
                "mental_model_min_refresh_interval_seconds": 14400,
                "observations_mission": None,
                "enable_auto_consolidation": False,
            },
        },
        {
            "bank": "also-small",
            "documents": 1,
            "overrides": {"mental_model_min_refresh_interval_seconds": 14400},
        },
    ]
    row = fi.plan_target_config(sources)
    assert row["updates"] == {
        "retain_strategies": {"a": 9, "b": 2},
        "mental_model_min_refresh_interval_seconds": 14400,
    }
    assert row["sources"] == {
        "retain_strategies": {"a": "big", "b": "small"},
        "mental_model_min_refresh_interval_seconds": "big",
    }
    # The same value elsewhere is no conflict; a different one is.
    assert row["conflicts"] == [
        {"key": "retain_strategies.a", "chosen": "big", "others": ["small"]}
    ]
    assert row["kept"] == []
    # The listing order does not move the choice.
    assert fi.plan_target_config(list(reversed(sources))) == row


def test_the_target_config_keeps_what_the_target_already_sets() -> None:
    sources = [
        {
            "bank": "b",
            "documents": 1,
            "overrides": {
                "mental_model_min_refresh_interval_seconds": 14400,
                "retain_chunk_size": 6000,
            },
        }
    ]
    row = fi.plan_target_config(
        sources, {"mental_model_min_refresh_interval_seconds": 60, "retain_chunk_size": 6000}
    )
    assert row["updates"] == {}
    # Already the same: nothing to say. Set to something else: kept, and said.
    assert row["kept"] == ["mental_model_min_refresh_interval_seconds"]


async def test_a_dry_run_shows_the_config_each_target_gets_and_sets_none(box: Box) -> None:
    seed_configs(box)
    plan = await box.fold().preflight()
    assert plan["refusals"] == []
    shared, private = plan["target_config"]["shared"], plan["target_config"]["private"]
    assert shared["target"] == "hal0:shared" and private["target"] == "hal0:private"
    assert shared["updates"] == WANTED
    assert shared["sources"]["retain_strategies"] == {
        "git": "coding-agent::web",
        "gitlog": "coding-agent::web",
        "survey": "pi-coder",
    }
    assert shared["sources"]["retain_extraction_mode"] == "shared"
    assert {c["key"] for c in shared["conflicts"]} == {
        "retain_strategies.gitlog",
        "mental_model_min_refresh_interval_seconds",
    }
    # The private target takes the same: private__brain sets nothing.
    assert private["updates"] == WANTED
    assert any("retain_strategies.gitlog" in w and "pi-coder" in w for w in plan["warnings"])
    assert box.events == []
    assert "hal0:shared" not in box.engine.banks


async def test_apply_sets_the_old_banks_config_on_the_targets_before_any_import(box: Box) -> None:
    seed_configs(box)
    result = await box.fold().run()
    assert result["status"] == "folded"
    e = box.engine
    assert e.config["hal0:shared"] == WANTED
    assert e.config["hal0:private"] == WANTED
    first_import = next(i for i, ev in enumerate(box.events) if ev.startswith("import:"))
    configured = [i for i, ev in enumerate(box.events) if ev.startswith("config:")]
    assert len(configured) == 2 and max(configured) < first_import
    ledger = fi.load_ledger()["target_config"]
    assert ledger["hal0:shared"]["set"] == sorted(WANTED)
    assert ledger["hal0:shared"]["sources"]["mental_model_min_refresh_interval_seconds"] == (
        "coding-agent::web"
    )
    assert result["target_config"]["shared"]["set"] == sorted(WANTED)


async def test_a_later_run_sends_no_config_the_targets_already_have(box: Box) -> None:
    seed_configs(box)
    await box.fold(only=["coding-agent::web"]).run()
    assert box.engine.config["hal0:shared"] == WANTED
    box.events.clear()
    result = await box.fold().run()
    assert result["status"] == "folded"
    assert not [ev for ev in box.events if ev.startswith("config:")]
    # The ledger keeps what the first run set.
    assert fi.load_ledger()["target_config"]["hal0:shared"]["set"] == sorted(WANTED)


async def test_a_config_the_target_already_sets_is_kept(box: Box) -> None:
    seed_configs(box)
    e = box.engine
    e.banks["hal0:shared"] = empty_bank()
    e.config["hal0:shared"] = {"mental_model_min_refresh_interval_seconds": 60}
    plan = await box.fold().preflight()
    assert plan["target_config"]["shared"]["kept"] == ["mental_model_min_refresh_interval_seconds"]
    assert any("hal0:shared already sets" in w for w in plan["warnings"])
    await box.fold().run()
    assert e.config["hal0:shared"]["mental_model_min_refresh_interval_seconds"] == 60
    assert e.config["hal0:shared"]["retain_strategies"] == WANTED["retain_strategies"]


@pytest.mark.parametrize("point", ["configured", "importing:coding-agent::web:shared"])
async def test_a_run_killed_around_the_config_step_sets_it_once(box: Box, point: str) -> None:
    seed_configs(box)
    await box.kill_at(point)
    assert box.engine.config["hal0:shared"] == WANTED
    result = await box.fold().resume()
    assert result["left"] == []
    _assert_folded(box)
    assert [ev for ev in box.events if ev.startswith("config:hal0:shared")] == [
        "config:hal0:shared:" + ",".join(sorted(WANTED))
    ]
    assert result["target_config"]["shared"]["set"] == sorted(WANTED)


async def test_refuses_when_the_engine_cannot_take_the_config(box: Box) -> None:
    seed_configs(box)
    box.engine.bank_config_api = False
    plan = await box.fold().preflight()
    assert "bank_config_api_off" in _codes(plan)
    # Nothing to carry, nothing to refuse.
    box.engine.config.clear()
    plan = await box.fold().preflight()
    assert "bank_config_api_off" not in _codes(plan)


async def test_a_client_config_that_cannot_be_read_is_a_refusal_not_a_warning(box: Box) -> None:
    """#4312 review: one home's config stalls past the owner time limit while
    root's holds a direct-engine Pi section. The fold-in refuses on both and
    names the stalled file; it does not go ahead on an empty list."""
    from hal0.memory.fold_in import ClientConfigsUnreadable

    readable = [
        (
            "/root/.hindsight/coding-agent.json",
            {"harnesses": {"pi": {"apiUrl": "http://127.0.0.1:9177"}}},
        )
    ]

    def stalled() -> list:  # type: ignore[type-arg]
        raise ClientConfigsUnreadable(
            readable,
            [("/var/lib/hal0/.hindsight/coding-agent.json", "OwnerWorkTimeout: stopped")],
        )

    box.client_configs = stalled  # type: ignore[attr-defined]
    plan = await box.fold().preflight()
    codes = _codes(plan)
    assert "client_configs_unreadable" in codes and "pi_direct_engine" in codes
    message = next(
        r["message"] for r in plan["refusals"] if r["code"] == "client_configs_unreadable"
    )
    assert "/var/lib/hal0/.hindsight/coding-agent.json" in message


async def test_any_other_failure_to_read_the_client_configs_is_a_refusal(box: Box) -> None:
    def broken() -> list:  # type: ignore[type-arg]
        raise RuntimeError("boom")

    box.client_configs = broken  # type: ignore[attr-defined]
    plan = await box.fold().preflight()
    assert "client_configs_unreadable" in _codes(plan)


def test_default_client_configs_names_a_stalled_home_and_keeps_the_rest(
    tmp_path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    import pwd as _pwd

    from hal0.memory import compat_client, fold_in
    from hal0.system.owner_fs import OwnerWorkTimeout

    mine = tmp_path / "me"
    other = tmp_path / "hal0"
    for home in (mine, other):
        (home / ".hindsight").mkdir(parents=True)
        (home / ".hindsight" / "coding-agent.json").write_text("{}")
    monkeypatch.setattr(fold_in.Path, "home", classmethod(lambda cls: mine))
    monkeypatch.setattr(_pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))
    monkeypatch.setattr(_pwd, "getpwnam", lambda name: type("P", (), {"pw_dir": str(other)})())

    def read(path, home):  # type: ignore[no-untyped-def]
        if home == other:
            raise OwnerWorkTimeout("stopped")
        return {"harnesses": {}}

    monkeypatch.setattr(compat_client, "read_client_config_for_check", read)
    with pytest.raises(fold_in.ClientConfigsUnreadable) as caught:
        fold_in._default_client_configs()
    assert caught.value.readable == [
        (str(mine / ".hindsight" / "coding-agent.json"), {"harnesses": {}})
    ]
    assert caught.value.unreadable[0][0] == str(other / ".hindsight" / "coding-agent.json")
    assert "OwnerWorkTimeout" in caught.value.unreadable[0][1]


def _one_home(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """Point the fold-in's client-config look at one home under tmp_path."""
    import pwd as _pwd

    from hal0.memory import fold_in

    home = tmp_path / "me"
    home.mkdir()
    monkeypatch.setattr(fold_in.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(_pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))
    monkeypatch.setattr(_pwd, "getpwnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    return home


def _make(kind: str, home, tmp_path) -> None:  # type: ignore[no-untyped-def]
    import os as _os

    d = home / ".hindsight"
    d.mkdir()
    path = d / "coding-agent.json"
    if kind == "directory":
        path.mkdir()
    elif kind == "link out of the home":
        (tmp_path / "elsewhere.json").write_text("{}")
        path.symlink_to(tmp_path / "elsewhere.json")
    elif kind == "dangling link":
        path.symlink_to(d / "gone.json")
    elif kind == "list":
        path.write_text("[]")
    elif kind == "not json":
        path.write_text("{")
    elif kind == "fifo":
        _os.mkfifo(path)
    elif kind == "mode 000":
        path.write_text("{}")
        path.chmod(0)


@pytest.mark.parametrize(
    ("kind", "said"),
    [
        ("directory", "is not a regular file; not read"),
        ("link out of the home", "outside"),
        ("dangling link", "No such file"),
        ("list", "holds a JSON list, not an object"),
        ("not json", "is not valid JSON"),
        ("fifo", "is not a regular file; not read"),
        ("mode 000", "Permission denied"),
    ],
)
def test_a_client_config_that_is_there_but_unusable_is_refused_and_says_what_was_found(
    tmp_path, monkeypatch, kind, said
) -> None:  # type: ignore[no-untyped-def]
    """#4312 review: none of these is "no config"; each reason says what was found."""
    from hal0.memory import fold_in

    if kind == "mode 000" and __import__("os").geteuid() == 0:
        pytest.skip("root reads a mode 000 file")
    home = _one_home(tmp_path, monkeypatch)
    _make(kind, home, tmp_path)
    with pytest.raises(fold_in.ClientConfigsUnreadable) as caught:
        fold_in._default_client_configs()
    [(path, why)] = caught.value.unreadable
    assert path == str(home / ".hindsight" / "coding-agent.json")
    assert said in why, why
    assert "not readable as a JSON object" not in why


@pytest.mark.parametrize("missing", ["file", "directory", "home"])
def test_no_client_config_is_not_a_refusal(tmp_path, monkeypatch, missing) -> None:  # type: ignore[no-untyped-def]
    from hal0.memory import fold_in

    home = _one_home(tmp_path, monkeypatch)
    if missing == "file":
        (home / ".hindsight").mkdir()
    elif missing == "home":
        home.rmdir()
    assert fold_in._default_client_configs() == []


def test_a_readable_client_config_is_read(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hal0.memory import fold_in

    home = _one_home(tmp_path, monkeypatch)
    (home / ".hindsight").mkdir()
    (home / ".hindsight" / "coding-agent.json").write_text('{"harnesses": {}}')
    assert fold_in._default_client_configs() == [
        (str(home / ".hindsight" / "coding-agent.json"), {"harnesses": {}})
    ]


def test_root_looks_for_a_client_config_only_as_the_homes_owner(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#4312 review: whether the file is there is asked inside the owner run
    (under its time limit), never by root following links in the home."""
    import os as _os

    from hal0.memory import fold_in
    from hal0.system import owner_fs

    home = _one_home(tmp_path, monkeypatch)
    (home / ".hindsight").mkdir()
    (home / ".hindsight" / "coding-agent.json").write_text("{}")
    runs: list[int] = []

    def as_owner_run(uid, gid, fn, *, timeout=owner_fs.OWNER_WORK_TIMEOUT_S):  # type: ignore[no-untyped-def]
        runs.append(uid)
        assert timeout is not None
        return fn()

    monkeypatch.setattr(owner_fs, "is_root", lambda: True)
    monkeypatch.setattr(owner_fs, "check_tree_entry", lambda tree: None)
    monkeypatch.setattr(owner_fs, "tree_owner", lambda tree: (4242, 4242))
    monkeypatch.setattr(owner_fs, "run_as_owner", as_owner_run)
    monkeypatch.setattr(
        fold_in.Path, "exists", lambda self, **kw: pytest.fail(f"root looked at {self}")
    )
    assert fold_in._default_client_configs() == [
        (str(home / ".hindsight" / "coding-agent.json"), {})
    ]
    assert runs == [4242]
    assert _os.path.lexists(home)
