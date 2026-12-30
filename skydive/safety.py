"""Defense-in-depth safety policy, loop detection, and audit logging."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from skydive.config import SafetyConfig
from skydive.perception import ScreenState, UIElement


RiskLevel = Literal["low", "medium", "high", "blocked"]


@dataclass(slots=True)
class SafetyDecision:
    allowed: bool
    needs_confirmation: bool
    risk: RiskLevel
    reason: str


# Catastrophic shell patterns that are unconditionally blocked
_BLOCKED_SHELL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME|\*)(?:\s|$)"), "Destructive recursive delete on root/home"),
    (re.compile(r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(/|~|\$HOME|\*)(?:\s|$)"), "Destructive recursive delete on root/home"),
    (re.compile(r"\bmkfs\b|\bdiskutil\s+erase"), "Disk erase/format command"),
    (re.compile(r"\bdd\s+if="), "Raw disk write (dd)"),
    (re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;"), "Fork bomb"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"), "System shutdown/reboot"),
]

# High-risk shell patterns requiring explicit confirmation
_HIGH_RISK_SHELL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsudo\b"), "Privileged sudo command"),
    (re.compile(r"\brm\s+"), "File deletion command"),
    (re.compile(r"\b(chmod|chown)\b"), "Permission/ownership change"),
    (re.compile(r"\b(kill|killall|pkill)\b"), "Process termination"),
    (re.compile(r"\b(curl|wget)\b.*\|\s*(sh|bash|zsh)"), "Remote script pipe to shell"),
    (re.compile(r"\bgit\s+(push|reset\s+--hard|clean\s+-f)"), "Destructive or remote git operation"),
    (re.compile(r"(~/\.ssh|/\.ssh/|\.env\b|id_rsa|id_ed25519|keychain|credentials)"), "Access to sensitive credentials/keys"),
    (re.compile(r"\b(osascript|security)\b"), "macOS AppleScript or Keychain utility"),
]

# Sensitive UI button / element labels (EN + ZH)
_SENSITIVE_UI_KEYWORDS: tuple[str, ...] = (
    "delete",
    "remove",
    "erase",
    "format",
    "destroy",
    "uninstall",
    "send",
    "submit",
    "pay",
    "purchase",
    "checkout",
    "buy now",
    "confirm order",
    "place order",
    "transfer",
    "wire",
    "sign out",
    "log out",
    "quit",
    "reset",
    "revoke",
    "删除",
    "清空",
    "移除",
    "卸载",
    "格式化",
    "发送",
    "提交",
    "支付",
    "付款",
    "转账",
    "确认下单",
    "立即购买",
    "退出登录",
    "注销",
)

# Dangerous hotkeys
_DANGEROUS_HOTKEYS: set[str] = {
    "cmd+q",
    "command+q",
    "cmd+option+esc",
    "cmd+option+escape",
    "cmd+shift+delete",
    "cmd+shift+backspace",
}

_READ_ONLY_TOOLS: set[str] = {"wait", "done", "ask_user"}


class SafetyGate:
    """Evaluates every planned action before execution."""

    def __init__(self, config: SafetyConfig) -> None:
        self.config = config

    def evaluate(
        self,
        tool_name: str,
        args: dict[str, Any],
        screen: ScreenState | None = None,
    ) -> SafetyDecision:
        if tool_name in _READ_ONLY_TOOLS:
            return SafetyDecision(allowed=True, needs_confirmation=False, risk="low", reason="Read-only/control action")

        # 1. Check cursor failsafe corner from latest screen state
        if screen is not None and self.config.failsafe_corner_px > 0:
            cx, cy = screen.cursor
            if 0 <= cx <= self.config.failsafe_corner_px and 0 <= cy <= self.config.failsafe_corner_px:
                return SafetyDecision(
                    allowed=False,
                    needs_confirmation=False,
                    risk="blocked",
                    reason=f"Emergency failsafe corner active (cursor at {cx},{cy})",
                )

        # 2. Shell command inspection
        if tool_name == "run_shell":
            cmd = str(args.get("command", "")).strip()
            for pattern, reason in _BLOCKED_SHELL_PATTERNS:
                if pattern.search(cmd):
                    return SafetyDecision(allowed=False, needs_confirmation=False, risk="blocked", reason=f"Blocked shell command: {reason}")
            for pattern, reason in _HIGH_RISK_SHELL_PATTERNS:
                if pattern.search(cmd):
                    return SafetyDecision(
                        allowed=True,
                        needs_confirmation=(self.config.mode in ("strict", "confirm")),
                        risk="high",
                        reason=f"High-risk shell command: {reason}",
                    )
            return SafetyDecision(
                allowed=True,
                needs_confirmation=(self.config.mode == "strict"),
                risk="medium",
                reason="Shell command execution",
            )

        # 3. Password field protection (hard-block typing or clicking password fields if enabled)
        target_elem: UIElement | None = None
        if screen is not None:
            if "element_id" in args and args["element_id"] is not None:
                try:
                    target_elem = screen.get_element(int(args["element_id"]))
                except (TypeError, ValueError):
                    target_elem = None
            elif tool_name == "type_text":
                # Check if currently focused element is a password field
                for elem in screen.elements:
                    if elem.focused:
                        target_elem = elem
                        break

        if self.config.block_password_fields and target_elem is not None and target_elem.is_password:
            return SafetyDecision(
                allowed=False,
                needs_confirmation=False,
                risk="blocked",
                reason=f"Hard-blocked interaction with password field [P{target_elem.id}]",
            )

        # 4. Sensitive app guard
        if screen is not None and screen.frontmost_app:
            app_lower = screen.frontmost_app.lower()
            for sensitive in self.config.sensitive_apps:
                if sensitive.lower() in app_lower:
                    return SafetyDecision(
                        allowed=True,
                        needs_confirmation=(self.config.mode in ("strict", "confirm")),
                        risk="high",
                        reason=f"Action inside sensitive app '{screen.frontmost_app}'",
                    )

        # 5. Sensitive UI element label check
        if target_elem is not None:
            haystack = f"{target_elem.label} {target_elem.title} {target_elem.value}".lower()
            for kw in _SENSITIVE_UI_KEYWORDS:
                if kw in haystack:
                    return SafetyDecision(
                        allowed=True,
                        needs_confirmation=(self.config.mode in ("strict", "confirm")),
                        risk="high",
                        reason=f"Sensitive UI element [{target_elem.id}] matches '{kw}'",
                    )

        # 6. Dangerous hotkey check
        if tool_name == "hotkey":
            combo = str(args.get("combo", "")).lower().replace(" ", "")
            if combo in _DANGEROUS_HOTKEYS:
                return SafetyDecision(
                    allowed=True,
                    needs_confirmation=(self.config.mode in ("strict", "confirm")),
                    risk="high",
                    reason=f"High-risk hotkey '{combo}'",
                )

        # 7. Default policy by safety mode
        if self.config.mode == "strict":
            return SafetyDecision(
                allowed=True,
                needs_confirmation=True,
                risk="medium",
                reason="Strict mode confirms every action",
            )

        return SafetyDecision(allowed=True, needs_confirmation=False, risk="low", reason="Standard action")


class LoopGuard:
    """Detects stuck action loops and consecutive failures."""

    def __init__(self, max_same: int = 3, max_errors: int = 3) -> None:
        self.max_same = max_same
        self.max_errors = max_errors
        self._last_signature: str | None = None
        self._same_count = 0
        self._error_count = 0

    def record_action(self, tool_name: str, args: dict[str, Any], ok: bool) -> str | None:
        """Returns a warning reason if a loop or error threshold is exceeded."""
        sig = f"{tool_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        if sig == self._last_signature:
            self._same_count += 1
        else:
            self._last_signature = sig
            self._same_count = 1

        if ok:
            self._error_count = 0
        else:
            self._error_count += 1

        if self._same_count >= self.max_same:
            return f"Loop detected: repeated identical action {self._same_count} times ({tool_name})"
        if self._error_count >= self.max_errors:
            return f"Error limit reached: {self._error_count} consecutive failures"
        return None

    def reset(self) -> None:
        self._last_signature = None
        self._same_count = 0
        self._error_count = 0


class AuditLogger:
    """Append-only JSONL audit log for every observation, decision, action, and interrupt."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **payload: Any) -> None:
        record = {
            "ts": round(time.time(), 3),
            "event": event,
            **payload,
        }
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
