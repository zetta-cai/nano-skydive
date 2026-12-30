"""Sliding vision window context manager optimized for vLLM Prefix Caching."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

from skydive.llm import LLMResponse
from skydive.perception import ScreenState

if TYPE_CHECKING:
    from skydive.llm import VLLMClient


SYSTEM_PROMPT = """You are Local Codex Skydive, a fast, precise, and safety-conscious macOS Computer-Use Agent.

Operating Rules:
1. You see the current macOS screen with Set-of-Mark (SoM) numbered tags `[1]`, `[2]`, ... overlaid on interactive Accessibility elements.
2. Prefer `click(element_id=..., label=...)` using the exact SoM ID and label from the list for 100% accuracy. Fall back to normalized `x, y` (0..1000) only for untagged canvas/web elements.
3. Hybrid GUI + CLI:
   - To launch or switch to any macOS app, ALWAYS use `focus_app(app_name=...)` or `run_shell("open -a ...")` directly—NEVER waste steps opening Spotlight.
   - If a local shell command (`run_shell`) or keyboard input (`type_text` / `hotkey`) can accomplish a step faster than clicking buttons one by one, prefer it.
4. Action Batching: For deterministic sequences on the SAME screen (e.g. clicking multiple visible SoM calculator buttons `[18]`, `[11]`, `[12]`, `[19]`, `[9]`, `[24]` in order), you MAY emit multiple tool calls in a single turn to execute them rapidly without extra round trips. Otherwise emit one tool call and observe the new screen.
5. Safety:
   - Never attempt to read or type into `[PASSWORD-PROTECTED]` (`[P#]`) fields. Use `ask_user` if authentication or credentials are required.
   - Never perform irreversible destructive actions, send external messages/emails, or complete purchases without explicit user instruction.
