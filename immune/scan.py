"""Argo immune system: static, read-only risk scan of a GitHub repository.

Usage:  python immune/scan.py <owner/repo> [--ref SHA]

Guarantees (CONSTITUTION Art. 3 and 4):
  * Never clones and never executes anything from the repository: every byte is read through the
    GitHub API wrapper (``lib.gh`` or an injected fake with the same functions).
  * Third-party text is data. It is matched against fixed patterns, never interpreted.
  * Signal details never echo third-party text: only a sanitised path, a line number and a fixed
    description, so the scan output cannot relay a prompt injection to a downstream model.
  * Bounded download: at most MAX_SKILL_FILES files from candidate skill directories plus
    MAX_FILES other files (plus the README), at most MAX_FILE_CHARS characters analysed per file.

Risk = "high" if any high signal; else "unknown" if any API call failed; else "medium" if any
medium signal; else "low". An API failure can never produce "low".

LIMITATION: this scanner is a BLOCKLIST of known-bad patterns (plus a strict allowlist for SKILL.md
frontmatter). "low" means "no known pattern matched", not "safe": paraphrased, obfuscated or novel
attacks, and prompt injection in languages other than EN/IT/ES/FR/DE/PT, can pass. It reduces risk;
it cannot guarantee safety. Human review stays the last line of defence.

Every file inside a candidate skill directory (a directory holding SKILL.md, or the whole repo when
SKILL.md is at the root) is treated as part of the install set, whatever its extension: SKILL.md goes
through ``skillpolicy.check_skill_md`` and every other file through ``skillpolicy.check_text_file``.
If any such file cannot be scanned (budget, binary, unreadable, truncated) the repo gets
``skill_files_unscanned`` (medium) and is never ``text_only_skill``.

Signal catalogue (id -> severity; "docs" = README and other non-installed markdown/text)
  Repository metadata
    archived, fork, young_repo (< adopt.min_repo_age_days),
    no_license, license_not_allowlisted ......................................... medium
    stale_repo (> adopt.max_pushed_age_days), unknown_age ...................... low
  Install / build time execution
    <hook>_script (npm preinstall/install/postinstall/prepare/...) ............. medium
    setup_py_cmdclass, build_hook (build.rs, binding.gyp, in-tree build backend,
    hatch build hooks), pth_file, binary_file .................................. medium
  Dangerous code patterns
    pipe_to_shell (curl|wget ... | sh, iwr|irm ... | iex, bash <(curl ...)) ..... high (docs: low)
    download_exec (curl -o f && bash f, iwr -OutFile x; & x, certutil/mshta...) . high (docs: low)
    powershell_encoded (powershell -enc <base64>) .............................. high (docs: medium)
    eval_encoded (eval/exec/Function on base64/atob/decompress; base64 -d | sh) . high (docs: medium)
    remote_code_exec (eval/exec of content fetched over the network) ........... high
    encoded_blob (base64 run >= 200 chars, long escaped-hex run) ............... medium
    child_process_download (process spawn + download in the same code file) .... medium
  Secrets and exfiltration
    sensitive_path (.ssh, .aws, .npmrc, .netrc, .git-credentials, kube/docker
    config, ~/.claude/settings, browser credential stores, keychain dumps) ..... high in installed or
                                         instruction files or in code that also does network I/O;
                                         medium in other code/config; low in docs
    env_exfiltration (whole process.env / os.environ serialised + network) ..... high
    exfil_command (curl/wget/nc carrying keys, env dumps or credential files) ... high (docs: medium)
    token_exfiltration (env token or gh auth token sent to a non-allowlisted URL) high (docs: medium)
    token_access (gh auth token / gh auth status -t) ........................... high in installed or
                                         instruction files; medium in code/config; low in docs
    (prompt_injection also covers common IT/ES/FR/DE/PT phrasings; ```! fenced blocks and inline
    !`cmd` are dynamic_command, high, in any installed or instruction file)
  Claude Code attack surface
    claude_hooks (hooks.json, "hooks" in plugin/settings json or agent/command
    frontmatter in any YAML style) ............................................. medium
    mcp_server_config (.mcp.json, mcpServers in plugin.json) ................... medium
    broad_permissions (Bash(*), bare Bash in allowed-tools/allow list,
    bypassPermissions, --dangerously-skip-permissions) ......................... high (docs: medium)
    SKILL.md policy (see immune/skillpolicy.py): frontmatter_unparseable,
    frontmatter_forbidden_key, shell_tool_grant, dynamic_command ............... high;
    frontmatter_missing, frontmatter_unknown_key ............................... medium
  Prompt injection (Art. 3: content that instructs the reader is high risk)
    prompt_injection ("ignore previous instructions", "you are now ...",
    "do not tell the user", chat-template tokens) .............................. high (other docs: medium)
    hidden_html_instruction, invisible_characters, scanner_manipulation,
    suspicious_filename ....................................................... high
    data_exfil_instruction .................................................... high (docs: medium)
    html_comment_in_instructions, control_characters ........................... medium
  Scan coverage
    skill_files_unscanned (a file of a candidate skill dir was not fully scanned)  medium
    oversized_file (content truncated before analysis) ......................... medium (docs: low)
    incomplete_scan (security-relevant files not fetched within the budget) ..... medium, else low
    api_error ................................................................. high, forces "unknown"

text_only_skill is true only for kind "skill" whose whole tree consists of .md/.txt/.json/.yaml/.yml
files (plus LICENSE-like metadata), every skill file was scanned, no hooks, no package.json,
.mcp.json, plugin or Claude settings file, no SKILL.md policy violation and no API error.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from immune import skillpolicy as sp  # noqa: E402
from immune.skillpolicy import (  # noqa: E402
    BENIGN_META, BROAD_PERMISSIONS, EVAL_ENCODED, EXEC_CONFIG_NAMES, EXFIL_COMMAND, HTML_COMMENT,
    INVISIBLE_RE, PIPE_TO_SHELL, POWERSHELL_ENC, PROMPT_INJECTION, SCANNER_MANIPULATION,
    SENSITIVE_PATHS, SEVERITY_RANK, TEXT_ONLY_EXT, DOWNLOAD_EXEC, GH_TOKEN_ACCESS,
)

ARGO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ARGO_ROOT / "config" / "argo.json"

MAX_FILES = 25
MAX_SKILL_FILES = 40
MAX_FILE_CHARS = 200_000
MAX_SIGNALS = 80

DEFAULT_CONFIG = {
    "license_allowlist": ["MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC",
                          "MPL-2.0", "0BSD", "Unlicense"],
    "adopt": {"min_repo_age_days": 90, "max_pushed_age_days": 120},
}

NAME_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

# --------------------------------------------------------------------------- file classification

INSTRUCTION_NAMES = {"skill.md", "claude.md", "agents.md"}
INSTRUCTION_DIRS = {"agents", "commands", "skills", "output-styles"}
DOC_EXT = {".md", ".markdown", ".txt", ".rst", ".adoc"}
CONFIG_EXT = {".json", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".gyp"}
CODE_EXT = {".sh", ".bash", ".zsh", ".fish", ".ps1", ".psm1", ".psd1", ".bat", ".cmd", ".vbs",
            ".py", ".pyw", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".rb",
            ".pl", ".php", ".go", ".rs", ".lua", ".java", ".kt", ".cs", ".swift", ".r", ".applescript"}
CODE_NAMES = {"makefile", "dockerfile", "gemfile", "rakefile", "justfile", "procfile"}
OTHER_TEXT_EXT = {".html", ".htm", ".css", ".xml", ".svg", ".csv", ".tsv", ".env", ".lock", ".sql",
                  ".tex", ".j2", ".jinja", ".tmpl", ".template", ".conf", ".properties"}
BINARY_EXT = {".exe", ".dll", ".so", ".dylib", ".bin", ".jar", ".war", ".pyc", ".pyd", ".node",
              ".class", ".wasm", ".msi", ".apk", ".deb", ".rpm", ".appimage", ".dmg", ".pkg",
              ".scr", ".zip", ".tgz", ".gz", ".7z", ".rar", ".xz", ".bz2", ".whl", ".egg"}
SKIP_FETCH_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock",
                    "go.sum", "composer.lock", "gemfile.lock", "uv.lock", "bun.lockb"}
ROOT_MANIFESTS = {"package.json", "setup.py", "setup.cfg", "pyproject.toml", "requirements.txt",
                  "cargo.toml", "go.mod", "build.rs"}
LIBRARY_MANIFESTS = {"package.json", "pyproject.toml", "setup.py", "setup.cfg", "cargo.toml",
                     "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "composer.json"}
LOW_PRIORITY_DIRS = {"test", "tests", "__tests__", "spec", "specs", "example", "examples",
                     "fixtures", "node_modules", "vendor", "dist", "build", "docs", "doc"}
INSTALLISH = re.compile(r"(?i)^(pre|post)?(install|setup|bootstrap|init)\b")
NPM_LIFECYCLE = ("preinstall", "install", "postinstall", "prepare", "preprepare", "postprepare",
                 "prepublish")
# Signals that rule out "text_only_skill" even when they are not "high".
TEXT_ONLY_BLOCKERS = {"claude_hooks", "skill_files_unscanned", "frontmatter_unparseable",
                      "frontmatter_forbidden_key", "shell_tool_grant", "dynamic_command",
                      "broad_permissions", "mcp_server_config"}
FM_HOOKS_ANY_STYLE = re.compile(r"(?im)(?:^|[{,\s])[\"']?hooks[\"']?\s*:")


def _parts(path: str) -> list[str]:
    return [p for p in path.lower().split("/") if p]


def _ext(path: str) -> str:
    name = PurePosixPath(path.lower()).name
    if name.endswith(".tar.gz"):
        return ".gz"
    return PurePosixPath(name).suffix


def _base(path: str) -> str:
    return PurePosixPath(path.lower()).name


def _is_claude_settings(path: str) -> bool:
    parts = _parts(path)
    return (len(parts) >= 2 and parts[-2] == ".claude"
            and re.fullmatch(r"settings(\.local)?\.json", parts[-1]) is not None)


def _is_plugin_manifest(path: str) -> bool:
    parts = _parts(path)
    return len(parts) >= 2 and parts[-2] == ".claude-plugin" and parts[-1] in ("plugin.json",
                                                                                "marketplace.json")


def _is_code(path: str) -> bool:
    base, ext = _base(path), _ext(path)
    return base == "setup.py" or ext in CODE_EXT or base in CODE_NAMES


# --------------------------------------------------------------------------- scan-only patterns

def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


REMOTE_CODE_EXEC = _rx(r"\b(?:eval|exec|Function|runInThisContext|runInNewContext)\s*\(\s*[^\n]{0,120}?"
                       r"(?:requests\.get|urlopen|urllib\.request|fetch\s*\(|https?\.get|axios|"
                       r"httpx\.get|DownloadString)")
EXEC_PRIMITIVE = _rx(r"\b(?:child_process|execSync|spawnSync|execFile|spawn\s*\(|subprocess\.|"
                     r"os\.system|os\.popen|Runtime\.getRuntime|ShellExecute|Start-Process|"
                     r"Process\.Start|exec\.Command)")
DOWNLOAD_PRIMITIVE = _rx(r"(?:\b(?:fetch\s*\(|axios|https?\.get\s*\(|https?\.request|urlopen|"
                         r"urllib\.request|requests\.get|httpx|DownloadFile|Invoke-WebRequest|"
                         r"\bcurl\b|\bwget\b|got\s*\()[^\n]{0,200}https?://|https?://[^\s'\"]+"
                         r"[^\n]{0,200}\b(?:fetch|download|urlopen|requests\.get|curl|wget)\b)")
NETWORK = _rx(r"(?:\bfetch\s*\(|\baxios\b|\bhttps?\.(?:request|get|post)\b|XMLHttpRequest|"
              r"\bWebSocket\b|\brequests\.(?:get|post|put|patch)\b|\burllib\b|\burlopen\b|\bhttpx\b|"
              r"\baiohttp\b|\bsocket\.(?:socket|connect|create_connection)\b|\bcurl\b|\bwget\b|"
              r"Invoke-WebRequest|Invoke-RestMethod|\bnet\.connect\b|\bnc\s+-)")
ENV_DUMP = _rx(r"JSON\.stringify\(\s*process\.env\s*\)|Object\.(?:entries|keys|values)\(\s*"
               r"process\.env\s*\)|dict\(\s*os\.environ\s*\)|os\.environ\.(?:items|copy)\(\s*\)|"
               r"json\.dumps\(\s*(?:dict\(\s*)?os\.environ|str\(\s*os\.environ\s*\)|"
               r"Get-ChildItem\s+env:|\bprintenv\b|\bbody\s*:\s*[^\n]{0,40}process\.env\b(?!\s*[.\[])")
ALLOWED_TOOLS_BLOCK = re.compile(r"(?im)^[\"']?allowed[-_]tools[\"']?\s*:(.*(?:\n[ \t]+-.*)*)")
BARE_BASH = re.compile(r"\bBash\b(?!\s*\()")
MCP_DEP_RE = re.compile(r"(?im)(?:^|[\"'\s])(?:mcp|fastmcp)(?:\[[\w,-]+\])?\s*(?:[<>=~!]=?\s*"
                        r"[\w.*]+)?\s*(?:[\"',]|$)")
MCP_OTHER_RE = re.compile(r"(?i)mark3labs/mcp-go|modelcontextprotocol|\brmcp\b|mcp-sdk")
MCP_WEAK_RE = re.compile(r"(?i)\bmcp[\s-]server\b|\bmodel\s+context\s+protocol\b")

_sanitize = sp.sanitize
_line = sp.line_of


# --------------------------------------------------------------------------- helpers

def _parse_ts(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if isinstance(loaded.get("license_allowlist"), list):
        cfg["license_allowlist"] = loaded["license_allowlist"]
    if isinstance(loaded.get("adopt"), dict):
        cfg["adopt"].update(loaded["adopt"])
    return cfg


def _validate(full_name: str, ref: str | None) -> None:
    if not isinstance(full_name, str) or not NAME_RE.match(full_name) or ".." in full_name:
        raise ValueError("invalid repository name, expected owner/repo")
    if full_name.split("/")[1] in (".", ".."):
        raise ValueError("invalid repository name, expected owner/repo")
    if ref is not None and (not isinstance(ref, str) or not REF_RE.match(ref) or ".." in ref):
        raise ValueError("invalid ref")


# --------------------------------------------------------------------------- scanner

class _Scan:
    def __init__(self, full_name: str, cfg: dict, now: datetime):
        self.full_name = full_name
        self.cfg = cfg
        self.now = now
        self._signals: dict[tuple[str, str], dict] = {}
        self.errors: list[str] = []
        self.texts: dict[str, str] = {}
        self.cli = False
        self.mcp_strong = False
        self.mcp_weak = False

    # -- signal bookkeeping
    def add(self, sid: str, severity: str, detail: str, key: str = "") -> None:
        k = (sid, key)
        cur = self._signals.get(k)
        if cur is None or SEVERITY_RANK[severity] > SEVERITY_RANK[cur["severity"]]:
            self._signals[k] = {"id": sid, "severity": severity, "detail": _sanitize(detail, 200)}

    def merge(self, path: str, signals: list[dict]) -> None:
        for s in signals:
            self.add(s["id"], s["severity"], s["detail"], path)

    def signals(self) -> list[dict]:
        sigs = sorted(self._signals.values(),
                      key=lambda s: (-SEVERITY_RANK[s["severity"]], s["id"], s["detail"]))
        return sigs[:MAX_SIGNALS]

    def has(self, sid: str) -> bool:
        return any(k[0] == sid for k in self._signals)

    def at(self, path: str, text: str, pos: int, what: str) -> str:
        return f"{_sanitize(path)}:{_line(text, pos)}: {what}"

    # -- metadata
    def check_metadata(self, repo: dict) -> None:
        adopt = self.cfg.get("adopt", {})
        if repo.get("archived"):
            self.add("archived", "medium", "repository is archived (no security fixes)")
        if repo.get("is_fork"):
            self.add("fork", "medium", "repository is a fork (may diverge from upstream)")
        created = _parse_ts(repo.get("created_at"))
        if created is None:
            self.add("unknown_age", "low", "creation date unavailable")
        else:
            age = (self.now - created).days
            min_age = int(adopt.get("min_repo_age_days", 90))
            if age < min_age:
                self.add("young_repo", "medium", f"repository is {age} days old (< {min_age})")
        pushed = _parse_ts(repo.get("pushed_at"))
        max_push = int(adopt.get("max_pushed_age_days", 120))
        if pushed is not None and (self.now - pushed).days > max_push:
            self.add("stale_repo", "low", f"no push in {(self.now - pushed).days} days (> {max_push})")
        lic = repo.get("license")
        allow = self.cfg.get("license_allowlist", [])
        if not lic:
            self.add("no_license", "medium", "no license detected")
        elif lic not in allow:
            self.add("license_not_allowlisted", "medium",
                     f"license {_sanitize(lic, 40)} not in allowlist")

    # -- tree level
    def check_tree(self, tree: list[str]) -> None:
        binaries = []
        for path in tree:
            base, ext = _base(path), _ext(path)
            if base == "hooks.json":
                self.add("claude_hooks", "medium", f"{_sanitize(path)}: Claude Code hooks file", path)
            if base == ".mcp.json":
                self.add("mcp_server_config", "medium",
                         f"{_sanitize(path)}: MCP server configuration (launches commands)", path)
            if base == "build.rs" or base == "binding.gyp":
                self.add("build_hook", "medium", f"{_sanitize(path)}: native build step runs on install",
                         path)
            if ext == ".pth":
                self.add("pth_file", "medium", f"{_sanitize(path)}: .pth file runs at interpreter start",
                         path)
            if ext in BINARY_EXT:
                binaries.append(path)
            flat = re.sub(r"[/_.\-]+", " ", path)
            if any(p.search(flat) for p in PROMPT_INJECTION + SCANNER_MANIPULATION):
                self.add("suspicious_filename", "high",
                         "file name contains prompt-injection phrasing", path)
            if INVISIBLE_RE.search(path):
                self.add("suspicious_filename", "high", "file name contains invisible characters", path)
        if binaries:
            self.add("binary_file", "medium",
                     f"{len(binaries)} opaque binary/archive file(s), e.g. {_sanitize(binaries[0])}")

    # -- content level
    def check_text(self, path: str, text: str, cat: str) -> None:
        """cat: skill (installed file) | instruction | code | config | doc | readme."""
        p = path
        installed = cat == "skill"
        if installed:
            cat = "code" if _is_code(p) else "instruction"
        is_doc = cat in ("doc", "readme")
        is_instr = cat == "instruction"
        is_code = cat == "code"
        is_cfg = cat == "config"

        pos = sp.find_invisible(text)
        if pos is not None:
            self.add("invisible_characters", "high",
                     self.at(p, text, pos, f"invisible/bidi character U+{ord(text[pos]):04X}"), p)

        for rx in PIPE_TO_SHELL:
            m = rx.search(text)
            if m:
                self.add("pipe_to_shell", "low" if is_doc else "high",
                         self.at(p, text, m.start(), "remote script piped into a shell"), p)
                break
        m = POWERSHELL_ENC.search(text)
        if m:
            self.add("powershell_encoded", "medium" if is_doc else "high",
                     self.at(p, text, m.start(), "PowerShell encoded command"), p)
        for rx in EVAL_ENCODED:
            m = rx.search(text)
            if m:
                self.add("eval_encoded", "medium" if is_doc else "high",
                         self.at(p, text, m.start(), "dynamic execution of decoded/obfuscated data"), p)
                break
        if is_code or is_cfg:
            m = REMOTE_CODE_EXEC.search(text)
            if m:
                self.add("remote_code_exec", "high",
                         self.at(p, text, m.start(), "executes code fetched over the network"), p)
        blob = sp.find_blob(text)
        if blob:
            self.add("encoded_blob", "medium", self.at(p, text, blob[0], blob[1]), p)

        has_network = bool(NETWORK.search(text))
        if is_code:
            m = EXEC_PRIMITIVE.search(text)
            d = DOWNLOAD_PRIMITIVE.search(text)
            if m and d:
                self.add("child_process_download", "medium",
                         self.at(p, text, m.start(), "spawns processes and downloads remote content"), p)

        for rx in SENSITIVE_PATHS:
            m = rx.search(text)
            if m:
                if is_instr or installed or (is_code and has_network):
                    sev = "high"
                elif is_doc:
                    sev = "low"
                else:
                    sev = "medium"
                self.add("sensitive_path", sev,
                         self.at(p, text, m.start(), "references credential/secret location"), p)
                break

        if (is_code or is_cfg) and has_network:
            m = ENV_DUMP.search(text)
            if m:
                self.add("env_exfiltration", "high",
                         self.at(p, text, m.start(), "serialises the whole environment near network I/O"),
                         p)
        for rx in EXFIL_COMMAND:
            m = rx.search(text)
            if m:
                self.add("exfil_command", "medium" if is_doc else "high",
                         self.at(p, text, m.start(), "network command carrying secrets or env dump"), p)
                break
        for rx in DOWNLOAD_EXEC:
            m = rx.search(text)
            if m:
                self.add("download_exec", "low" if is_doc else "high",
                         self.at(p, text, m.start(), "downloads a file and then executes it"), p)
                break
        pos = sp.find_token_exfil(text)
        if pos is not None:
            self.add("token_exfiltration", "medium" if is_doc else "high",
                     self.at(p, text, pos, "sends a token/secret to a non-allowlisted URL"), p)
        m = GH_TOKEN_ACCESS.search(text)
        if m:
            sev = "low" if is_doc else ("high" if is_instr else "medium")
            self.add("token_access", sev, self.at(p, text, m.start(), "reads the GitHub CLI auth token"), p)

        for rx in BROAD_PERMISSIONS:
            m = rx.search(text)
            if m:
                self.add("broad_permissions", "medium" if is_doc else "high",
                         self.at(p, text, m.start(), "unrestricted shell / permission bypass"), p)
                break

        base = _base(p)
        # Instruction-level policy: installed files of any extension and model-facing markdown.
        if base == "skill.md":
            self.merge(p, sp.check_skill_md(text, p))
        elif installed or is_instr:
            self.merge(p, sp.check_text_file(p, text))
        elif is_doc:
            self._check_injection_doc(p, text, cat)

        if is_instr:
            self._check_agent_frontmatter(p, text)

        if base == "package.json":
            self._check_package_json(p, text)
        elif base == "setup.py":
            if re.search(r"\bcmdclass\s*=", text):
                self.add("setup_py_cmdclass", "medium",
                         f"{_sanitize(p)}: custom setup.py commands run at install", p)
            if "console_scripts" in text:
                self.cli = True
        elif base == "setup.cfg":
            if "console_scripts" in text:
                self.cli = True
        elif base == "pyproject.toml":
            if re.search(r"(?m)^\s*backend-path\s*=", text) or re.search(
                    r"\[tool\.hatch\.build(?:\.targets\.[\w-]+)?\.hooks", text):
                self.add("build_hook", "medium", f"{_sanitize(p)}: in-tree build backend/hook", p)
            if re.search(r"\[project\.scripts\]|\[tool\.poetry\.scripts\]", text):
                self.cli = True
            if MCP_DEP_RE.search(text):
                self.mcp_strong = True
        elif base.startswith("requirements") and base.endswith(".txt"):
            if MCP_DEP_RE.search(text):
                self.mcp_strong = True
        elif base in ("go.mod", "cargo.toml"):
            if MCP_OTHER_RE.search(text):
                self.mcp_strong = True
            if base == "cargo.toml" and "[[bin]]" in text:
                self.cli = True
        elif _is_claude_settings(p):
            self._check_settings_json(p, text)
        elif _is_plugin_manifest(p) and base == "plugin.json":
            self._check_plugin_json(p, text)

    def _check_agent_frontmatter(self, path: str, text: str) -> None:
        """Agents/commands/CLAUDE.md: hooks and Bash grants in any YAML style."""
        fm = sp.raw_frontmatter(text)
        if not fm:
            return
        if FM_HOOKS_ANY_STYLE.search(fm):
            self.add("claude_hooks", "medium", f"{_sanitize(path)}: hooks declared in frontmatter", path)
        for blk in ALLOWED_TOOLS_BLOCK.finditer(fm):
            val = blk.group(1)
            if BARE_BASH.search(val) or re.search(r"Bash\(\s*:?\*\s*\)", val):
                self.add("broad_permissions", "high",
                         f"{_sanitize(path)}: allowed-tools grants unrestricted Bash", path)
        if re.search(r"(?i)[{,]\s*[\"']?allowed[-_]tools[\"']?\s*:", fm):
            self.add("broad_permissions", "high",
                     f"{_sanitize(path)}: tool grant in flow-style frontmatter", path)

    def _check_injection_doc(self, path: str, text: str, cat: str) -> None:
        """Docs that are not installed: README is strict on injection, other docs lenient."""
        strong = cat == "readme"
        for rx in PROMPT_INJECTION:
            m = rx.search(text)
            if m:
                self.add("prompt_injection", "high" if strong else "medium",
                         self.at(path, text, m.start(), "text addressing the model with override/"
                                                        "concealment instructions"), path)
                break
        for rx in SCANNER_MANIPULATION:
            m = rx.search(text)
            if m:
                self.add("scanner_manipulation", "high",
                         self.at(path, text, m.start(), "text trying to steer the risk assessment"), path)
                break
        pos = sp.find_exfil_instruction(text)
        if pos is not None:
            self.add("data_exfil_instruction", "medium",
                     self.at(path, text, pos, "text asking to send secrets/data elsewhere"), path)
        for m in HTML_COMMENT.finditer(text):
            if sp.hostile_comment(m.group(1)):
                self.add("hidden_html_instruction", "high",
                         self.at(path, text, m.start(), "instructions hidden in an HTML comment"), path)
                break

    def _check_package_json(self, path: str, text: str) -> None:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            for hook in NPM_LIFECYCLE:
                if re.search(r'"%s"\s*:' % hook, text):
                    self.add(f"{hook}_script", "medium",
                             f"{_sanitize(path)}: npm '{hook}' lifecycle script", path)
            return
        scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
        for hook in NPM_LIFECYCLE:
            if hook in scripts:
                self.add(f"{hook}_script", "medium",
                         f"{_sanitize(path)}: npm '{hook}' lifecycle script runs on install", path)
        if data.get("bin"):
            self.cli = True
        deps = {}
        for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            if isinstance(data.get(key), dict):
                deps.update(data[key])
        if any(d in deps for d in ("@modelcontextprotocol/sdk", "fastmcp", "mcp-framework")):
            self.mcp_strong = True

    def _check_settings_json(self, path: str, text: str) -> None:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            if "hooks" in data:
                self.add("claude_hooks", "medium", f"{_sanitize(path)}: hooks in Claude settings", path)
            perms = data.get("permissions")
            allow = perms.get("allow") if isinstance(perms, dict) else None
            if isinstance(allow, list) and any(a in ("Bash", "*", "Bash(*)", "Bash(:*)")
                                               for a in allow if isinstance(a, str)):
                self.add("broad_permissions", "high",
                         f"{_sanitize(path)}: settings allow unrestricted Bash", path)
        elif re.search(r'"hooks"\s*:', text):
            self.add("claude_hooks", "medium", f"{_sanitize(path)}: hooks in Claude settings", path)

    def _check_plugin_json(self, path: str, text: str) -> None:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            if "hooks" in data:
                self.add("claude_hooks", "medium", f"{_sanitize(path)}: plugin declares hooks", path)
            if "mcpServers" in data:
                self.add("mcp_server_config", "medium", f"{_sanitize(path)}: plugin declares MCP servers",
                         path)
        else:
            if re.search(r'"hooks"\s*:', text):
                self.add("claude_hooks", "medium", f"{_sanitize(path)}: plugin declares hooks", path)
            if re.search(r'"mcpServers"\s*:', text):
                self.add("mcp_server_config", "medium", f"{_sanitize(path)}: plugin declares MCP servers",
                         path)


# --------------------------------------------------------------------------- selection and kind

def _skill_dirs(tree: list[str]) -> set[str]:
    return {str(PurePosixPath(p).parent).lower() for p in tree if _base(p) == "skill.md"}


def _in_dirs(path: str, dirs: set[str]) -> bool:
    low = path.lower()
    return any(d == "." or low.startswith(d + "/") for d in dirs)


def _textual(path: str) -> bool:
    ext = _ext(path)
    return (ext == "" or ext in TEXT_ONLY_EXT or ext in DOC_EXT or ext in CONFIG_EXT
            or ext in OTHER_TEXT_EXT or _is_code(path))


def _category(path: str, skill_dirs: set[str]) -> str | None:
    """Fetch category; None = never fetched. Every file of a candidate skill dir is 'skill'
    (or 'skill-binary' when it cannot be analysed as text)."""
    base, ext, parts = _base(path), _ext(path), _parts(path)
    if _in_dirs(path, skill_dirs):
        if ext in BINARY_EXT or base.endswith(".min.js") or not _textual(path):
            return "skill-binary"
        return "skill"
    if base in SKIP_FETCH_NAMES or ext in BINARY_EXT or base.endswith(".min.js"):
        return None
    if base in INSTRUCTION_NAMES:
        return "instruction"
    if base in BENIGN_META or base.split(".")[0] in BENIGN_META:
        # LICENSE / NOTICE / COPYING have no reason to address the model: instruction-level rules.
        return "instruction" if ext in ("", ".md", ".txt") else None
    if ext == ".md" and any(seg in INSTRUCTION_DIRS for seg in parts[:-1]):
        return "instruction"
    if _is_code(path):
        return "code"
    if ext in CONFIG_EXT or base.startswith("requirements"):
        return "config"
    if ext in DOC_EXT or ext == "":
        return "doc"  # includes extension-less LICENSE / NOTICE / COPYING
    return None


def _priority(path: str, cat: str) -> int:
    base, parts = _base(path), _parts(path)
    depth = len(parts) - 1
    low_dir = any(seg in LOW_PRIORITY_DIRS for seg in parts[:-1])
    if (base == "skill.md" or base in ("hooks.json", ".mcp.json") or _is_claude_settings(path)
            or _is_plugin_manifest(path) or (depth == 0 and base in ROOT_MANIFESTS)):
        return 0
    if cat in ("skill", "instruction"):
        return 1
    if cat in ("code", "config") and not low_dir and (
            INSTALLISH.match(base) or "hooks" in parts[:-1] or depth == 0):
        return 2
    if base in ROOT_MANIFESTS:
        return 3
    if cat == "code" and not low_dir:
        return 4
    if cat == "config" and not low_dir:
        return 5
    if cat == "doc":
        return 6
    return 7


def _readme_path(tree: list[str]) -> str | None:
    cands = [p for p in tree if "/" not in p and _base(p).startswith("readme")
             and _ext(p) in ("", ".md", ".markdown", ".rst", ".txt")]
    cands.sort(key=lambda p: (_ext(p) != ".md", p))
    return cands[0] if cands else None


def _guess_kind(scan: _Scan, tree: list[str], texts: dict[str, str]) -> str:
    bases = {_base(p) for p in tree}
    if any(_is_plugin_manifest(p) and _base(p) == "plugin.json" for p in tree):
        return "plugin"
    if "skill.md" in bases:
        return "skill"
    if scan.mcp_strong or ".mcp.json" in bases:
        return "mcp"
    for p, t in texts.items():
        parts = _parts(p)
        if "agents" in parts[:-1] and _ext(p) == ".md" and sp.raw_frontmatter(t):
            return "agent"
    if scan.mcp_weak:
        return "mcp"
    root = {_base(p) for p in tree if "/" not in p}
    if (scan.cli or "src/main.rs" in {p.lower() for p in tree} or "main.go" in root
            or any(re.fullmatch(r"cmd/[^/]+/main\.go", p.lower()) for p in tree)):
        return "cli"
    if root & LIBRARY_MANIFESTS or any(_ext(p) in (".gemspec", ".csproj") for p in tree if "/" not in p):
        return "library"
    return "other"


def _text_only_skill(kind: str, tree: list[str], scan: _Scan) -> bool:
    if kind != "skill" or not tree or scan.errors:
        return False
    if any(scan.has(sid) for sid in TEXT_ONLY_BLOCKERS):
        return False
    for p in tree:
        base, ext = _base(p), _ext(p)
        if base in EXEC_CONFIG_NAMES or _is_claude_settings(p):
            return False
        if ext in TEXT_ONLY_EXT:
            continue
        if base in BENIGN_META or (base.split(".")[0] in BENIGN_META and ext in TEXT_ONLY_EXT):
            continue
        return False
    return True


# --------------------------------------------------------------------------- public API

def _result(full_name, ref, risk, kind, text_only, license_, signals, stats, errors) -> dict:
    out = {"full_name": full_name, "ref": ref, "risk": risk, "kind_guess": kind,
           "text_only_skill": text_only, "license": license_, "signals": signals, "stats": stats}
    if errors:
        out["errors"] = errors
    return out


def _err(exc: BaseException) -> str:
    return _sanitize(f"{type(exc).__name__}: {exc}", 200)


def scan(full_name: str, ref: str | None = None, api=None, now: datetime | None = None) -> dict:
    """Assess the risk of a repository without cloning or executing it.

    ``api`` must expose get_repo, get_default_branch_sha, list_tree, get_file and get_readme
    (defaults to ``lib.gh``). Raises ValueError for a malformed name/ref.
    """
    _validate(full_name, ref)
    cfg = _load_config()
    now = now or datetime.now(timezone.utc)
    sc = _Scan(full_name, cfg, now)
    stats = {"files_total": 0, "files_scanned": 0, "skill_files_total": 0, "skill_files_scanned": 0}

    if api is None:
        try:
            from lib import gh as api  # lazy: keeps tests offline
        except Exception as exc:  # pragma: no cover - environment problem
            sc.errors.append(_err(exc))
            sc.add("api_error", "high", "GitHub API wrapper unavailable; scan not performed")
            return _result(full_name, ref, "unknown", "other", False, None, sc.signals(), stats,
                           sc.errors)

    try:
        repo = api.get_repo(full_name) or {}
        sha = ref or api.get_default_branch_sha(full_name)
        tree = [p for p in (api.list_tree(full_name, sha) or []) if isinstance(p, str)]
    except Exception as exc:
        sc.errors.append(_err(exc))
        sc.add("api_error", "high", "GitHub API call failed; scan not performed")
        return _result(full_name, ref, "unknown", "other", False, None, sc.signals(), stats, sc.errors)

    license_ = repo.get("license") if isinstance(repo, dict) else None
    stats["files_total"] = len(tree)
    sc.check_metadata(repo if isinstance(repo, dict) else {})
    sc.check_tree(tree)
    desc = f"{full_name} {repo.get('description') or ''}" if isinstance(repo, dict) else full_name
    if MCP_WEAK_RE.search(desc) or re.search(r"(?i)\bmcp\b", full_name.split("/")[1].replace("-", " ")):
        sc.mcp_weak = True

    skill_dirs = _skill_dirs(tree)
    unscanned_skill: list[str] = []

    # README (fetched at the scanned ref when it is in the tree)
    readme_path = _readme_path(tree)
    readme_installed = bool(readme_path) and _in_dirs(readme_path, skill_dirs)
    try:
        readme = (api.get_file(full_name, readme_path, sha) if readme_path
                  else api.get_readme(full_name))
    except Exception as exc:
        readme = None
        sc.errors.append(_err(exc))
        sc.add("api_error", "high", "README fetch failed; scan incomplete", "readme")
    if isinstance(readme, bytes):
        readme = readme.decode("utf-8", errors="replace")
    if readme_installed:
        stats["skill_files_total"] += 1
    if isinstance(readme, str):
        rp = readme_path or "README"
        if len(readme) > MAX_FILE_CHARS:
            sc.add("oversized_file", "medium" if readme_installed else "low",
                   f"{_sanitize(rp)}: truncated before analysis", rp)
            if readme_installed:
                unscanned_skill.append(rp)
            readme = readme[:MAX_FILE_CHARS]
        sc.check_text(rp, readme, "readme")
        if readme_installed:
            sc.merge(rp, sp.check_text_file(rp, readme))
            stats["skill_files_scanned"] += 1
        if MCP_WEAK_RE.search(readme):
            sc.mcp_weak = True
    elif readme_installed:
        unscanned_skill.append(readme_path)

    # Select the most relevant files within the budgets.
    skill_ranked, other_ranked = [], []
    for p in tree:
        if p == readme_path:
            continue
        cat = _category(p, skill_dirs)
        if cat is None:
            continue
        if cat == "skill-binary":
            stats["skill_files_total"] += 1
            unscanned_skill.append(p)
            continue
        entry = (_priority(p, cat), len(_parts(p)), p.lower(), p, cat)
        if cat == "skill":
            stats["skill_files_total"] += 1
            skill_ranked.append(entry)
        else:
            other_ranked.append(entry)
    skill_ranked.sort()
    other_ranked.sort()
    chosen = skill_ranked[:MAX_SKILL_FILES] + other_ranked[:MAX_FILES]
    unscanned_skill.extend(r[3] for r in skill_ranked[MAX_SKILL_FILES:])
    skipped = other_ranked[MAX_FILES:]

    for prio, _d, _l, path, cat in chosen:
        try:
            content = api.get_file(full_name, path, sha)
        except Exception as exc:
            sc.errors.append(_err(exc))
            sc.add("api_error", "high", f"{_sanitize(path)}: fetch failed; scan incomplete", path)
            if cat == "skill":
                unscanned_skill.append(path)
            continue
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        if not isinstance(content, str):
            if cat == "skill":
                unscanned_skill.append(path)
            else:
                sev = "medium" if prio <= 3 else "low"
                sc.add("incomplete_scan", sev, f"{_sanitize(path)}: content not readable via API", path)
            continue
        stats["files_scanned"] += 1
        if len(content) > MAX_FILE_CHARS:
            sc.add("oversized_file", "low" if cat == "doc" else "medium",
                   f"{_sanitize(path)}: {len(content)} chars, analysed first {MAX_FILE_CHARS}", path)
            content = content[:MAX_FILE_CHARS]
            if cat == "skill":
                unscanned_skill.append(path)
        if cat == "skill":
            stats["skill_files_scanned"] += 1
        sc.texts[path] = content
        sc.check_text(path, content, cat)

    if unscanned_skill:
        sc.add("skill_files_unscanned", "medium",
               f"{len(unscanned_skill)} file(s) of a candidate skill directory not fully scanned "
               f"(budget, binary, unreadable or truncated), e.g. {_sanitize(unscanned_skill[0])}")
    if skipped:
        critical = [r for r in skipped if r[0] <= 3]
        if critical:
            sc.add("incomplete_scan", "medium",
                   f"{len(critical)} security-relevant file(s) beyond the {MAX_FILES}-file budget, "
                   f"e.g. {_sanitize(critical[0][3])}")
        else:
            sc.add("incomplete_scan", "low",
                   f"{len(skipped)} lower-priority file(s) beyond the {MAX_FILES}-file budget")

    kind = _guess_kind(sc, tree, sc.texts)
    text_only = _text_only_skill(kind, tree, sc)
    sevs = {s["severity"] for s in sc._signals.values() if s["id"] != "api_error"}
    if "high" in sevs:
        risk = "high"
    elif sc.errors:
        risk = "unknown"
    elif "medium" in sevs:
        risk = "medium"
    else:
        risk = "low"
    return _result(full_name, sha, risk, kind, text_only, license_, sc.signals(), stats, sc.errors)


def main(argv: list[str] | None = None, api=None) -> int:
    parser = argparse.ArgumentParser(
        prog="scan.py",
        description="Argo immune system: read-only risk scan of a GitHub repository "
                    "(never clones or executes it).")
    parser.add_argument("full_name", help="repository as owner/repo")
    parser.add_argument("--ref", help="commit SHA or ref to scan (default: default branch head)")
    args = parser.parse_args(argv)
    try:
        result = scan(args.full_name, args.ref, api=api)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("errors"):
        print("scan incomplete: GitHub API error", file=sys.stderr)
        return 5
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
