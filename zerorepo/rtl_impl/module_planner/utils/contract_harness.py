"""Bounded turns with durable responses and explicit validation feedback.

Inspired by pi's turn-boundary preparation and durable tool-result replay.
Only complete, fingerprinted, revalidated results are reusable; errors are
feedback, not successful artifacts. Cancellation is deliberately not caught.
"""
from __future__ import annotations

import json
from pathlib import Path

from .artifact_store import atomic_write_json
from .local_repair import fingerprint, strict_json


class ContractHarness:
    def __init__(self, client, root, *, module, stage, max_repairs=2):
        self.client = client
        self.root = Path(root)
        self.module = module
        self.stage = stage
        self.max_repairs = max_repairs
        self.events = []

    def run(self, *, instructions, context, validate):
        key = fingerprint({"version": "contract_turn_v1", "instructions": instructions, "context": context})
        path = self.root / "generate/state/contract_turns" / self.stage / self.module / f"{key}.json"
        try:
            saved = json.loads(path.read_text())
            if saved["key"] == key and saved["result_fingerprint"] == fingerprint(saved["result"]):
                result = validate(saved["result"])
                self.events = saved.get("events", [])
                return result
        except (OSError, ValueError, TypeError, KeyError):
            pass
        feedback = []
        pending = path.with_name(f"{key}.pending.json")
        try:
            saved = json.loads(pending.read_text())
            if saved["key"] == key:
                self.events = saved.get("events", [])
                last = self.events[-1]
                if last.get("response_fingerprint") == fingerprint(last.get("response")):
                    try:
                        payload = strict_json(last["response"])
                        result = validate(payload)
                        atomic_write_json(path, {"key": key, "result": payload,
                            "result_fingerprint": fingerprint(payload), "events": self.events})
                        pending.unlink(missing_ok=True)
                        return result
                    except Exception as exc:
                        feedback.append({"error": str(exc), "previous_response": last["response"]})
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            pass
        # A persisted response/error already consumed its turn. Recovery may
        # validate that response again, but cannot grant a fresh repair budget.
        for attempt in range(len(self.events), self.max_repairs + 1):
            # Fresh bounded reading view: never drop source evidence or add an
            # unbounded conversation of rejected candidates to the next turn.
            from .prompt_context import shared_input_prompt
            inputs = {"INPUT": context}
            if feedback:
                inputs["VALIDATION_FEEDBACK"] = feedback[-1]
            prompt = shared_input_prompt(instructions, inputs)
            event = {"attempt": attempt + 1, "input_fingerprint": key}
            try:
                args = dict(system_prompt="You refine grounded RTL contracts. Return complete JSON only.",
                            user_prompt=prompt, images=None)
                factory = getattr(self.client, "request_options", None)
                if factory:
                    args["request_options"] = factory(stage=self.stage, module=self.module,
                                                      output_root=self.root, attempt=attempt + 1)
                raw = self.client.complete(**args)
                event["response"] = raw.model_dump() if hasattr(raw, "model_dump") else raw
                event["response_fingerprint"] = fingerprint(event["response"])
                # Persist response before validating, so a failed turn is inspectable.
                atomic_write_json(pending, {"key": key, "events": [*self.events, event]})
                payload = strict_json(raw)
                result = validate(payload)
                event["status"] = "validated"
                self.events.append(event)
                atomic_write_json(path, {"key": key, "result": payload,
                    "result_fingerprint": fingerprint(payload), "events": self.events})
                pending.unlink(missing_ok=True)
                return result
            except Exception as exc:
                event.update(status="error", error=f"{type(exc).__name__}: {exc}")
                self.events.append(event)
                feedback.append({"error": event["error"], "previous_response": event.get("response")})
                try:
                    atomic_write_json(path.with_name(f"{key}.pending.json"), {"key": key, "events": self.events})
                except OSError:
                    pass
        reason = feedback[-1]['error'] if feedback else self.events[-1].get('error', 'Persisted turns exhausted')
        raise ValueError(f"{self.stage} repair budget exhausted: {reason}")
