"""
Run from the backend folder:  python check_providers.py

For every provider that has a key in .env it:
  1. lists the model IDs the provider currently offers
  2. sends one tiny request with the configured model
and prints the exact error, so you can tell a retired model ID from a rate
limit or a billing/subscription block.
"""
from openai import OpenAI  # type: ignore
import insight_engine as ie


def main() -> None:
    for p in ie.PROVIDERS:
        name = p["name"]
        key = ie._key(p)
        model = ie._model(p)
        print(f"\n=== {name} (model: {model}) ===")
        if not key:
            print(f"  skipped: {p['key_env']} not set")
            continue
        client = OpenAI(api_key=key, base_url=p["base_url"], timeout=60, max_retries=0)
        try:
            ids = [m.id for m in client.models.list().data]
            print(f"  models available ({len(ids)}): {', '.join(ids[:12])}")
            if model not in ids and f"models/{model}" not in ids:
                print(f"  WARNING: '{model}' not in list. Set {p['model_env']} in .env")
        except Exception as e:  # noqa: BLE001
            print(f"  could not list models: {str(e)[:200]}")
        try:
            r = client.chat.completions.create(
                model=model, max_tokens=ie.MIN_TOKENS,
                messages=[{"role": "user", "content": "Reply with the single word OK"}])
            text = (r.choices[0].message.content or "").strip()
            if text:
                print(f"  test call OK -> {text[:40]}")
            else:
                print("  test call WARNING: request worked but the reply was EMPTY")
        except Exception as e:  # noqa: BLE001
            print(f"  test call FAILED: {str(e)[:300]}")


if __name__ == "__main__":
    main()