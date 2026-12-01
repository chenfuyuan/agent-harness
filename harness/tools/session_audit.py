#!/usr/bin/env python3
"""母仓专属跨会话工作流审计与耗时剖析引擎（纯 Python 标准库、库外状态、步级增量水位）。

设计原则：
- 仅在母仓运行，绝不修改任何业务仓，也绝不随 ws init / ws sync 下发到下游项目；
- 零私有业务词、零硬编码本机账号或用户名，通过库外配置文件声明日志源；
- 确定性脚本先算清节点耗时与摩擦税，再输出脱敏报告供 AI 定性归因与人工拍板；
- 步级增量水位表（watermark.json）+ 两段确认（scan -> mark-reviewed）：
  已分析会话零重复扫描，续聊老会话仅增量统计新增步数，活跃期会话冷静暂缓。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any

HUB_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agent-harness" / "audit.json"
DEFAULT_STATE_DIR = Path.home() / ".local" / "share" / "agent-harness-audit"

# 单步异常长间隔上限（超过视作息屏/休眠/离开电脑，不计入有效执行耗时）
MAX_ACTIVE_STEP_SEC = 1800.0
APPROVAL_OR_GAP_WARN_SEC = 120.0

# 头部正则解析工具起止时间戳（仅取前 400 字符中的首对，防命令输出伪造）
CREATED_AT_RE = re.compile(r"Created At:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+-]+(?:Z|[+-][0-9]{2}:[0-9]{2}))")
COMPLETED_AT_RE = re.compile(r"Completed At:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+-]+(?:Z|[+-][0-9]{2}:[0-9]{2}))")
EXIT_CODE_RE = re.compile(r"Command exited with code ([1-9]\d*)")
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
SKILL_RE = re.compile(r"/skills/([A-Za-z0-9_.-]+)/SKILL\.md")
PLAYBOOK_PATH_RE = re.compile(r"/harness/playbooks/([^/\s\"'\\]+\.md)")
MOD_AGENTS_PATH_RE = re.compile(
    r"/(?:src|bridge|backend|frontend|app|apps|packages|lib|cmd|internal|ios|macos|web)/.*/AGENTS\.md$"
)
DISTILL_CMD_RE = re.compile(r"\bws\s+line\s+(?:distill|finish)\b")
HOME_PREFIX_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")
CODE_PROJ_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/code/(?:worktrees/)?([A-Za-z0-9_.-]+)")

# 严格用户纠偏信号（避开普通商议问句，聚焦真实纠错/打断/嫌慢/重来）
CORRECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "纠偏/返工",
        re.compile(
            r"(不对|不对劲|理解错|理解偏|跑偏|搞错|写错|算错|漏了|又忘了|忘了|没按|违反|别急着|先别|别直接|不要改|别这样|重来|回滚|撤销|推翻|没修好|还报错|还是报错)"
        ),
    ),
    ("交互/节奏不满", re.compile(r"((?:回复|回答|输出|写得|内容|文档)太长|太长了|太啰嗦|太复杂|过度设计|别弹|不要弹|一次性问.*好几个|抢跑)")),
]

# 脱敏正则：与 check_secrets 同源防泄漏，避免任何凭据落入审计报告
SECRET_REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\b(?:sk|pk|rk)-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b(?:xoxb|xoxp|xoxa|xoxr)-[0-9A-Za-z-]{16,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)((?:api[_-]?key|secret|token|password|passwd|app_secret)\s*[:=]\s*['\"]?)([^\s'\",;]{8,})"), r"\1[REDACTED]"),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1[REDACTED]\3"),
]

# 轻量模型识别（按分隔符词界匹配，避免误把 gemini 中的 mini 判为轻量模型）
LIGHT_MODEL_RE = re.compile(r"(?:^|[-_/])(flash|mini|haiku|lite|nano|small)(?:$|[-_/0-9])", re.I)
CODEGEN_STREAM_TOOLS = {"edit_file", "write_file", "replace_file_content", "multi_replace_file_content", "update_steps"}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_iso_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def unquote_arg(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if (len(s) >= 2 and s[0] == '"' and s[-1] == '"') or s in ("true", "false", "null") or re.fullmatch(r"-?\d+(?:\.\d+)?", s):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return val
    return val


def redact_text(text: str, max_len: int = 160) -> str:
    s = HOME_PREFIX_RE.sub("~/", text)
    for pat, repl in SECRET_REDACT_PATTERNS:
        s = pat.sub(repl, s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * (p / 100.0)
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def fmt_dur(sec: float) -> str:
    sec = max(0.0, float(sec))
    if sec < 60:
        return f"{sec:.1f}s"
    mins = sec / 60.0
    if mins < 60:
        return f"{mins:.1f}m"
    return f"{mins / 60.0:.2f}h"


def fmt_int(n: int) -> str:
    return f"{int(n):,}"


def resolve_config_path(arg_path: str | None) -> Path:
    raw = arg_path or os.environ.get("WS_AUDIT_CONFIG") or str(DEFAULT_CONFIG_PATH)
    return Path(raw).expanduser().resolve()


def resolve_state_dir(arg_dir: str | None) -> Path:
    raw = arg_dir or os.environ.get("WS_AUDIT_STATE_DIR") or str(DEFAULT_STATE_DIR)
    return Path(raw).expanduser().resolve()


def load_registered_project_names() -> set[str]:
    env_reg = os.environ.get("WS_REGISTRY_FILE")
    reg_file = Path(env_reg).expanduser().resolve() if env_reg else (HUB_ROOT / ".ws-registry.json")
    data = load_json(reg_file, {})
    names = {HUB_ROOT.name}
    for p in data.get("projects") or []:
        if isinstance(p, str) and p.strip():
            names.add(Path(p).name)
    return names


def discover_default_sources(home: Path | None = None) -> list[dict[str, str]]:
    h = (home or Path.home()).expanduser()
    sources: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    acct_root = h / ".gemini-accounts"
    extra_brains: list[tuple[str, Path]] = []
    if acct_root.is_dir():
        try:
            for d in sorted(acct_root.iterdir()):
                brain = d / "antigravity-cli" / "brain"
                if brain.is_dir():
                    extra_brains.append((d.name, brain))
        except OSError:
            pass

    default_brain = h / ".gemini" / "antigravity-cli" / "brain"
    if default_brain.is_dir():
        extra_names = {n for n, _ in extra_brains}
        default_name = "agy-1" if ("agy-1" not in extra_names and any(n.startswith("agy-") for n in extra_names)) else "agy-default"
        rel = "~/.gemini/antigravity-cli/brain" if h == Path.home() else str(default_brain)
        sources.append({"name": default_name, "adapter": "antigravity", "path": rel})
        seen_paths.add(str(default_brain.resolve()))

    for name, brain in extra_brains:
        rpath = str(brain.resolve())
        if rpath in seen_paths:
            continue
        seen_paths.add(rpath)
        rel = f"~/.gemini-accounts/{name}/antigravity-cli/brain" if h == Path.home() else str(brain)
        sources.append({"name": name, "adapter": "antigravity", "path": rel})

    return sources


def normalize_project_name(raw_name: str) -> str:
    if raw_name.endswith("-lines"):
        return raw_name[: -len("-lines")]
    return raw_name


def classify_command(cmd: str) -> str:
    c = cmd.strip()
    if not c:
        return "other"
    lc = c.lower()
    if re.search(r"(?:^|\s|/)pytest\b|test_harness\.py|unittest\b|go test\b|cargo test\b|vitest\b|jest\b", lc):
        return "test (pytest/unit)"
    if re.search(r"scripts/check\b|\bws\s+check\b|harness_guard\.py|check_prototype|ruff\b|mypy\b|eslint\b|tsc\b", lc):
        return "gate/lint (check)"
    if re.search(r"\bdocker\b|docker-compose|orbstack", lc):
        return "docker/compose"
    if re.search(r"\b(?:npm|pnpm|yarn|npx|node|playwright|vite|next|swift|xcodebuild)\b", lc):
        return "frontend/build"
    if re.search(r"(?:^|\s|&&|\|)git\s+", lc):
        return "git"
    if re.search(r"(?:^|\s|&&|\|)(?:ssh|scp|rsync|curl|wget)\b", lc):
        return "remote/net (ssh/curl)"
    if re.search(r"(?:^|\s|&&|\|)(?:rg|grep|find|ls|wc|cat|head|tail|sed|awk|stat|du)\b", lc):
        return "inspect (rg/ls/cat)"
    if re.search(r"\bws\s+(?:line|mode|map|sync|link|learn|doctor|init)\b", lc):
        return "ws-cli"
    if re.search(r"\bpython3?\b", lc):
        return "python-script"
    return "other"


def ctx_bucket(tokens: int) -> str:
    if tokens < 60_000:
        return "<60k"
    if tokens < 120_000:
        return "60k-120k"
    if tokens < 250_000:
        return "120k-250k"
    return "250k+"


def parse_tool_header_times(content: str) -> tuple[float | None, float | None]:
    head = content[:400]
    m1 = CREATED_AT_RE.search(head)
    m2 = COMPLETED_AT_RE.search(head)
    t1 = parse_iso_ts(m1.group(1)) if m1 else None
    t2 = parse_iso_ts(m2.group(1)) if m2 else None
    return t1, t2


def safe_duration(start_ts: float | None, end_ts: float | None) -> tuple[float, bool]:
    """返回 (有效秒数, 是否被视作休眠/长挂起截断)。"""
    if start_ts is None or end_ts is None:
        return 0.0, False
    delta = end_ts - start_ts
    if delta < 0:
        return 0.0, False
    if delta > MAX_ACTIVE_STEP_SEC:
        return 0.0, True
    return delta, False


def iter_source_transcripts(config: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for src in config.get("sources") or []:
        name = str(src.get("name") or "default")
        adapter = str(src.get("adapter") or "antigravity")
        raw_path = str(src.get("path") or "").strip()
        if not raw_path:
            continue
        root = Path(raw_path).expanduser()
        if not root.is_dir():
            continue
        if adapter != "antigravity":
            continue
        try:
            entries = sorted(root.iterdir())
        except PermissionError as exc:
            raise PermissionError(f"无法读取日志目录 {root}：{exc}") from exc
        for d in entries:
            if not d.is_dir():
                continue
            tf = d / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = tf.stat()
            except OSError:
                continue
            items.append(
                {
                    "key": f"{name}:{d.name}",
                    "source": name,
                    "cid": d.name,
                    "path": tf,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
    return items


def read_transcript_lines(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
    return out


def quick_max_step(path: Path) -> int:
    """快速从文件尾部读取最后一行有效 JSON 的 step_index（无需整本解析）。"""
    try:
        size = path.stat().st_size
        if size == 0:
            return -1
        with path.open("rb") as f:
            chunk_size = min(size, 65536)
            f.seek(max(0, size - chunk_size))
            tail = f.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and "step_index" in obj:
                    return int(obj["step_index"])
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
    except OSError:
        return -1
    # 回退全扫描（极少见：最后一行 >64KB）
    lines = read_transcript_lines(path)
    if not lines:
        return -1
    return max(int(x.get("step_index", i)) for i, x in enumerate(lines))


def detect_project_and_kind(lines: list[dict[str, Any]]) -> tuple[str, str]:
    has_user = any(x.get("type") == "USER_INPUT" for x in lines)
    kind = "main" if has_user else "subagent"
    proj_counts: Counter[str] = Counter()
    for x in lines[:50]:
        c = x.get("content")
        if isinstance(c, str):
            for m in CODE_PROJ_RE.findall(c[:3000]):
                if m not in ("back", "worktrees"):
                    proj_counts[normalize_project_name(m)] += 1
        for tc in x.get("tool_calls") or []:
            if isinstance(tc, dict):
                s = json.dumps(tc, ensure_ascii=False)
                for m in CODE_PROJ_RE.findall(s):
                    if m not in ("back", "worktrees"):
                        proj_counts[normalize_project_name(m)] += 1
    proj = proj_counts.most_common(1)[0][0] if proj_counts else "(unknown)"
    return proj, kind


def analyze_session(
    item: dict[str, Any],
    start_after_step: int,
    delta_mode: str,
) -> dict[str, Any]:
    """对单个会话（全量或 step_index > start_after_step 的增量区间）执行确定性耗时与摩擦剖析。"""
    all_lines = read_transcript_lines(item["path"])
    if not all_lines:
        return {
            "key": item["key"],
            "source": item["source"],
            "cid": item["cid"],
            "kind": "subagent",
            "project": "(unknown)",
            "delta_mode": delta_mode,
            "max_step": -1,
            "analyzed_steps": 0,
            "empty": True,
        }

    project, kind = detect_project_and_kind(all_lines)
    max_step = max(int(x.get("step_index", i)) for i, x in enumerate(all_lines))

    # 只统计增量区间内的步骤，同时保留整个会话的身份/项目属性
    lines = [
        x for i, x in enumerate(all_lines)
        if int(x.get("step_index", i)) > start_after_step
    ]
    if not lines:
        return {
            "key": item["key"],
            "source": item["source"],
            "cid": item["cid"],
            "kind": kind,
            "project": project,
            "delta_mode": delta_mode,
            "max_step": max_step,
            "analyzed_steps": 0,
            "empty": True,
        }

    skills: set[str] = set()
    models: Counter[str] = Counter()
    total_in = 0
    total_cache = 0
    total_out = 0
    max_ctx = 0
    user_turns = 0
    compactions = 0
    compaction_sec = 0.0
    ask_question_count = 0
    read_guard_blocks = 0
    mode_guard_blocks = 0
    harness_guard_fails = 0
    edit_mismatches = 0
    sandbox_blocks = 0
    sandbox_retry_pairs = 0
    error_steps = 0
    idle_gaps = 0

    think_events: list[dict[str, Any]] = []
    stream_sec = 0.0
    cmd_wall_sec = 0.0
    read_wall_sec = 0.0
    other_tool_wall_sec = 0.0
    approval_wait_sec = 0.0
    approval_count = 0
    tool_events: list[dict[str, Any]] = []
    cmd_events: list[dict[str, Any]] = []
    corrections: list[dict[str, str]] = []
    rework_sec = Counter()  # read_guard / mode_guard / edit_mismatch / failed_cmd / sandbox_block
    sandbox_reasons: Counter[str] = Counter()
    sandbox_cmd_prefixes: Counter[str] = Counter()
    ws_cli_fails: Counter[str] = Counter()
    check_fail_reasons: Counter[str] = Counter()
    read_guard_buckets: Counter[str] = Counter()
    playbook_index_reads = 0
    playbook_card_reads: Counter[str] = Counter()
    has_distill = False
    edited_mod_agents = False
    edited_harness_rules = False

    # 跟踪最近一次被沙箱拦的命令，识别紧随其后的 BypassSandbox 重试
    last_sandbox_cmd_ts: float | None = None

    # 单轮端到端计时器（按 USER_INPUT 切分）
    turns: list[dict[str, Any]] = []
    cur_turn: dict[str, Any] | None = None

    def close_turn() -> None:
        nonlocal cur_turn
        if cur_turn is not None:
            turns.append(cur_turn)
            cur_turn = None

    n = len(lines)
    i = 0
    while i < n:
        obj = lines[i]
        t = str(obj.get("type") or "")
        status = str(obj.get("status") or "")
        step_ts = parse_iso_ts(obj.get("created_at"))
        content = obj.get("content") or ""
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)

        if t == "USER_INPUT":
            close_turn()
            user_turns += 1
            m = USER_REQ_RE.search(content)
            req = (m.group(1) if m else content).strip()
            cur_turn = {
                "source": item["source"],
                "cid": item["cid"][:8],
                "project": project,
                "prompt": redact_text(req, 100),
                "start_ts": step_ts,
                "think_sec": 0.0,
                "stream_sec": 0.0,
                "cmd_sec": 0.0,
                "file_sec": 0.0,
                "other_tool_sec": 0.0,
                "approval_sec": 0.0,
                "compaction_sec": 0.0,
                "steps": 0,
                "errors": 0,
            }
            if len(req) <= 320:
                for label, pat in CORRECTION_PATTERNS:
                    if pat.search(req):
                        corrections.append(
                            {
                                "label": label,
                                "project": project,
                                "cid": item["cid"][:8],
                                "source": item["source"],
                                "text": redact_text(req, 140),
                            }
                        )
                        break
            i += 1
            continue

        if cur_turn is not None:
            cur_turn["steps"] += 1

        if t == "CHECKPOINT":
            compactions += 1
            next_ts = parse_iso_ts(lines[i + 1].get("created_at")) if i + 1 < n else None
            c_sec, is_idle = safe_duration(step_ts, next_ts)
            if is_idle:
                idle_gaps += 1
            else:
                compaction_sec += c_sec
                if cur_turn is not None:
                    cur_turn["compaction_sec"] += c_sec
            i += 1
            continue

        if t == "PLANNER_RESPONSE":
            m_name = obj.get("model")
            if m_name:
                models[str(m_name)] += 1
            inp = int(obj.get("input_tokens") or 0)
            cache = int(obj.get("cache_read_tokens") or 0)
            out = int(obj.get("output_tokens") or 0)
            ctx_now = inp + cache
            total_in += inp
            total_cache += cache
            total_out += out
            if ctx_now > max_ctx:
                max_ctx = ctx_now

            tcs = [tc for tc in (obj.get("tool_calls") or []) if isinstance(tc, dict)]
            has_bypass = False
            tc_names: list[str] = []
            for tc in tcs:
                tn = str(tc.get("name") or tc.get("tool_name") or "unknown")
                tc_names.append(tn)
                if tn == "ask_question":
                    ask_question_count += 1
                args_dict = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if unquote_arg(args_dict.get("BypassSandbox")) is True:
                    has_bypass = True
                    if last_sandbox_cmd_ts is not None and step_ts is not None and (step_ts - last_sandbox_cmd_ts) <= 180:
                        sandbox_retry_pairs += 1
                        last_sandbox_cmd_ts = None
                tc_str = json.dumps(tc, ensure_ascii=False)
                for sm in SKILL_RE.findall(tc_str):
                    skills.add(sm)
                if tn in ("read_file", "view_file"):
                    rpath = str(unquote_arg(args_dict.get("Path") or args_dict.get("AbsolutePath")) or "")
                    pm = PLAYBOOK_PATH_RE.search(rpath)
                    if pm:
                        pname = pm.group(1)
                        if pname == "INDEX.md":
                            playbook_index_reads += 1
                        else:
                            playbook_card_reads[pname] += 1
                elif tn == "run_command":
                    rcmd = str(unquote_arg(args_dict.get("CommandLine")) or "")
                    if DISTILL_CMD_RE.search(rcmd):
                        has_distill = True
                elif tn in ("edit_file", "write_file", "create_file", "replace_file_content", "multi_replace_file_content"):
                    epath = str(unquote_arg(args_dict.get("Path") or args_dict.get("TargetFile")) or "")
                    if epath.endswith(".harness-rules.json"):
                        edited_harness_rules = True
                    elif MOD_AGENTS_PATH_RE.search(epath):
                        edited_mod_agents = True

            # 配对紧随其后的 GENERIC 工具结果（按发射顺序 1-to-1 对齐，跳过插队的 SYSTEM_MESSAGE）
            if tcs:
                matched_generics: list[tuple[int, dict[str, Any]]] = []
                j = i + 1
                while j < n and len(matched_generics) < len(tcs):
                    nt = str(lines[j].get("type") or "")
                    if nt == "GENERIC":
                        matched_generics.append((j, lines[j]))
                    elif nt in ("PLANNER_RESPONSE", "USER_INPUT", "CHECKPOINT"):
                        break
                    j += 1

                # 预解析该并发批次每个工具的起止时间戳，避免并行调用重叠累加与流式生成串账
                parsed_batch: list[tuple[dict[str, Any], dict[str, Any], float | None, float | None, str]] = []
                min_created_ts: float | None = None
                max_created_ts: float | None = None
                max_completed_ts: float | None = None
                for idx_tc, (_, gobj) in enumerate(matched_generics):
                    tc = tcs[idx_tc]
                    gc = gobj.get("content") or ""
                    if not isinstance(gc, str):
                        gc = json.dumps(gc, ensure_ascii=False)
                    h_start, h_end = parse_tool_header_times(gc)
                    if h_start is None:
                        h_start = parse_iso_ts(gobj.get("created_at"))
                    if h_end is None:
                        h_end = h_start
                    if h_start is not None:
                        if min_created_ts is None or h_start < min_created_ts:
                            min_created_ts = h_start
                        if max_created_ts is None or h_start > max_created_ts:
                            max_created_ts = h_start
                    if h_end is not None and (max_completed_ts is None or h_end > max_completed_ts):
                        max_completed_ts = h_end
                    parsed_batch.append((tc, gobj, h_start, h_end, gc))

                # 阶段 1：planner.created_at -> min(tool.created_at) = 纯模型思考（或 BypassSandbox 人工审批等待）
                t_sec, is_idle = safe_duration(step_ts, min_created_ts)
                if is_idle:
                    idle_gaps += 1
                elif min_created_ts is not None:
                    if has_bypass:
                        approval_count += 1
                        approval_wait_sec += t_sec
                        if cur_turn is not None:
                            cur_turn["approval_sec"] += t_sec
                    else:
                        think_events.append(
                            {
                                "sec": t_sec,
                                "ctx": ctx_now,
                                "bucket": ctx_bucket(ctx_now),
                                "out_tokens": out,
                                "tools": tc_names[:4],
                                "project": project,
                                "source": item["source"],
                                "cid": item["cid"][:8],
                            }
                        )
                        if cur_turn is not None:
                            cur_turn["think_sec"] += t_sec

                # 阶段 2A：min(tool.created_at) -> max(tool.created_at) = 同批次多工具参数流式输出（仅算一次，零重复累加）
                stream_prefix, sp_idle = safe_duration(min_created_ts, max_created_ts)
                if sp_idle:
                    idle_gaps += 1
                batch_has_codegen = any(str(tc.get("name") or "") in CODEGEN_STREAM_TOOLS for tc, _, _, _, _ in parsed_batch)

                batch_cmd_exec_max = 0.0
                batch_read_exec_max = 0.0
                batch_other_exec_max = 0.0
                batch_codegen_tail_max = 0.0

                for tc, gobj, h_start, h_end, gc in parsed_batch:
                    tn = str(tc.get("name") or tc.get("tool_name") or "unknown")
                    args_dict = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    gstatus = str(gobj.get("status") or "")

                    # 剔除兄弟代码生成流式输出造成的虚高：工具在全批次流式结束后才统一起跑
                    eff_start = h_start
                    if (
                        len(parsed_batch) > 1
                        and max_created_ts is not None
                        and h_start is not None
                        and h_end is not None
                        and h_start < max_created_ts <= h_end
                        and (batch_has_codegen or tn in CODEGEN_STREAM_TOOLS)
                    ):
                        eff_start = max_created_ts
                    elif (
                        len(parsed_batch) > 1
                        and max_created_ts is not None
                        and h_start is not None
                        and h_end is not None
                        and h_end <= max_created_ts
                        and tn in CODEGEN_STREAM_TOOLS
                    ):
                        eff_start = h_end

                    d_sec, g_idle = safe_duration(eff_start, h_end)
                    if g_idle:
                        idle_gaps += 1

                    # 工具级标签（如 MCP 细分到 Server/Tool）
                    tool_key = tn
                    if tn == "call_mcp_tool":
                        srv = str(unquote_arg(args_dict.get("ServerName")) or "mcp")
                        mtool = str(unquote_arg(args_dict.get("ToolName")) or "call")
                        tool_key = f"mcp:{srv}/{mtool}"

                    is_err = gstatus == "ERROR"
                    if is_err:
                        error_steps += 1
                        if cur_turn is not None:
                            cur_turn["errors"] += 1

                    # 精确识别门禁与摩擦类型
                    head_gc = gc[:500]
                    is_read_guard = "[Read Guard]" in head_gc or ("pre-tool hook" in head_gc and "read_guard" in head_gc.lower())
                    is_mode_guard = "[Mode Gate" in head_gc or ("pre-tool hook" in head_gc and "mode_guard" in head_gc.lower())
                    is_edit_mismatch = is_err and tn in ("edit_file", "replace_file_content", "multi_replace_file_content") and bool(
                        re.search(r"target|exact|not found|occurrence", head_gc, re.I)
                    )
                    is_sandbox_err = ("sandbox errors" in gc or "Operation not permitted" in gc) and tn == "run_command"

                    if is_read_guard:
                        read_guard_blocks += 1
                        rework_sec["read_guard"] += d_sec + t_sec
                        if "跨度过大" in head_gc:
                            m_sp = re.search(r"共\s*(\d+)\s*行", head_gc)
                            sp_n = int(m_sp.group(1)) if m_sp else 0
                            if sp_n and sp_n <= 450:
                                read_guard_buckets["span_<=450"] += 1
                            else:
                                read_guard_buckets["span_>450"] += 1
                        else:
                            m_ln = re.search(r"共\s*(\d+)\s*行", head_gc)
                            ln_n = int(m_ln.group(1)) if m_ln else 0
                            if ln_n <= 550:
                                read_guard_buckets["whole_<=550"] += 1
                            elif ln_n <= 800:
                                read_guard_buckets["whole_551_800"] += 1
                            else:
                                read_guard_buckets["whole_>800"] += 1
                    if is_mode_guard:
                        mode_guard_blocks += 1
                        rework_sec["mode_guard"] += d_sec + t_sec
                    if is_edit_mismatch:
                        edit_mismatches += 1
                        rework_sec["edit_mismatch"] += d_sec + t_sec
                    if is_sandbox_err:
                        sandbox_blocks += 1
                        last_sandbox_cmd_ts = h_end or step_ts
                        rework_sec["sandbox_block"] += d_sec
                        raw_sbx_cmd = str(unquote_arg(args_dict.get("CommandLine")) or "")
                        lc_sbx = raw_sbx_cmd.lower()
                        if "docker" in lc_sbx:
                            sandbox_reasons["docker"] += 1
                        elif "ssh" in lc_sbx or "scp" in lc_sbx or "curl" in lc_sbx or "http://" in lc_sbx or "https://" in lc_sbx:
                            sandbox_reasons["network/ssh/localhost"] += 1
                        elif "/bin/ws" in lc_sbx or re.search(r"(?:^|\s)ws\s+", lc_sbx):
                            sandbox_reasons["ws_cli"] += 1
                        elif "git " in lc_sbx:
                            sandbox_reasons["git"] += 1
                        elif "scripts/check" in lc_sbx or "scripts/dev" in lc_sbx or "pytest" in lc_sbx:
                            sandbox_reasons["test/check/dev"] += 1
                        else:
                            sandbox_reasons["other"] += 1
                        toks_sbx = raw_sbx_cmd.strip().split()
                        pref_sbx = redact_text(" ".join(toks_sbx[:3]), 64) if toks_sbx else "(empty)"
                        sandbox_cmd_prefixes[pref_sbx] += 1
                    if tn == "run_command" and "harness_guard" in gc and ("FAIL" in gc or "违规" in gc):
                        harness_guard_fails += 1

                    tool_events.append(
                        {
                            "tool": tool_key,
                            "base_tool": tn,
                            "sec": d_sec,
                            "is_err": is_err,
                        }
                    )

                    if tn == "run_command":
                        batch_cmd_exec_max = max(batch_cmd_exec_max, d_sec)
                        raw_cmd = str(unquote_arg(args_dict.get("CommandLine")) or "")
                        fam = classify_command(raw_cmd)
                        exit_m = EXIT_CODE_RE.search(gc)
                        exit_code = int(exit_m.group(1)) if exit_m else (1 if is_err else 0)
                        if exit_code != 0:
                            rework_sec["failed_cmd"] += d_sec
                            lc_cmd = raw_cmd.lower()
                            if "/bin/ws" in lc_cmd or re.search(r"(?:^|\s)ws\s+(?:line|mode|map|sync|link|learn|doctor|init|check)", lc_cmd):
                                sub_m = re.search(r"\bws\s+([a-z-]+(?:\s+[a-z-]+)?)", lc_cmd)
                                ws_sub = sub_m.group(1) if sub_m else "ws"
                                ws_cli_fails[f"{ws_sub} (sbx={is_sandbox_err})"] += 1
                            if "scripts/check" in lc_cmd or "ws check" in lc_cmd:
                                out_part = gc.split("Command output:")[-1]
                                if "full-covered" in lc_cmd:
                                    pass  # --full-covered exit 1 为正常未命中信号
                                elif is_sandbox_err:
                                    check_fail_reasons["sandbox_permission"] += 1
                                elif "ruff" in out_part.lower() or "mypy" in out_part.lower() or "pyright" in out_part.lower() or "eslint" in out_part.lower() or "tsc" in out_part.lower():
                                    check_fail_reasons["lint_typecheck"] += 1
                                elif "harness_guard" in out_part or "违规" in out_part or "stub-ok" in out_part:
                                    check_fail_reasons["harness_guard"] += 1
                                elif "failed" in out_part.lower() or "assertionerror" in out_part.lower():
                                    check_fail_reasons["test_failure"] += 1
                                else:
                                    check_fail_reasons["other"] += 1
                        cmd_events.append(
                            {
                                "family": fam,
                                "sec": d_sec,
                                "exit_code": exit_code,
                                "bypass": unquote_arg(args_dict.get("BypassSandbox")) is True,
                                "cmd": redact_text(raw_cmd, 110),
                                "project": project,
                                "source": item["source"],
                                "cid": item["cid"][:8],
                            }
                        )
                    elif tn in CODEGEN_STREAM_TOOLS:
                        # edit_file / write_file / update_steps 磁盘写 <0.2s，其余为模型流式输出代码参数耗时
                        batch_codegen_tail_max = max(batch_codegen_tail_max, d_sec)
                    elif tn in ("read_file", "view_file"):
                        batch_read_exec_max = max(batch_read_exec_max, d_sec)
                    else:
                        batch_other_exec_max = max(batch_other_exec_max, d_sec)

                # 物理守恒的批次墙钟分解：仅按单批次真实墙钟计入，绝不因并发调用重复叠加
                tail_wall, tw_idle = safe_duration(max_created_ts, max_completed_ts)
                if tw_idle:
                    idle_gaps += 1
                batch_stream_total = stream_prefix
                b_cmd = 0.0
                b_read = 0.0
                b_other = 0.0
                if tail_wall > 0:
                    # 尾窗按主导耗时归属（避免并发把同一段尾窗算多份）
                    if batch_cmd_exec_max >= max(batch_codegen_tail_max, batch_read_exec_max, batch_other_exec_max) and batch_cmd_exec_max > 0:
                        b_cmd = tail_wall
                    elif batch_other_exec_max >= max(batch_codegen_tail_max, batch_read_exec_max) and batch_other_exec_max > 0:
                        b_other = tail_wall
                    elif batch_codegen_tail_max >= batch_read_exec_max and batch_codegen_tail_max > 0:
                        batch_stream_total += tail_wall
                    else:
                        b_read = tail_wall

                stream_sec += batch_stream_total
                cmd_wall_sec += b_cmd
                read_wall_sec += b_read
                other_tool_wall_sec += b_other

                if cur_turn is not None:
                    cur_turn["stream_sec"] += batch_stream_total
                    cur_turn["cmd_sec"] += b_cmd
                    cur_turn["file_sec"] += b_read
                    cur_turn["other_tool_sec"] += b_other

                i = j
                continue

            i += 1
            continue

        # 其余零散错误行（非已配对 GENERIC）
        if status == "ERROR":
            error_steps += 1
            if cur_turn is not None:
                cur_turn["errors"] += 1
        i += 1

    close_turn()

    # 子代理总墙钟耗时（首步到末步，封顶剔除异常休眠）
    first_ts = parse_iso_ts(lines[0].get("created_at"))
    last_ts = parse_iso_ts(lines[-1].get("created_at"))
    wall_sec, _ = safe_duration(first_ts, last_ts)
    primary_model = models.most_common(1)[0][0] if models else "(unknown)"

    # 计算每轮汇总时间
    for tr in turns:
        tr["active_sec"] = (
            tr["think_sec"]
            + tr["stream_sec"]
            + tr["cmd_sec"]
            + tr["file_sec"]
            + tr["other_tool_sec"]
            + tr["approval_sec"]
            + tr["compaction_sec"]
        )

    return {
        "key": item["key"],
        "source": item["source"],
        "cid": item["cid"],
        "kind": kind,
        "project": project,
        "delta_mode": delta_mode,
        "max_step": max_step,
        "analyzed_steps": len(lines),
        "empty": False,
        "primary_model": primary_model,
        "models": dict(models),
        "skills": sorted(skills),
        "user_turns": user_turns,
        "total_in": total_in,
        "total_cache": total_cache,
        "total_out": total_out,
        "max_ctx": max_ctx,
        "wall_sec": wall_sec,
        "stream_sec": stream_sec,
        "cmd_wall_sec": cmd_wall_sec,
        "read_wall_sec": read_wall_sec,
        "other_tool_wall_sec": other_tool_wall_sec,
        "compactions": compactions,
        "compaction_sec": compaction_sec,
        "approval_count": approval_count,
        "approval_wait_sec": approval_wait_sec,
        "ask_question_count": ask_question_count,
        "read_guard_blocks": read_guard_blocks,
        "mode_guard_blocks": mode_guard_blocks,
        "harness_guard_fails": harness_guard_fails,
        "edit_mismatches": edit_mismatches,
        "sandbox_blocks": sandbox_blocks,
        "sandbox_retry_pairs": sandbox_retry_pairs,
        "error_steps": error_steps,
        "idle_gaps": idle_gaps,
        "think_events": think_events,
        "tool_events": tool_events,
        "cmd_events": cmd_events,
        "turns": turns,
        "corrections": corrections,
        "rework_sec": dict(rework_sec),
        "sandbox_reasons": dict(sandbox_reasons),
        "sandbox_cmd_prefixes": dict(sandbox_cmd_prefixes),
        "ws_cli_fails": dict(ws_cli_fails),
        "check_fail_reasons": dict(check_fail_reasons),
        "read_guard_buckets": dict(read_guard_buckets),
        "learning": {
            "playbook_index_reads": playbook_index_reads,
            "playbook_card_reads": dict(playbook_card_reads),
            "has_distill": has_distill,
            "has_compound_learn": "compound-learn" in skills,
            "edited_mod_agents": edited_mod_agents,
            "edited_harness_rules": edited_harness_rules,
        },
    }


def list_hub_playbook_cards() -> list[str]:
    env_pb = os.environ.get("WS_PLAYBOOKS_DIR")
    pb_dir = Path(env_pb).expanduser().resolve() if env_pb else (HUB_ROOT / "harness" / "playbooks")
    if not pb_dir.is_dir():
        return []
    return sorted(p.name for p in pb_dir.glob("*.md") if p.name != "INDEX.md")


def load_hub_watchlist_health(state_dir: Path | None) -> dict[str, Any]:
    env_wl = os.environ.get("WS_LEARN_HUB_WATCHLIST")
    if env_wl:
        wl_path = Path(env_wl).expanduser().resolve()
    else:
        wl_path = (state_dir or DEFAULT_STATE_DIR) / "watchlist.json"
    data = load_json(wl_path, {})
    items = data.get("items") if isinstance(data, dict) else {}
    if not isinstance(items, dict):
        items = {}
    ready: list[dict[str, Any]] = []
    watching = 0
    for slug, it in items.items():
        if not isinstance(it, dict):
            continue
        cnt = int(it.get("count") or 1)
        if cnt >= 2:
            ready.append(
                {
                    "slug": str(it.get("slug") or slug),
                    "count": cnt,
                    "summary": redact_text(str(it.get("summary") or ""), 120),
                }
            )
        else:
            watching += 1
    ready.sort(key=lambda x: (-x["count"], x["slug"]))
    return {"ready": ready, "watching_count": watching}


def aggregate_batch(
    results: list[dict[str, Any]],
    meta: dict[str, Any],
    registered_projects: set[str],
    state_dir: Path | None = None,
) -> dict[str, Any]:
    valid = [r for r in results if not r.get("empty")]
    mains = [r for r in valid if r["kind"] == "main"]
    subs = [r for r in valid if r["kind"] != "main"]

    think_events = [e for r in valid for e in r["think_events"]]
    tool_events = [e for r in valid for e in r["tool_events"]]
    cmd_events = [e for r in valid for e in r["cmd_events"]]
    all_turns = [tr for r in mains for tr in r["turns"]]
    all_corrections = [c for r in mains for c in r["corrections"]]

    total_think_sec = sum(e["sec"] for e in think_events)
    total_stream_sec = sum(r["stream_sec"] for r in valid)
    total_cmd_sec = sum(r["cmd_wall_sec"] for r in valid)
    total_file_sec = sum(r["read_wall_sec"] for r in valid)
    total_other_tool_sec = sum(r["other_tool_wall_sec"] for r in valid)
    total_approval_sec = sum(r["approval_wait_sec"] for r in valid)
    total_compaction_sec = sum(r["compaction_sec"] for r in valid)
    total_node_sec = (
        total_think_sec
        + total_stream_sec
        + total_cmd_sec
        + total_file_sec
        + total_other_tool_sec
        + total_approval_sec
        + total_compaction_sec
    )

    # 按上下文桶汇总模型思考耗时
    ctx_order = ["<60k", "60k-120k", "120k-250k", "250k+"]
    think_by_ctx: dict[str, list[float]] = defaultdict(list)
    for e in think_events:
        think_by_ctx[e["bucket"]].append(e["sec"])
    think_ctx_rows = []
    for b in ctx_order:
        vals = think_by_ctx.get(b, [])
        if vals:
            think_ctx_rows.append(
                {
                    "bucket": b,
                    "count": len(vals),
                    "total_sec": round(sum(vals), 1),
                    "p50_sec": round(percentile(vals, 50), 1),
                    "p90_sec": round(percentile(vals, 90), 1),
                    "max_sec": round(max(vals), 1),
                }
            )

    # 按工具汇总耗时
    by_tool: dict[str, list[float]] = defaultdict(list)
    tool_errs: Counter[str] = Counter()
    for e in tool_events:
        by_tool[e["tool"]].append(e["sec"])
        if e["is_err"]:
            tool_errs[e["tool"]] += 1
    tool_rows = []
    for tk, vals in by_tool.items():
        tool_rows.append(
            {
                "tool": tk,
                "count": len(vals),
                "total_sec": round(sum(vals), 1),
                "p50_sec": round(percentile(vals, 50), 1),
                "p90_sec": round(percentile(vals, 90), 1),
                "max_sec": round(max(vals), 1),
                "errors": tool_errs[tk],
            }
        )
    tool_rows.sort(key=lambda x: x["total_sec"], reverse=True)

    # 按命令族汇总耗时
    by_fam: dict[str, list[float]] = defaultdict(list)
    fam_fails: Counter[str] = Counter()
    for e in cmd_events:
        by_fam[e["family"]].append(e["sec"])
        if e["exit_code"] != 0:
            fam_fails[e["family"]] += 1
    cmd_fam_rows = []
    for fam, vals in by_fam.items():
        cnt = len(vals)
        fails = fam_fails[fam]
        cmd_fam_rows.append(
            {
                "family": fam,
                "count": cnt,
                "total_sec": round(sum(vals), 1),
                "p50_sec": round(percentile(vals, 50), 1),
                "p90_sec": round(percentile(vals, 90), 1),
                "max_sec": round(max(vals), 1),
                "fail_count": fails,
                "fail_rate_pct": round(fails / max(cnt, 1) * 100.0, 1),
            }
        )
    cmd_fam_rows.sort(key=lambda x: x["total_sec"], reverse=True)

    # 按项目汇总（主会话 + 子代理合并展示，标注是否已挂工作流）
    proj_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"main": 0, "sub": 0, "steps": 0, "think_sec": 0.0, "cmd_sec": 0.0, "read_guard": 0, "mode_guard": 0, "edit_err": 0, "compactions": 0}
    )
    for r in valid:
        p = r["project"]
        st = proj_stats[p]
        if r["kind"] == "main":
            st["main"] += 1
        else:
            st["sub"] += 1
        st["steps"] += r["analyzed_steps"]
        st["think_sec"] += sum(e["sec"] for e in r["think_events"])
        st["cmd_sec"] += sum(e["sec"] for e in r["cmd_events"])
        st["read_guard"] += r["read_guard_blocks"]
        st["mode_guard"] += r["mode_guard_blocks"]
        st["edit_err"] += r["edit_mismatches"]
        st["compactions"] += r["compactions"]
    project_rows = []
    for p, st in proj_stats.items():
        project_rows.append(
            {
                "project": p,
                "managed": p in registered_projects,
                **st,
                "think_sec": round(st["think_sec"], 1),
                "cmd_sec": round(st["cmd_sec"], 1),
            }
        )
    project_rows.sort(key=lambda x: (x["think_sec"] + x["cmd_sec"]), reverse=True)

    # 子代理模型档位与墙钟统计
    sub_models: Counter[str] = Counter()
    sub_light = 0
    for s in subs:
        m = s["primary_model"]
        sub_models[m] += 1
        if LIGHT_MODEL_RE.search(m):
            sub_light += 1
    sub_walls = [s["wall_sec"] for s in subs if s["wall_sec"] > 0]
    top_slow_subs = [
        {
            "source": s["source"],
            "cid": s["cid"][:8],
            "project": s["project"],
            "model": s["primary_model"],
            "wall_sec": round(s["wall_sec"], 1),
            "steps": s["analyzed_steps"],
            "max_ctx": s["max_ctx"],
        }
        for s in sorted(subs, key=lambda x: x["wall_sec"], reverse=True)[:10]
    ]

    # 浪费型摩擦税与非思考节点根因下钻汇总
    rework_totals: Counter[str] = Counter()
    sbx_reasons_all: Counter[str] = Counter()
    sbx_cmds_all: Counter[str] = Counter()
    ws_fails_all: Counter[str] = Counter()
    check_fails_all: Counter[str] = Counter()
    rg_buckets_all: Counter[str] = Counter()
    for r in valid:
        for k, v in r["rework_sec"].items():
            rework_totals[k] += v
        sbx_reasons_all.update(r.get("sandbox_reasons") or {})
        sbx_cmds_all.update(r.get("sandbox_cmd_prefixes") or {})
        ws_fails_all.update(r.get("ws_cli_fails") or {})
        check_fails_all.update(r.get("check_fail_reasons") or {})
        rg_buckets_all.update(r.get("read_guard_buckets") or {})

    # 按非思考工程摩擦对主会话打分，供 ws audit digest 抽样给 AI 精读
    top_op_sessions = []
    for r in mains:
        cmd_fails_n = sum(1 for c in r["cmd_events"] if c["exit_code"] != 0)
        op_score = (
            cmd_fails_n * 2
            + r["sandbox_blocks"] * 2
            + r["read_guard_blocks"] * 2
            + r["mode_guard_blocks"] * 4
            + r["edit_mismatches"] * 3
            + r["ask_question_count"] * 5
        )
        top_op_sessions.append(
            {
                "key": r["key"],
                "source": r["source"],
                "cid": r["cid"],
                "project": r["project"],
                "op_score": op_score,
                "steps": r["analyzed_steps"],
                "cmd_fails": cmd_fails_n,
                "sandbox_blocks": r["sandbox_blocks"],
                "read_guard_blocks": r["read_guard_blocks"],
                "mode_guard_blocks": r["mode_guard_blocks"],
                "edit_mismatches": r["edit_mismatches"],
            }
        )
    top_op_sessions.sort(key=lambda x: x["op_score"], reverse=True)

    total_in = sum(r["total_in"] for r in valid)
    total_cache = sum(r["total_cache"] for r in valid)
    total_out = sum(r["total_out"] for r in valid)
    cache_ratio = round(total_cache / max(total_in + total_cache, 1) * 100.0, 1)

    skill_counts: Counter[str] = Counter()
    pb_index_reads = 0
    pb_card_reads: Counter[str] = Counter()
    for r in valid:
        for sk in r["skills"]:
            skill_counts[sk] += 1
        lr = r.get("learning") or {}
        pb_index_reads += int(lr.get("playbook_index_reads") or 0)
        pb_card_reads.update(lr.get("playbook_card_reads") or {})

    all_hub_cards = list_hub_playbook_cards()
    cold_cards = [c for c in all_hub_cards if pb_card_reads.get(c, 0) == 0]
    biz_distill_mains = [
        r for r in mains
        if r["project"] != HUB_ROOT.name and bool((r.get("learning") or {}).get("has_distill"))
    ]
    distill_total = len(biz_distill_mains)
    distill_with_skill = sum(1 for r in biz_distill_mains if (r.get("learning") or {}).get("has_compound_learn"))
    distill_with_mod_agents = sum(1 for r in biz_distill_mains if (r.get("learning") or {}).get("edited_mod_agents"))
    distill_with_rules = sum(1 for r in biz_distill_mains if (r.get("learning") or {}).get("edited_harness_rules"))
    hub_wl_health = load_hub_watchlist_health(state_dir)

    return {
        "meta": meta,
        "overview": {
            "analyzed_sessions": len(valid),
            "main_sessions": len(mains),
            "subagent_sessions": len(subs),
            "new_sessions": sum(1 for r in valid if r["delta_mode"] == "new"),
            "resumed_sessions": sum(1 for r in valid if r["delta_mode"] == "resumed"),
            "total_steps": sum(r["analyzed_steps"] for r in valid),
            "total_user_turns": len(all_turns),
            "total_in_tokens": total_in,
            "total_cache_tokens": total_cache,
            "total_out_tokens": total_out,
            "cache_hit_ratio_pct": cache_ratio,
            "main_over_120k": sum(1 for r in mains if r["max_ctx"] > 120_000),
            "main_over_250k": sum(1 for r in mains if r["max_ctx"] > 250_000),
        },
        "latency": {
            "total_node_sec": round(total_node_sec, 1),
            "breakdown": {
                "model_think_sec": round(total_think_sec, 1),
                "model_stream_sec": round(total_stream_sec, 1),
                "run_command_sec": round(total_cmd_sec, 1),
                "file_io_sec": round(total_file_sec, 1),
                "other_tools_sec": round(total_other_tool_sec, 1),
                "approval_wait_sec": round(total_approval_sec, 1),
                "compaction_sec": round(total_compaction_sec, 1),
            },
            "think_by_ctx": think_ctx_rows,
            "by_tool": tool_rows[:18],
            "by_cmd_family": cmd_fam_rows,
            "top_slow_commands": sorted(cmd_events, key=lambda x: x["sec"], reverse=True)[:15],
            "top_slow_thinks": sorted(think_events, key=lambda x: x["sec"], reverse=True)[:10],
            "top_slow_turns": sorted(all_turns, key=lambda x: x["active_sec"], reverse=True)[:10],
            "subagents": {
                "count": len(subs),
                "light_model_count": sub_light,
                "top_tier_count": len(subs) - sub_light,
                "models": dict(sub_models.most_common(8)),
                "p50_wall_sec": round(percentile(sub_walls, 50), 1),
                "p90_wall_sec": round(percentile(sub_walls, 90), 1),
                "total_wall_sec": round(sum(sub_walls), 1),
                "top_slow": top_slow_subs,
            },
        },
        "friction": {
            "read_guard_blocks": sum(r["read_guard_blocks"] for r in valid),
            "mode_guard_blocks": sum(r["mode_guard_blocks"] for r in valid),
            "harness_guard_fails": sum(r["harness_guard_fails"] for r in valid),
            "edit_mismatches": sum(r["edit_mismatches"] for r in valid),
            "sandbox_blocks": sum(r["sandbox_blocks"] for r in valid),
            "sandbox_retry_pairs": sum(r["sandbox_retry_pairs"] for r in valid),
            "ask_question_calls": sum(r["ask_question_count"] for r in valid),
            "compactions": sum(r["compactions"] for r in valid),
            "approval_prompts": sum(r["approval_count"] for r in valid),
            "error_steps": sum(r["error_steps"] for r in valid),
            "rework_sec": {k: round(v, 1) for k, v in rework_totals.items()},
            "operational_drilldown": {
                "sandbox_reasons": dict(sbx_reasons_all.most_common(10)),
                "sandbox_top_cmds": dict(sbx_cmds_all.most_common(10)),
                "ws_cli_fails": dict(ws_fails_all.most_common(12)),
                "check_fail_reasons": dict(check_fails_all.most_common(10)),
                "read_guard_buckets": dict(rg_buckets_all.most_common(10)),
            },
            "top_op_friction_sessions": top_op_sessions[:12],
            "corrections_count": len(all_corrections),
            "correction_samples": all_corrections[:15],
        },
        "skills": dict(skill_counts.most_common(20)),
        "learning_health": {
            "playbook_index_reads": pb_index_reads,
            "playbook_card_reads": dict(pb_card_reads.most_common(20)),
            "cold_playbook_cards": cold_cards,
            "biz_distill_sessions": distill_total,
            "distill_with_compound_learn": distill_with_skill,
            "distill_with_mod_agents": distill_with_mod_agents,
            "distill_with_harness_rules": distill_with_rules,
            "hub_watchlist_ready": hub_wl_health["ready"],
            "hub_watchlist_watching_count": hub_wl_health["watching_count"],
        },
        "projects": project_rows,
    }


def render_markdown_report(summary: dict[str, Any]) -> str:
    m = summary["meta"]
    ov = summary["overview"]
    lat = summary["latency"]
    br = lat["breakdown"]
    fr = summary["friction"]
    total_sec = max(lat["total_node_sec"], 0.1)

    def pct(v: float) -> str:
        return f"{v / total_sec * 100.0:.1f}%"

    lines: list[str] = [
        f"# 母仓跨会话工作流与耗时复盘报告（Batch `{m['batch_id']}`）",
        "",
        f"> 生成时间：{m['generated_at']} | 数据源：{', '.join(m['sources'])} | 水位状态：`{m['watermark_state']}`",
        "> 本报告已脱敏，存于库外状态目录，仅用于反哺 `agent-harness` 母仓工作流优化，绝不影响业务仓。",
        "",
        "## 一、批次总览与水位过滤",
        "",
        f"- **本批新分析**：**{ov['analyzed_sessions']}** 个会话（主会话 **{ov['main_sessions']}** / 子代理 **{ov['subagent_sessions']}**；全新 {ov['new_sessions']}，续聊增量 {ov['resumed_sessions']}），覆盖 **{fmt_int(ov['total_steps'])}** 步 / **{ov['total_user_turns']}** 轮用户输入。",
        f"- **水位跳过**：已审零重扫 **{m['skipped_reviewed']}** 个，历史基线跳过 **{m['skipped_baseline']}** 个，活跃冷静期暂缓 **{m['deferred_active']}** 个（<{m['cooldown_minutes']}m），微幅尾步暂缓 **{m['skipped_minor_tail']}** 个。",
        f"- **上下文与缓存**：总输入 `{fmt_int(ov['total_in_tokens'])}` / 缓存读 `{fmt_int(ov['total_cache_tokens'])}` / 输出 `{fmt_int(ov['total_out_tokens'])}`（缓存命中率 **{ov['cache_hit_ratio_pct']}%**）；主会话峰值 `>120k` 占 **{ov['main_over_120k']}/{ov['main_sessions']}**，`>250k` 占 **{ov['main_over_250k']}/{ov['main_sessions']}**。",
        "",
        "## 二、耗时结构总览（钱与时间花在哪些节点）",
        "",
        f"合计可统计节点耗时：**{fmt_dur(lat['total_node_sec'])}**（已自动剔除单步 >30m 的休眠/离开间隙）：",
        "",
        "| 耗时节点类别 | 累计耗时 | 占比 | 说明 |",
        "| :--- | ---: | ---: | :--- |",
        f"| **模型纯思考 / 规划（参考基线，不降配）** | {fmt_dur(br['model_think_sec'])} | {pct(br['model_think_sec'])} | 保留满血推理质量，仅作耗时基线观察 |",
        f"| **模型代码/参数流式输出（`edit/write` 生成）** | {fmt_dur(br['model_stream_sec'])} | {pct(br['model_stream_sec'])} | 并发工具按真实墙钟去重，反映代码生成输出耗时 |",
        f"| **终端命令执行（`run_command` 墙钟）** | {fmt_dur(br['run_command_sec'])} | {pct(br['run_command_sec'])} | **重点优化面**：测试、门禁、Docker、CLI 失败重试 |",
        f"| **文件读取（`read_file` 墙钟）** | {fmt_dur(br['file_io_sec'])} | {pct(br['file_io_sec'])} | 并发读按批次墙钟去重 |",
        f"| **人工审批 / 越沙箱等待** | {fmt_dur(br['approval_wait_sec'])} | {pct(br['approval_wait_sec'])} | **重点优化面**：共 {fr['approval_prompts']} 次 `BypassSandbox` 等待 |",
        f"| **其他工具（MCP / 搜索 / 派子代理）** | {fmt_dur(br['other_tools_sec'])} | {pct(br['other_tools_sec'])} | 同步调用墙钟（子代理完整墙钟另列 2.6） |",
        f"| **上下文压缩（`CHECKPOINT`）** | {fmt_dur(br['compaction_sec'])} | {pct(br['compaction_sec'])} | 共触发 {fr['compactions']} 次自动压缩 |",
        "",
        "### 2.1 模型思考耗时分布（参考基线，不降配）",
        "",
        "| 上下文窗口区间 | 思考次数 | 累计耗时 | P50 中位 | P90 尾部 | 最慢单步 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in lat["think_by_ctx"]:
        lines.append(
            f"| `{row['bucket']}` | {row['count']} | {fmt_dur(row['total_sec'])} | {fmt_dur(row['p50_sec'])} | {fmt_dur(row['p90_sec'])} | {fmt_dur(row['max_sec'])} |"
        )
    if not lat["think_by_ctx"]:
        lines.append("| (无数据) | 0 | 0s | 0s | 0s | 0s |")

    lines += [
        "",
        "### 2.2 终端命令耗时分布（按命令族）",
        "",
        "| 命令族 | 次数 | 累计耗时 | P50 | P90 | 最慢 | 失败率 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in lat["by_cmd_family"]:
        lines.append(
            f"| `{row['family']}` | {row['count']} | {fmt_dur(row['total_sec'])} | {fmt_dur(row['p50_sec'])} | {fmt_dur(row['p90_sec'])} | {fmt_dur(row['max_sec'])} | {row['fail_rate_pct']}% ({row['fail_count']}) |"
        )
    if not lat["by_cmd_family"]:
        lines.append("| (无命令) | 0 | 0s | 0s | 0s | 0s | 0% |")

    lines += [
        "",
        "### 2.3 工具节点耗时分布（Top 12）",
        "",
        "| 工具名 | 调用次数 | 累计耗时 | P50 | P90 | 最慢 | 报错次数 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in lat["by_tool"][:12]:
        lines.append(
            f"| `{row['tool']}` | {row['count']} | {fmt_dur(row['total_sec'])} | {fmt_dur(row['p50_sec'])} | {fmt_dur(row['p90_sec'])} | {fmt_dur(row['max_sec'])} | {row['errors']} |"
        )

    lines += [
        "",
        "### 2.4 Top 10 最慢单次命令（已脱敏）",
        "",
        "| 耗时 | 退出码 | 项目 | 命令族 | 命令摘要 |",
        "| ---: | ---: | :--- | :--- | :--- |",
    ]
    for c in lat["top_slow_commands"][:10]:
        cmd_clean = c["cmd"].replace("|", "\\|")
        lines.append(f"| {fmt_dur(c['sec'])} | `{c['exit_code']}` | `{c['project']}` | `{c['family']}` | `{cmd_clean}` |")

    lines += [
        "",
        "### 2.5 Top 8 最慢单轮端到端等待（用户输入 → 交付）",
        "",
        "| 总耗时 | 思考 | 写码输出 | 命令 | 读文件 | 审批 | 步数 | 项目 | 首句摘要 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
    ]
    for tr in lat["top_slow_turns"][:8]:
        pr = tr["prompt"].replace("|", "\\|")
        lines.append(
            f"| **{fmt_dur(tr['active_sec'])}** | {fmt_dur(tr['think_sec'])} | {fmt_dur(tr['stream_sec'])} | {fmt_dur(tr['cmd_sec'])} | {fmt_dur(tr['file_sec'])} | {fmt_dur(tr['approval_sec'])} | {tr['steps']} | `{tr['project']}` | {pr} |"
        )

    sa = lat["subagents"]
    lines += [
        "",
        "### 2.6 子代理耗时概览（参考基线，不降配）",
        "",
        f"- 共 **{sa['count']}** 个子代理会话（主力档 {sa['top_tier_count']} / 轻量档 {sa['light_model_count']}）；墙钟总耗时 **{fmt_dur(sa['total_wall_sec'])}**（P50 `{fmt_dur(sa['p50_wall_sec'])}` / P90 `{fmt_dur(sa['p90_wall_sec'])}`）。",
    ]
    if sa["top_slow"]:
        lines += [
            "",
            "| 墙钟耗时 | 步数 | 峰值上下文 | 模型 | 项目 | 会话 |",
            "| ---: | ---: | ---: | :--- | :--- | :--- |",
        ]
        for s in sa["top_slow"][:6]:
            lines.append(
                f"| {fmt_dur(s['wall_sec'])} | {s['steps']} | {fmt_int(s['max_ctx'])} | `{s['model']}` | `{s['project']}` | `{s['source']}:{s['cid']}` |"
            )

    rw = fr["rework_sec"]
    lines += [
        "",
        "## 三、工作流摩擦税与规则漂移",
        "",
        "| 摩擦 / 违规信号 | 命中次数 | 估算浪费耗时 | 优化线索 |",
        "| :--- | ---: | ---: | :--- |",
        f"| `read_guard` 大文件拦截 | {fr['read_guard_blocks']} | {fmt_dur(rw.get('read_guard', 0))} | 高频撞墙说明应优化提示或先查行号习惯 |",
        f"| `edit_file` 目标文本不匹配 | {fr['edit_mismatches']} | {fmt_dur(rw.get('edit_mismatch', 0))} | 常伴随压缩后未重读或上下文漂移 |",
        f"| `mode_guard` 阶段门禁拦截 | {fr['mode_guard_blocks']} | {fmt_dur(rw.get('mode_guard', 0))} | 区分真防抢跑 vs 误伤场景 |",
        f"| `run_command` 失败命令耗时 | - | {fmt_dur(rw.get('failed_cmd', 0))} | 含退出码非 0 命令的纯消耗 |",
        f"| 沙箱拦截 / 紧随提权重试 | {fr['sandbox_blocks']} / {fr['sandbox_retry_pairs']} | {fmt_dur(rw.get('sandbox_block', 0))} | 检查能否提前拆步或规避重复试错 |",
        f"| `ask_question` 违规弹框 | {fr['ask_question_calls']} | - | 规则明确禁弹简短提问框，口头规则已漂移 |",
        f"| 自动上下文压缩（`CHECKPOINT`） | {fr['compactions']} | {fmt_dur(br['compaction_sec'])} | 观察是否未及时提示 `/compact` 导致拖慢 |",
    ]

    dd = fr.get("operational_drilldown") or {}
    sbx_r = dd.get("sandbox_reasons") or {}
    sbx_c = dd.get("sandbox_top_cmds") or {}
    ws_f = dd.get("ws_cli_fails") or {}
    chk_f = dd.get("check_fail_reasons") or {}
    rg_b = dd.get("read_guard_buckets") or {}
    if sbx_r or ws_f or chk_f or rg_b:
        lines += ["", "### 3.1 非思考节点根因下钻（沙箱 / CLI / 门禁 / Read Guard）", ""]
        if sbx_r:
            r_str = "、".join(f"`{k}` ({v})" for k, v in sbx_r.items())
            lines.append(f"- **沙箱撞墙分类**：{r_str}")
        if sbx_c:
            c_str = "、".join(f"`{k}` ({v})" for k, v in list(sbx_c.items())[:6])
            lines.append(f"- **沙箱高频命令前缀**：{c_str}")
        if ws_f:
            w_str = "、".join(f"`{k}` ({v})" for k, v in list(ws_f.items())[:6])
            lines.append(f"- **`ws-cli` 失败分布**：{w_str}")
        if chk_f:
            ch_str = "、".join(f"`{k}` ({v})" for k, v in chk_f.items())
            lines.append(f"- **`scripts/check` / `ws check` 非零退出归因**：{ch_str}")
        if rg_b:
            rg_str = "、".join(f"`{k}` ({v})" for k, v in rg_b.items())
            lines.append(f"- **`read_guard` 拦截区间分布**：{rg_str}")

    lines += [
        "",
        "## 四、按项目分布（仅观察归因，不改动任何下游仓）",
        "",
        "| 项目 | 类型 | 主/子会话 | 步数 | 思考耗时 | 命令耗时 | read_guard | mode_guard | edit失配 | 压缩 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for p in summary["projects"][:15]:
        tag = "已挂工作流" if p["managed"] else "其他"
        lines.append(
            f"| `{p['project']}` | {tag} | {p['main']}/{p['sub']} | {p['steps']} | {fmt_dur(p['think_sec'])} | {fmt_dur(p['cmd_sec'])} | {p['read_guard']} | {p['mode_guard']} | {p['edit_err']} | {p['compactions']} |"
        )

    if summary["skills"]:
        sk_str = "、".join(f"`{k}` ({v})" for k, v in list(summary["skills"].items())[:12])
        lines += ["", "## 五、技能真实激活热度", "", f"- {sk_str}"]

    lh = summary.get("learning_health") or {}
    has_lh = bool(
        lh.get("playbook_index_reads")
        or lh.get("playbook_card_reads")
        or lh.get("biz_distill_sessions")
        or lh.get("hub_watchlist_ready")
        or lh.get("hub_watchlist_watching_count")
    )
    if has_lh:
        lines += ["", "### 5.1 沉淀质量与错法卡命中体检", ""]
        pb_cards = lh.get("playbook_card_reads") or {}
        cold_cards = lh.get("cold_playbook_cards") or []
        if lh.get("playbook_index_reads") or pb_cards:
            hot_str = "、".join(f"`{k}` ({v})" for k, v in list(pb_cards.items())[:10]) if pb_cards else "无"
            lines.append(f"- **母仓错法卡命中**：`INDEX.md` 读取 {lh.get('playbook_index_reads', 0)} 次；卡片读取：{hot_str}")
            if cold_cards:
                cold_str = "、".join(f"`{c}`" for c in cold_cards[:10])
                lines.append(f"- **本批 0 命中冷卡（定期评估合并或退场）**：{cold_str}")
        dtot = int(lh.get("biz_distill_sessions") or 0)
        if dtot > 0:
            lines.append(
                f"- **业务收线沉淀结构**：共 {dtot} 次收线｜加载 `compound-learn` {lh.get('distill_with_compound_learn', 0)}/{dtot}｜"
                f"改模块 `AGENTS.md` {lh.get('distill_with_mod_agents', 0)}/{dtot} vs 改 `.harness-rules.json` {lh.get('distill_with_harness_rules', 0)}/{dtot}"
            )
        wl_ready = lh.get("hub_watchlist_ready") or []
        wl_watching = int(lh.get("hub_watchlist_watching_count") or 0)
        if wl_ready or wl_watching:
            lines.append(f"- **母仓观察单**：待晋升（`count >= 2`）**{len(wl_ready)}** 项，观察中（`1/2`）{wl_watching} 项")
            for item in wl_ready[:8]:
                lines.append(f"  - `[待晋升 x{item['count']}]` `{item['slug']}`: {item['summary']}")

    if fr["correction_samples"]:
        lines += ["", f"## 六、用户纠偏高信号抽样（共 {fr['corrections_count']} 条，展示前 {len(fr['correction_samples'])} 条）", ""]
        for c in fr["correction_samples"]:
            lines.append(f"- `[{c['label']}]` `{c['project']}` (`{c['source']}:{c['cid']}`): {c['text']}")

    lines += [
        "",
        "---",
        "### 下一步（AI 定性精读 + 两段水位确认）",
        "- 如需 AI 深度精读本批高摩擦/慢节点具体会话（不止看统计表），运行 `./bin/ws audit digest --top 6` 导出脱敏剧情摘要；",
        f"- 审阅完本报告并落盘你认可的母仓优化后，运行 `./bin/ws audit mark-reviewed` 推进水位表（Batch `{m['batch_id']}`），下次扫描将彻底跳过这批会话。",
    ]
    return "\n".join(lines) + "\n"


def load_watermark(state_dir: Path) -> dict[str, Any]:
    wm_path = state_dir / "watermark.json"
    data = load_json(wm_path, None)
    if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
        return data
    return {
        "version": 1,
        "initialized_at": None,
        "last_scan_at": None,
        "last_reviewed_at": None,
        "sessions": {},
    }


def save_watermark(state_dir: Path, wm: dict[str, Any]) -> None:
    atomic_write_json(state_dir / "watermark.json", wm)


def apply_baseline(
    items: list[dict[str, Any]],
    wm: dict[str, Any],
    days: float,
    now_ts: float,
) -> int:
    cutoff = now_ts - days * 86400.0
    sessions = wm["sessions"]
    added = 0
    for it in items:
        if it["key"] in sessions:
            continue
        if it["mtime"] < cutoff:
            mstep = quick_max_step(it["path"])
            sessions[it["key"]] = {
                "source": it["source"],
                "cid": it["cid"],
                "status": "baseline_skipped",
                "reviewed_step": mstep,
                "reviewed_size": it["size"],
                "reviewed_mtime": round(it["mtime"], 3),
                "reviewed_at": now_iso(),
                "batch_id": "baseline",
            }
            added += 1
    if not wm.get("initialized_at"):
        wm["initialized_at"] = now_iso()
    return added


def cmd_init_config(args: argparse.Namespace) -> int:
    cfg_path = resolve_config_path(args.config)
    if cfg_path.is_file() and not args.force:
        print(f"配置文件已存在：{cfg_path}（如需覆盖请追加 --force）")
        return 0

    sources: list[dict[str, str]] = []
    if args.source:
        for spec in args.source:
            if "=" not in spec:
                print(f"错误：--source 格式须为 NAME=PATH，收到：{spec}", file=sys.stderr)
                return 1
            name, raw_p = spec.split("=", 1)
            sources.append({"name": name.strip(), "adapter": "antigravity", "path": raw_p.strip()})
    else:
        sources = discover_default_sources()

    cfg = {
        "version": 1,
        "sources": sources,
        "cooldown_minutes": int(args.cooldown),
        "resume_min_new_steps": int(args.resume_min_steps),
        "baseline_days": int(args.baseline_days),
        "exclude_self_env": True,
    }
    atomic_write_json(cfg_path, cfg)
    print(f"已写入库外审计配置：{cfg_path}")
    if sources:
        for s in sources:
            print(f"  - {s['name']} ({s['adapter']}): {s['path']}")
    else:
        print("  [提示] 未自动探测到默认日志目录，请手动编辑 sources 或传入 --source NAME=PATH")
    return 0


def cmd_baseline(args: argparse.Namespace) -> int:
    cfg_path = resolve_config_path(args.config)
    state_dir = resolve_state_dir(args.state_dir)
    cfg = load_json(cfg_path, None)
    if not cfg:
        print(f"错误：未找到配置文件 {cfg_path}，请先运行 `ws audit init-config`。", file=sys.stderr)
        return 1
    days = float(args.days if args.days is not None else cfg.get("baseline_days", 7))
    items = iter_source_transcripts(cfg)
    wm = load_watermark(state_dir)
    added = apply_baseline(items, wm, days=days, now_ts=time.time())
    save_watermark(state_dir, wm)
    print(f"基线已更新：将 {added} 个超过 {days:g} 天未活跃的旧会话记为 baseline_skipped（水位表总计 {len(wm['sessions'])} 条）。")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg_path = resolve_config_path(args.config)
    state_dir = resolve_state_dir(args.state_dir)
    cfg = load_json(cfg_path, None)
    wm = load_watermark(state_dir)
    pending = load_json(state_dir / "pending_batch.json", None)

    print("=== 母仓会话审计状态（库外存储，零下游影响）===")
    print(f"  配置文件: {cfg_path} ({'存在' if cfg else '未初始化'})")
    print(f"  状态目录: {state_dir}")
    sessions = wm.get("sessions") or {}
    c_status = Counter(v.get("status", "unknown") for v in sessions.values())
    print(
        f"  水位记录: 总计 {len(sessions)} 条（已审 reviewed={c_status['reviewed']}, 历史基线跳过 baseline_skipped={c_status['baseline_skipped']}）"
    )
    if wm.get("last_scan_at"):
        print(f"  最近扫描: {wm['last_scan_at']} | 最近确认水位: {wm.get('last_reviewed_at') or '尚未确认'}")
    if pending:
        print(
            f"  [待确认批次] batch={pending.get('batch_id')}（涵盖 {len(pending.get('sessions') or {})} 个会话）-> 审阅完运行 `ws audit mark-reviewed`"
        )
        if pending.get("report_md"):
            print(f"  报告路径: {pending['report_md']}")

    if cfg:
        print("  已配置日志源:")
        for s in cfg.get("sources") or []:
            p = Path(s["path"]).expanduser()
            print(f"    - {s['name']}: {s['path']} ({'就绪' if p.is_dir() else '目录不存在'})")
        try:
            items = iter_source_transcripts(cfg)
            now_ts = time.time()
            cooldown_sec = float(cfg.get("cooldown_minutes", 30)) * 60.0
            new_cnt = 0
            resumed_cnt = 0
            cool_cnt = 0
            for it in items:
                ent = sessions.get(it["key"])
                if ent and it["size"] <= ent.get("reviewed_size", -1) and it["mtime"] <= ent.get("reviewed_mtime", 0) + 1.0:
                    continue
                if now_ts - it["mtime"] < cooldown_sec:
                    cool_cnt += 1
                    continue
                if ent:
                    resumed_cnt += 1
                else:
                    new_cnt += 1
            print(f"  当前待扫概览: 候选全新 {new_cnt} 个，候选续聊变化 {resumed_cnt} 个，冷静期暂缓 {cool_cnt} 个")
        except PermissionError as exc:
            print(f"  [提示] 暂未探测实时待扫数：{exc}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    cfg_path = resolve_config_path(args.config)
    state_dir = resolve_state_dir(args.state_dir)
    cfg = load_json(cfg_path, None)
    if not cfg:
        print(f"错误：未找到配置文件 {cfg_path}，请先运行 `ws audit init-config`。", file=sys.stderr)
        return 1

    now_ts = time.time()
    cooldown_min = float(args.cooldown if args.cooldown is not None else cfg.get("cooldown_minutes", 30))
    cooldown_sec = max(0.0, cooldown_min * 60.0)
    resume_min = int(args.resume_min_steps if args.resume_min_steps is not None else cfg.get("resume_min_new_steps", 10))
    baseline_days = float(args.baseline_days if args.baseline_days is not None else cfg.get("baseline_days", 7))

    items = iter_source_transcripts(cfg)
    wm = load_watermark(state_dir)
    wm_existed = (state_dir / "watermark.json").is_file()

    if not wm_existed and baseline_days > 0:
        apply_baseline(items, wm, days=baseline_days, now_ts=now_ts)
        save_watermark(state_dir, wm)

    # 识别当前活跃会话自身（若有），避免把正在复盘的自己混入统计
    self_cids: set[str] = set()
    if not args.include_self and cfg.get("exclude_self_env", True):
        for env_k in ("ANTIGRAVITY_CONVERSATION_ID", "AGY_CONVERSATION_ID"):
            v = os.environ.get(env_k)
            if v:
                self_cids.add(v.strip())
        if args.exclude_cid:
            for c in args.exclude_cid:
                self_cids.add(c.strip())

    sessions_wm = wm["sessions"]
    skipped_reviewed = 0
    skipped_baseline = 0
    deferred_active = 0
    skipped_minor_tail = 0

    candidates: list[tuple[dict[str, Any], int, str]] = []
    for it in items:
        if it["cid"] in self_cids:
            deferred_active += 1
            continue
        ent = sessions_wm.get(it["key"])
        # O(1) 快速跳过：文件尺寸与修改时间均未超过已审/基线水位
        if ent is not None and it["size"] <= ent.get("reviewed_size", -1) and it["mtime"] <= ent.get("reviewed_mtime", 0) + 1.0:
            if ent.get("status") == "baseline_skipped":
                skipped_baseline += 1
            else:
                skipped_reviewed += 1
            continue

        # 冷静期暂缓进行中会话
        if cooldown_sec > 0 and (now_ts - it["mtime"]) < cooldown_sec:
            deferred_active += 1
            continue

        if ent is None:
            candidates.append((it, -1, "new"))
        else:
            prev_step = int(ent.get("reviewed_step", -1))
            cur_max = quick_max_step(it["path"])
            delta_steps = cur_max - prev_step
            if delta_steps <= 0:
                if ent.get("status") == "baseline_skipped":
                    skipped_baseline += 1
                else:
                    skipped_reviewed += 1
                continue
            if delta_steps < resume_min:
                skipped_minor_tail += 1
                continue
            candidates.append((it, prev_step, "resumed"))

    # 按最近活跃时间倒序，支持 --limit 限流
    candidates.sort(key=lambda x: x[0]["mtime"], reverse=True)
    if args.limit and args.limit > 0:
        candidates = candidates[: args.limit]

    batch_id = datetime.now().astimezone().strftime("%Y-%m-%d-%H%M%S")
    if not candidates:
        wm["last_scan_at"] = now_iso()
        save_watermark(state_dir, wm)
        print(
            f"无新增待分析会话（已审跳过 {skipped_reviewed}，历史基线跳过 {skipped_baseline}，冷静期暂缓 {deferred_active}，微幅尾步 {skipped_minor_tail}）。"
        )
        return 0

    results: list[dict[str, Any]] = []
    pending_sessions: dict[str, dict[str, Any]] = {}
    for it, start_after, delta_mode in candidates:
        res = analyze_session(it, start_after_step=start_after, delta_mode=delta_mode)
        results.append(res)
        pending_sessions[it["key"]] = {
            "source": it["source"],
            "cid": it["cid"],
            "kind": res["kind"],
            "project": res["project"],
            "status": "reviewed",
            "reviewed_step": res["max_step"],
            "reviewed_size": it["size"],
            "reviewed_mtime": round(it["mtime"], 3),
            "batch_id": batch_id,
        }

    registered_projects = load_registered_project_names()
    wm_state = "auto-marked (已自动推进)" if args.auto_mark else "pending (待 mark-reviewed 确认推进)"
    meta = {
        "batch_id": batch_id,
        "generated_at": now_iso(),
        "sources": [s["name"] for s in (cfg.get("sources") or [])],
        "cooldown_minutes": cooldown_min,
        "resume_min_new_steps": resume_min,
        "skipped_reviewed": skipped_reviewed,
        "skipped_baseline": skipped_baseline,
        "deferred_active": deferred_active,
        "skipped_minor_tail": skipped_minor_tail,
        "watermark_state": wm_state,
    }
    summary = aggregate_batch(results, meta=meta, registered_projects=registered_projects, state_dir=state_dir)
    md_text = render_markdown_report(summary)

    reports_dir = state_dir / "reports"
    report_md_path = reports_dir / f"{batch_id}-audit.md"
    latest_md_path = reports_dir / "latest.md"
    latest_json_path = reports_dir / "latest.json"
    atomic_write_text(report_md_path, md_text)
    atomic_write_text(latest_md_path, md_text)
    atomic_write_json(latest_json_path, summary)

    wm["last_scan_at"] = now_iso()
    if args.auto_mark:
        now_str = now_iso()
        for k, ent in pending_sessions.items():
            ent["reviewed_at"] = now_str
            wm["sessions"][k] = ent
        wm["last_reviewed_at"] = now_str
        save_watermark(state_dir, wm)
        pending_file = state_dir / "pending_batch.json"
        if pending_file.exists():
            pending_file.unlink()
    else:
        save_watermark(state_dir, wm)
        atomic_write_json(
            state_dir / "pending_batch.json",
            {
                "version": 1,
                "batch_id": batch_id,
                "created_at": now_iso(),
                "report_md": str(report_md_path),
                "sessions": pending_sessions,
            },
        )

    ov = summary["overview"]
    lat = summary["latency"]
    br = lat["breakdown"]
    fr = summary["friction"]
    print(f"=== 母仓会话审计完成（Batch {batch_id}）===")
    print(
        f"  本批分析: {ov['analyzed_sessions']} 会话（主 {ov['main_sessions']} / 子 {ov['subagent_sessions']}；新 {ov['new_sessions']} / 续聊 {ov['resumed_sessions']}）| 跳过已审 {skipped_reviewed} / 基线 {skipped_baseline} / 冷静期 {deferred_active}"
    )
    print(
        f"  耗时拆解: 总 {fmt_dur(lat['total_node_sec'])} = 思考 {fmt_dur(br['model_think_sec'])} + 写码流 {fmt_dur(br['model_stream_sec'])} + 命令 {fmt_dur(br['run_command_sec'])} + 读文件 {fmt_dur(br['file_io_sec'])} + 审批 {fmt_dur(br['approval_wait_sec'])} + 压缩 {fmt_dur(br['compaction_sec'])}"
    )
    print(
        f"  摩擦摘要: read_guard={fr['read_guard_blocks']}, mode_guard={fr['mode_guard_blocks']}, edit失配={fr['edit_mismatches']}, ask_question={fr['ask_question_calls']}, 压缩={fr['compactions']}"
    )
    print(f"  报告路径: {report_md_path}")
    print(f"  最新软读: {latest_md_path}")
    if not args.auto_mark:
        print("  水位提示: 审阅并落盘改进后运行 `ws audit mark-reviewed` 锁定本批水位，下次将跳过已分析会话。")
    return 0


def build_session_digest_md(
    tf: Path,
    source: str,
    cid: str,
    project: str,
    rank: int,
    max_lines: int = 240,
) -> str:
    """将单个高摩擦主会话浓缩为脱敏的时间线剧情摘要，供 AI 深度定性分析具体卡点。"""
    lines = read_transcript_lines(tf)
    out: list[str] = [
        f"# 会话剧情摘要 #{rank}: `{project}` ({source}:{cid[:8]})",
        "",
    ]
    n = len(lines)
    i = 0
    while i < n:
        obj = lines[i]
        t = str(obj.get("type") or "")
        sidx = obj.get("step_index", i)
        ts = str(obj.get("created_at") or "")[11:19]
        c = obj.get("content") or ""
        if not isinstance(c, str):
            c = ""
        if t == "USER_INPUT":
            m = USER_REQ_RE.search(c)
            out.append(f"\n[Step {sidx} {ts}] USER: {redact_text(m.group(1) if m else c, 200)}")
            i += 1
            continue
        if t == "CHECKPOINT":
            out.append(f"[Step {sidx} {ts}] *** CHECKPOINT (COMPACTION) ***")
            i += 1
            continue
        if t == "PLANNER_RESPONSE":
            tcs = [tc for tc in (obj.get("tool_calls") or []) if isinstance(tc, dict)]
            if not tcs:
                reply = redact_text(c, 150)
                if reply:
                    out.append(f"[Step {sidx} {ts}] AI: {reply}")
                i += 1
                continue
            generics: list[dict[str, Any]] = []
            j = i + 1
            while j < n and len(generics) < len(tcs):
                nt = str(lines[j].get("type") or "")
                if nt == "GENERIC":
                    generics.append(lines[j])
                elif nt in ("PLANNER_RESPONSE", "USER_INPUT", "CHECKPOINT"):
                    break
                j += 1
            for k, g in enumerate(generics):
                tc = tcs[k]
                tn = str(tc.get("name") or "")
                args_d = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                gc = g.get("content") or ""
                if not isinstance(gc, str):
                    gc = ""
                gstatus = str(g.get("status") or "")
                h1, h2 = parse_tool_header_times(gc)
                dur, _ = safe_duration(h1, h2)
                is_rg = "[Read Guard]" in gc[:500]
                is_mg = "[Mode Gate" in gc[:500]
                is_sbx = ("sandbox errors" in gc or "Operation not permitted" in gc) and tn == "run_command"
                ex_m = EXIT_CODE_RE.search(gc)
                ec = int(ex_m.group(1)) if ex_m else (1 if gstatus == "ERROR" else 0)
                is_bp = unquote_arg(args_d.get("BypassSandbox")) is True

                if tn == "ask_question":
                    out.append(f"  [Step {sidx} {ts}] ASK_QUESTION: {redact_text(json.dumps(args_d, ensure_ascii=False), 140)}")
                elif tn == "invoke_subagent":
                    out.append(f"  [Step {sidx} {ts}] SUBAGENT role={redact_text(str(unquote_arg(args_d.get('Role')) or ''), 60)}")
                elif is_rg:
                    out.append(f"  [Step {sidx} {ts}] READ_GUARD: {redact_text(str(unquote_arg(args_d.get('Path')) or ''), 70)} | {redact_text(gc.split('[Read Guard]')[-1], 100)}")
                elif is_mg:
                    out.append(f"  [Step {sidx} {ts}] MODE_GUARD[{tn}]: {redact_text(gc.split('[Mode Gate')[-1], 120)}")
                elif tn == "run_command" and (ec != 0 or is_sbx or is_bp or dur >= 10.0 or "scripts/check" in str(args_d) or "/bin/ws" in str(args_d)):
                    cmd_s = redact_text(str(unquote_arg(args_d.get("CommandLine")) or ""), 110)
                    tags = []
                    if is_sbx:
                        tags.append("SBX")
                    if is_bp:
                        tags.append("BYPASS")
                    if ec != 0:
                        tags.append(f"EXIT={ec}")
                    if dur >= 8.0:
                        tags.append(f"{dur:.0f}s")
                    tag_s = ",".join(tags) if tags else f"OK {dur:.0f}s"
                    tail = redact_text(gc.split("Command output:")[-1][-130:] if "Command output:" in gc else gc[-130:], 110)
                    out.append(f"  [Step {sidx} {ts}] CMD[{tag_s}]: {cmd_s}" + (f" -> {tail}" if (ec != 0 or is_sbx) else ""))
                elif gstatus == "ERROR":
                    out.append(f"  [Step {sidx} {ts}] ERR[{tn}]: {redact_text(gc, 120)}")
            i = j
            continue
        i += 1

    if max_lines > 20 and len(out) > max_lines:
        head_n = max_lines // 2
        tail_n = max_lines - head_n
        out = out[:head_n] + [f"\n... ({len(out) - max_lines} middle lines omitted) ...\n"] + out[-tail_n:]
    return "\n".join(out) + "\n"


def cmd_digest(args: argparse.Namespace) -> int:
    cfg_path = resolve_config_path(args.config)
    state_dir = resolve_state_dir(args.state_dir)
    cfg = load_json(cfg_path, None)
    if not cfg:
        print(f"错误：未找到配置文件 {cfg_path}，请先运行 `ws audit init-config`。", file=sys.stderr)
        return 1
    latest = load_json(state_dir / "reports" / "latest.json", None)
    if not latest:
        print("错误：尚未找到最近一次扫描结果（reports/latest.json），请先运行 `ws audit scan`。", file=sys.stderr)
        return 1

    source_roots = {str(s["name"]): Path(str(s["path"])).expanduser() for s in (cfg.get("sources") or []) if s.get("path")}
    candidates = list((latest.get("friction") or {}).get("top_op_friction_sessions") or [])
    if not candidates:
        print("当前批次无主会话可导出剧情摘要。")
        return 0

    top_n = max(1, int(args.top))
    max_per_proj = max(1, int(args.max_per_project))
    max_lines = max(40, int(args.max_lines))

    picked = []
    proj_cnt: Counter[str] = Counter()
    for c in candidates:
        p = str(c.get("project") or "(unknown)")
        if proj_cnt[p] >= max_per_proj:
            continue
        picked.append(c)
        proj_cnt[p] += 1
        if len(picked) >= top_n:
            break

    batch_id = str((latest.get("meta") or {}).get("batch_id") or "latest")
    out_dir = state_dir / "digests" / batch_id
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for idx, c in enumerate(picked, 1):
        root = source_roots.get(str(c["source"]))
        if not root:
            continue
        tf = root / str(c["cid"]) / ".system_generated" / "logs" / "transcript.jsonl"
        if not tf.is_file():
            continue
        md = build_session_digest_md(
            tf,
            source=str(c["source"]),
            cid=str(c["cid"]),
            project=str(c["project"]),
            rank=idx,
            max_lines=max_lines,
        )
        safe_proj = re.sub(r"[^A-Za-z0-9._-]+", "_", str(c["project"]))
        out_file = out_dir / f"{idx:02d}-{safe_proj}-{str(c['cid'])[:8]}.md"
        atomic_write_text(out_file, md)
        written.append(out_file)

    print(f"已导出 {len(written)} 份脱敏会话剧情摘要至：{out_dir}")
    for p in written:
        print(f"  - {p}")
    return 0


def cmd_mark_reviewed(args: argparse.Namespace) -> int:
    state_dir = resolve_state_dir(args.state_dir)
    pending_path = state_dir / "pending_batch.json"
    pending = load_json(pending_path, None)
    if not pending or not isinstance(pending.get("sessions"), dict):
        print("当前没有待确认的审计批次（pending_batch.json 不存在）。")
        return 0

    batch_id = str(pending.get("batch_id") or "")
    if args.batch and args.batch != batch_id:
        print(f"错误：指定批次 `{args.batch}` 与当前待确认批次 `{batch_id}` 不一致。", file=sys.stderr)
        return 1

    wm = load_watermark(state_dir)
    now_str = now_iso()
    updated = 0
    for k, ent in pending["sessions"].items():
        prev = wm["sessions"].get(k)
        # 单调推进水位，绝不倒退
        if prev and int(prev.get("reviewed_step", -1)) > int(ent.get("reviewed_step", -1)):
            continue
        ent_copy = dict(ent)
        ent_copy["reviewed_at"] = now_str
        wm["sessions"][k] = ent_copy
        updated += 1

    wm["last_reviewed_at"] = now_str
    if not wm.get("initialized_at"):
        wm["initialized_at"] = now_str
    save_watermark(state_dir, wm)
    pending_path.unlink(missing_ok=True)
    print(f"水位表已推进：批次 `{batch_id}` 共锁定 {updated} 个会话（水位表累计 {len(wm['sessions'])} 条）。下次扫描将自动跳过。")
    return 0


def cmd_reset_watermark(args: argparse.Namespace) -> int:
    if not args.confirm:
        print("错误：重置水位表为破坏性操作，请显式追加 `--confirm`。", file=sys.stderr)
        return 1
    state_dir = resolve_state_dir(args.state_dir)
    for name in ("watermark.json", "pending_batch.json"):
        p = state_dir / name
        if p.exists():
            p.unlink()
    print(f"已清空水位表与待确认批次：{state_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ws audit",
        description="母仓专属跨会话工作流复盘与节点耗时剖析工具（库外状态，绝不影响下游项目）",
        allow_abbrev=False,
    )
    p.add_argument("--config", default=None, help=f"库外配置文件路径（默认 {DEFAULT_CONFIG_PATH}）")
    p.add_argument("--state-dir", default=None, help=f"库外水位表与报告目录（默认 {DEFAULT_STATE_DIR}）")
    sub = p.add_subparsers(dest="audit_cmd", required=True)

    p_init = sub.add_parser("init-config", help="初始化库外配置文件（自动探测或手动传入 --source）", allow_abbrev=False)
    p_init.add_argument("--source", action="append", default=[], metavar="NAME=PATH", help="显式声明日志源（可重复传参）")
    p_init.add_argument("--baseline-days", type=int, default=7, help="首次基线跳过天数（默认 7 天前直接跳过）")
    p_init.add_argument("--cooldown", type=int, default=30, help="活跃会话冷静期分钟数（默认 30）")
    p_init.add_argument("--resume-min-steps", type=int, default=10, help="续聊老会话触发增量分析的最少新增步数（默认 10）")
    p_init.add_argument("--force", action="store_true", help="覆盖已有配置文件")
    p_init.set_defaults(func=cmd_init_config)

    p_st = sub.add_parser("status", help="查看数据源、水位表统计与待确认批次状态", allow_abbrev=False)
    p_st.set_defaults(func=cmd_status)

    p_base = sub.add_parser("baseline", help="将 N 天前未入表的历史旧会话标记为 baseline_skipped", allow_abbrev=False)
    p_base.add_argument("--days", type=float, default=None, help="基线天数（默认读取配置中的 baseline_days）")
    p_base.set_defaults(func=cmd_baseline)

    p_scan = sub.add_parser("scan", help="按步级水位表增量扫描新会话与续聊片段，生成耗时与摩擦复盘报告", allow_abbrev=False)
    p_scan.add_argument("--cooldown", type=float, default=None, help="覆盖活跃冷静期分钟数（0 表示不暂缓）")
    p_scan.add_argument("--baseline-days", type=float, default=None, help="首次建表时的基线天数（默认读取配置）")
    p_scan.add_argument("--resume-min-steps", type=int, default=None, help="覆盖续聊增量最小步数阈值")
    p_scan.add_argument("--limit", type=int, default=0, help="本次最多分析前 N 个最新会话（0 表示不限）")
    p_scan.add_argument("--auto-mark", action="store_true", help="扫描后立即推进水位表（默认关闭，走两段确认）")
    p_scan.add_argument("--include-self", action="store_true", help="包含当前环境变量指向的会话自身")
    p_scan.add_argument("--exclude-cid", action="append", default=[], help="额外排除指定会话 ID")
    p_scan.set_defaults(func=cmd_scan)

    p_mark = sub.add_parser("mark-reviewed", help="确认已审阅最近一次 scan 批次，推进水位表防重复分析", allow_abbrev=False)
    p_mark.add_argument("--batch", default="", help="可选校验批次号")
    p_mark.set_defaults(func=cmd_mark_reviewed)

    p_dig = sub.add_parser("digest", help="导出本批 Top-N 高摩擦主会话脱敏剧情摘要，供 AI 深度定性精读", allow_abbrev=False)
    p_dig.add_argument("--top", type=int, default=6, help="最多导出几份典型主会话（默认 6）")
    p_dig.add_argument("--max-per-project", type=int, default=2, help="单项目最多抽样数，保证跨项目视角（默认 2）")
    p_dig.add_argument("--max-lines", type=int, default=240, help="单份摘要最大行数（默认 240）")
    p_dig.set_defaults(func=cmd_digest)

    p_rst = sub.add_parser("reset-watermark", help="清空水位表与待确认批次（需 --confirm）", allow_abbrev=False)
    p_rst.add_argument("--confirm", action="store_true", help="确认重置")
    p_rst.set_defaults(func=cmd_reset_watermark)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PermissionError as exc:
        print(f"权限错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
