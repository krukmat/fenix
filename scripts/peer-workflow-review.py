#!/usr/bin/env python3
"""peer-workflow-review.py — Phase F provider-aware peer workflow review gate.

Single local interface used by the portable agent workflow to request an
independent peer review of a task, in one of two modes:

  * task-readiness   — before presenting a task card (reviews task + plan + card)
  * post-code-review — before closing a development task (reviews the diff)

Reviewer resolution follows the Phase F contract
(docs/playbooks/AGENT_WORKFLOW_GUIDE.md#peer-review):

    every caller kind -> local-gemma (local model via Ollama)

Operator decision (2026-12-05): peer review always runs on local models.
Codex and Claude are never used as reviewers.

The gate FAILS CLOSED: it exits 0 only for a `pass` verdict. Any other verdict,
an invalid/unparseable verdict, an unavailable/unauthenticated peer CLI, or a
timeout writes a `blocked`/`needs_changes` artifact and exits nonzero. The caller
must revise the work or obtain an explicit user waiver rather than self-review.

This script never mutates repository state: reviewer adapters run in read-only /
non-mutating mode and reviewer-generated patches are never applied.

Policy reference: docs/policies/HITL_AUTONOMY_POLICY.md (peer review does not
replace RRI/HITL human approval).

Run: python3 scripts/peer-workflow-review.py task-readiness --caller-kind ...
     python3 scripts/peer-workflow-review.py post-code-review --caller-kind ...
"""

from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gemma_local
import workflow_shadow

VALID_CALLER_KINDS = {
    "claude-code",
    "codex",
    "local-provider",
    "remote-provider",
    "unknown",
}

VALID_STATUSES = {"pass", "needs_changes", "out_of_scope", "blocked"}

DEFAULT_OUT_DIR = os.environ.get(
    "FENIX_PEER_REVIEW_DIR", "logs/peer-workflow-review"
)
DEFAULT_TIMEOUT = int(os.environ.get("FENIX_PEER_REVIEW_TIMEOUT", "180"))
LOCAL_FALLBACK_REVIEWER = "local-gemma"
ADVISORY_LOCAL_REVIEWER = "local-qwen"
DEFAULT_CLAUDE_REVIEW_MODEL = "claude-sonnet-4-6"
DEFAULT_CRITICAL_REVIEW_MODEL = os.environ.get(
    "FENIX_REVIEW_CRITICAL_MODEL", "qwen3.6:35b-a3b"
)
REVIEWER_ENV_VARS = {
    "claude": ("FENIX_CLAUDE_BIN", "CLAUDE_BIN"),
    "codex": ("FENIX_CODEX_BIN", "CODEX_BIN"),
}

REVIEW_INSTRUCTIONS = (
    "You review work on a personal prototype. It has no customers and no "
    "commercial goals, so judge it as a hobby project, not a product. "
    "Do not change any files.\n"
    "Check that the work is clear, consistent and does what the task says. "
    "Write every finding as one short, plain sentence: what is wrong and the "
    "smallest fix. Avoid jargon.\n"
    "Reply with ONE JSON object and nothing else:\n"
    '  {"status": "pass|needs_changes|out_of_scope|blocked", '
    '"summary": "<one plain sentence>", "findings": ["<finding>", ...]}\n'
    "Statuses: \"pass\" = ready as it is. \"needs_changes\" = something must "
    "be fixed first. \"out_of_scope\" = the work goes beyond the task. "
    "\"blocked\" = you could not review it."
)

TASK_READINESS_CRITICALITY_INSTRUCTIONS = (
    "The task has a `criticality` label (critical or standard) and a reason "
    "for it. Say whether you agree. If you disagree, add a finding that says "
    "why. Do not change the label yourself."
)


# --------------------------------------------------------------------------- #
# Errors — all map to a fail-closed blocked/needs_changes verdict.
# --------------------------------------------------------------------------- #
class ReviewerError(Exception):
    """Base class for reviewer failures. `reason` is stamped on the artifact."""

    reason = "reviewer_error"


class ReviewerUnavailable(ReviewerError):
    reason = "reviewer_unavailable"


class ReviewerTimeout(ReviewerError):
    reason = "reviewer_timeout"


class InvalidVerdict(ReviewerError):
    reason = "invalid_verdict"


# --------------------------------------------------------------------------- #
# Caller / reviewer resolution
# --------------------------------------------------------------------------- #
def normalize_caller_kind(kind, provider=None):
    # type: (Optional[str], Optional[str]) -> str
    """Return a canonical caller kind from a raw kind + optional provider."""
    if kind:
        low = kind.strip().lower()
        if low in VALID_CALLER_KINDS:
            return low
    if provider:
        prov = provider.strip().lower()
        if prov in ("claude-code", "codex"):
            return prov
    return "unknown"


