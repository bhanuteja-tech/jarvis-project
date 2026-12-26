# Jarvis Session Handoff — Resume at Phase D

> **Saved:** 2026-12-27 (IST)  
> **Repo:** `bhanuteja-tech/jarvis-project` · **Branch:** `master`  
> **Plan:** [SKYDIVE_SYSTEM_CONTROL_PLAN.md](SKYDIVE_SYSTEM_CONTROL_PLAN.md)

## Quick Resume Prompt for Tomorrow
> *"Read `docs/SESSION_HANDOFF.md` and `docs/SKYDIVE_SYSTEM_CONTROL_PLAN.md`, then continue with Phase D (physical mouse/keyboard kill-switch, ghost cursor & Teach Mode overlay, and live steering loop)."*

---

## Locked-In Design Decisions
- **Privacy / Vision default:** `hybrid` (Accessibility-first UIA tree → cloud Gemini Vision fallback when configured + local Ollama vision option; `local_only` strictly blocks cloud uploads).
- **Platform priority:** **Windows 11 first** (clean cross-platform protocols for macOS/Linux later).
- **Execution cadence:** One phase at a time with unit tests, ruff, live QA on this PC, and git push after each milestone.

---

## Completed & Pushed Milestones

| Milestone | Commit | Highlights |
| --- | --- | --- |
| Live WS QA fixes | `d2653b2` | Preserved snake_case/hyphenated folder names, domain-scoped `CAREER_HELP`/`COMPUTER_HELP`, enriched `confirmation_required` payload with `tool`/`params`/`task_id`/timeouts. |
| Computer Control & Interlock fixes | `37f6701` | Wired single-use `confirm_action` + chat confirm/cancel phrases, fixed `"send message to Alice saying hi"` regex body parsing, fast non-retryable missing-directory errors, moved `ConfirmationInterlock` into wide center Mission Console (removed global bare-`Enter` auto-approve, fixed countdown reset, added `params` preview), deduplicated `stepResults`, synced `Awaiting approval` orb/badge states. Verified **7/7 PASS** live in Chrome (`0` console errors). |
| **Phase A** — Full OS Primitives + Redis backoff | `36433f0` | `os_backend.py` (DPI/multi-monitor math, `JARVIS_EVENT_MAGIC`, `is_protected_path`), `input_controller.py` (tagged Win32 `SendInput`, hotkey safety), `system_controller.py` (CPU/RAM/disk/battery, `pycaw` volume/mute, Registry dark mode, clipboard secret redaction, confirmation-gated lock/power), extended `window_controller.py` (`snap_window`, `move_resize_window`, `get_monitors`) & `filesystem_controller.py` (safe CRUD + Recycle Bin `send2trash` + `undo_hint`), `RedisSessionStore` 30s offline cooldown (latency dropped ~3s → **1–207ms**). Installed `mss`, `pillow`, `pyperclip`, `send2trash`, `pycaw`, `comtypes`. Live WS **4/4 PASS**. |
| **Phase B** — Accessibility-First UIA Grounding | `e79762b` | Installed `uiautomation==2.0.29`. Built `app/desktop/accessibility.py` (`WindowsUIAProvider` with `UIAutomationInitializerInThread`, depth/node/time budgets, indexed `[1]..[N]` elements, `ui_tree_hash`, camelCase password detection + `[REDACTED]` masking, `inspect_ui`, `click_element`, `type_into_element`, `set_toggle`, `read_ui_text`). Fixed `_execute_tool` dispatch overlap. Live WS **2/2 PASS** (`inspect ui` **143ms / 68ms UIA**, `list buttons` **78ms / 22ms UIA**). |
| **Phase C** — Fast Vision, Frame Diff & Set-of-Mark | *(this commit)* | Built `app/desktop/sensitive_guard.py` (password managers, UAC, Incognito, login/2FA/banking, custom blocklist, `cloud_upload_allowed`), upgraded `app/desktop/screen_observer.py` (`mss` in-memory JPEG capture, 160×90 diff hash, zero disk writes, Set-of-Mark overlay), built `app/llm/vision_provider.py` (`GeminiVisionProvider`, `OllamaVisionProvider`, `analyze_with_privacy_policy`), registered `capture_screen_frame`. **Live benchmark:** `1280×720` frame in **53ms** steady-state (**93ms** first frame, 85 KB JPEG). |

---

## Next Steps (Tomorrow)
1. **Phase D — Live Agent Loop, Physical Override & Teach Mode:**
   - Install `pynput>=1.7` into `.venv`.
   - Build `app/desktop/human_override.py`: passive global mouse/keyboard listener filtering out `JARVIS_EVENT_MAGIC` injected events; pauses running task in `<50ms` on genuine user movement (`>12px`), click, or keypress (`PAUSED_BY_USER`).
   - Build `app/desktop/overlay.py`: lightweight click-through Win32 `tkinter` overlay (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST`) for subtle ghost cursor ripple + **Teach Mode** bounding-box highlight & label (zero clicks!).
   - Build `app/computer/live_loop.py`: `do` vs `teach` modes, speed presets (`careful` / `normal` / `fast`), mid-task steering via generation bump, and combined UIA-hash + frame-diff stagnation detection.
2. **Phase E — Web UI Live Preview & Control Strip:**
   - `LiveScreenPreview.tsx` (throttled 1–4 fps preview, ghost cursor overlay, one-click `Take Control / Pause`).
   - `Do` / `Teach`, Speed, Privacy (`Local` / `Hybrid` / `Cloud`), `Paused — You took control` banner (`Resume` / `Cancel`), and `Undo` button for reversible file/theme ops.
3. **Phase F — Hardening, OSWorld-Style Benchmarks & Red-Teaming:**
   - 20+ task reliability suite, prompt-injection screenshot red-team tests, sensitive-window pause tests, latency budgets, and `jarvis_agent` remote parity.

---

## Local Environment Notes
- **Python venv:** `.venv\Scripts\python.exe` (Python 3.14.4); packages installed: `mss`, `pillow`, `pyperclip`, `send2trash`, `pycaw`, `comtypes`, `uiautomation`. Still to install for Phase D: `pynput`.
- **Services offline locally:** Redis (`6379`, handled gracefully with 30s cooldown), PostgreSQL (`5432`, tested in GitHub Actions `backend-postgres` job), Docker daemon.
- **Ollama:** Running locally at `127.0.0.1:11434` (`llama3.2:3b`). To test local vision in Phase C/D, pull a vision model like `ollama pull llama3.2-vision` or `qwen2.5vl`.
- **Dev server launch command (temporary flags only — never modify `.env`):**
  ```powershell
  $env:JARVIS_ALLOW_UNAUTHENTICATED="true"; $env:JARVIS_ALLOW_LOCAL_EXECUTION_FALLBACK="true"; .venv\Scripts\uvicorn.exe app.main:create_app --factory --host 127.0.0.1 --port 8000
  ```
- **Standing constraints:** Phase 1 frozen; zero arbitrary shell/eval tools; never commit `.env`, secrets, or `bhanu_teja_resume.txt`; do **not** merge `origin/fix/computer-confirmation-fail-closed` (has `0004_agent_devices.py`) without explicit approval.
