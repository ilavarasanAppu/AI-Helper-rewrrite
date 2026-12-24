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
        self.default_provider = "ollama"
        self.fallback_model: str = ""
        self.fallback_provider: str = ""
        self.keep_alive = keep_alive
        self._selected_model: Optional[str] = None
        self._selected_provider: Optional[str] = None
        self.provider = "ollama"
        self.provider_type = "ollama"
        self.api_key = ""
        self._config = config or {}
        if self._config:
            self.configure_from_config(self._config)
        self._resolve_model()

    def _get_provider_connection(self, provider_name: str) -> Tuple[str, str, str]:
        """Return (provider_type, base_url, api_key) for any configured provider."""
        providers = self._config.get("providers", {}) or {}
        # Case-insensitive lookup fallback
        cfg = providers.get(provider_name)
        if cfg is None:
            for k, v in providers.items():
                if k.lower() == (provider_name or "").lower():
                    cfg = v
                    break
        cfg = cfg or {}
        ptype = cfg.get("type")
        if not ptype:
            ptype = "ollama" if (provider_name or "").lower() == "ollama" else "openai-compatible"
        endpoint = (cfg.get("endpoint") or "").rstrip("/")
        if not endpoint:
            if ptype == "ollama":
                endpoint = self._config.get("ollama_url", "http://localhost:11434").rstrip("/")
            elif ptype == "google":
                endpoint = "https://generativelanguage.googleapis.com/v1beta"
            elif (provider_name or "").lower() == "openai":
                endpoint = "https://api.openai.com/v1"
            else:
                endpoint = "http://localhost:1234/v1"
        api_key = cfg.get("api_key", "") or ""
        return ptype, endpoint, api_key

    def _find_provider_for_model(self, model_name: str) -> Optional[str]:
        """Find the first enabled configured provider that lists model_name."""
        if not model_name:
            return None
        providers = self._config.get("providers", {}) or {}
        # Prefer active provider if it owns the model
        active = self._selected_provider or self.provider
        active_cfg = providers.get(active, {}) or {}
        if model_name in (active_cfg.get("models") or []):
            return active
        for pname, pcfg in providers.items():
            if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
                continue
            if model_name in (pcfg.get("models") or []):
                return pname
        return None

    def configure_from_config(self, config: dict):
        """Update provider, endpoint, API key, default model, and fallback model from configuration."""
        self._config = config
        self.provider = config.get("ai_provider", "ollama")
        providers = config.get("providers", {}) or {}
        # Match key case-insensitively while preserving stored key name
        matched_key = self.provider
        if matched_key not in providers:
            for k in providers:
                if k.lower() == self.provider.lower():
                    matched_key = k
                    break
        self.provider = matched_key
        self._selected_provider = matched_key

        ptype, endpoint, api_key = self._get_provider_connection(matched_key)
        self.provider_type = ptype
        self.base_url = endpoint
        self.api_key = api_key

        provider_cfg = providers.get(matched_key, {}) or {}
        # Separate top-level default & fallback models take priority
        def_model = config.get("default_model") or provider_cfg.get("default_model")
        def_provider = config.get("default_provider") or self._find_provider_for_model(def_model) or matched_key
        if def_model:
            self.default_model = def_model
            self.default_provider = def_provider
            self._selected_model = def_model
            self._selected_provider = def_provider
            p_type, p_url, p_key = self._get_provider_connection(def_provider)
            self.provider_type = p_type
            self.base_url = p_url
            self.api_key = p_key

        fb_model = config.get("fallback_model") or provider_cfg.get("fallback_model") or ""
        fb_provider = config.get("fallback_provider") or (self._find_provider_for_model(fb_model) if fb_model else "") or ""
        self.fallback_model = fb_model
        self.fallback_provider = fb_provider

    def _models_url(self, base_url: Optional[str] = None) -> str:
        """OpenAI-compatible models list endpoint (respects an existing /v1 suffix)."""
        base = (base_url or self.base_url).rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/models"
        return f"{base}/v1/models"

    def get_all_provider_models(self, include_live: bool = False) -> List[Tuple[str, str]]:
        """Return deduplicated list of (provider_name, model_name) across ALL configured providers."""
        providers = self._config.get("providers", {}) or {}
        result: List[Tuple[str, str]] = []
        seen = set()

        def _add(pname: str, mname: str):
            m = (mname or "").strip()
            if not m:
                return
            key = (pname, m)
            if key not in seen:
                seen.add(key)
                result.append(key)

        for pname, pcfg in providers.items():
            if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
                continue
            saved = pcfg.get("models") or []
            for m in saved:
                _add(pname, m)
            if include_live:
                for m in self._fetch_models_for_provider(pname):
                    _add(pname, m)

        # Also ensure configured default & fallback models are always present
        if self.default_model:
            _add(self.default_provider or self.provider, self.default_model)
        if self.fallback_model:
            _add(self.fallback_provider or self.provider, self.fallback_model)

        if not result and self.default_model:
            _add(self.provider, self.default_model)
        return result

    def _fetch_models_for_provider(self, provider_name: str) -> List[str]:
        """Fetch live model list from a specific provider endpoint."""
        ptype, endpoint, api_key = self._get_provider_connection(provider_name)
        try:
            if ptype == "ollama":
                req = urllib.request.Request(
                    f"{endpoint}/api/tags",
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
            elif ptype == "google":
                if not api_key:
                    return []
                req = urllib.request.Request(f"{endpoint}/models?key={api_key}", method="GET")
                with urllib.request.urlopen(req, timeout=4) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                out = []
                for m in data.get("models", []):
                    name = m.get("name", "") if isinstance(m, dict) else ""
                    if name:
                        out.append(name[len("models/"):] if name.startswith("models/") else name)
                return out
            else:  # openai-compatible
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                req = urllib.request.Request(self._models_url(endpoint), headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=4) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return [m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
        except Exception:
            return []

    def get_available_models(self, include_all: bool = False) -> List[str]:
        """Fetch list of installed/configured models.

        When include_all=True, returns unique model names across ALL configured providers.
        """
        if include_all:
            seen = set()
            out = []
            for _pname, mname in self.get_all_provider_models(include_live=False):
                if mname not in seen:
                    seen.add(mname)
                    out.append(mname)
            return out

        live = self._fetch_models_for_provider(self._selected_provider or self.provider)
        if live:
            return live

        # Fallback to configured models list if API is unreachable
        providers = self._config.get("providers", {}) or {}
        provider_cfg = providers.get(self._selected_provider or self.provider, {}) or {}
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

    def _stream_from_provider(self, provider_name: str, selected_model: str,
                              prompt: str, system_prompt: str, temp: float) -> Generator[str, None, None]:
        """Stream chunks from a specific provider/model. Raises on connection/API error."""
        ptype, base_url, api_key = self._get_provider_connection(provider_name)

        # --- OpenAI-compatible API format ---
        if ptype == "openai-compatible" or (ptype != "ollama" and ptype != "google") or "/v1" in base_url:
            if ptype == "google":
                raise RuntimeError("Google provider streaming uses Gemini API format")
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
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            chat_url = f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/v1/chat/completions"
            req = urllib.request.Request(
                chat_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers
            )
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
            return

        # --- Google Gemini API format ---
        if ptype == "google":
            if not api_key:
                raise RuntimeError("Google API key is missing")
            url = f"{base_url}/models/{selected_model}:generateContent?key={api_key}"
            body: dict = {"contents": [{"parts": [{"text": prompt}]}]}
            if system_prompt:
                body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=45) as response:
                data = json.loads(response.read().decode("utf-8"))
                candidates = data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                    if text:
                        yield text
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
            f"{base_url}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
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

    def stream_generate(self, prompt: str, system_prompt: str = "",
                        model: Optional[str] = None,
                        temperature: Optional[float] = None,
                        provider: Optional[str] = None) -> Generator[str, None, None]:
        """Stream response chunks from active provider/model with automatic fallback."""
        selected_model = model or self._selected_model or self.default_model
        selected_provider = provider or (
            self._find_provider_for_model(selected_model) if model else None
        ) or self._selected_provider or self.default_provider or self.provider
        self.ensure_model_loaded(selected_model)
        temp = temperature if temperature is not None else 0.6

        yielded_any = False
        try:
            for chunk in self._stream_from_provider(selected_provider, selected_model, prompt, system_prompt, temp):
                yielded_any = True
                yield chunk
            return
        except Exception as primary_err:
            # Automatically fall back to separate fallback model if configured
            fb_model = self.fallback_model
            fb_provider = self.fallback_provider or (
                self._find_provider_for_model(fb_model) if fb_model else ""
            ) or selected_provider
            if not yielded_any and fb_model and (fb_model != selected_model or fb_provider != selected_provider):
                try:
                    for chunk in self._stream_from_provider(fb_provider, fb_model, prompt, system_prompt, temp):
                        yield chunk
                    return
                except Exception as fb_err:
                    yield (
                        f"\n[Error connecting to {selected_provider}/{selected_model}: {primary_err}. "
                        f"Fallback {fb_provider}/{fb_model} also failed: {fb_err}]"
                    )
                    return
            yield f"\n[Error connecting to {selected_provider}/{selected_model}: {primary_err}]"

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

    def get_provider_name(self) -> str:
        return self._selected_provider or self.default_provider or self.provider

    def get_model_for_action(self, action: str) -> str:
        """Return preferred model for an action, falling back to default if not available."""
        preferred = self._ACTION_MODELS.get(action)
        available = self.get_available_models(include_all=True)
        if preferred and preferred in available:
            return preferred
        return self._selected_model or self.default_model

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

    def set_model(self, model_name: str, provider: Optional[str] = None):
        """Dynamically switch active model (and provider if specified or auto-detected)."""
        if model_name:
            self.default_model = model_name
            self._selected_model = model_name
            target_provider = provider or self._find_provider_for_model(model_name)
            if target_provider:
                self._selected_provider = target_provider
                self.default_provider = target_provider
                self.provider = target_provider
                ptype, endpoint, api_key = self._get_provider_connection(target_provider)
                self.provider_type = ptype
                self.base_url = endpoint
                self.api_key = api_key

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