def resolve_reviewer(kind):
    # type: (str) -> str
    """Resolve the independent reviewer for a caller kind (Phase F contract)."""
    # Operator decision (2026-12-05): reviews always run on local models.
    # Codex and Claude are never selected as reviewers.
    return LOCAL_FALLBACK_REVIEWER


def resolve_fallback_reviewer():
    # type: () -> str
    return LOCAL_FALLBACK_REVIEWER


def _env_first(*keys, default=None):
    # type: (*str, Optional[str]) -> Optional[str]
    for key in keys:
        value = os.environ.get(key)
        if value not in (None, ""):
            return value
    return default


def _is_executable(path):
    # type: (str) -> bool
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _resolve_explicit_executable(value):
    # type: (str) -> Optional[str]
    if not value:
        return None
    expanded = os.path.expanduser(value)
    has_sep = os.path.sep in expanded or (
        os.path.altsep is not None and os.path.altsep in expanded
    )
    if has_sep:
        candidate = os.path.abspath(expanded)
        return candidate if _is_executable(candidate) else None
    found = shutil.which(expanded)
    if found:
        return found
    return expanded if _is_executable(expanded) else None


def known_reviewer_location_patterns(reviewer):
    # type: (str) -> List[str]
    home = os.path.expanduser("~")
    if reviewer == "codex":
        return [
            os.path.join(
                home,
                ".vscode",
                "extensions",
                "openai.chatgpt-*",
                "bin",
                "*",
                "codex",
            ),
            os.path.join(
                home,
                ".vscode-insiders",
                "extensions",
                "openai.chatgpt-*",
                "bin",
                "*",
                "codex",
            ),
            os.path.join(
                home,
                ".cursor",
                "extensions",
                "openai.chatgpt-*",
                "bin",
                "*",
                "codex",
            ),
            os.path.join(home, ".local", "bin", "codex"),
            "/opt/homebrew/bin/codex",
            "/usr/local/bin/codex",
        ]
    if reviewer == "claude":
        return [
            "/opt/homebrew/bin/claude",
            "/usr/local/bin/claude",
            os.path.join(home, ".local", "bin", "claude"),
        ]
    raise ReviewerUnavailable("unknown reviewer: %s" % reviewer)


def resolve_reviewer_executable(reviewer):
    # type: (str) -> str
    env_keys = REVIEWER_ENV_VARS.get(reviewer)
    if env_keys is None:
        raise ReviewerUnavailable("unknown reviewer: %s" % reviewer)

    explicit = _env_first(*env_keys)
    if explicit:
        resolved = _resolve_explicit_executable(explicit)
        if resolved:
            return resolved
        raise ReviewerUnavailable(
            "reviewer CLI override is not executable for %s: %s=%s"
            % (reviewer, env_keys[0], explicit)
        )

    discovered = shutil.which(reviewer)
    if discovered:
        return discovered

    checked = ["PATH:%s" % reviewer]
    for pattern in known_reviewer_location_patterns(reviewer):
        checked.append(pattern)
        matches = sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
        for match in matches:
            if _is_executable(match):
                return match

    raise ReviewerUnavailable(
        "reviewer CLI not found for %s (checked %s)"
        % (reviewer, ", ".join(checked))
    )


# --------------------------------------------------------------------------- #
# Secret redaction
# --------------------------------------------------------------------------- #
_SECRET_KV = re.compile(
    r"(?i)("
    r"\b(?:token|api[_-]?key|apikey|key|password|passwd|secret|credential"
    r"|client[_-]?secret)\b\s*[:=]\s*)"
    r"(['\"]?)([^\s'\",]+)"
)
_SECRET_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]+")
_SECRET_PREFIX = re.compile(r"\b(sk|ghp|gho|xox[baprs]|AKIA)[A-Za-z0-9_\-]{8,}")

REDACTED = "[REDACTED]"


def redact_text(text):
    # type: (str) -> str
    """Mask token/key/password/secret/credential-like values in free text."""
    if not text:
        return text
    text = _SECRET_KV.sub(lambda m: m.group(1) + m.group(2) + REDACTED, text)
    text = _SECRET_BEARER.sub(lambda m: m.group(1) + REDACTED, text)
    text = _SECRET_PREFIX.sub(REDACTED, text)
    return text


def redact_packet(packet):
    # type: (dict) -> dict
    """Return a copy of the packet with every string value redacted."""
    out = {}  # type: Dict[str, object]
    for key, value in packet.items():
        if isinstance(value, str):
            out[key] = redact_text(value)
        else:
            out[key] = value
    return out


# --------------------------------------------------------------------------- #
# Packet building
# --------------------------------------------------------------------------- #
def _read_text(path):
    # type: (Optional[str]) -> str
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError as err:
        return "<<unreadable: %s (%s)>>" % (path, err)