6. Mid-flight Steering: If a `[USER STEERING]` message arrives, immediately prioritize the user's new direction and abandon obsolete plans.
7. When the goal is fully achieved, FIRST visually verify the latest screenshot (e.g. exact numbers, text, or window state) matches the user's goal—never trust prior assumptions or mental math over what is actually on screen. If there is any mismatch, correct it; only call `done(summary=...)` once visually confirmed. If blocked or needing login/clarification, call `ask_user(question=...)`.
"""


@dataclass
class ObservationTurn:
    frame_index: int
    app_name: str
    window_title: str
    elements_text: str
    image_b64: str
    goal_header: str | None = None
    steering_notes: list[str] = field(default_factory=list)
    assistant_content: str = ""
    tool_calls_payload: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, str]] = field(default_factory=list)


class ContextManager:
    """Maintains multi-turn conversation history with sliding vision window and /compact compression."""

    def __init__(self, goal: str = "", vision_window_size: int = 4) -> None:
        self.goal = goal
        self.vision_window_size = max(1, vision_window_size)
        self.turns: list[ObservationTurn] = []
        self.compacted_summary: str = ""
        self._pending_goal_header: str | None = goal or None

    def start_new_goal(self, goal: str) -> None:
        """Start a follow-up goal within the same multi-turn session."""
        self.goal = goal
        self._pending_goal_header = goal

    def reset(self) -> None:
        """Clear all history to start a brand-new session (/new)."""
        self.goal = ""
        self.turns.clear()
        self.compacted_summary = ""
        self._pending_goal_header = None

    def estimate_text_chars(self) -> int:
        total = len(SYSTEM_PROMPT) + len(self.compacted_summary)
        for t in self.turns:
            total += len(t.elements_text) + len(t.assistant_content)
            total += sum(len(tr.get("content", "")) for tr in t.tool_results)
        return total

    def add_observation(
        self,
        screen: ScreenState,
        steering_notes: list[str] | None = None,
    ) -> ObservationTurn:
        turn = ObservationTurn(
            frame_index=screen.frame_index,
            app_name=screen.frontmost_app,
            window_title=screen.window_title,
            elements_text=screen.format_elements_prompt(),
            image_b64=screen.som_jpeg_b64,
            goal_header=self._pending_goal_header,
            steering_notes=list(steering_notes or []),
        )
        self._pending_goal_header = None
        self.turns.append(turn)
        return turn

    async def compact(self, llm_client: "VLLMClient", keep_recent: int = 4) -> str:
        """Compress older turns into a concise semantic checkpoint via the LLM."""
        if len(self.turns) <= keep_recent:
            return "Nothing to compact (turn count within recent window)."

        older = self.turns[:-keep_recent]
        lines: list[str] = []
        if self.compacted_summary:
            lines.append(f"Previous summary:\n{self.compacted_summary}")
        for t in older:
            if t.goal_header:
                lines.append(f"User Goal: {t.goal_header}")
            if t.steering_notes:
                lines.append("User Steering: " + " | ".join(t.steering_notes))
            actions = [
                f"{tr.get('name')} -> {tr.get('content', '')[:120]}"
                for tr in t.tool_results
            ]
            lines.append(
                f"Frame #{t.frame_index} ({t.app_name}): "
                + ("; ".join(actions) if actions else (t.assistant_content[:120] or "observed"))
            )

        transcript = "\n".join(lines)[-12000:]
        prompt_msgs = [
            {
                "role": "system",
                "content": (
                    "Summarize this macOS Computer-Use agent history into a concise, factual state checkpoint "
                    "(bullet points: completed goals, key facts/numbers found, currently open apps/windows, "
                    "and user preferences). Max 250 words."
                ),
            },
            {"role": "user", "content": transcript},
        ]
        # Temporarily force fast non-thinking summary
        orig_fast = llm_client.config.fast_mode
        llm_client.config.fast_mode = True
        try:
            resp = await llm_client.stream_chat(messages=prompt_msgs, tools=[])
        finally:
            llm_client.config.fast_mode = orig_fast

        summary = (resp.content or "").strip() or transcript[:1000]
        self.compacted_summary = summary
        self.turns = self.turns[-keep_recent:]
        return summary

    def record_assistant_response(self, turn: ObservationTurn, response: LLMResponse) -> None:
        turn.assistant_content = response.content
        turn.tool_calls_payload = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": tc.arguments_raw,
                },
            }
            for tc in response.tool_calls
        ]

    def record_tool_result(self, turn: ObservationTurn, tool_call_id: str, name: str, output: str) -> None:
        turn.tool_results.append(
            {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "name": name,
                "content": output,
            }
        )

    def build_messages(self) -> list[dict[str, Any]]:
        """Build OpenAI messages list keeping full images only for the latest N turns."""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
        ]
        if self.compacted_summary:
            messages.append(
                {
                    "role": "user",
                    "content": f"[Compacted Session History]\n{self.compacted_summary}",
                }
            )
        if not self.turns and self.goal:
            messages.append({"role": "user", "content": f"Goal: {self.goal}"})

        total = len(self.turns)
        keep_from = max(0, total - self.vision_window_size)

        for idx, turn in enumerate(self.turns):
            keep_image = idx >= keep_from
            prefix_parts: list[str] = []
            if turn.goal_header:
                prefix_parts.append(f"Goal: {turn.goal_header}")
            if turn.steering_notes:
                prefix_parts.append(
                    "\n".join(f"[USER STEERING]: {note}" for note in turn.steering_notes)
                )
            prefix_block = ("\n\n".join(prefix_parts) + "\n\n") if prefix_parts else ""

            if keep_image:
                user_content: Any = [
                    {
                        "type": "text",
                        "text": f"{prefix_block}Frame #{turn.frame_index}\n{turn.elements_text}",
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{turn.image_b64}",
                        },
                    },
                ]
            else:
                # Fold older image into a compact text summary to protect 256K budget & prefix cache
                win_part = f" | Window: {turn.window_title}" if turn.window_title else ""
                user_content = (
                    f"{prefix_block}[Frame #{turn.frame_index} image folded] "
                    f"Active App: {turn.app_name or 'Unknown'}{win_part}"
                )

            messages.append({"role": "user", "content": user_content})

            if turn.assistant_content or turn.tool_calls_payload:
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": turn.assistant_content or None,
                }
                if turn.tool_calls_payload:
                    assistant_msg["tool_calls"] = turn.tool_calls_payload
                messages.append(assistant_msg)

            for tr in turn.tool_results:
                messages.append(tr)

        return messages
