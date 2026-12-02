"""Verify all configured LLM and external API keys in .env."""
import os
from pathlib import Path

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from dotenv import load_dotenv
from litellm import completion


def _load_env() -> None:
    here = Path(__file__).resolve().parent
    for cand in (
        here / ".env",
        here.parents[1] / "repointel-ai-2" / ".env",
    ):
        if cand.is_file():
            load_dotenv(cand, override=False)


def verify_provider(model_name: str, api_key: str | None, provider_label: str) -> bool:
    """Probe a LiteLLM provider with a tiny prompt (never prints secret values)."""
    if not api_key or not api_key.strip():
        print(f"[!] {provider_label} SKIPPED: Missing or empty API key.")
        return False

    print(f"[*] Probing {provider_label} via '{model_name}' (key len={len(api_key.strip())})...")
    try:
        response = completion(
            model=model_name,
            messages=[{"role": "user", "content": "Respond with the single word: operational"}],
            api_key=api_key.strip(),
            max_tokens=16,
            timeout=15.0,
        )
        content = (response.choices[0].message.content or "").strip()
        print(f"[+] {provider_label} SUCCESS: {content!r}\n")
        return True
    except Exception as exc:
        print(f"[-] {provider_label} FAILURE: {type(exc).__name__}: {str(exc)[:220]}\n")
        return False


def main() -> int:
    _load_env()
    print("=================================================================")
    print("         LLM & API KEY VERIFICATION SUITE                        ")
    print("=================================================================\n")

    results: dict[str, bool] = {}

    results["NVIDIA NIM"] = verify_provider(
        "nvidia_nim/nvidia/nemotron-3.5-lightning-30b-a3b",
        os.getenv("NVIDIA_NIM_API_KEY"),
        "NVIDIA NIM",
    )

    cf_key = os.getenv("CLOUDFLARE_API_KEY")
    cf_acct = os.getenv("CLOUDFLARE_ACCOUNT_ID")
    if cf_key and cf_acct:
        results["CLOUDFLARE"] = verify_provider(
            "cloudflare/@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            cf_key,
            "CLOUDFLARE WORKERS AI",
        )
    else:
        print("[!] CLOUDFLARE SKIPPED: Missing CLOUDFLARE_API_KEY or CLOUDFLARE_ACCOUNT_ID.\n")
        results["CLOUDFLARE"] = False

    results["MISTRAL"] = verify_provider(
        "mistral/mistral-small-latest",
        os.getenv("MISTRAL_API_KEY"),
        "MISTRAL",
    )

    groq_key = os.getenv("GROQ_API_KEY")
    results["GROQ (120B)"] = verify_provider(
        "groq/openai/gpt-oss-120b",
        groq_key,
        "GROQ (gpt-oss-120b)",
    )
    results["GROQ (qwen3.8-27b)"] = verify_provider(
        "groq/qwen/qwen3.8-27b",
        groq_key,
        "GROQ (qwen3.8-27b)",
    )

    results["OPENROUTER (:free)"] = verify_provider(
        "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
        os.getenv("OPENROUTER_API_KEY"),
        "OPENROUTER (:free)",
    )

    gemini_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    results["GEMINI"] = verify_provider(
        "gemini/gemini-2.5-flash",
        gemini_key,
        "GOOGLE GEMINI",
    )

    results["COHERE"] = verify_provider(
        "cohere_chat/command-a-03-2025",
        os.getenv("COHERE_API_KEY"),
        "COHERE",
    )

    passed = sum(1 for v in results.values() if v)
    print(f"Summary: {passed}/{len(results)} providers succeeded.")
    for name, ok in results.items():
        print(f"  - {name}: {'OK' if ok else 'FAILED/SKIPPED'}")
    return 0 if passed > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
