"""Tests for generalized WhatsApp messaging and VS Code/Python script workflows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.computer.agent import ComputerAgent
from app.computer.firewall import SemanticFirewall
from app.desktop.dev_controller import open_in_vscode, run_python_script
from app.desktop.messaging_controller import MessagingController
from app.desktop.state import ComputerState


class _FakeInput:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def hotkey(self, keys: list[str]) -> dict[str, Any]:
        self.calls.append(("hotkey", keys))
        return {"success": True}

    def press_key(self, key: str) -> dict[str, Any]:
        self.calls.append(("press_key", key))
        return {"success": True}

    def type_text(self, text: str) -> dict[str, Any]:
        self.calls.append(("type_text", text))
        return {"success": True}


class _FakeWindowCtrl:
    def __init__(self, win: dict[str, Any] | None) -> None:
        self.win = win
        self.focused: list[int] = []

    def find_window(self, query: str, app_canonical: str | None = None) -> dict[str, Any] | None:
        return self.win

    def bring_to_front(self, hwnd: int) -> bool:
        self.focused.append(hwnd)
        return True


class _FakeAppCtrl:
    def open_application(self, name: str) -> dict[str, Any]:
        return {"success": False}


class _FakeUI:
    is_available = False


def test_general_whatsapp_intent_parsing_for_any_contact_and_message() -> None:
    agent = ComputerAgent()

    p1 = agent._system0_deterministic_decision(
        "open my whatsapp and search for Lohith and send him hi"
    )
    assert p1 is not None and p1["tool"] == "prepare_message"
    assert p1["arguments"]["recipient"] == "Lohith"
    assert p1["arguments"]["message"] == "hi"

    p2 = agent._system0_deterministic_decision(
        "open whatsapp and then send good morning to Alice"
    )
    assert p2 is not None and p2["tool"] == "prepare_message"
    assert p2["arguments"]["recipient"] == "Alice"
    assert p2["arguments"]["message"] == "good morning"

    p3 = agent._semantic_reasoner_fallback("message Sarah saying running 5 min late")
    assert p3["tool"] == "prepare_message"
    assert p3["arguments"]["recipient"] == "Sarah"
    assert p3["arguments"]["message"] == "running 5 min late"


def test_messaging_controller_uses_safe_sendinput_and_never_fabricates_send() -> None:
    inp = _FakeInput()
    win = {"hwnd": 42, "window_id": "w42", "title": "WhatsApp"}
    state = ComputerState()
    ctrl = MessagingController(
        app_controller=_FakeAppCtrl(),  # type: ignore[arg-type]
        window_controller=_FakeWindowCtrl(win),  # type: ignore[arg-type]
        ui_automation=_FakeUI(),  # type: ignore[arg-type]
        input_controller=inp,  # type: ignore[arg-type]
        state=state,
    )

    prep = ctrl.prepare_message("Lohith", "Hi 'team' {test} +100%")
    assert prep["success"] is True
    assert prep["needs_confirmation"] is True
    assert prep["contact_verified"] is False  # honest when UIA unavailable
    assert ("hotkey", ["ctrl", "f"]) in inp.calls
    assert ("type_text", "Lohith") in inp.calls

    # Execute after confirmation uses Unicode type_text (zero shell/SendKeys injection)
    sent = ctrl.execute_confirmed_send()
    assert sent["success"] is True
    assert ("type_text", "Hi 'team' {test} +100%") in inp.calls
    assert ("press_key", "enter") in inp.calls

    # When WhatsApp window disappears, never fabricate send success
    ctrl_missing = MessagingController(
        app_controller=_FakeAppCtrl(),  # type: ignore[arg-type]
        window_controller=_FakeWindowCtrl(None),  # type: ignore[arg-type]
        ui_automation=_FakeUI(),  # type: ignore[arg-type]
        input_controller=inp,  # type: ignore[arg-type]
        state=ComputerState(),
    )
    ctrl_missing.state.pending_confirmation = {
        "type": "send_message",
        "app": "whatsapp",
        "recipient": "Bob",
        "message": "hello",
    }
    fail_res = ctrl_missing.execute_confirmed_send()
    assert fail_res["success"] is False
    assert fail_res["error"] == "whatsapp_window_missing"


def test_dev_controller_guards_and_runs_calculator_script(tmp_path: Path) -> None:
    assert open_in_vscode(r"C:\Windows")["success"] is False
    assert run_python_script(r"C:\Windows\System32\x.py")["success"] is False

    txt = tmp_path / "notes.txt"
    txt.write_text("hi", encoding="utf-8")
    bad_ext = run_python_script(str(txt))
    assert bad_ext["success"] is False
    assert bad_ext["error"] == "invalid_file_type"

    calc = tmp_path / "calculator.py"
    calc.write_text(
        "def add(a, b): return a + b\n"
        "def mul(a, b): return a * b\n"
        "print(f'2+3={add(2,3)} 4*5={mul(4,5)}')\n",
        encoding="utf-8",
    )
    res = run_python_script(str(calc))
    assert res["success"] is True
    assert res["returncode"] == 0
    assert "2+3=5 4*5=20" in res["stdout"]

    fw = SemanticFirewall()
    v = fw.validate_tool_call("run_python_script", {"path": str(calc)}, context={})
    assert v.valid is True
    assert v.requires_confirmation is True


def test_vscode_and_run_py_system0_routes() -> None:
    agent = ComputerAgent()
    p_open = agent._system0_deterministic_decision("open my_calc in vs code")
    assert p_open is not None and p_open["tool"] == "open_in_vscode"
    assert p_open["arguments"]["path"] == "my_calc"

    p_run = agent._system0_deterministic_decision("run python script calc/calculator.py")
    assert p_run is not None and p_run["tool"] == "run_python_script"
    assert p_run["arguments"]["path"] == "calc/calculator.py"


def test_firewall_allows_prepare_message_but_gates_send_message() -> None:
    fw = SemanticFirewall()
    args = {"recipient": "Lohith", "message": "hi", "platform": "whatsapp"}
    v_prep = fw.validate_tool_call("prepare_message", args, context={})
    assert v_prep.valid is True
    assert v_prep.requires_confirmation is False

    v_send = fw.validate_tool_call("send_message", args, context={})
    assert v_send.valid is True
    assert v_send.requires_confirmation is True

    v_send_ok = fw.validate_tool_call("send_message", args, context={}, confirmed=True)
    assert v_send_ok.valid is True
    assert v_send_ok.requires_confirmation is False


def test_harness_confirmed_send_executes_send_not_prepare() -> None:
    from unittest.mock import MagicMock

    from app.desktop.agent_harness import AgentHarness

    state = ComputerState()
    harness = AgentHarness(state=state)
    harness.messaging_controller = MagicMock()
    harness.messaging_controller.execute_confirmed_send.return_value = {
        "success": True,
        "action": "send_message",
        "message": "I sent the message to Lohith in Whatsapp.",
    }
    res = harness.send_message("Lohith", "hi", platform="whatsapp", confirmed=True)
    assert res["success"] is True
    harness.messaging_controller.execute_confirmed_send.assert_called_once()
    harness.messaging_controller.prepare_message.assert_not_called()


def test_recipient_matching_distinguishes_chelli_from_lohith() -> None:
    from app.desktop.messaging_controller import _recipient_matches_label, _recipient_score

    lohith_row = "1 unread message Lohith.. 4:25 pm Sticker"
    chelli_row = "Chelli ❣️ Yesterday https://netmirror.gg/10/en-in"

    assert _recipient_matches_label("Chelli", chelli_row) is True
    assert _recipient_matches_label("Chelli", lohith_row) is False
    assert _recipient_matches_label("Lohith", lohith_row) is True
    assert _recipient_matches_label("Lohith", chelli_row) is False
    assert _recipient_score("Chelli", chelli_row) > _recipient_score("Chelli", lohith_row)


def test_execute_confirmed_send_refuses_wrong_open_chat_header() -> None:
    inp = _FakeInput()
    win = {"hwnd": 99, "window_id": "w99", "title": "WhatsApp"}

    class _UiaAvailable:
        is_available = True

    state = ComputerState()
    state.pending_confirmation = {
        "type": "send_message",
        "app": "whatsapp",
        "recipient": "Chelli",
        "message": "hii",
    }
    ctrl = MessagingController(
        app_controller=_FakeAppCtrl(),  # type: ignore[arg-type]
        window_controller=_FakeWindowCtrl(win),  # type: ignore[arg-type]
        ui_automation=_UiaAvailable(),  # type: ignore[arg-type]
        input_controller=inp,  # type: ignore[arg-type]
        state=state,
    )
    # Simulate Lohith's chat still being open instead of Chelli!
    ctrl._verify_active_chat_matches = lambda hwnd, rec: (False, "Lohith..")  # type: ignore[method-assign]

    res = ctrl.execute_confirmed_send()
    assert res["success"] is False
    assert res["error"] == "recipient_mismatch"
    assert "Lohith.." in res["message"]
    assert "Chelli" in res["message"]
    # CRITICAL: zero characters typed, zero Enter pressed!
    assert inp.calls == []


def test_uia_header_and_composer_on_maximized_whatsapp_webview2() -> None:
    """Regression: scrolled date/time overlays under the WhatsApp header hid the
    real contact name, and pane_left=0.30 missed the composer on 1920px windows.
    """
    from app.desktop.messaging_controller import MessagingController, _recipient_matches_label

    class _Rect:
        def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
            self.left = left
            self.top = top
            self.right = right
            self.bottom = bottom

        def width(self) -> int:
            return self.right - self.left

        def height(self) -> int:
            return self.bottom - self.top

    class _Node:
        def __init__(
            self, ct: str, name: str, rect: _Rect, children: list[_Node] | None = None
        ) -> None:
            self.ControlTypeName = ct
            self.Name = name
            self.BoundingRectangle = rect
            self._children = children or []

        def GetChildren(self) -> list[_Node]:
            return self._children

    doc_rect = _Rect(-8, -8, 1928, 1040)
    doc = _Node(
        "DocumentControl",
        "WhatsApp",
        doc_rect,
        children=[
            _Node("TextControl", "18/12/2026", _Rect(1145, 80, 1209, 95)),
            _Node("TextControl", "7:14 pm", _Rect(1784, 46, 1828, 61)),
            _Node("TextControl", "Delivered", _Rect(1831, 45, 1847, 62)),
            _Node("TextControl", "MACHALA CHETAN REDDY", _Rect(515, 60, 712, 80)),
            _Node("EditControl", "", _Rect(133, 114, 372, 135)),
            _Node(
                "EditControl",
                "Type a message to MACHALA CHETAN REDDY",
                _Rect(548, 982, 1857, 1006),
            ),
        ],
    )
    mc = MessagingController()
    hdr = mc._uia_read_active_chat_header(doc, doc_rect)
    assert "MACHALA CHETAN REDDY" in hdr
    assert "18/12/2026" not in hdr
    assert "7:14 pm" not in hdr
    assert "Delivered" not in hdr
    assert _recipient_matches_label("machala chetan reddy", hdr) is True
    assert _recipient_matches_label("lohith", hdr) is False
    comp = mc._uia_locate_composer(doc, doc_rect)
    assert comp is not None
    assert "MACHALA CHETAN REDDY" in comp.Name


def test_parse_whatsapp_send_intent_multiword_and_repeat_count() -> None:
    from app.computer.agent import LLMComputerAgent

    agent = LLMComputerAgent()

    # Exact screenshot case 1: multi-word contact must NEVER truncate to "matcha"!
    d1 = agent._system0_deterministic_decision("Send hi to matcha la chaitan refi.")
    assert d1 is not None
    assert d1["tool"] == "prepare_message"
    assert d1["arguments"]["recipient"] == "matcha la chaitan refi"
    assert d1["arguments"]["message"] == "hi"
    assert "repeat_count" not in d1["arguments"]

    # Exact screenshot case 2: wake prefix + repeat count ("for 20 times") must split cleanly!
    d2 = agent._system0_deterministic_decision(
        "Hi Jarvis. Open WhatsApp and send Hi for 20 times to gain."
    )
    assert d2 is not None
    assert d2["tool"] == "prepare_message"
    assert d2["arguments"]["recipient"] == "gain"
    assert d2["arguments"]["message"] == "Hi"
    assert d2["arguments"]["repeat_count"] == 20
    assert "20 times" in d2["thought"]

    # Other natural repeat phrasings
    d3 = agent._system0_deterministic_decision("send hi to Lohith Kumar twice on whatsapp")
    assert d3 is not None
    assert d3["arguments"] == {
        "recipient": "Lohith Kumar",
        "message": "hi",
        "platform": "whatsapp",
        "repeat_count": 2,
    }

    d4 = agent._system0_deterministic_decision(
        "send a whatsapp message to Alice Bob saying good morning 5 times"
    )
    assert d4 is not None
    assert d4["arguments"] == {
        "recipient": "Alice Bob",
        "message": "good morning",
        "platform": "whatsapp",
        "repeat_count": 5,
    }

    # Must NOT hijack email commands
    assert agent._parse_whatsapp_send_intent("send email to Alice saying hi") is None


def test_messaging_controller_repeat_count_staged_and_executed_safely() -> None:
    from app.desktop.messaging_controller import MessagingController

    class _FakeWin:
        def find_window(self, name: str, app_canonical: str = "") -> dict[str, object]:
            return {"window_id": "1", "hwnd": 1, "title": "WhatsApp", "pid": 1}

        def bring_to_front(self, hwnd: int) -> dict[str, object]:
            return {"success": True}

    class _FakeInput:
        def __init__(self) -> None:
            self.typed: list[str] = []
            self.keys: list[str] = []

        def hotkey(self, keys: list[str]) -> dict[str, object]:
            return {"success": True}

        def type_text(self, text: str) -> dict[str, object]:
            self.typed.append(text)
            return {"success": True}

        def press_key(self, key: str) -> dict[str, object]:
            self.keys.append(key)
            return {"success": True}

    class _NoUi:
        is_available = False

    inp = _FakeInput()
    mc = MessagingController(
        window_controller=_FakeWin(),
        input_controller=inp,
        ui_automation=_NoUi(),
    )
    prep = mc.prepare_message("Gane", "Hi", app_name="whatsapp", repeat_count=3)
    assert prep["success"] is True
    assert prep["needs_confirmation"] is True
    assert prep["repeat_count"] == 3
    assert "(3 times)" in prep["message"]
    assert inp.typed == ["Gane"]  # ONLY search input, zero message sent before confirmation!

    sent = mc.execute_confirmed_send()
    assert sent["success"] is True
    assert sent["sent_count"] == 3
    assert "3 times" in sent["message"]
    assert inp.typed[1:] == ["Hi", "Hi", "Hi"]
    assert inp.keys == ["enter", "enter", "enter"]

    # Clamp excessive repeat counts to safety limit of 50
    clamped = mc.prepare_message("Gane", "Hi", app_name="whatsapp", repeat_count=999)
    assert clamped["repeat_count"] == 50


def test_barge_in_does_not_drop_next_voice_turn_reply() -> None:
    import asyncio
    from types import SimpleNamespace

    from app.config.settings import Settings
    from app.jarvis.orchestrator import JarvisOrchestrator
    from app.jarvis.sessions import InMemorySessionStore

    emitted: list[dict[str, object]] = []

    async def fake_send(env: dict[str, object]) -> None:
        emitted.append(env)

    class _FakeAgent:
        def __init__(self) -> None:
            self.current_generation = 5
            self.state = SimpleNamespace(pending_confirmation=None)

        def cancel_current_task(self) -> None:
            self.current_generation += 1

        async def run(self, text: str, generation: int | None = None, **kwargs: object):
            yield {
                "agent_event_type": "response",
                "text": "I couldn't find a chat matching 'gain' in WhatsApp.",
                "generation": generation,
                "verified": False,
            }
            yield {
                "agent_event_type": "task_completed",
                "generation": generation,
                "verified": False,
            }

    async def run_test() -> None:
        store = InMemorySessionStore()
        session = store.get_or_create("barge-in-gen-test")
        session.mode = "computer"
        session.computer_agent = _FakeAgent()
        orch = JarvisOrchestrator(Settings(jarvis_assistant_llm_enabled=False), session_store=store)
        await orch.handle_message(
            session, {"type": "voice_barge_in", "generation": 5}, send=fake_send
        )
        await orch.handle_message(
            session, {"type": "voice_turn", "text": "Hi", "generation": 2}, send=fake_send
        )
        if orch._current_task is not None:
            await asyncio.wait_for(orch._current_task, timeout=5.0)

    asyncio.run(run_test())
    msgs = [e for e in emitted if e.get("type") == "assistant_message"]
    assert msgs, f"next turn reply was dropped! emitted={[e.get('type') for e in emitted]}"
    assert msgs[-1]["data"]["generation"] > 5


def test_minimize_folder_strips_folder_suffix_and_close_youtube_targets_tab() -> None:
    from app.computer.agent import LLMComputerAgent

    agent = LLMComputerAgent()
    d_min = agent._system0_deterministic_decision("Minimize the desktop folder.")
    assert d_min is not None
    assert d_min["tool"] == "snap_window"
    assert d_min["arguments"] == {"window": "desktop", "position": "minimize"}

    d_max = agent._system0_deterministic_decision("maximize music folder")
    assert d_max is not None
    assert d_max["arguments"] == {"window": "music", "position": "maximize"}

    d_close_yt = agent._system0_deterministic_decision("close youtube")
    assert d_close_yt is not None
    assert d_close_yt["tool"] == "browser_close_tab"
    assert d_close_yt["arguments"] == {"identifier": "youtube"}

    d_close_yt2 = agent._system0_deterministic_decision("close the youtube tab")
    assert d_close_yt2 is not None
    assert d_close_yt2["tool"] == "browser_close_tab"
    assert d_close_yt2["arguments"] == {"identifier": "youtube"}


def test_open_file_remembers_previous_folder_context(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from app.computer.agent import LLMComputerAgent

    fake_home = tmp_path / "home"
    music_dir = fake_home / "Music"
    desktop_dir = fake_home / "Desktop"
    music_dir.mkdir(parents=True)
    desktop_dir.mkdir(parents=True)
    resume_music = music_dir / "Final Resume.pdf"
    resume_music.write_bytes(b"%PDF-1.4 music")
    resume_desktop = desktop_dir / "Final Resume.pdf"
    resume_desktop.write_bytes(b"%PDF-1.4 desktop")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    agent = LLMComputerAgent()
    # Explicit folder request
    d_exp = agent._system0_deterministic_decision("Open final resume in music folder.")
    assert d_exp is not None
    assert d_exp["tool"] == "open_file"
    assert Path(d_exp["arguments"]["path"]) == resume_music.resolve()

    # Remembered previous folder context ("Music" opened earlier -> picks Music over Desktop!)
    agent.typed_context.last_opened_folder = "Music"
    d_ctx = agent._system0_deterministic_decision("Open final resume.")
    assert d_ctx is not None
    assert d_ctx["tool"] == "open_file"
    assert Path(d_ctx["arguments"]["path"]) == resume_music.resolve()

    # Must truthfully report when an explicit folder lacks the requested file
    d_miss = agent._system0_deterministic_decision("Open nonexistent doc in music folder.")
    assert d_miss is not None
    assert d_miss["decision"] == "complete"
    assert "couldn't find" in d_miss["response"].lower()

    # Must never hijack normal app/site commands
    d_yt = agent._system0_deterministic_decision("Open YouTube.")
    assert d_yt is not None and d_yt["tool"] == "browser_navigate"


def test_youtube_compound_search_and_open_video_does_not_swallow_clause() -> None:
    from app.computer.agent import ActionRecord, LLMComputerAgent

    agent = LLMComputerAgent()
    goal = "open youtube and search for llm evals and open a video on that"

    # Step 1: YouTube not open yet -> navigate to YouTube
    d1 = agent._system0_deterministic_decision(goal, turn_actions=[])
    assert d1 is not None and d1["tool"] == "browser_navigate"

    # Step 2: YouTube open -> search ONLY "llm evals" (must NOT include "and open a video on that"!)
    t1 = [
        ActionRecord(
            step_id="s1",
            tool="browser_navigate",
            arguments={"url": "https://www.youtube.com"},
            result={"success": True},
            observation={},
            verified=True,
        )
    ]
    d2 = agent._system0_deterministic_decision(goal, turn_actions=t1)
    assert d2 is not None and d2["tool"] == "browser_search"
    assert d2["arguments"] == {"query": "llm evals", "site": "youtube"}

    # Step 3: Search done -> must open a real video (NOT stop early and claim complete!)
    t2 = t1 + [
        ActionRecord(
            step_id="s2",
            tool="browser_search",
            arguments={"query": "llm evals", "site": "youtube"},
            result={"success": True},
            observation={},
            verified=True,
        )
    ]
    d3 = agent._system0_deterministic_decision(goal, turn_actions=t2)
    assert d3 is not None and d3["tool"] == "open_youtube_video"
    assert d3["arguments"] == {"query": "llm evals"}
    assert agent._check_turn_completion(t2, user_goal=goal) is None

    # Step 4a: Video opened -> truthfully report exact video title
    t3_ok = t2 + [
        ActionRecord(
            step_id="s3",
            tool="open_youtube_video",
            arguments={"query": "llm evals"},
            result={"success": True, "title": "LLM Evals Explained"},
            observation={},
            verified=True,
        )
    ]
    d4_ok = agent._system0_deterministic_decision(goal, turn_actions=t3_ok)
    assert d4_ok is not None and d4_ok["decision"] == "complete"
    assert "LLM Evals Explained" in d4_ok["response"]

    # Step 4b: Video open failed -> truthfully admit it failed (zero false success!)
    t3_fail = t2 + [
        ActionRecord(
            step_id="s3",
            tool="open_youtube_video",
            arguments={"query": "llm evals"},
            result={"success": False},
            observation={},
            verified=False,
        )
    ]
    d4_fail = agent._system0_deterministic_decision(goal, turn_actions=t3_fail)
    assert d4_fail is not None and d4_fail["decision"] == "complete"
    assert "couldn't" in d4_fail["response"].lower()


def test_gemini_client_sends_key_in_header_not_url() -> None:
    import asyncio

    import httpx

    from app.config.settings import Settings
    from app.llm.gemini import GeminiClient

    seen: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["header"] = req.headers.get("x-goog-api-key", "")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]},
        )

    client = GeminiClient(
        Settings(gemini_api_key="test-secret-gem-key", gemini_model="gemini-3.1-flash-lite"),
        transport=httpx.MockTransport(handler),
    )
    out = asyncio.run(client.generate(system_prompt="s", user_prompt="u"))
    assert out == "OK"
    assert "test-secret-gem-key" not in seen["url"]
    assert "key=" not in seen["url"]
    assert seen["header"] == "test-secret-gem-key"


def test_gemini_computer_use_preserves_multilingual_chat_reply() -> None:
    import asyncio

    import httpx

    from app.config.settings import Settings
    from app.llm.gemini_computer_use import GeminiComputerUseProvider

    def handler(req: httpx.Request) -> httpx.Response:
        assert "key=" not in str(req.url)
        assert req.headers.get("x-goog-api-key") == "test-key"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Nenu ikkade unnanu, cheppu em cheyyali!"}
                            ]
                        }
                    }
                ]
            },
        )

    prov = GeminiComputerUseProvider(
        Settings(gemini_api_key="test-key", gemini_model="gemini-3.1-flash-lite"),
        transport=httpx.MockTransport(handler),
    )
    res = asyncio.run(
        prov.decide_action(
            goal="Em chestunnav ra",
            observation={},
            context_payload={},
            tools=[],
        )
    )
    assert res["decision"] == "complete"
    assert "ikkade unnanu" in res["response"]


def test_compound_folder_and_file_intents_and_correction_prefix(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from app.computer.agent import ActionRecord, LLMComputerAgent

    fake_home = tmp_path / "home"
    (fake_home / "Desktop").mkdir(parents=True)
    music_dir = fake_home / "Music"
    music_dir.mkdir(parents=True)
    resume = music_dir / "Final Resume.pdf"
    resume.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    agent = LLMComputerAgent()

    # Exact screenshot prompt #1
    g1 = "open desktop and open music folder and open final resume in it"
    d1 = agent._system0_deterministic_decision(g1, turn_actions=[])
    assert d1 is not None and d1["tool"] == "open_folder" and d1["arguments"] == {"path": "Desktop"}

    a1 = [
        ActionRecord(
            step_id="s1",
            tool="open_folder",
            arguments={"path": "Desktop"},
            result={"success": True},
            observation={},
            verified=True,
        )
    ]
    assert agent._check_turn_completion(a1, user_goal=g1) is None
    d2 = agent._system0_deterministic_decision(g1, turn_actions=a1)
    assert d2 is not None and d2["tool"] == "open_folder" and d2["arguments"] == {"path": "Music"}

    a2 = a1 + [
        ActionRecord(
            step_id="s2",
            tool="open_folder",
            arguments={"path": "Music"},
            result={"success": True},
            observation={},
            verified=True,
        )
    ]
    assert agent._check_turn_completion(a2, user_goal=g1) is None
    d3 = agent._system0_deterministic_decision(g1, turn_actions=a2)
    assert d3 is not None and d3["tool"] == "open_file"
    assert Path(d3["arguments"]["path"]) == resume

    a3 = a2 + [
        ActionRecord(
            step_id="s3",
            tool="open_file",
            arguments={"path": str(resume)},
            result={"success": True},
            observation={},
            verified=True,
        )
    ]
    d4 = agent._system0_deterministic_decision(g1, turn_actions=a3)
    assert d4 is not None and d4["decision"] == "complete"
    assert "Desktop" in d4["response"] and "Music" in d4["response"]
    assert "Final Resume.pdf" in d4["response"]

    # Exact screenshot prompt #2 (correction prefix "i told to ...")
    g2 = "i told to open music folder and open final resume in it"
    c1 = agent._system0_deterministic_decision(g2, turn_actions=[])
    assert c1 is not None and c1["tool"] == "open_folder" and c1["arguments"] == {"path": "Music"}

    ca1 = [
        ActionRecord(
            step_id="s1",
            tool="open_folder",
            arguments={"path": "Music"},
            result={"success": True},
            observation={},
            verified=True,
        )
    ]
    c2 = agent._system0_deterministic_decision(g2, turn_actions=ca1)
    assert c2 is not None and c2["tool"] == "open_file"
    assert Path(c2["arguments"]["path"]) == resume


def test_reveal_in_explorer_and_pruned_recursive_search(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from app.computer.agent import LLMComputerAgent
    from app.desktop.filesystem_controller import FileSystemController

    fake_home = tmp_path / "home"
    videos_dir = fake_home / "Videos"
    videos_dir.mkdir(parents=True)
    guide = videos_dir / "interview_guide.html"
    guide.write_text("<h1>Guide</h1>", encoding="utf-8")

    # Noise dir that must be pruned by search_files(recursive=True)
    nm = fake_home / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "interview_guide.html").write_text("skip me", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    agent = LLMComputerAgent()
    # "open ..." OPENS the file directly; "show/reveal ..." HIGHLIGHTS it in File Explorer!
    for prompt in (
        "open interview_guide.html in file explorer",
        "open interview_guide file in explorer",
        "open interview_guide.html in explorer",
    ):
        d = agent._system0_deterministic_decision(prompt)
        assert d is not None, f"failed to match: {prompt}"
        assert d["tool"] == "open_file"
        assert Path(d["arguments"]["path"]) == guide.resolve()

    for reveal_prompt in (
        "show interview_guide.html in file explorer",
        "reveal interview_guide in explorer",
    ):
        d_rev = agent._system0_deterministic_decision(reveal_prompt)
        assert d_rev is not None, f"failed to match: {reveal_prompt}"
        assert d_rev["tool"] == "reveal_in_explorer"
        assert Path(d_rev["arguments"]["path"]) == guide.resolve()

    # Exact screenshot regression: "open it" MUST NEVER match digitally-signed.jpeg!
    sig = videos_dir / "digitally-signed.jpeg"
    sig.write_bytes(b"fake-jpeg")
    from app.desktop.system_file_search import score_filename, search_best_files

    assert score_filename("it", sig) == 0
    assert score_filename("that", sig) == 0
    best_it, _ = search_best_files("it", preferred_dirs=[videos_dir], home=fake_home)
    assert best_it is None

    # After revealing interview_guide.html, "open it" opens THAT exact file!
    agent.typed_context.last_opened_file = str(guide)
    d_it = agent._system0_deterministic_decision("open it")
    assert d_it is not None
    assert d_it["tool"] == "open_file"
    assert Path(d_it["arguments"]["path"]) == guide

    # Whole-home pruned search finds nested files outside top-level folders!
    nested = fake_home / "Downloads" / "Project_Files" / "deep_notes.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("notes", encoding="utf-8")
    d_nested = agent._system0_deterministic_decision("open deep_notes")
    assert d_nested is not None
    assert d_nested["tool"] == "open_file"
    assert Path(d_nested["arguments"]["path"]) == nested.resolve()

    fc = FileSystemController()
    res = fc.search_files(directory=str(fake_home), query="interview_guide", recursive=True)
    assert res["success"] is True
    paths = [Path(m["path"]) for m in res["matches"]]
    assert guide.resolve() in paths
    assert (nm / "interview_guide.html").resolve() not in paths
