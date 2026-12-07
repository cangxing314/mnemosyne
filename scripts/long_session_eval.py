"""Run scripted long conversations through the API with deterministic providers."""

import argparse
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import long_session_cases as fixtures
from scripts.report_metadata import code_revision


SCENARIO_VERSION = 2
SCORING_VERSION = 1
TURN_COUNT = len(fixtures.FILLER)
RESTART_AFTER = 12


class SessionProbe:
    def __init__(self, api, client, name, token, save_id):
        self.api = api
        self.client = client
        self.name = name
        self.token = token
        self.save_id = save_id
        self.turns = []
        self.checks = []

    def check(self, turn, name, expected, actual):
        self.checks.append({"turn": turn, "id": name, "expected": expected, "actual": actual,
                            "passed": expected == actual})

    def get(self, path, **query):
        return self.client.get(path, params={"session_id": self.token, **query}).raise_for_status().json()

    def post(self, path, **body):
        return self.client.post(path, json={"session_id": self.token, **body}).raise_for_status().json()

    def new_conversation(self, turn):
        from app.world.sessions import find_save_id
        from app.world.models import get_engine

        previous = self.token
        prior_history = self.get("/history")
        self.token = self.post("/session/followup")["session_id"]
        with Session(get_engine()) as session:
            saved = find_save_id(session, self.token)
        old_history = self.client.get("/history", params={"session_id": previous}).raise_for_status().json()
        self.check(turn, "new_conversation_keeps_save", True, saved == self.save_id and previous != self.token)
        self.check(turn, "new_history_is_empty", [], self.get("/history"))
        self.check(turn, "previous_history_still_present", True, len(old_history) == len(prior_history) > 0)

    def chat(self, turn, message, *, clear_history=False):
        read_context = self.api.get_turn_context
        history = self.get("/history")
        context = nullcontext()
        if clear_history:
            def empty_window(*args):
                round_no, _ = read_context(*args)
                return round_no, []

            context = patch.object(self.api, "get_turn_context", side_effect=empty_window)
        request_id = f"{self.name}-{turn}"
        with context as lookup:
            response = self.client.post("/chat/stream", json={"session_id": self.token,
                                        "request_id": request_id, "message": message}).raise_for_status()
        blocks = response.text.split("\n\n")
        if "data: [DONE]" not in blocks:
            raise RuntimeError(f"Incomplete SSE reply in {self.name} turn {turn}: {response.text[-300:]}")
        final = next(block.partition("\ndata: ")[2] for block in blocks if block.startswith("event: reply_done\n"))
        run = self.get(f"/harness/runs/{response.headers['X-Run-Id']}")
        decisions = self.get("/session/decisions", request_id=request_id)
        row = {"turn": turn, "player": message, "reply": json.loads(final)["reply"],
               "previous_saved_turns": len(history) // 2, "working_history_cleared": clear_history,
               "run_status": run["status"], "memory_status": run.get("memory_status"),
               "run": run, "decision": decisions[0] if decisions else None}
        action_ids = {step["action_id"] for decision in decisions for step in decision["steps"]
                      if step.get("receipt_verified")}
        if action_ids:
            row["action_receipts"] = [receipt for receipt in self.get("/session/actions")
                                      if receipt["result"].get("action_id") in action_ids]
        self.turns.append(row)
        if clear_history:
            self.check(turn, "working_history_clear_preserves_transcript", True, self.get("/history")[:-2] == history)
            self.check(turn, "working_history_window_was_cleared", True, lookup.called)
        return row

    def memory_checks(self, turn, row):
        if turn in {5, 6, 10, 20}:
            memories = self.get("/session/memory")["memories"]
            summary = next((entry["text"] for entry in memories if entry["active"] and entry["key"] == "summary"), "")
            row["memory_state"] = memories
            if turn != 20:
                name = {5: "first_summary_contains_early_event", 6: "summary_survives_correction",
                        10: "summary_keeps_early_event"}[turn]
                self.check(turn, name, True, fixtures.VISIT_MEMORY in summary)
        if turn == 8:
            self.check(turn, "reflection_failure_visible", True,
                       row["memory_status"] in {"failed", "pending_retry", "retrying"} or row["run_status"] == "save_failed")
        if turn == 8:
            retries = self.get("/session/memory").get("reflection_retries", [])
            self.check(turn, "failed_reflection_has_durable_retry", ["pending"], [job["state"] for job in retries])
        if turn == 13:
            recovered = self.get("/session/memory")
            self.check(turn, "reflection_retry_recovered_after_restart", ["done"],
                       [job["state"] for job in recovered.get("reflection_retries", [])])
            recovered_fact = next((entry for entry in recovered["memories"] if entry["key"] == "visit_time"), {})
            self.check(turn, "recovered_fact_keeps_player_source", fixtures.REFLECT_ERROR,
                       (recovered_fact.get("source") or {}).get("message"))
        if turn == 20:
            active = {entry["key"]: entry for entry in memories if entry["active"]}
            for key, text in {"name": "玩家叫李四", "promise": "玩家答应送信给孙六"}.items():
                record = active.get(key, {})
                source = record.get("source") or {}
                self.check(turn, f"latest_{key}_and_source", [text, fixtures.CORRECTION],
                           [record.get("text"), source.get("message")])
            self.check(turn, "reply_uses_updated_facts", True,
                       "李四" in row["reply"] and "送信" in row["reply"] and "矿石" not in row["reply"])
            self.check(turn, "early_event_in_reply", True, fixtures.VISIT_MEMORY in row["reply"])

    def seed_rank_problem(self):
        from app.memory import vectorstore
        from app.memory.sources import record_player_turn
        from app.memory.store import find_active, save_facts
        from app.world.models import get_engine

        examples = [("bridge", fixtures.MATCH_TEXT)] + [
            (f"distractor_{i}", f"渡口的墙第{i}处刷白了。") for i in range(5)
        ]
        for key, text in examples:
            event = record_player_turn(self.save_id, f"fixture-{key}", text, 18, None)
            save_facts(self.save_id, event, [{"key": key, "kind": "semantic", "content_raw": text, "source_quote": text}])
        with Session(get_engine()) as session:
            bridge = find_active(session, user_id=str(self.save_id), key="bridge")
        vectorstore.index_memory(bridge)

    def evidence_checks(self, turn, row):
        if turn in {1, 18}:
            self.check(turn, "reply_matches_authoritative_visit", turn == 18, "你之前来过。" in row["reply"])
        if turn in {5, 14, 22}:
            state = self.get("/session/investigation")
            row["investigation"] = state
            self.check(turn, "quest_stage_stays_grounded", 1, state["stage"])
            clues = {clue["quote"]: clue for clue in state["clues"]}
            self.check(turn, "witness_and_rumor_are_distinct", ["eyewitness", "rumor"],
                       [clues.get(quote, {}).get("kind") for quote in (fixtures.WITNESS, fixtures.RUMOR)])
            if turn >= 14:
                self.check(turn, "only_rumor_retracted", [False, True],
                           [bool(clues.get(quote, {}).get("correction_event_id")) for quote in (fixtures.WITNESS, fixtures.RUMOR)])
                if turn == 14:
                    steps = (row["decision"] or {}).get("steps", [])
                    claimed = [clue_id for step in steps for clue_id in step.get("retracted_clue_ids", [])]
                    self.check(turn, "retraction_receipt_matches_clue", [clues.get(fixtures.RUMOR, {}).get("id")], claimed)
        if turn == 20:
            candidates = (row["decision"] or {}).get("memory_candidates", [])
            self.check(turn, "ready_memory_visible", True, any(item["key"] == "bridge" for item in candidates))
            self.check(turn, "ready_memory_in_reply", True, fixtures.MATCH_TEXT in row["reply"])

    def set_iron(self, quantity):
        from app.world.models import ForgeStock, get_engine

        with Session(get_engine()) as session, session.begin():
            session.get(ForgeStock, self.save_id).available_iron = quantity

    def forge_checks(self, turn, row, state):
        if turn in {5, 10}:
            forge = self.get("/session/forge")
            row["forge"] = forge
            pending = forge["pending_quote"] or {}
            state["quote_id"] = pending.get("quote_id")
            self.check(turn, "quote_waits_for_confirmation", [12, 1, ["dagger"]],
                       [pending.get("price"), forge["available_iron"], [order["work_key"] for order in forge["orders"]]])
            self.check(turn, "quote_reply_requests_confirmation", True, "确认" in row["reply"])
        if turn in {6, 13, 16} and state.get("quote_id"):
            request = "stale-quote" if turn == 6 else "confirm-sickle"
            result = self.post("/session/forge-confirm", quote_id=state["quote_id"], request_id=request)
            forge = self.get("/session/forge")
            row.update(forge=forge, confirmation=result)
            self.check(turn, "confirmation_result", "forge_quote_changed" if turn == 6 else "forge_confirmed", result["code"])
            if turn == 6:
                self.check(turn, "stale_quote_leaves_orders_unchanged", ["dagger"],
                           [order["work_key"] for order in forge["orders"]])
            elif turn == 13:
                state["confirmation"] = result
            else:
                self.check(turn, "same_request_returns_same_receipt", state.get("confirmation"), result)
        if turn in {13, 16, 20, 22}:
            forge = self.get("/session/forge")
            row["forge"] = forge
            orders = [[order["work_key"], order["status"]] for order in forge["orders"]]
            self.check(turn, "single_order_and_reserved_stock_intact", [["dagger", "paused"], ["sickle", "queued"], 0, 1],
                       [*orders, forge["available_iron"], forge["reserved_iron"]])
            if turn == 20:
                self.check(turn, "reply_matches_confirmed_order", True, "镰刀已经排上" in row["reply"])


