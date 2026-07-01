"""Cross-tool AI assistant package.

Why a *separate* tool folder?
----------------------------
Every other tool under ``tools/`` owns a single pipeline (Locust,
LoadRunner, JMeter, …). The AI assistant doesn't — it's a horizontal
service that any tool's UI can call to ask a local LLM (Ollama on
``127.0.0.1:11434``) for help with naming, classification, payload
synthesis, etc.

Keeping it in its own package means:
  * one place to change the model / prompt templates,
  * one set of HTTP routes (``/ai/*``) that every tool's UI can call,
  * no state — the assistant is fully stateless, so it can be reset by
    just restarting Ollama (or pointing this package at a different
    backend).
"""
