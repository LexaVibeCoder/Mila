"""One independent annotation request before running the comparisons."""
import argparse
import asyncio
import json
from pathlib import Path

from .protocol import BLIND_INSTRUCTION, DIGEST, MAIN, blind_sheet
from .provider import Halt, Router


def payload():
    sheet, _ = blind_sheet()
    return {"model": MAIN, "max_tokens": 1024, "temperature": 0,
            "reasoning": {"effort": "none"}, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": BLIND_INSTRUCTION},
                         {"role": "user", "content": json.dumps(sheet, ensure_ascii=False)}]}


def grade(data):
    _, key = blind_sheet()
    try:
        choice, = data["choices"]
        grades = json.loads(choice["message"]["content"])
        if (choice.get("finish_reason") != "stop" or not isinstance(grades, dict)
                or set(grades) != set(key) or not all(type(v) is bool for v in grades.values())):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Halt("invalid independent assessment") from None
    return {"digest": DIGEST, "model": MAIN, "labels": {key[k][0]: grades[k] for k in key}}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--paid", action="store_true", required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    router = Router(args.ledger)
    try:
        result = grade(await router.ask("blind", payload()))
        args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")
    except Halt as exc:
        raise SystemExit(str(exc)) from None
    finally:
        print(json.dumps(router.usage()))


if __name__ == "__main__":
    asyncio.run(main())
