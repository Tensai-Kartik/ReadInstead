import json
import logging
from typing import Dict, Any
from services.groq_service import GroqKeyPoolManager, RateLimitedGroqClient, TokenManager

logger = logging.getLogger("ReadInstead.TranslationService")

LANGUAGE_NAMES = {
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "hi": "Hindi",
    "ja": "Japanese"
}


class TranslationService:
    @classmethod
    async def translate_summary(
        cls,
        summary_data: Dict[str, Any],
        target_lang: str,
        pool_manager: GroqKeyPoolManager
    ) -> Dict[str, Any]:
        """
        Translates summary content into the requested target language using Groq LLM
        via RateLimitedGroqClient (reusing clients, respecting 429/token limits, closing cleanly).
        """
        lang_name = LANGUAGE_NAMES.get(target_lang, target_lang.capitalize())
        if target_lang == "en":
            return summary_data

        if not pool_manager.keys:
            logger.warning("No Groq API keys found. Returning original summary.")
            return summary_data

        serialized = json.dumps(summary_data, ensure_ascii=False)
        if TokenManager.estimate_tokens(serialized) > 4500:
            # Trim detailed_notes modestly if oversized so translation never hits 413
            trimmed = dict(summary_data)
            notes = list(trimmed.get("detailed_notes") or [])
            while notes and TokenManager.estimate_tokens(json.dumps(trimmed, ensure_ascii=False)) > 4500:
                notes.pop()
                trimmed["detailed_notes"] = notes
            serialized = json.dumps(trimmed, ensure_ascii=False)

        prompt = (
            f"You are a professional multilingual translator. Translate the following educational summary into {lang_name}.\n"
            f"Keep the exact same JSON structure with all keys intact:\n"
            f"- executive_summary\n- tldr\n- detailed_notes (array)\n- key_takeaways (array)\n"
            f"- important_concepts (array of {{term, definition}})\n"
            f"- chapter_timeline (array of {{time, seconds, title, description}})\n\n"
            f"SUMMARY JSON TO TRANSLATE:\n{serialized}"
        )

        client = RateLimitedGroqClient(pool_manager)
        try:
            translated_json = await client.execute_structured_request(
                messages=[
                    {"role": "system", "content": f"You are a translator outputting valid JSON only in {lang_name}."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                max_completion_tokens=2500,
                candidate_models=["llama-3.3-70b-versatile", "openai/gpt-oss-20b", "llama-3.1-8b-instant", "openai/gpt-oss-120b"],
                stage=f"translate_{target_lang}",
            )
            if isinstance(translated_json, dict) and translated_json.get("executive_summary"):
                return translated_json
        except Exception as e:
            logger.warning(f"Translation to {lang_name} failed: {e}")
        finally:
            await client.aclose()

        return summary_data
