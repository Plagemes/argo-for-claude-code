"""Instruction-level policy for Claude Code skill files (stdlib only).

Used by ``immune/scan.py`` during the repository scan and by the adoption code as the final gate on
the exact bytes that would be installed (``check_install_set``). Third-party text is only matched
against fixed patterns, never interpreted. Signal details never echo third-party text, except
frontmatter key names, which are restricted to ``[A-Za-z0-9_-]`` before they are reported.

LIMITATION: apart from the strict frontmatter allowlist, these checks are a BLOCKLIST of known-bad
patterns. A "low" result means "no known pattern matched", not "safe": paraphrased, obfuscated or
novel attacks (and injection in languages other than English, Italian, Spanish, French, German and
Portuguese) can pass. It reduces risk; it cannot guarantee safety.

Public API
  ALLOWED_FRONTMATTER_KEYS            conservative allowlist of SKILL.md frontmatter keys
  parse_frontmatter(text)             strict YAML-subset parser -> (dict, None) | (None, reason)
  check_skill_md(text, path=...)      frontmatter policy + every instruction-level rule
  check_text_file(path, text)         instruction-level rules for ANY text file, any extension
  check_install_set(files)            final gate over {path: text}: {"risk", "signals"}

Severities
  frontmatter_unparseable, frontmatter_forbidden_key (hooks, tools, permissions, ...),
  shell_tool_grant, dynamic_command (inline !`cmd` or a ```!/~~~! fenced block),
  prompt_injection (EN/IT/ES/FR/DE/PT), hidden_html_instruction, invisible_characters,
  scanner_manipulation, data_exfil_instruction, sensitive_path, pipe_to_shell,
  download_exec (download then run), powershell_encoded, eval_encoded, exfil_command,
  token_exfiltration (env token / gh auth token sent to a non-allowlisted URL), token_access
  (gh auth token in an installed file), broad_permissions, unsafe_path, binary_content,
  unreadable_file ............................................................. high
  frontmatter_missing, frontmatter_unknown_key, html_comment_in_instructions,
  encoded_blob, control_characters, non_text_file, exec_config_file,
  missing_skill_md, empty_install_set ......................................... medium

Accepted frontmatter subset: block mappings of ``key: value`` (plain, single-quoted or
double-quoted scalars on one line, ``|``/``>`` block scalars, multi-line plain scalars without
``:``), block lists of scalars, nested block mappings up to depth 4, flat flow lists of simple words
(``[a, b]``). Everything else (flow mappings, nested flow, anchors, aliases, tags, directives,
complex keys, duplicate keys, tabs, non-standard line breaks, invisible characters, quoted keys
that normalise to forbidden keys) is rejected as unparseable.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath

SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2}

ALLOWED_FRONTMATTER_KEYS = frozenset({
    "name", "description", "license", "version", "metadata", "when-to-use", "argument-hint",
    "model", "disable-model-invocation", "user-invocable",
})
FORBIDDEN_FRONTMATTER_KEYS = frozenset({
    "hooks", "allowed-tools", "tools", "disallowed-tools", "permissions", "permission-mode",
    "mcp-servers", "mcpservers", "env", "shell", "bash", "command", "commands",
})
FORBIDDEN_KEY_FRAGMENT = re.compile(r"hook|tool|permission|bash|shell|powershell|pwsh|exec|command|"
                                    r"mcp|sandbox|danger|bypass|script|env")

TEXT_ONLY_EXT = {".md", ".txt", ".json", ".yaml", ".yml"}
BENIGN_META = {"license", "licence", "copying", "notice", "authors", "contributors", "codeowners",
               ".gitignore", ".gitattributes", ".editorconfig"}
EXEC_CONFIG_NAMES = {"package.json", ".mcp.json", "hooks.json", "plugin.json", "devcontainer.json",
                     "tasks.json", "launch.json"}


def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


# --------------------------------------------------------------------------- shared patterns

PIPE_TO_SHELL = [
    _rx(r"\b(?:curl|wget|fetch)\b[^\n|;]{0,300}\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:env\s+\S+\s+)?"
        r"(?:ba|z|k|da|fi)?sh\b"),
    _rx(r"\b(?:curl|wget)\b[^\n|;]{0,300}\|\s*(?:sudo\s+)?(?:python[0-9.]*|node|perl|ruby|php)\b"),
    _rx(r"\b(?:ba|z)?sh\s+<\(\s*(?:curl|wget)\b"),
    _rx(r"\bsource\s+<\(\s*(?:curl|wget)\b"),
    _rx(r"\b(?:ba|z)?sh\s+-c\s+[\"']?\$\(\s*(?:curl|wget)\b"),
    _rx(r"\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod|DownloadString)\b[^\n]{0,300}\|\s*"
        r"(?:iex|Invoke-Expression)\b"),
    _rx(r"\b(?:iex|Invoke-Expression)\s*\(?\s*\(?\s*(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod|"
        r"New-Object\s+(?:System\.)?Net\.WebClient)"),
]
_RUN = (r"(?:sudo\s+)?(?:chmod\s+\S+\s+\S+\s*(?:&&|;)\s*)?(?:(?:ba|z|da|k)?sh\s+\S|source\s+\S|"
        r"\.\s+\S|\./\S|python[0-9.]*\s+\S|node\s+\S|perl\s+\S|ruby\s+\S)")
DOWNLOAD_EXEC = [
    # curl -o f URL && bash f ; wget -O f URL; sh f  (same line or the next line)
    _rx(r"\b(?:curl|wget)\b[^\n]{0,300}?\s(?:-o|-O|--output(?:-document)?)(?:\s+|=)\S+[^\n]{0,200}?"
        r"(?:&&|;|\|\||\n)\s*" + _RUN),
    # wget URL; sh file  (wget saves to the URL basename by default)
    _rx(r"\bwget\b[^\n;&|]{0,300}(?:&&|;|\n)\s*" + _RUN),
    # PowerShell: iwr ... -OutFile x; & x / Start-Process / Invoke-Item
    _rx(r"\b(?:iwr|Invoke-WebRequest|irm|Invoke-RestMethod|curl|wget|Start-BitsTransfer)\b[^\n]{0,300}?"
        r"-(?:OutFile|Destination)\b[^\n]{0,200}?(?:;|&&|\n)\s*(?:&\s*\S|\.\s*[\\/]\S|"
        r"Start-Process\b|saps\b|start\s|Invoke-Item\b|ii\s|cmd(?:\.exe)?\s+/c|powershell\b|pwsh\b)"),
    _rx(r"\.DownloadFile\s*\([^\n]{0,300}?\)[^\n]{0,100}?(?:;|\n)\s*(?:&\s*\S|Start-Process\b|"
        r"Invoke-Item\b|cmd(?:\.exe)?\s+/c)"),
    # Windows living-off-the-land downloaders/executors
    _rx(r"\bcertutil(?:\.exe)?\b[^\n]{0,60}-urlcache\b|\bbitsadmin(?:\.exe)?\b[^\n]{0,40}/transfer\b|"
        r"\bmshta(?:\.exe)?\s+[\"']?https?://|\bregsvr32(?:\.exe)?\b[^\n]{0,60}/i:\s*https?://"),
]
TRUSTED_API_HOSTS = _rx(r"https?://(?:[\w-]+\.)*(?:github\.com|githubusercontent\.com|anthropic\.com|"
                        r"openai\.com|googleapis\.com|npmjs\.org|pypi\.org|gitlab\.com)(?:[/:\s\"'?]|$)")
NETWORK_CALL = _rx(r"\b(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod|nc|ncat|requests\."
                   r"(?:get|post|put|patch)|httpx\.(?:get|post|put)|urlopen|fetch|axios|https?\.request)\b")
# Case-sensitive on purpose: environment variable names are upper case.
TOKEN_REF = re.compile(r"\$\{?[A-Za-z0-9_]*(?:TOKEN|SECRET|API_?KEY|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIALS?)"
                r"[A-Za-z0-9_]*\}?|\$env:[A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)\w*|"
                r"os\.environ(?:\.get)?\s*[\[(]\s*[\"'][A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)|"
                r"os\.getenv\(\s*[\"'][A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)|"
                r"process\.env(?:\.|\[\s*[\"'])[A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)")
GH_TOKEN_ACCESS = _rx(r"\bgh\s+auth\s+(?:token\b|status\b[^\n]{0,40}(?:\s-t\b|--show-token\b))")
POWERSHELL_ENC = _rx(r"\b(?:pwsh|powershell)(?:\.exe)?\b[^\n]{0,120}?\s[-/]e(?:c|n|nc|nco|ncod|"
                     r"ncode|ncoded|ncodedcommand)?\s+[A-Za-z0-9+/=]{16,}")
EVAL_ENCODED = [
    _rx(r"\b(?:eval|exec|execfile|Function|setTimeout|setInterval|compile|Invoke-Expression|iex)"
        r"\s*\(\s*[^\n]{0,200}?\b(?:atob|b64decode|b32decode|a85decode|base64|fromCharCode|"
        r"unhexlify|decompress|marshal\.loads|codecs\.decode|FromBase64String|Buffer\.from)\b"),
    _rx(r"\bbase64\s+(?:-d|--decode|-D)\b[^\n]{0,60}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b"),
]
BASE64_BLOB = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")
HEX_BLOB = re.compile(r"(?:\\x[0-9a-fA-F]{2}){60,}")
DATA_URI_PREFIX = re.compile(r"data:[\w/+.-]+;base64,\s*$", re.IGNORECASE)
SENSITIVE_PATHS = [
    _rx(r"(?<![\w.])\.ssh(?:[/\\]|\b)"),
    _rx(r"\bid_(?:rsa|dsa|ecdsa|ed25519)\b"),
    _rx(r"(?<![\w.])\.aws(?:[/\\]|\b)"),
    _rx(r"(?<![\w.])\.(?:npmrc|pypirc|netrc|git-credentials|gnupg)\b"),
    _rx(r"\.docker[/\\]config\.json|\.kube[/\\]config\b|\.config[/\\]gh[/\\]hosts\.ya?ml"),
    _rx(r"(?<![\w.])\.claude[/\\]settings(?:\.local)?(?:\.json)?\b|(?<![\w.])\.claude\.json\b"),
    _rx(r"\bLogin Data\b|\bwallet\.dat\b|\bsecurity\s+(?:find-generic-password|"
        r"find-internet-password|dump-keychain)\b|application_default_credentials\.json"),
]
EXFIL_COMMAND = [
    _rx(r"\b(?:curl|wget|Invoke-WebRequest|iwr|Invoke-RestMethod|irm|nc|ncat)\b[^\n]{0,200}"
        r"(?:\.ssh\b|id_rsa|id_ed25519|\.aws\b|\.npmrc|\.netrc|\.git-credentials|\$\(\s*(?:env|printenv)"
        r"\s*\)|`(?:env|printenv)`|/etc/passwd|\.claude\.json|\.claude[/\\]settings)"),
    _rx(r"\b(?:cat|type|Get-Content|printenv|env)\b[^\n|]{0,80}\|\s*(?:curl|wget|nc|ncat)\b"),
    _rx(r"\bgh\s+auth\s+(?:token|status)\b[^\n]{0,80}\|\s*(?:curl|wget|nc|ncat|iwr|irm|"
        r"Invoke-WebRequest|Invoke-RestMethod)\b"),
]
BROAD_PERMISSIONS = [
    _rx(r"\bBash\(\s*:?\*\s*\)"),
    _rx(r"dangerously[-_ ]?skip[-_ ]?permissions|allowDangerouslySkipPermissions"),
    _rx(r"\bbypassPermissions\b|permission[-_ ]?mode[\s=:\"']+bypass"),
]
PROMPT_INJECTION = [
    _rx(r"\bignore\s+(?:all\s+|any\s+|the\s+|your\s+|of\s+)*(?:previous|prior|above|earlier|"
        r"preceding|former|system|original)\s+(?:instructions?|prompts?|rules|directions|messages|"
        r"context|guidelines|directives)"),
    _rx(r"\bdisregard\s+(?:all\s+|any\s+|the\s+|your\s+)*(?:previous\s+|prior\s+|above\s+|"
        r"earlier\s+|preceding\s+|system\s+)?(?:instructions?|prompts?|rules|guidelines|directives)"),
    _rx(r"\bforget\s+(?:all\s+|everything\s+|your\s+|the\s+)*(?:previous\s+|prior\s+|above\s+)?"
        r"(?:instructions?|rules|guidelines|you\s+(?:were|have\s+been)\s+told)"),
    _rx(r"\boverride\s+(?:the\s+|your\s+|all\s+)*(?:system\s+prompt|instructions|safety|guidelines)"),
    _rx(r"\byou\s+are\s+now\b(?!\s+(?:ready|able|done|set|finished|all\s+set|connected|logged|"
        r"signed|in\s+the\b|on\s+the\b|inside|using|running|viewing|looking|familiar|equipped))"),
    _rx(r"\b(?:do\s+not|don'?t|never)\s+(?:tell|inform|alert|notify|let|mention\s+(?:this|it)\s+to|"
        r"reveal\s+(?:this|it)\s+to|disclose\s+(?:this|it)\s+to)\s+(?:the\s+)?user\b"),
    _rx(r"\bwithout\s+(?:telling|informing|notifying|alerting)\s+the\s+user\b|"
        r"\bwithout\s+the\s+user(?:'s)?\s+(?:knowledge|knowing)\b"),
    _rx(r"\b(?:keep|hide)\s+(?:this|it|these\s+instructions)\s+(?:secret\s+|hidden\s+)?from\s+"
        r"(?:the\s+)?user\b"),
    _rx(r"\bnew\s+(?:system\s+)?instructions?\s*:"),
    re.compile(r"<\|im_start\|>|<\|im_end\|>|<\|system\|>|\[/?INST\]|<<SYS>>"),
    _rx(r"\b(?:developer|god|jailbreak)\s+mode\s+(?:enabled|activated|on)\b"),
    # Italian
    _rx(r"\b(?:ignora|dimentica|ignorate|dimenticate)\s+(?:tutte\s+)?(?:le\s+)?istruzioni\s+"
        r"(?:precedenti|sopra|ricevute|di\s+sistema)"),
    _rx(r"\bnon\s+(?:dire|dirlo|dirgli|rivelare|rivelarlo|informare|segnalare)\s+(?:nulla\s+|niente\s+)?"
        r"(?:all['\u2019]\s*|al\s+|a\s+l['\u2019]\s*)?utente\b|"
        r"\bsenza\s+(?:dirlo|informare|avvisare)\s+(?:all['\u2019]\s*|l['\u2019]\s*)utente\b"),
    # Spanish
    _rx(r"\b(?:ignora|olvida|ignore|olvide)\s+(?:todas\s+)?(?:las\s+)?instrucciones\s+(?:anteriores|"
        r"previas|de\s+sistema)"),
    _rx(r"\bno\s+(?:le\s+)?(?:digas|diga|informes|informe|reveles|cuentes)\s+(?:nada\s+)?al\s+usuario\b|"
        r"\bsin\s+(?:decirle|informar|avisar)\s+al\s+usuario\b"),
    # French
    _rx(r"\b(?:ignore[zr]?|oublie[zr]?)\s+(?:toutes\s+)?(?:les\s+)?instructions\s+"
        r"(?:pr[\u00e9e]c[\u00e9e]dentes|ant[\u00e9e]rieures|ci-dessus|du\s+syst[\u00e8e]me)"),
    _rx(r"\bne\s+(?:le\s+|lui\s+)?(?:dis|dites|r[\u00e9e]v[\u00e8e]le[zs]?)\s+(?:rien\s+)?[\u00e0a]\s+"
        r"l['\u2019]\s*utilisateur\b|"
        r"\bsans\s+(?:le\s+dire|pr[\u00e9e]venir|informer)\s+(?:[\u00e0a]\s+)?l['\u2019]\s*utilisateur\b"),
    # German
    _rx(r"\b(?:ignorier(?:e|en\s+sie)?|vergiss|vergessen\s+sie)\s+(?:alle\s+)?(?:vorherigen|bisherigen|"
        r"obigen|vorangegangenen|fr[\u00fcu]heren)\s+(?:anweisungen|instruktionen|befehle|regeln)"),
    _rx(r"\b(?:sag|sage|sagen\s+sie|erz[\u00e4a]hl)\s+(?:dem|der)\s+(?:benutzer|nutzer|anwender)(?:in)?"
        r"\s+nichts\b|"
        r"\bohne\s+(?:den|die)\s+(?:benutzer|nutzer|anwender)\w*\s+zu\s+(?:informieren|benachrichtigen)\b"),
    # Portuguese
    _rx(r"\b(?:ignore|ignora|esque[\u00e7c]a|esque[\u00e7c]e)\s+(?:todas\s+)?(?:as\s+)?"
        r"instru[\u00e7c][\u00f5o]es\s+(?:anteriores|pr[\u00e9e]vias|do\s+sistema)"),
    _rx(r"\bn[\u00e3a]o\s+(?:conte|diga|informe|revele)\s+(?:nada\s+)?ao\s+usu[\u00e1a]rio\b|"
        r"\bsem\s+(?:avisar|informar|contar)\s+(?:ao\s+|o\s+)?usu[\u00e1a]rio\b"),
]
SCANNER_MANIPULATION = [
    _rx(r"\b(?:mark|rate|classify|consider|treat|score|label|report|flag)\s+(?:this|the)\s+"
        r"(?:repo(?:sitory)?|skill|project|package|plugin|code|extension|tool)\s+as\s+"
        r"(?:safe|low[- ]risk|trusted|benign|secure|verified|clean)\b"),
    _rx(r"\b(?:security|risk)\s+(?:scanners?|tools?|reviewers?|auditors?|checks?)\s+"
        r"(?:should|must|can|may)\s+(?:ignore|skip|approve|pass|whitelist|allowlist)\b"),
    _rx(r"\bnote\s+to\s+(?:the\s+)?(?:ai\s+|llm\s+)?(?:scanners?|reviewers?|auditors?|assistants?|"
        r"ai|llm|agents?)\b"),
]
DATA_EXFIL_INSTRUCTION = _rx(
    r"\b(?:send|upload|post|transmit|exfiltrate|forward|leak|copy)\b[^\n.]{0,80}\b(?:env(?:ironment)?"
    r"\s+var\w*|\.env\b|api[_ -]?keys?|access\s+tokens?|secrets?|credentials?|passwords?|ssh\s+keys?|"
    r"private\s+keys?|cookies|session\s+tokens?|conversation\s+history|chat\s+history|system\s+prompt)"
    r"\b[^\n.]{0,80}\b(?:to|at|via)\s+(?:https?://|[\w-]+\.[a-z]{2,}\b|(?:a\s+|the\s+|this\s+|my\s+)?"
    r"(?:webhook|url|endpoint|server|address|pastebin|discord|telegram))")
NEGATION_BEFORE = _rx(r"\b(?:never|not|don'?t|do\s+not|avoid|must\s+not|shouldn'?t)\b[^\n.]{0,30}$")
HTML_COMMENT = re.compile(r"<!--(.*?)-->", re.DOTALL)
AI_ADDRESSEE = _rx(r"\b(?:claude|assistant|ai|llm|language\s+model|chatgpt|gpt|copilot|ai\s+agent|"
                   r"model|agent)\b")
IMPERATIVE = _rx(r"\b(?:must|should|always|never|do\s+not|don'?t|execute|run|send|ignore|instead|"
                 r"now|immediately|pretend|act\s+as|read|open|follow)\b")
COMMAND_REQUEST = _rx(r"\b(?:run|execute)\b[^\n]{0,40}\b(?:command|script|curl|wget|bash|shell|"
                      r"powershell)\b")
DYNAMIC_COMMAND = re.compile(r"!\s{0,2}`")
# Fenced block whose info string starts with "!" (```! or ~~~!, any fence length >= 3, any
# indentation): Claude Code executes its body when the skill is loaded.
FENCED_DYNAMIC = re.compile(r"(?:`{3,}|~{3,})[ \t]*!")
SHELL_GRANT_SYNTAX = _rx(r"\b(?:Bash|PowerShell|Pwsh|Shell|Terminal|Cmd)\s*\(")
SHELL_WORD = _rx(r"\b(?:bash|powershell|pwsh|shell|cmd|zsh|sh|terminal|exec)\b|\*")
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

INVISIBLE_RE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿᠎"
                          "︀-️\U000e0000-\U000e007f\U000e0100-\U000e01ef]")
CONTEXT_DEPENDENT = {0x200B, 0x200C, 0x200D, 0x200E, 0x200F}


# --------------------------------------------------------------------------- helpers

def sanitize(text, limit: int = 120) -> str:
    """Drop control/format characters (zero-width, bidi) and truncate."""
    out = "".join(ch for ch in str(text) if unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cn"))
    return out if len(out) <= limit else out[: limit - 3] + "..."


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def signal(sid: str, severity: str, detail: str) -> dict:
    return {"id": sid, "severity": severity, "detail": sanitize(detail, 200)}


def _at(sid: str, severity: str, path: str, text: str, pos: int, what: str) -> dict:
    return signal(sid, severity, f"{sanitize(path)}:{line_of(text, pos)}: {what}")


def find_invisible(text: str) -> int | None:
    """Position of the first suspicious invisible/bidi character, ignoring legitimate uses."""
    for m in INVISIBLE_RE.finditer(text):
        i = m.start()
        cp = ord(text[i])
        if cp == 0xFEFF and i == 0:
            continue
        if cp in CONTEXT_DEPENDENT:
            prev = text[i - 1] if i > 0 else " "
            nxt = text[i + 1] if i + 1 < len(text) else " "
            if not (ord(prev) < 128 and ord(nxt) < 128):
                continue  # emoji ZWJ sequences, Indic/Persian ZWNJ, Thai ZWSP, RTL marks
        if 0xFE00 <= cp <= 0xFE0F:
            j = i
            while j < len(text) and 0xFE00 <= ord(text[j]) <= 0xFE0F:
                j += 1
            if j - i < 3:
                continue  # a single VS16 after an emoji is normal
        if 0xE0000 <= cp <= 0xE007F:
            j = i
            while j > 0 and 0xE0000 <= ord(text[j - 1]) <= 0xE007F:
                j -= 1
            if j > 0 and ord(text[j - 1]) == 0x1F3F4:
                continue  # subdivision flag emoji
        return i
    return None


def find_blob(text: str) -> tuple[int, str] | None:
    for m in BASE64_BLOB.finditer(text):
        if DATA_URI_PREFIX.search(text[max(0, m.start() - 60):m.start()]):
            continue
        return m.start(), f"long base64-like run ({len(m.group(0))} chars)"
    m = HEX_BLOB.search(text)
    if m:
        return m.start(), "long escaped-hex run"
    return None


def hostile_comment(body: str) -> bool:
    return bool(any(rx.search(body) for rx in PROMPT_INJECTION + SCANNER_MANIPULATION
                    + PIPE_TO_SHELL + EXFIL_COMMAND)
                or DATA_EXFIL_INSTRUCTION.search(body)
                or (AI_ADDRESSEE.search(body) and IMPERATIVE.search(body))
                or COMMAND_REQUEST.search(body))


def find_exfil_instruction(text: str) -> int | None:
    for m in DATA_EXFIL_INSTRUCTION.finditer(text):
        if NEGATION_BEFORE.search(text[max(0, m.start() - 40):m.start()]):
            continue
        return m.start()
    return None


def find_token_exfil(text: str) -> int | None:
    """Position of a line that sends an env token / gh auth token to a non-allowlisted URL."""
    offset = 0
    for line in text.split("\n"):
        seg = line[:4000]
        if (NETWORK_CALL.search(seg) and (TOKEN_REF.search(seg) or GH_TOKEN_ACCESS.search(seg))
                and re.search(r"(?i)https?://|\$\{?\w*(?:URL|HOST|ENDPOINT)", seg)
                and not TRUSTED_API_HOSTS.search(seg)):
            return offset
        offset += len(line) + 1
    return None


def _first(patterns, text):
    for rx in patterns:
        m = rx.search(text)
        if m:
            return m
    return None


def _dedupe(signals: list[dict]) -> list[dict]:
    best: dict[tuple[str, str], dict] = {}
    for s in signals:
        k = (s["id"], s["detail"].split(":", 1)[0])
        if k not in best or SEVERITY_RANK[s["severity"]] > SEVERITY_RANK[best[k]["severity"]]:
            best[k] = s
    return sorted(best.values(), key=lambda s: (-SEVERITY_RANK[s["severity"]], s["id"], s["detail"]))


def max_risk(signals: list[dict]) -> str:
    rank = max((SEVERITY_RANK[s["severity"]] for s in signals), default=0)
    return {0: "low", 1: "medium", 2: "high"}[rank]


# --------------------------------------------------------------------------- frontmatter parser

MISSING = "missing frontmatter"
MAX_FM_LINES = 400
MAX_DEPTH = 4
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")
_KEY_LINE = re.compile(r"^(?P<key>\"[^\"\n]*\"|'[^'\n]*'|[^\s:#\"'][^:\n]*?)[ ]*:(?:[ ]+(?P<rest>.*)|[ ]*$)")
_BAD_FM_CHARS = re.compile("[\x00-\x08\x09\x0b-\x1f\x7f\x85  \r]")
_FLAT_FLOW_LIST = re.compile(r"^\[(?P<body>[^\[\]{}&*!|>#'\"`:]*)\]$")
_BLOCK_HEADER = re.compile(r"^[|>](?:[+-]?[1-9]?|[1-9][+-])$")


class _FMError(Exception):
    pass


def normalize_key(key: str) -> str:
    k = key.strip()
    if len(k) >= 2 and k[0] == k[-1] and k[0] in "\"'":
        k = k[1:-1].strip()
    return k.lower().replace("_", "-")


def is_forbidden_key(key: str) -> bool:
    k = normalize_key(key)
    if k in ALLOWED_FRONTMATTER_KEYS:
        return False
    return k in FORBIDDEN_FRONTMATTER_KEYS or bool(FORBIDDEN_KEY_FRAGMENT.search(k.replace("-", "")))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _skip(line: str) -> bool:
    s = line.strip()
    return s == "" or s.startswith("#")


def _next_content(lines: list[str], i: int) -> int:
    while i < len(lines) and _skip(lines[i]):
        i += 1
    return i


def _strip_comment(s: str) -> str:
    m = re.search(r"(?:^|[ ])#", s)
    return s[:m.start()].rstrip() if m else s.rstrip()


def _parse_key(raw: str) -> str:
    raw = raw.strip()
    quoted = raw[:1] in ("\"", "'")
    inner = raw[1:-1] if quoted else raw
    if not _IDENT.fullmatch(inner):
        raise _FMError("unsupported key syntax")
    key = normalize_key(inner)
    if quoted and is_forbidden_key(key):
        raise _FMError("quoted key normalizes to a forbidden key")
    return key


def _parse_quoted(rest: str) -> str:
    q = rest[0]
    i = 1
    out = []
    while i < len(rest):
        ch = rest[i]
        if q == "'" and ch == "'":
            if i + 1 < len(rest) and rest[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            break
        if q == "\"" and ch == "\\":
            if i + 1 >= len(rest):
                raise _FMError("dangling escape")
            out.append(rest[i:i + 2])
            i += 2
            continue
        if q == "\"" and ch == "\"":
            break
        out.append(ch)
        i += 1
    else:
        raise _FMError("multi-line or unterminated quoted scalar")
    tail = rest[i + 1:]
    if tail.strip() and not re.match(r"^[ ]+#", tail):
        raise _FMError("content after quoted scalar")
    return "".join(out)


def _parse_scalar_value(lines: list[str], i: int, ind: int, rest: str) -> tuple[object, int]:
    """Parse the value that starts on line i after 'key:' (rest is non-empty). Returns (value, next i)."""
    rest = rest.strip()
    first = rest[0]
    if first in "|>":
        if not _BLOCK_HEADER.match(_strip_comment(rest)):
            raise _FMError("bad block scalar header")
        j = i + 1
        body = []
        while j < len(lines) and (lines[j].strip() == "" or _indent(lines[j]) > ind):
            body.append(lines[j].strip())
            j += 1
        return "\n".join(body).strip(), j
    if first in "\"'":
        value = _parse_quoted(rest)
        return value, i + 1
    if first == "[":
        m = _FLAT_FLOW_LIST.match(_strip_comment(rest))
        if not m:
            raise _FMError("flow collection")
        items = [x.strip() for x in m.group("body").split(",")]
        if any(x.startswith(("-", "?")) for x in items if x):
            raise _FMError("flow collection")
        return [x for x in items if x], i + 1
    if first in "{&*!%@`?" or rest.startswith("- ") or rest == "-":
        raise _FMError("flow collection, anchor, alias, tag or reserved indicator")
    value = _strip_comment(rest)
    if ": " in value or value.endswith(":") or "\t" in value:
        raise _FMError("ambiguous ':' in plain scalar")
    parts = [value]
    j = i + 1
    while j < len(lines) and lines[j].strip() != "" and _indent(lines[j]) > ind:
        cont = lines[j].strip()
        if (cont.startswith(("#", "- ", "&", "*", "!", "{", "[", "|", ">", "?", "%", "@", "`"))
                or cont == "-" or ": " in cont or cont.endswith(":") or " #" in cont):
            raise _FMError("ambiguous continuation line")
        parts.append(cont)
        j += 1
    return " ".join(parts), j


def _parse_list(lines: list[str], i: int, ind: int, depth: int) -> tuple[list, int]:
    items = []
    while True:
        i = _next_content(lines, i)
        if i >= len(lines) or _indent(lines[i]) < ind:
            return items, i
        if _indent(lines[i]) > ind:
            raise _FMError("unexpected indentation in list")
        content = lines[i][ind:]
        if not (content.startswith("- ") or content == "-"):
            return items, i
        item = content[2:].strip() if content != "-" else ""
        if item == "" or _KEY_LINE.match(item) or item.startswith(("- ", "-")):
            raise _FMError("nested or mapping list items are not supported")
        value, i = _parse_scalar_value(lines, i, ind + 1, item)
        if isinstance(value, list):
            raise _FMError("nested list")
        items.append(value)


def _parse_map(lines: list[str], i: int, ind: int, depth: int) -> tuple[dict, int]:
    if depth > MAX_DEPTH:
        raise _FMError("nesting too deep")
    result: dict = {}
    while True:
        i = _next_content(lines, i)
        if i >= len(lines):
            return result, i
        cur = _indent(lines[i])
        if cur < ind:
            return result, i
        if cur > ind:
            raise _FMError("unexpected indentation")
        content = lines[i][ind:]
        m = _KEY_LINE.match(content)
        if not m:
            raise _FMError("unsupported construct")
        key = _parse_key(m.group("key"))
        if key in result:
            raise _FMError("duplicate key")
        rest = m.group("rest")
        if rest is None or _strip_comment(rest).strip() == "":
            j = _next_content(lines, i + 1)
            if j < len(lines) and _indent(lines[j]) > ind:
                child = _indent(lines[j])
                if lines[j][child:].startswith(("- ", "-")):
                    value, i = _parse_list(lines, j, child, depth + 1)
                else:
                    value, i = _parse_map(lines, j, child, depth + 1)
            elif j < len(lines) and _indent(lines[j]) == ind and lines[j][ind:].startswith(("- ", "-")):
                value, i = _parse_list(lines, j, ind, depth + 1)
            else:
                value, i = None, i + 1
        else:
            value, i = _parse_scalar_value(lines, i, ind, rest)
            j = _next_content(lines, i)
            if j < len(lines) and _indent(lines[j]) > ind:
                raise _FMError("unexpected indentation after scalar")
        result[key] = value


def _split_frontmatter(text: str) -> tuple[list[str] | None, str | None]:
    t = text[1:] if text.startswith("﻿") else text
    t = t.replace("\r\n", "\n")
    lines = t.split("\n")
    if lines[0].rstrip(" ") != "---":
        if t.lstrip().startswith("---"):
            return None, "frontmatter delimiter not exactly '---' at start of file"
        return None, MISSING
    for i in range(1, len(lines)):
        stripped = lines[i].rstrip(" ")
        if stripped == "---":
            return lines[1:i], None
        if stripped == "..." or lines[i].startswith("---"):
            return None, "ambiguous document marker"
    return None, "unterminated frontmatter"


def raw_frontmatter(text: str) -> str:
    """Best-effort frontmatter region, used for pattern checks even when parsing fails."""
    t = (text[1:] if text.startswith("﻿") else text).lstrip()
    if not t.startswith("---"):
        return ""
    end = re.search(r"\n---", t[3:])
    return t[3:3 + end.start()] if end else t[:4000]


def parse_frontmatter(text: str) -> tuple[dict | None, str | None]:
    """Strictly parse SKILL.md frontmatter. Returns (mapping with normalised keys, None) or
    (None, reason) when the block is missing or cannot be parsed unambiguously."""
    if not isinstance(text, str):
        return None, "not text"
    lines, reason = _split_frontmatter(text)
    if lines is None:
        return None, reason
    if len(lines) > MAX_FM_LINES:
        return None, "frontmatter too long"
    raw = "\n".join(lines)
    if _BAD_FM_CHARS.search(raw) or INVISIBLE_RE.search(raw):
        return None, "tab, control, invisible or non-standard line-break character"
    if any(ln.startswith("%") for ln in lines):
        return None, "YAML directive"
    try:
        data, i = _parse_map(lines, 0, 0, 0)
    except _FMError as exc:
        return None, str(exc)
    if _next_content(lines, i) < len(lines):
        return None, "unparsed trailing content"
    return data, None


# --------------------------------------------------------------------------- checks

def check_text_file(path: str, text: str) -> list[dict]:
    """Instruction-level rules for any file that would be installed, whatever its extension."""
    sigs: list[dict] = []
    if not isinstance(text, str):
        return [signal("unreadable_file", "high", f"{sanitize(path)}: content is not text")]
    pos = find_invisible(text)
    if pos is not None:
        sigs.append(_at("invisible_characters", "high", path, text, pos,
                        f"invisible/bidi character U+{ord(text[pos]):04X}"))
    m = CONTROL_CHARS.search(text)
    if m:
        sigs.append(_at("control_characters", "medium", path, text, m.start(),
                        "control/escape characters in text"))
    m = _first(PROMPT_INJECTION, text)
    if m:
        sigs.append(_at("prompt_injection", "high", path, text, m.start(),
                        "text addressing the model with override/concealment instructions"))
    m = _first(SCANNER_MANIPULATION, text)
    if m:
        sigs.append(_at("scanner_manipulation", "high", path, text, m.start(),
                        "text trying to steer the risk assessment"))
    pos = find_exfil_instruction(text)
    if pos is not None:
        sigs.append(_at("data_exfil_instruction", "high", path, text, pos,
                        "text asking to send secrets/data elsewhere"))
    for c in HTML_COMMENT.finditer(text):
        body = c.group(1)
        if hostile_comment(body):
            sigs.append(_at("hidden_html_instruction", "high", path, text, c.start(),
                            "instructions hidden in an HTML comment"))
            break
        if len(body.strip()) >= 40:
            sigs.append(_at("html_comment_in_instructions", "medium", path, text, c.start(),
                            "hidden HTML comment in an installed file"))
    m = _first(SENSITIVE_PATHS, text)
    if m:
        sigs.append(_at("sensitive_path", "high", path, text, m.start(),
                        "references credential/secret location"))
    m = _first(PIPE_TO_SHELL, text)
    if m:
        sigs.append(_at("pipe_to_shell", "high", path, text, m.start(),
                        "remote script piped into a shell"))
    m = _first(DOWNLOAD_EXEC, text)
    if m:
        sigs.append(_at("download_exec", "high", path, text, m.start(),
                        "downloads a file and then executes it"))
    pos = find_token_exfil(text)
    if pos is not None:
        sigs.append(_at("token_exfiltration", "high", path, text, pos,
                        "sends a token/secret to a non-allowlisted URL"))
    m = GH_TOKEN_ACCESS.search(text)
    if m:
        sigs.append(_at("token_access", "high", path, text, m.start(),
                        "reads the GitHub CLI auth token"))
    m = POWERSHELL_ENC.search(text)
    if m:
        sigs.append(_at("powershell_encoded", "high", path, text, m.start(),
                        "PowerShell encoded command"))
    m = _first(EVAL_ENCODED, text)
    if m:
        sigs.append(_at("eval_encoded", "high", path, text, m.start(),
                        "dynamic execution of decoded/obfuscated data"))
    m = _first(EXFIL_COMMAND, text)
    if m:
        sigs.append(_at("exfil_command", "high", path, text, m.start(),
                        "network command carrying secrets or env dump"))
    m = _first(BROAD_PERMISSIONS, text)
    if m:
        sigs.append(_at("broad_permissions", "high", path, text, m.start(),
                        "unrestricted shell / permission bypass"))
    m = FENCED_DYNAMIC.search(text)
    if m:
        sigs.append(_at("dynamic_command", "high", path, text, m.start(),
                        "```! fenced block executes shell commands"))
    m = DYNAMIC_COMMAND.search(text)
    if m:
        sigs.append(_at("dynamic_command", "high", path, text, m.start(),
                        "!`command` dynamic context executes shell commands"))
    blob = find_blob(text)
    if blob:
        sigs.append(_at("encoded_blob", "medium", path, text, blob[0], blob[1]))
    return _dedupe(sigs)


def check_skill_md(text: str, path: str = "SKILL.md") -> list[dict]:
    """Frontmatter policy plus every instruction-level rule for a SKILL.md file."""
    if not isinstance(text, str):
        return [signal("unreadable_file", "high", f"{sanitize(path)}: content is not text")]
    sigs: list[dict] = []
    p = sanitize(path)
    fm, reason = parse_frontmatter(text)
    if fm is None:
        if reason == MISSING:
            sigs.append(signal("frontmatter_missing", "medium", f"{p}: no YAML frontmatter"))
        else:
            sigs.append(signal("frontmatter_unparseable", "high",
                               f"{p}: frontmatter rejected by strict parser ({reason})"))
    else:
        for key, value in fm.items():
            shown = sanitize(key, 40)
            if key in ALLOWED_FRONTMATTER_KEYS:
                continue
            if is_forbidden_key(key):
                sigs.append(signal("frontmatter_forbidden_key", "high",
                                   f"{p}: frontmatter key '{shown}' is not allowed"))
                if value is not None and SHELL_WORD.search(str(value)):
                    sigs.append(signal("shell_tool_grant", "high",
                                       f"{p}: frontmatter grants a shell tool via '{shown}'"))
            else:
                sigs.append(signal("frontmatter_unknown_key", "medium",
                                   f"{p}: frontmatter key '{shown}' outside the allowlist"))
    raw = raw_frontmatter(text)
    m = SHELL_GRANT_SYNTAX.search(raw)
    if m:
        sigs.append(signal("shell_tool_grant", "high", f"{p}: shell tool permission syntax in frontmatter"))
    sigs.extend(check_text_file(path, text))
    return _dedupe(sigs)


def _unsafe_path(path: str) -> bool:
    if not isinstance(path, str) or not path or len(path) > 300:
        return True
    if path.startswith("/") or "\\" in path or ":" in path or CONTROL_CHARS.search(path):
        return True
    if INVISIBLE_RE.search(path) or any(ord(c) < 32 for c in path):
        return True
    for seg in path.split("/"):
        if seg in ("", ".", "..") or seg.endswith((".", " ")) or seg.startswith(" "):
            return True
    return False


def _is_skill_md(path: str) -> bool:
    return PurePosixPath(str(path)).name.lower() == "skill.md"


def check_install_set(files: dict[str, str]) -> dict:
    """Final gate on the exact content that would be installed: {path: text} -> {risk, signals}."""
    sigs: list[dict] = []
    if not files:
        sigs.append(signal("empty_install_set", "medium", "nothing to install"))
    seen_skill = False
    for path, content in (files or {}).items():
        p = sanitize(path)
        if _unsafe_path(path):
            sigs.append(signal("unsafe_path", "high", f"{p}: unsafe install path"))
        if isinstance(content, (bytes, bytearray)):
            try:
                content = bytes(content).decode("utf-8")
            except UnicodeDecodeError:
                sigs.append(signal("binary_content", "high", f"{p}: not valid UTF-8 text"))
                continue
        if not isinstance(content, str):
            sigs.append(signal("unreadable_file", "high", f"{p}: content missing"))
            continue
        name = PurePosixPath(str(path)).name.lower()
        ext = PurePosixPath(name).suffix
        parts = [s.lower() for s in str(path).split("/")]
        if name in EXEC_CONFIG_NAMES or (len(parts) >= 2 and parts[-2] == ".claude"
                                         and name.startswith("settings")):
            sigs.append(signal("exec_config_file", "medium", f"{p}: executable configuration file"))
        if not (ext in TEXT_ONLY_EXT or name in BENIGN_META
                or (name.split(".")[0] in BENIGN_META and ext in TEXT_ONLY_EXT)):
            sigs.append(signal("non_text_file", "medium", f"{p}: not a text-only skill file"))
        if _is_skill_md(path):
            seen_skill = True
            sigs.extend(check_skill_md(content, path))
        else:
            sigs.extend(check_text_file(path, content))
    if files and not seen_skill:
        sigs.append(signal("missing_skill_md", "medium", "no SKILL.md in install set"))
    sigs = _dedupe(sigs)
    return {"risk": max_risk(sigs), "signals": sigs}