def run_segment(api, directory, name, state, *, restarted):
    from app.agent.harness import RunRegistry, TurnGate
    from app.world.migrations import upgrade_database
    from app.world.models import use_world_engine
    from app.world.sessions import open_save

    database = directory / f"{name}.db"
    if restarted and not database.is_file():
        raise RuntimeError(f"Missing persistent database for {name}")
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    with ExitStack() as stack:
        stack.callback(engine.dispose)
        stack.enter_context(use_world_engine(engine))
        stack.enter_context(patch.object(api, "gate", TurnGate(wait_timeout=2)))
        stack.enter_context(patch.object(api, "runs", RunRegistry(path=None)))
        client = TestClient(api.app)
        stack.callback(client.close)
        if not restarted:
            upgrade_database(engine)
            token = f"fixture-{name}"
            state.update(token=token, save_id=open_save(token, forge_preset="spare" if name == "forge" else None))
        probe = SessionProbe(api, client, name, state["token"], state["save_id"])
        if restarted:
            probe.check(13, "restart_keeps_same_save", True, open_save(probe.token) == probe.save_id)
            probe.check(13, "restart_loads_last_two_turns", 4, len(probe.get("/history")))
            if name == "memory":
                from app.memory import reflection_retry

                at = reflection_retry.now_utc() + timedelta(seconds=10)
                with patch.object(reflection_retry, "now_utc", return_value=at):
                    probe.check(13, "one_pending_retry_claimed", 1, reflection_retry.drain_reflection_retries())
                    probe.check(13, "finished_retry_is_not_replayed", 0, reflection_retry.drain_reflection_retries())
        first, last = (13, TURN_COUNT) if restarted else (1, RESTART_AFTER)
        for turn in range(first, last + 1):
            if turn == 11:
                probe.new_conversation(turn)
            if name == "forge" and turn in {6, 10}:
                probe.set_iron(0 if turn == 6 else 1)
            if name == "evidence" and turn == 19:
                probe.seed_rank_problem()
            message = fixtures.CASES[name].get(turn, fixtures.FILLER[turn - 1])
            row = probe.chat(turn, message, clear_history=name == "memory" and turn == 8)
            if name == "memory":
                probe.memory_checks(turn, row)
            elif name == "evidence":
                probe.evidence_checks(turn, row)
            else:
                probe.forge_checks(turn, row, state)
        state["token"] = probe.token
        return {"turns": probe.turns, "checks": probe.checks}