def read_diff(base):
    # type: (Optional[str]) -> str
    """Return the working-tree diff against `base` (read-only git call).

    Uses the two-dot `git diff <base>` form, which compares `base` against the
    current working tree (committed + uncommitted changes). The three-dot
    `<base>...HEAD` form was intentionally dropped: it compares commits only and
    returns an empty diff in the common pre-commit closure flow, which would let
    the reviewer `pass` code it never saw.
    """
    if not base:
        return ""
    try:
        result = subprocess.run(
            ["git", "diff", "--no-color", base],
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout


def build_packet(args, caller_kind, reviewer):
    # type: (argparse.Namespace, str, str) -> dict
    """Assemble the review packet for the requested mode (pre-redaction)."""
    packet = {
        "mode": args.mode,
        "caller_kind": caller_kind,
        "reviewer": reviewer,
        "task": _read_text(args.task),
        "plan": _read_text(args.plan),
    }  # type: Dict[str, object]
    if args.mode == "task-readiness":
        packet["task_card"] = _read_text(getattr(args, "task_card", None))
    else:
        packet["base_ref"] = args.base or ""
        packet["criticality"] = getattr(args, "criticality", "standard")
        packet["diff"] = read_diff(args.base)
        packet["verification_log"] = _read_text(
            getattr(args, "verification_log", None)
        )
    return packet


def build_prompt(mode, packet):
    # type: (str, dict) -> str
    """Render the review prompt sent to the peer adapter."""
    parts = [REVIEW_INSTRUCTIONS, "", "MODE: %s" % mode, ""]
    if mode == "task-readiness":
        parts.extend([TASK_READINESS_CRITICALITY_INSTRUCTIONS, ""])
    for section in ("task", "plan", "task_card", "verification_log", "diff"):
        if section in packet and packet[section]:
            parts.append("=== %s ===" % section.upper())
            parts.append(str(packet[section]))
            parts.append("")
    return "\n".join(parts)


LOCAL_REVIEW_MAX_SECTION_CHARS = int(
    os.environ.get("FENIX_REVIEW_LOCAL_MAX_SECTION_CHARS", "4000")
)
LOCAL_REVIEW_MAX_PROMPT_CHARS = int(
    os.environ.get("FENIX_REVIEW_LOCAL_MAX_PROMPT_CHARS", "12000")
)
LOCAL_REVIEW_SECTION_LIMITS = {
    "task": LOCAL_REVIEW_MAX_SECTION_CHARS,
    "plan": int(os.environ.get("FENIX_REVIEW_LOCAL_PLAN_MAX_CHARS", "3200")),
    "task_card": int(
        os.environ.get("FENIX_REVIEW_LOCAL_TASK_CARD_MAX_CHARS", "2200")
    ),
    "verification_log": int(
        os.environ.get("FENIX_REVIEW_LOCAL_VERIFICATION_MAX_CHARS", "1800")
    ),
    "diff": int(os.environ.get("FENIX_REVIEW_LOCAL_DIFF_MAX_CHARS", "4800")),
}
LOCAL_REVIEW_SECTION_FLOORS = {
    "task": 900,
    "plan": 700,
    "task_card": 600,
    "verification_log": 600,
    "diff": 900,
}
LOCAL_REVIEW_SECTION_ORDER = ("task", "plan", "task_card", "verification_log", "diff")
LOCAL_REVIEW_TRIM_ORDER = {
    "task-readiness": ("plan", "task_card", "task"),
    "post-code-review": ("plan", "task", "verification_log", "diff"),
}
LOCAL_REVIEW_TASK_SECTION_KEYWORDS = (
    "task card",
    "summary",
    "acceptance criteria",
    "scope",
    "risks",
    "high-level pseudocode",
    "rri",
)
LOCAL_REVIEW_PLAN_SECTION_KEYWORDS = (
    "purpose",
    "scope",
    "problem statement",
    "current analysis",
    "proposed direction",
    "recommended correction",
    "implementation plan",
    "verification plan",
    "acceptance signal",
)


def _truncate_middle(text, limit, label):
    # type: (str, int, str) -> str
    """Keep both ends of a long section with a local-review truncation marker."""
    if len(text) <= limit:
        return text
    marker = (
        "\n\n[... %s truncated for local review: %d of %d chars shown ...]\n\n"
        % (label, limit, len(text))
    )
    if limit <= len(marker) + 40:
        head_limit = max(0, limit - len(marker))
        return text[:head_limit] + marker
    head = max(20, (limit - len(marker)) // 2)
    tail = max(20, limit - len(marker) - head)
    return text[:head] + marker + text[-tail:]


def _split_frontmatter(text):
    # type: (str) -> Tuple[str, str]
    if not text.startswith("---\n"):
        return "", text
    lines = text.splitlines(True)
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "".join(lines[: idx + 1]).strip(), "".join(lines[idx + 1 :]).lstrip()
    return "", text


def _parse_markdown_sections(text):
    # type: (str) -> Tuple[str, List[Tuple[str, str]]]
    lines = text.splitlines()
    preamble = []  # type: List[str]
    sections = []  # type: List[Tuple[str, str]]
    current_heading = None  # type: Optional[str]
    current_lines = []  # type: List[str]
    for line in lines:
        if line.startswith("#"):
            if current_heading is None:
                if preamble:
                    preamble_text = "\n".join(preamble).strip()
                    preamble = [preamble_text] if preamble_text else []
            else:
                sections.append((current_heading, "\n".join(current_lines).strip()))
            current_heading = line.strip()
            current_lines = []
            continue
        if current_heading is None:
            preamble.append(line)
        else:
            current_lines.append(line)
    if current_heading is not None:
        sections.append((current_heading, "\n".join(current_lines).strip()))
    return "\n".join([line for line in preamble if line]).strip(), sections


def _heading_priority(heading, keywords):
    # type: (str, Tuple[str, ...]) -> int
    low = heading.lower()
    for idx, keyword in enumerate(keywords):
        if keyword in low:
            return idx
    return len(keywords) + 100


def _fit_chunks(chunks, limit, label):
    # type: (List[str], int, str) -> str
    if limit <= 0:
        return ""
    rendered = []  # type: List[str]
    used = 0
    separator = 0
    for chunk in chunks:
        if not chunk:
            continue
        chunk = chunk.strip()
        if not chunk:
            continue
        extra = separator + len(chunk)
        if used + extra <= limit:
            rendered.append(chunk)
            used += extra
            separator = 2
            continue
        remaining = limit - used - separator
        if remaining > 0:
            rendered.append(_truncate_middle(chunk, remaining, label))
        break
    return "\n\n".join(rendered).strip()


def _compact_markdown_document(text, limit, keywords, label):
    # type: (str, int, Tuple[str, ...], str) -> str
    if len(text) <= limit:
        return text
    frontmatter, body = _split_frontmatter(text)
    preamble, sections = _parse_markdown_sections(body)
    prioritized = sorted(
        enumerate(sections),
        key=lambda item: (_heading_priority(item[1][0], keywords), item[0]),
    )
    chunks = []  # type: List[str]
    if frontmatter:
        chunks.append(frontmatter)
    if preamble:
        chunks.append(preamble)
    for _, (heading, content) in prioritized:
        block = heading if not content else heading + "\n" + content
        chunks.append(block)
    compacted = _fit_chunks(chunks, limit, label)
    if compacted:
        return compacted
    return _truncate_middle(text, limit, label)


def _compact_local_section(section, text):
    # type: (str, str) -> str
    limit = LOCAL_REVIEW_SECTION_LIMITS.get(section, LOCAL_REVIEW_MAX_SECTION_CHARS)
    if section == "task":
        return _compact_markdown_document(
            text, limit, LOCAL_REVIEW_TASK_SECTION_KEYWORDS, "task"
        )
    if section == "plan":
        return _compact_markdown_document(
            text, limit, LOCAL_REVIEW_PLAN_SECTION_KEYWORDS, "plan"
        )
    return _truncate_middle(text, limit, section)


def _shrink_local_section(packet, section, limit):
    # type: (dict, str, int) -> None
    if not packet.get(section):
        return
    packet[section] = _truncate_middle(str(packet[section]), limit, section)


def compact_packet_for_local_review(mode, packet):
    # type: (str, dict) -> dict
    """Compact the local-review packet to preserve high-signal context.

    The primary Claude/Codex reviewers still receive the full packet. This
    compaction is applied only to the local fallback/advisory reviewers, where
    prompt budget and narrative dominance are the main failure modes.
    """
    compacted = dict(packet)
    for section in LOCAL_REVIEW_SECTION_ORDER:
        if compacted.get(section):
            compacted[section] = _compact_local_section(section, str(compacted[section]))

    trim_order = LOCAL_REVIEW_TRIM_ORDER.get(
        mode, LOCAL_REVIEW_TRIM_ORDER["post-code-review"]
    )
    for _ in range(12):
        prompt = build_prompt(mode, compacted)
        overflow = len(prompt) - LOCAL_REVIEW_MAX_PROMPT_CHARS
        if overflow <= 0:
            break
        reduced = False
        for section in trim_order:
            text = str(compacted.get(section) or "")
            floor = LOCAL_REVIEW_SECTION_FLOORS.get(section, 600)
            if len(text) <= floor:
                continue
            target = max(floor, len(text) - overflow)
            new_text = _truncate_middle(text, target, section)
            if new_text != text:
                compacted[section] = new_text
                reduced = True
                break
        if not reduced:
            break
    prompt = build_prompt(mode, compacted)
    if len(prompt) > LOCAL_REVIEW_MAX_PROMPT_CHARS:
        for section in trim_order:
            text = str(compacted.get(section) or "")
            if not text:
                continue
            compacted[section] = _truncate_middle(text, max(240, len(text) // 2), section)
            prompt = build_prompt(mode, compacted)
            if len(prompt) <= LOCAL_REVIEW_MAX_PROMPT_CHARS:
                break
    return compacted


def build_local_fallback_system_prompt():
    # type: () -> str
    return (
        "You are a reviewer running on a local model. "
        + REVIEW_INSTRUCTIONS
    )


def build_advisory_local_system_prompt():
    # type: () -> str
    return (
        "You are a second, advisory reviewer for a critical task. Your answer "
        "is extra input and does not decide the result. "
        + REVIEW_INSTRUCTIONS
    )


# --------------------------------------------------------------------------- #
# Reviewer adapters — command construction kept in isolated functions so tests
# can assert argv without invoking a real CLI.
# --------------------------------------------------------------------------- #
def claude_command(prompt, executable="claude"):
    # type: (str, str) -> List[str]
    """Claude Code in non-mutating print mode requesting a JSON verdict."""
    return [
        executable,
        "-p",
        prompt,
        "--model",
        DEFAULT_CLAUDE_REVIEW_MODEL,
        "--output-format",
        "json",
    ]


def codex_exec_command(prompt, executable="codex"):
    # type: (str, str) -> List[str]
    """Codex readiness review: `codex exec` with read-only sandboxing."""
    return [executable, "exec", "--sandbox", "read-only", prompt]


def codex_review_command(base, executable="codex"):
    # type: (Optional[str], str) -> List[str]
    """Codex post-code review against a base ref.

    Codex CLI 0.142.5 rejects a positional PROMPT together with `--base`
    (`the argument '--base <BRANCH>' cannot be used with '[PROMPT]'`), and
    `codex review` emits natural-language findings rather than the JSON verdict
    this gate parses. We therefore invoke `codex review` with only the base ref
    and translate its native output via `parse_codex_review_output`.
    """
    cmd = [executable, "review"]
    if base:
        cmd += ["--base", base]
    return cmd


# `codex review` finding line: "- [P1] <title> — <file>:<lines>".
_CODEX_FINDING = re.compile(r"^\s*-\s*\[(P\d+)\]\s*(.+)$")
_CODEX_CLEAN = re.compile(
    r"^\s*(?:no (?:blocking |actionable |critical )?(?:issues|findings|problems)\b"
    r"|(?:0|zero) (?:issues|findings)\b)",
    re.IGNORECASE,
)


def parse_codex_review_output(raw):
    # type: (str) -> str
    """Translate `codex review` text output into a gate JSON verdict string.

    `codex review` returns a summary paragraph followed by bulleted
    `- [P1] ...` findings. A run with one or more findings maps to
    `needs_changes`; a run with no findings maps to `pass`. The return value is
    a JSON string so the existing `parse_verdict` path is unchanged.
    """
    text = raw or ""
    if not text.strip():
        raise InvalidVerdict("codex review returned empty output")
    findings = []  # type: List[str]
    for line in text.splitlines():
        match = _CODEX_FINDING.match(line)
        if match:
            findings.append("[%s] %s" % (match.group(1), match.group(2).strip()))
    # Summary = first non-empty line, or a default.
    summary = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            summary = stripped
            break
    if not findings and not any(
        _CODEX_CLEAN.match(line) for line in text.splitlines()
    ):
        raise InvalidVerdict("codex review did not explicitly confirm no findings")
    status = "needs_changes" if findings else "pass"
    return json.dumps(
        {
            "status": status,
            "summary": summary or "codex review completed",
            "findings": findings,
        }
    )


def _run(cmd, timeout):
    # type: (List[str], int) -> str
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError:
        raise ReviewerUnavailable("reviewer CLI not found: %s" % cmd[0])
    except subprocess.TimeoutExpired:
        raise ReviewerTimeout("reviewer timed out after %ss" % timeout)
    if result.returncode != 0:
        raise ReviewerUnavailable(
            "reviewer '%s' exited %d: %s"
            % (cmd[0], result.returncode, (result.stderr or "").strip())
        )
    return result.stdout


def invoke_reviewer(reviewer, mode, packet, base, timeout):
    # type: (str, str, dict, Optional[str], int) -> str
    """Dispatch to the correct adapter and return raw reviewer stdout."""
    if reviewer == LOCAL_FALLBACK_REVIEWER:
        return invoke_local_fallback_reviewer(mode, packet, timeout)
    prompt = build_prompt(mode, packet)
    executable = resolve_reviewer_executable(reviewer)
    if reviewer == "claude":
        workflow_shadow.note("explicit_prompt", model=DEFAULT_CLAUDE_REVIEW_MODEL, prompts=(prompt,))
        return _run(claude_command(prompt, executable=executable), timeout)
    if reviewer == "codex":
        if mode == "task-readiness":
            workflow_shadow.note("explicit_prompt", prompts=(prompt,))
            return _run(codex_exec_command(prompt, executable=executable), timeout)
        workflow_shadow.note("native_base_only")
        raw = _run(codex_review_command(base, executable=executable), timeout)
        return parse_codex_review_output(raw)
    raise ReviewerUnavailable("unknown reviewer: %s" % reviewer)


def invoke_local_fallback_reviewer(mode, packet, timeout):
    # type: (str, dict, int) -> str
    host = _env_first("FENIX_OLLAMA_HOST", "OLLAMA_HOST", default=gemma_local.DEFAULT_HOST)
    model = _env_first(
        "FENIX_REVIEW_MODEL",
        "FENIX_LOW_RRI_MODEL",
        default=gemma_local.DEFAULT_MODEL,
    )
    idle_timeout = int(
        _env_first(
            "FENIX_REVIEW_IDLE_TIMEOUT_SECONDS",
            "FENIX_LOW_RRI_IDLE_TIMEOUT_SECONDS",
            default=str(gemma_local.DEFAULT_IDLE_TIMEOUT_SECONDS),
        )
    )
    max_wall = int(
        _env_first(
            "FENIX_REVIEW_MAX_WALL_SECONDS",
            "FENIX_LOW_RRI_MAX_WALL_SECONDS",
            default=str(gemma_local.DEFAULT_MAX_WALL_SECONDS),
        )
    )
    num_ctx = int(
        _env_first(
            "FENIX_REVIEW_NUM_CTX",
            "FENIX_LOW_RRI_NUM_CTX",
            default=str(gemma_local.DEFAULT_NUM_CTX),
        )
    )
    num_predict = int(
        _env_first(
            "FENIX_REVIEW_NUM_PREDICT",
            "FENIX_LOW_RRI_NUM_PREDICT",
            default=str(gemma_local.DEFAULT_NUM_PREDICT),
        )
    )
    temperature = float(
        _env_first(
            "FENIX_REVIEW_TEMPERATURE",
            "FENIX_LOW_RRI_TEMPERATURE",
            default=str(gemma_local.DEFAULT_TEMPERATURE),
        )
    )
    think = gemma_local.bool_from_env(
        "FENIX_REVIEW_THINK",
        gemma_local.bool_from_env("FENIX_LOW_RRI_THINK", gemma_local.DEFAULT_THINK),
    )

    # Honor the caller-supplied timeout as an upper bound on the fallback's idle
    # and wall limits, so a short `--timeout` still fails fast instead of letting
    # the local model block for minutes on the env/default limits.
    if timeout and timeout > 0:
        idle_timeout = min(idle_timeout, timeout)
        max_wall = min(max_wall, timeout)

    try:
        gemma_local.ensure_model_available(host, model, idle_timeout)
        payload = gemma_local.build_chat_payload(
            model=model,
            system_prompt=build_local_fallback_system_prompt(),
            packet=build_prompt(mode, compact_packet_for_local_review(mode, packet)),
            num_ctx=num_ctx,
            num_predict=num_predict,
            temperature=temperature,
            think=think,
        )
        workflow_shadow.note_payload("local_compacted_prompt", payload, model=model)
        result = gemma_local.stream_chat(
            gemma_local.endpoint(host, "/api/chat"),
            payload,
            idle_timeout=idle_timeout,
            max_wall=max_wall,
            progress_label="peer-review-fallback",
        )
        workflow_shadow.usage(lambda: gemma_local.stream_result_usage(result))
    except gemma_local.GemmaIdleTimeout as err:
        raise ReviewerTimeout(str(err))
    except gemma_local.GemmaWallTimeout as err:
        raise ReviewerTimeout(str(err))
    except RuntimeError as err:
        raise ReviewerUnavailable(str(err))
    return gemma_local.stream_result_content(result)


def advisory_blocked_verdict(blocked_reason, detail):
    # type: (str, str) -> dict
    return {
        "status": "blocked",
        "summary": "advisory review blocked: %s" % blocked_reason,
        "findings": [detail],
        "reason": "advisory_blocked",
        "blocked_reason": blocked_reason,
    }


def invoke_advisory_qwen_reviewer(mode, packet, timeout):
    # type: (str, dict, int) -> dict
    host = _env_first("FENIX_OLLAMA_HOST", "OLLAMA_HOST", default=gemma_local.DEFAULT_HOST)
    model = _env_first("FENIX_REVIEW_CRITICAL_MODEL", default=DEFAULT_CRITICAL_REVIEW_MODEL)
    idle_timeout = int(
        _env_first(
            "FENIX_REVIEW_IDLE_TIMEOUT_SECONDS",
            "FENIX_LOW_RRI_IDLE_TIMEOUT_SECONDS",
            default=str(gemma_local.DEFAULT_IDLE_TIMEOUT_SECONDS),
        )
    )
    max_wall = int(
        _env_first(
            "FENIX_REVIEW_MAX_WALL_SECONDS",
            "FENIX_LOW_RRI_MAX_WALL_SECONDS",
            default=str(gemma_local.DEFAULT_MAX_WALL_SECONDS),
        )
    )
    num_ctx = int(
        _env_first(
            "FENIX_REVIEW_NUM_CTX",
            "FENIX_LOW_RRI_NUM_CTX",
            default=str(gemma_local.DEFAULT_NUM_CTX),
        )
    )
    num_predict = int(
        _env_first(
            "FENIX_REVIEW_NUM_PREDICT",
            "FENIX_LOW_RRI_NUM_PREDICT",
            default=str(gemma_local.DEFAULT_NUM_PREDICT),
        )
    )
    temperature = float(
        _env_first(
            "FENIX_REVIEW_TEMPERATURE",
            "FENIX_LOW_RRI_TEMPERATURE",
            default=str(gemma_local.DEFAULT_TEMPERATURE),
        )
    )
    think = gemma_local.bool_from_env(
        "FENIX_REVIEW_THINK",
        gemma_local.bool_from_env("FENIX_LOW_RRI_THINK", gemma_local.DEFAULT_THINK),
    )

    if timeout and timeout > 0:
        idle_timeout = min(idle_timeout, timeout)
        max_wall = min(max_wall, timeout)

    last_err = None  # type: Optional[ReviewerError]
    for attempt in (1, 2):
        with workflow_shadow.observe(mode, "advisory", ADVISORY_LOCAL_REVIEWER,
                                     task_id=workflow_shadow.task_id_from_text(packet.get("task"))):
            try:
                gemma_local.ensure_model_available(host, model, idle_timeout)
                payload = gemma_local.build_chat_payload(
                    model=model,
                    system_prompt=build_advisory_local_system_prompt(),
                    packet=build_prompt(mode, compact_packet_for_local_review(mode, packet)),
                    num_ctx=num_ctx,
                    num_predict=num_predict,
                    temperature=temperature,
                    think=think,
                    keep_alive=0,
                )
                workflow_shadow.note_payload("local_compacted_prompt", payload, model=model)
                result = gemma_local.stream_chat(
                    gemma_local.endpoint(host, "/api/chat"),
                    payload,
                    idle_timeout=idle_timeout,
                    max_wall=max_wall,
                    progress_label="peer-review-critical-advisory",
                )
                workflow_shadow.usage(lambda: gemma_local.stream_result_usage(result))
                verdict = parse_verdict(gemma_local.stream_result_content(result))
                workflow_shadow.outcome(verdict)
                return _attempt_record("advisory-local", ADVISORY_LOCAL_REVIEWER, verdict)
            except gemma_local.GemmaIdleTimeout as err:
                last_err = ReviewerTimeout(str(err))
                workflow_shadow.failure("timeout")
            except gemma_local.GemmaWallTimeout as err:
                last_err = ReviewerTimeout(str(err))
                workflow_shadow.failure("timeout")
            except RuntimeError as err:
                last_err = ReviewerUnavailable(str(err))
                workflow_shadow.failure("unavailable")
            except InvalidVerdict as err:
                workflow_shadow.failure("invalid")
                verdict = advisory_blocked_verdict(err.reason, str(err))
                return _attempt_record("advisory-local", ADVISORY_LOCAL_REVIEWER, verdict)
            if attempt == 2:
                break

    blocked_reason = last_err.reason if last_err else "reviewer_error"
    detail = str(last_err) if last_err else "advisory reviewer failed"
    verdict = advisory_blocked_verdict(blocked_reason, detail)
    return _attempt_record("advisory-local", ADVISORY_LOCAL_REVIEWER, verdict)


# --------------------------------------------------------------------------- #
# Verdict parsing
# --------------------------------------------------------------------------- #
def _load_json_relaxed(raw):
    # type: (str) -> Optional[object]
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except ValueError:
            return None
    return None


def parse_verdict(raw):
    # type: (str) -> dict
    """Parse a strict JSON verdict; raise InvalidVerdict on any deviation."""
    obj = _load_json_relaxed(raw)
    # Unwrap a `claude -p --output-format json` envelope: {"result": "..."}.
    if (
        isinstance(obj, dict)
        and "status" not in obj
        and isinstance(obj.get("result"), str)
    ):
        obj = _load_json_relaxed(obj["result"])
    if not isinstance(obj, dict):
        raise InvalidVerdict("verdict is not a JSON object")
    status = obj.get("status")
    if status not in VALID_STATUSES:
        raise InvalidVerdict("invalid or missing status: %r" % (status,))
    findings = obj.get("findings", [])
    if not isinstance(findings, list):
        findings = [str(findings)]
    return {
        "status": status,
        "summary": str(obj.get("summary", "")),
        "findings": [str(f) for f in findings],
    }


def blocked_verdict(reason, detail):
    # type: (str, str) -> dict
    """Build a fail-closed verdict for an unreachable/invalid review."""
    return {
        "status": "blocked",
        "summary": "peer review blocked: %s" % reason,
        "findings": [detail],
        "reason": reason,
    }


def should_attempt_fallback(verdict):
    # type: (dict) -> bool
    return verdict.get("status") == "blocked" and verdict.get("reason") in (
        "reviewer_timeout",
        "reviewer_unavailable",
    )


# --------------------------------------------------------------------------- #
# Artifact + reporting
# --------------------------------------------------------------------------- #
def _timestamp():
    # type: () -> str
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    )


def write_artifact(out_dir, mode, caller_kind, reviewer, packet, verdict, attempts=None):
    # type: (str, str, str, str, dict, dict, Optional[list]) -> str
    """Write a redacted JSON review artifact and return its path."""
    os.makedirs(out_dir, exist_ok=True)
    record = {
        "mode": mode,
        "caller_kind": caller_kind,
        "reviewer": reviewer,
        "timestamp": _timestamp(),
        "verdict": verdict,
        "packet": redact_packet(packet),
    }
    if attempts is not None:
        record["attempts"] = attempts
    name = "%s_%s_by_%s_%s.json" % (
        mode,
        caller_kind,
        reviewer,
        record["timestamp"],
    )
    path = os.path.join(out_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return path


def print_summary(artifact, reviewer, verdict):
    # type: (str, str, dict) -> None
    status = verdict.get("status", "unknown")
    labels = {
        "pass": "PASS - ready",
        "needs_changes": "NEEDS CHANGES - fix the findings first",
        "out_of_scope": "OUT OF SCOPE - the work goes beyond the task",
        "blocked": "BLOCKED - the review could not run",
    }
    print("Review by %s: %s" % (reviewer, labels.get(status, status)))
    if verdict.get("summary"):
        print("Summary: %s" % verdict["summary"])
    print("Full result: %s" % artifact)


def _attempt_record(role, reviewer, verdict):
    # type: (str, str, dict) -> dict
    return {
        "role": role,
        "reviewer": reviewer,
        "verdict": verdict,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _add_common(sub):
    # type: (argparse.ArgumentParser) -> None
    sub.add_argument("--caller-kind", default="unknown")
    sub.add_argument("--caller-provider", default=None)
    sub.add_argument("--task", required=True)
    sub.add_argument("--plan", required=True)
    sub.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    sub.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)


def parse_args(argv):
    # type: (List[str]) -> argparse.Namespace
    parser = argparse.ArgumentParser(
        description="Provider-aware peer workflow review gate (Phase F)."
    )
    subparsers = parser.add_subparsers(dest="mode")
    subparsers.required = True

    readiness = subparsers.add_parser(
        "task-readiness", help="Peer-review a task before task-card presentation."
    )
    _add_common(readiness)
    readiness.add_argument("--task-card", default=None)

    postcode = subparsers.add_parser(
        "post-code-review", help="Peer-review a diff before task closure."
    )
    _add_common(postcode)
    postcode.add_argument("--base", required=True)
    postcode.add_argument("--verification-log", default=None)
    postcode.add_argument(
        "--criticality",
        choices=("standard", "critical"),
        default="standard",
    )

    return parser.parse_args(argv)


def main(argv=None):
    # type: (Optional[List[str]]) -> int
    args = parse_args(sys.argv[1:] if argv is None else argv)
    caller_kind = normalize_caller_kind(args.caller_kind, args.caller_provider)
    primary_reviewer = resolve_reviewer(caller_kind)
    packet = build_packet(args, caller_kind, primary_reviewer)
    base = getattr(args, "base", None)
    attempts = []
    reviewer = primary_reviewer

    task_id = workflow_shadow.task_id_from_text(packet.get("task"))
    with workflow_shadow.observe(args.mode, "primary", primary_reviewer, task_id=task_id):
        try:
            raw = invoke_reviewer(primary_reviewer, args.mode, packet, base, args.timeout)
            verdict = parse_verdict(raw)
        except ReviewerError as err:
            verdict = blocked_verdict(err.reason, str(err))
        workflow_shadow.outcome(verdict)
    attempts.append(_attempt_record("primary", primary_reviewer, verdict))

    if should_attempt_fallback(verdict):
        reviewer = resolve_fallback_reviewer()
        with workflow_shadow.observe(args.mode, "fallback", reviewer, task_id=task_id):
            try:
                raw = invoke_local_fallback_reviewer(args.mode, packet, args.timeout)
                verdict = parse_verdict(raw)
            except ReviewerError as err:
                verdict = blocked_verdict(err.reason, str(err))
            workflow_shadow.outcome(verdict)
        attempts.append(_attempt_record("fallback", reviewer, verdict))

    if args.mode == "post-code-review" and getattr(args, "criticality", "standard") == "critical":
        attempts.append(
            invoke_advisory_qwen_reviewer(args.mode, packet, args.timeout)
        )

    artifact = write_artifact(
        args.out_dir, args.mode, caller_kind, reviewer, packet, verdict, attempts
    )
    print_summary(artifact, reviewer, verdict)
    return 0 if verdict.get("status") == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
