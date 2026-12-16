"""
Ollama & AI Provider Service for Win AI Helper
Handles communication with Ollama, LM Studio, and OpenAI-compatible inference APIs.
Provides lazy model management, prompt templates, streaming generation, and diff comparison.
"""

import os
import json
import difflib
import urllib.request
import urllib.error
from typing import Generator, Optional, Tuple, List


class OllamaService:
    """AI API client with lazy model management, multi-provider support, and streaming."""

    # ── Action prompt definitions ──
    _ACTIONS = {
        "rewrite": (
            "GRAMMAR REWRITE ENGINE\n\n"
            "You are an automated text improvement system. Your ONLY job is to rewrite the text that appears "
            "between <<<DRAFT_START>>> and <<<DRAFT_END>>> markers, fixing grammar, clarity, word choice, and flow. "
            "Return ONLY the polished version of that text - nothing else, no explanations, no thinking tags.\n\n"
            "Anti-patterns to fix:\n"
            "- Run-on sentences -> split or restructure\n"
            "- Passive voice -> convert to active where possible\n"
            "- Redundant phrases like 'in order to', 'due to the fact that' -> simplify\n"
            "- Wordy expressions -> concise alternatives\n"
            "- Grammar errors -> correct\n"
            "- Awkward phrasing -> rephrase naturally\n\n"
            "Output ONLY the polished sentences. Do not include any preamble or postamble."
        ),
        "feather": (
            "FEATHER LIGHT REWRITE ENGINE\n\n"
            "You are a lightweight writing assistant. Lighten and soften the tone of the provided text. "
            "Make it breezy, natural, clear, and friendly without stiff formal jargon or bureaucratic phrasing. "
            "Keep it concise, effortless to read, and human. "
            "Return ONLY the polished text. Do not output thinking tags or reasoning steps."
        ),
        "grammar": (
            "STRICT GRAMMAR & SPELL CHECKER\n\n"
            "Your ONLY task is to correct spelling mistakes, punctuation errors, capitalization, and grammatical bugs. "
            "Do NOT alter original word choice or tone unless strictly necessary for correctness. "
            "Preserve original meaning and formatting exactly. "
            "Return ONLY the corrected text. Do not output thinking tags or reasoning steps."
        ),
        "improve": (
            "Enhance and improve the following text for maximum clarity, elegance, and natural flow. "
            "Eliminate ambiguity and awkward wording while preserving the author's intent. "
            "Return ONLY the improved text. Do not output thinking tags or reasoning steps."
        ),
        "professional": (
            "Transform the provided text into a polished, executive-ready professional message suitable for "
            "business communication, formal emails, or executive summaries. "
            "Ensure clear, polite, and authoritative phrasing. Return ONLY the polished professional text."
        ),
        "plan": (
            "You are an expert planner. Break down the provided objective or context into a clear, actionable, "
            "structured step-by-step plan with priorities and milestones. Do not output thinking tags or reasoning steps."
        ),
        "explain": (
            "You are a concise tutor. Explain the meaning, concept, or logic of the provided text clearly "
            "with simple terms and concise examples. Do not output thinking tags or reasoning steps."
        ),
        "translate": (
            "Translate the following text accurately into natural English (or Tamil if input is English). "
            "Preserve nuance and tone. Return only the translation. Do not output thinking tags or reasoning steps."
        ),
        "summarize": (
            "Summarize the key points of the provided text into clear, concise bullet points. "
            "Do not output thinking tags or reasoning steps."
        ),
        "bullet_points": (
            "Organize the following information into clean, logical, beautifully structured Markdown bullet points. "
            "Highlight key takeaways with bold text. Do not output thinking tags or reasoning steps."
        ),
        "code_fix": (
            "You are an expert software engineer. Review, debug, and optimize the provided code snippet. "
            "Fix any errors, improve efficiency, and add brief inline comments explaining the fix. "
            "Return ONLY the clean code block and concise explanation. Do not output thinking tags."
        ),
        "details": (
            "Provide detailed information, additional context, or deeper analysis on the following topic. "
            "Be thorough and structured. Do not output thinking tags or reasoning steps."
        ),
        "answer_mode": (
            "Answer the following question or task with a short, concise response. "
            "Do not output thinking tags, reasoning steps, or explanations. Answer only."
        ),
        "nearby_suggestion": (
            "SUGGESTION ENGINE\n\n"
            "You are a smart desktop assistant that generates a single, concise, actionable suggestion "
            "based on the text the user just selected or copied. "
            "The suggestion should be short, practical, and directly useful. "
            "Return ONLY the suggestion text. Do not output thinking tags or reasoning steps."
        ),
        "writing_assist": (
            "WRITING ASSISTANT\n\n"
            "Review the current text draft the user is typing. Provide a single, concise, high-quality "
            "rewrite or natural continuation that fixes grammar, removes repetition, and polishes the sentence. "
            "Return ONLY the suggested sentence or phrase. Do not output thinking tags or explanation."
        ),
    }

    # Model preference mapping for actions
    _ACTION_MODELS = {
        "rewrite": "gemma3:1b",
        "rewrite_short": "gemma3:1b",
        "rewrite_long": "gemma3:1b",
        "feather": "gemma3:1b",
        "grammar": "gemma3:1b",
        "improve": "gemma3:1b",
        "professional": "gemma3:1b",
        "plan": "gemma3:1b",
        "explain": "gemma3:1b",
        "translate": "gemma3:1b",
        "summarize": "gemma3:1b",
        "bullet_points": "gemma3:1b",
        "code_fix": "gemma3:1b",
        "answer_mode": "gemma3:1b",
        "nearby_suggestion": "gemma3:1b",
        "writing_assist": "gemma3:1b",
        "compare_diff": "gemma3:1b",
        "enhance": "lfm2.5:ela",
        "details": "lfm2.5:ela",
    }

    def __init__(self, base_url: str = "http://localhost:11434",
                 default_model: str = "gemma4:e2b",
                 keep_alive: str = "2m",
                 config: Optional[dict] = None):
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.keep_alive = keep_alive
        self._selected_model: Optional[str] = None
        self.provider = "ollama"
        self.provider_type = "ollama"
        self.api_key = ""
        self._config = config or {}
        if self._config:
            self.configure_from_config(self._config)
        self._resolve_model()

    def configure_from_config(self, config: dict):
        """Update provider, endpoint, and API key from configuration."""
        self._config = config
        self.provider = config.get("ai_provider", "ollama").lower()
        providers = config.get("providers", {})
        provider_cfg = providers.get(self.provider, {}) or {}

        # Provider type determines API shape (ollama vs OpenAI-compatible v1)
        self.provider_type = provider_cfg.get("type")
        if not self.provider_type:
            self.provider_type = "ollama" if self.provider == "ollama" else "openai-compatible"

        endpoint = provider_cfg.get("endpoint", "")
        if endpoint:
            self.base_url = endpoint.rstrip("/")
        elif self.provider_type == "ollama":
            self.base_url = config.get("ollama_url", "http://localhost:11434").rstrip("/")
        elif self.provider_type == "openai-compatible":
            # fall back to legacy named endpoints
            if self.provider == "lm_studio":
                self.base_url = "http://localhost:1234/v1"
            elif self.provider == "openai":
                self.base_url = "https://api.openai.com/v1"
            else:
                self.base_url = "http://localhost:1234/v1"
        else:
            self.base_url = "http://localhost:11434"

        self.api_key = provider_cfg.get("api_key", "")
        def_model = provider_cfg.get("default_model") or config.get("default_model")
        if def_model:
            self.default_model = def_model
            self._selected_model = def_model

    def _models_url(self) -> str:
        """OpenAI-compatible models list endpoint (respects an existing /v1 suffix)."""
        base = self.base_url.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/models"
        return f"{base}/v1/models"

    def get_available_models(self) -> List[str]:
        """Fetch list of installed models from active AI provider."""
        try:
            if self.provider_type == "ollama":
                req = urllib.request.Request(
                    f"{self.base_url}/api/tags",
                    headers={"Content-Type": "application/json"},
                    method="GET"
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, list):
                    return [m.get("name") for m in data if isinstance(m, dict) and m.get("name")]
                elif isinstance(data, dict):
                    models = data.get("models", [])
                    return [m.get("name") for m in models if isinstance(m, dict) and m.get("name")]

            else:  # openai-compatible: lm_studio, openai, or custom multi-endpoint
                headers = {"Content-Type": "application/json"}
                if self.api_key:
                    headers["Authorization"] = f"Bearer {self.api_key}"
                req = urllib.request.Request(self._models_url(), headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=4) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return [m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
        except Exception:
            pass

        # Fallback to configured models list if API is unreachable
        provider_cfg = self._config.get("providers", {}).get(self.provider, {})
        return provider_cfg.get("models", [])

    def _resolve_model(self):
        """Ensure default_model exists in provider; fallback if not."""
        available = self.get_available_models()
        if not available:
            self._selected_model = self.default_model
            return
        if any(m == self.default_model or m.startswith(self.default_model.split(":")[0]) for m in available):
            self._selected_model = self.default_model
        else:
            valid = [m for m in available if "embed" not in m.lower() and "bge" not in m.lower()]
            fallback = valid[0] if valid else available[0]
            self.default_model = fallback
            self._selected_model = fallback

    def ensure_model_loaded(self, model_name: Optional[str] = None):
        """Set active model name (Ollama loads lazily on request)."""
        if not model_name:
            model_name = self.default_model
        self._selected_model = model_name

    def stream_generate(self, prompt: str, system_prompt: str = "",
                        model: Optional[str] = None,
                        temperature: Optional[float] = None) -> Generator[str, None, None]:
        """Stream response chunks from Ollama or OpenAI/LM Studio API."""
        selected_model = model or self.default_model
        self.ensure_model_loaded(selected_model)
        temp = temperature if temperature is not None else 0.6

        # --- OpenAI or LM Studio API format ---
        if self.provider_type == "openai-compatible" or self.provider in ("lm_studio", "openai") or "/v1" in self.base_url:
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})

            payload = {
                "model": selected_model,
                "messages": messages,
                "stream": True,
                "temperature": temp,
            }
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

            req = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers
            )
            try:
                with urllib.request.urlopen(req, timeout=45) as response:
                    for line in response:
                        if not line:
                            continue
                        line_str = line.decode("utf-8").strip()
                        if line_str.startswith("data: "):
                            data_str = line_str[6:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                                delta = chunk.get("choices", [{}])[0].get("delta", {})
                                content = delta.get("content", "")
                                if content:
                                    yield content
                            except Exception:
                                continue
            except Exception as e:
                yield f"\n[Error connecting to {self.provider}: {str(e)}]"
            return

        # --- Native Ollama API format ---
        payload = {
            "model": selected_model,
            "prompt": prompt,
            "system": system_prompt,
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": temp,
                "top_p": 0.9,
                "repeat_penalty": 1.1
            }
        }

        req = urllib.request.Request(
            f"{self.base_url}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )

        try:
            with urllib.request.urlopen(req, timeout=45) as response:
                for line in response:
                    if not line:
                        continue
                    chunk = json.loads(line.decode("utf-8"))
                    resp_text = chunk.get("response", "")
                    if resp_text:
                        yield resp_text
                    if chunk.get("done", False):
                        break
        except Exception as e:
            yield f"\n[Error connecting to Ollama: {str(e)}. Ensure 'ollama serve' is running and model '{selected_model}' is installed.]"

    def generate_full(self, prompt: str, system_prompt: str = "",
                      model: Optional[str] = None,
                      temperature: Optional[float] = None) -> str:
        """Generate full (non-streaming) response. Returns complete text."""
        chunks = []
        for chunk in self.stream_generate(prompt, system_prompt=system_prompt, model=model, temperature=temperature):
            chunks.append(chunk)
        return "".join(chunks).strip()

    def get_action_prompt(self, action_type: str, text: str, target_lang: str = "Tamil") -> Tuple[str, str]:
        """Return (system_prompt, user_text) for the given action.

        A user-customized system prompt (Settings -> System Prompts) takes
        precedence over the built-in default for that action.
        """
        custom_prompts = self._config.get("action_system_prompts", {}) or {}

        def _custom(key):
            val = custom_prompts.get(key)
            if isinstance(val, str) and val.strip():
                return val
            return None

        # Map action aliases to their base system-prompt key.
        base_key = "rewrite" if action_type in ("rewrite_short", "rewrite_long") else action_type

        if action_type == "translate":
            sys_prompt = _custom(base_key)
            if sys_prompt is None:
                sys_prompt = (
                    f"Translate the following text accurately into natural {target_lang}. "
                    "Preserve nuance and tone. Return only the translation. Do not output thinking tags or reasoning steps."
                )
        elif action_type in ("expand", "enhance"):
            sys_prompt = _custom(base_key)
            if sys_prompt is None:
                sys_prompt = (
                    "Enhance and expand the following text with richer vocabulary, better structure, and more detail. "
                    "Preserve the core idea but make it professional and compelling. Return only the expanded text. "
                    "Do not output thinking tags or reasoning steps."
                )
        elif action_type in ("rewrite_short", "rewrite_long"):
            sys_prompt = _custom(base_key)
            if sys_prompt is None:
                sys_prompt = self._ACTIONS.get("rewrite", "")
            if action_type == "rewrite_long":
                sys_prompt += "\nWrite a full, comprehensive rewrite that preserves all original detail."
            text = f"<<<DRAFT_START>>>{text}<<<DRAFT_END>>>"
            return sys_prompt, text
        else:
            sys_prompt = _custom(base_key)
            if sys_prompt is None:
                sys_prompt = self._ACTIONS.get(
                    action_type, "You are a helpful and concise Windows desktop assistant."
                )
        return sys_prompt, text

    def get_model_name(self) -> str:
        return self._selected_model or self.default_model

    def get_model_for_action(self, action: str) -> str:
        """Return preferred model for an action, falling back to default if not available."""
        preferred = self._ACTION_MODELS.get(action)
        available = self.get_available_models()
        if preferred and preferred in available:
            return preferred
        return self.default_model

    def _get_temperature_for_prompt(self, system_prompt: str) -> float:
        """Auto-determine temperature based on task type."""
        sys_lower = system_prompt.lower() if system_prompt else ""
        if "grammar" in sys_lower or "check" in sys_lower:
            return 0.1
        if "short" in sys_lower or "only the revised" in sys_lower or "answer" in sys_lower:
            return 0.2
        if "feather" in sys_lower or "explain" in sys_lower or "summarize" in sys_lower:
            return 0.3
        if "plan" in sys_lower or "improve" in sys_lower:
            return 0.4
        return 0.6

    def set_model(self, model_name: str):
        """Dynamically switch active model."""
        if model_name:
            self.default_model = model_name
            self._selected_model = model_name

    def generate_diff(self, prompt: str, system_prompt: str = "",
                      model_a: Optional[str] = None, model_b: Optional[str] = None,
                      temperature: Optional[float] = None) -> str:
        """Generate responses from two models and return a diff."""
        if model_a is None:
            model_a = self.get_model_for_action("rewrite_short")
        if model_b is None:
            available = self.get_available_models()
            model_b = available[0] if available and available[0] != model_a else self.default_model
        temp = temperature if temperature is not None else 0.6
        result_a = self.generate_full(prompt, system_prompt, model=model_a, temperature=temp)
        result_b = self.generate_full(prompt, system_prompt, model=model_b, temperature=temp)
        return self._format_diff(result_a, result_b, model_a, model_b)

    @staticmethod
    def _format_diff(result_a: str, result_b: str, model_a: str, model_b: str) -> str:
        """Format a side-by-side diff between two model outputs."""
        lines_a = result_a.strip().split("\n")
        lines_b = result_b.strip().split("\n")
        output = [
            f"=== Model Comparison: {model_a} vs {model_b} ===",
            "",
            f"--- {model_a} ---",
            result_a.strip(),
            "",
            f"--- {model_b} ---",
            result_b.strip(),
            "",
            "=== Unified Differences ==="
        ]
        diff = difflib.unified_diff(lines_a, lines_b, fromfile=model_a, tofile=model_b, lineterm="")
        diff_text = "\n".join(diff)
        if diff_text.strip():
            output.append(diff_text)
        else:
            output.append("(Outputs are identical)")
        return "\n".join(output)