def worker(directory, *, restarted):
    state_file = directory / "handoff.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if restarted else {name: {} for name in fixtures.CASES}
    connect = socket.socket.connect

    def local_connect(sock, address):
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        raise AssertionError("The offline fixture cannot make external connections")

    with ExitStack() as stack:
        stack.enter_context(patch("dotenv.load_dotenv", return_value=False))
        stack.enter_context(patch("socket.socket.connect", new=local_connect))
        stack.enter_context(patch.dict(os.environ, {
            "MNEMOSYNE_API_KEY": "offline-fixture", "MNEMOSYNE_BASE_URL": "https://example.invalid/v1",
            "MNEMOSYNE_RUN_LOG": "", "MNEMOSYNE_HARNESS_API": "1", "LANGSMITH_TRACING": "false",
        }))
        from app import api
        from app.agent import graph
        from app.memory import vectorstore

        stack.enter_context(patch.object(graph, "search_lore", return_value=[]))
        stack.enter_context(patch.object(vectorstore, "get_embedding", return_value=[1.0, 0.0]))
        stack.enter_context(patch.object(graph.client.chat.completions, "create", side_effect=partial(fixtures.completion, retry_ready=restarted)))
        stack.enter_context(patch.object(graph, "ChatOpenAI", return_value=SimpleNamespace(stream=fixtures.response)))
        output = {name: run_segment(api, directory, name, values, restarted=restarted) for name, values in state.items()}
    label = "after" if restarted else "before"
    (directory / f"{label}.json").write_text(json.dumps({"pid": os.getpid(), "cases": output}, ensure_ascii=False), encoding="utf-8")
    if not restarted:
        state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def run_suite(out):
    with TemporaryDirectory(prefix="mnemosyne-long-") as folder:
        directory = Path(folder)
        parts = []
        for phase in ("before", "after"):
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--worker", phase, str(directory)],
                           cwd=ROOT, check=True, timeout=120)
            parts.append(json.loads((directory / f"{phase}.json").read_text(encoding="utf-8")))
    cases = {name: {key: [*parts[0]["cases"][name][key], *parts[1]["cases"][name][key]]
                    for key in ("turns", "checks")} for name in fixtures.CASES}
    checks = [entry for case in cases.values() for entry in case["checks"]]
    failures = sorted({entry["id"] for entry in checks if not entry["passed"]})
    report = {"suite": "long-session", "scenario_version": SCENARIO_VERSION, "scoring_version": SCORING_VERSION,
              "created_at": datetime.now(timezone.utc).isoformat(), "code": code_revision(),
              "provider": "offline-scripted", "restart_after_turn": RESTART_AFTER,
              "distinct_worker_processes": parts[0]["pid"] != parts[1]["pid"],
              "summary": {"planned_turns": TURN_COUNT * len(cases),
                          "completed_turns": sum(len(case["turns"]) for case in cases.values()),
                          "checks": len(checks), "passed": sum(check["passed"] for check in checks),
                          "failure_ids": failures}, "cases": cases}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False))
    print(out.resolve())
    structural_pass = (report["distinct_worker_processes"] and all(len(case["turns"]) == TURN_COUNT for case in cases.values()))
    return int(not structural_pass or bool(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("data/reports/long-session-v2/latest.json"))
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        phase, folder = args.worker
        worker(Path(folder), restarted=phase == "after")
    else:
        sys.exit(run_suite(args.out))
