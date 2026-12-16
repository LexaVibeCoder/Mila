"""Opt-in synthetic evaluation. Configure an empty environment before importing Mila."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from .protocol import ARMS, HERE, LIQUID, MAIN, sample
from .provider import Halt, Router, cost_in_nanos, token_count

DATASETS = {
    "main": ("cases", 4, "c576211c8c6badf4cc2a9dda199fa938f526c193d5c435c482e4e2e5a7a20ad5"),
    "low": ("low_activity", 5, "205204da38f2741f35c2327afc67819e33dac96f4ae85f5cc1376868d3605c76"),
    "friends": ("friend_supplement", 4, "c76355fba21fb739a33e8641e172b916033dc4bf59ee9e2014e8bcf4cdb636cc"),
}


def isolated_env(root):
    """No login, user runtime, real embeddings or paths to the account's data."""
    keep = ("PATH", "SYSTEMROOT", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY",
            "HTTPS_PROXY", "NO_PROXY", "OPENROUTER_API_KEY")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(MILA_LOAD_DOTENV="0", API_ID="1", API_HASH="synthetic", LOCAL_TIMEZONE="UTC",
               LLM_API_KEY="synthetic", MAIN_LLM_MODEL=MAIN, MAIN_LLM_TEMPERATURE="0",
               LLM_API_BASE="http://127.0.0.1:9/v1", DECISION_API_KEY="synthetic",
               DECISION_API_BASE="http://127.0.0.1:9", DECISION_MODEL=LIQUID,
               EMBED_API_KEY="synthetic", EMBED_API_BASE="http://127.0.0.1:9/v1", EMBED_MODEL="disabled",
               MILA_RUNTIME_CONFIG_PATH=str(root/"config.json"), SQLITE_PATH=str(root/"app.sqlite"),
               CONTEXT_DB_PATH=str(root/"context.sqlite"), TD_FILES_DIRECTORY=str(root/"disabled"),
               LOG_DIR=str(root/"logs"), FAISS_TEXT_PATH=str(root/"index"), FAISS_CHUNK_PATH=str(root/"chunks"),
               MEDIA_DIR=str(root/"media"), PHOTOS_DIR=str(root/"photos"), DAILY_REPORTS=str(root/"reports"))
    return env


def load_cases(group):
    name, _, digest = DATASETS[group]
    raw = (HERE.parent / (name+".json")).read_text(encoding="utf-8")
    if hashlib.sha256(raw.encode()).hexdigest() != digest:
        raise Halt("legacy sample changed")
    return json.loads(raw)


def decision(state):
    """The same criteria and instruction as the runtime decision client."""
    from core.groups.liquid import CRITERIA
    from core.llm.persona import load_prompt

    return {"model": LIQUID, "state": state, "questions": {"action": {
        "type": "choice", "instructions": load_prompt("groups/attention"), "criteria": CRITERIA}}}


def jobs():
    from core.llm.persona import load_prompt

    for dataset, (_, length, _) in DATASETS.items():
        for item in load_cases(dataset):
            for variant, name in (("name", "Мила"), ("interests", load_prompt("groups/interests"))):
                state = {"identity": name, "relationships": item["relationships"],
                         "history": item["history"][-length:], "event": item["event"]}
                yield f"{dataset}/{item['id']}/{variant}", decision(state)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)+"\n",
                   encoding="utf-8")
    tmp.replace(path)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def measurement(response):
    usage = response["usage"]
    return {"input": token_count(usage, "input_tokens", "prompt_tokens"),
            "output": token_count(usage, "output_tokens", "completion_tokens"),
            "nanos": cost_in_nanos(usage), "ms": response["latency_ms"]}


async def static(router, path, limit):
    """Pair requests for each event. Only validated predictions and measurements leave memory."""
    tasks = dict(jobs())
    signature = digest(tasks)
    report = {"signature": signature, "results": {}}
    if path.exists():
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["signature"] != signature or not set(report["results"]) <= tasks.keys():
            raise Halt("static resume mismatch")
    done = report["results"]
    pending = [k for k in tasks if k not in done][:limit]
    print(f"Static: {len(done)} saved, {len(pending)} to run", flush=True)

    async def request(key):
        result = await router.ask("static", tasks[key])
        try:
            answer = result["answers"]["action"]
            if answer["type"] != "choice" or answer["choice"] not in ("ignore", "look", "reply"):
                raise ValueError
        except (TypeError, KeyError, ValueError):
            raise Halt("invalid decision response") from None
        done[key] = {"choice": answer["choice"], **measurement(result)}
        save(path, report)
        if len(done) % 40 == 0:
            print(f"Static: {len(done)}/{len(tasks)}", flush=True)

    for key in pending:
        await request(key)
    print(f"Static: {len(done)}/{len(tasks)} saved", flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--reuse-from", type=Path, help="Earlier cache directory. Reuse matching request digests only")
    parser.add_argument("--paid", action="store_true", required=True)
    parser.add_argument("--phase", choices=("static", "dynamic", "memory", "followup", "corrected", "anchors"),
                        required=True)
    parser.add_argument("--limit", type=int, help="Limit new static calls or whole scenarios")
    parser.add_argument("--arm", choices=ARMS)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("limit must be positive")
    if args.arm and args.phase not in ("dynamic", "corrected"):
        parser.error("--arm only applies to a conversation run")
    if args.reuse_from and args.phase == "static":
        parser.error("static reruns do not use the conversation cache")
    if "config" in sys.modules or "Mila_observatory.runtime" in sys.modules:
        parser.error("run in a fresh process")
    args.results.mkdir(parents=True, exist_ok=True)
    sample()
    router = Router(args.ledger)
    try:
        with tempfile.TemporaryDirectory(prefix="mila-evaluation-") as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, isolated_env(root), clear=True):
                if args.phase == "static":
                    await static(router, args.results/"static.json", args.limit)
                else:
                    from .simulation import simulate
                    await simulate(root, args, router)
    except Halt as exc:
        raise SystemExit(str(exc)) from None
    finally:
        print(json.dumps(router.usage()), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
