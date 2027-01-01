"""
env_honesty — the container-native Layer-1 honesty contract.

This is the Layer-1 contract for the container-native build locus. Which per-step
env-build invariants it subsumes is data, in agent/skills/invariants.py. The
honesty model collapses because the locus collapses install-and-ship into ONE
event:

    host model:   install on host → record sha256/commit → REPLAY in a linux image
                  → re-hash / re-clone / re-verify at finalize (drift could happen
                  between the two events, so every claim is re-anchored).

    container-native: install == ship is one event. The download's `sha256sum -c`,
                  the `git checkout {ref}`, the base64-baked file all live INSIDE the
                  RUN that becomes the image. A failed or mismatched anchor fails
                  `docker build` — there is no image to ship. Nothing is re-anchored
                  because there is no second event to drift from.

So nine env-build invariants + three re-anchoring walks (binary re-hash, source
re-clone, authored re-hash) collapse into THREE structural guarantees:

  BUILT              — the image was built (image + image_digest recorded as the
                       daemon reported them at freeze). Every RUN, each carrying
                       its own inline anchor, returned 0; else no image. Absorbs
                       I1 + the structural core of the other re-anchoring
                       invariants (see the registry).
  VALIDATED_IN_IMAGE — every declared tool's evidence passes when re-run in the
                       SHIPPED image, AND each evidence genuinely exercises its tool
                       (the anti-echo-cheat shape rule — the one piece of I2 that
                       still has work to do, since the presence anchor is now free:
                       a clean image can't `command -v X` a tool it doesn't carry).
                       This is I2 in its strongest form — validated == shipped.
  POLICY_CLEAN       — accelerator honesty (I12) + the license firewall (I13),
                       carried verbatim. These are policy (what we may ship), not
                       anchoring, so the locus shift doesn't touch them.

`content_digest` (the EnvCache key) is a REPRODUCIBILITY property, not an honesty
gate, and lives in freeze.py — it answers "same request → same bytes?", a different
question from "did we ship what we validated?".

Pure: check_build(build_result: dict) -> list[violation], unit-testable with a
hand-built BuildResult (no container needed).
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Iterable, Optional

# The declared shape of the sub-records WELL_FORMED asserts. core_data is a leaf
# (pydantic/yaml only) so this keeps the module import-cycle-free; it is not
# stdlib-pure, which is the price of the contract knowing what a record IS.
from agent.models import core_data as _core_data

# For BUILT.platform's ONE reading of a platform spelling. locus is a leaf too
# (stdlib + subprocess), and only its PURE `target_arch` is used here — the contract
# compares two recorded fields and never talks to Docker itself.
from agent.skills import locus as _locus

# ---------------------------------------------------------------------------
# The anti-echo-cheat shape rule (carried from evidence.py / env_manager.verify).
#
# In the host model the cheat was the "library-only echo cheat": agent-supplied
# stdout like `echo "samtools 1.21"` faking a verify. The defense layered a word-
# boundary token check WITH an independent presence anchor (which / conda-list).
# In the container-native model the presence anchor is FREE — evidence runs in a
# clean image, so `command -v X` can only pass if X is genuinely installed; no
# agent stdout is trusted. What remains to guard is the LAZY evidence: a constant-
# true (`true`, `:`, `exit 0`) or a bare `echo` that passes without touching the
# tool. So we keep I2's word-boundary token rule (evidence must reference the tool)
# and reject constant-true / bare-echo shapes.
# ---------------------------------------------------------------------------

_CONST_TRUE = re.compile(
    r"^\s*(true|:|exit\s+0|\[\s*1\s*=\s*1\s*\]|test\s+1\s*=\s*1)\s*$", re.I)
_BARE_ECHO = re.compile(r"^\s*(echo|printf)\b", re.I)

#: A shell comment. Stripped BEFORE the token check, because `true # samtools` referenced
#: the tool as a perfectly good word-boundary token in text the shell never executes —
#: the token rule was reading a comment as an invocation.
_COMMENT = re.compile(r"(?:^|\s)#[^\n]*")

_TRUE_WORD = r"(?:true|:|exit\s+0)"
#: RC LAUNDERING — the command's exit status is forced to 0 whatever the tool did, so
#: `passed: True` stops meaning anything. `|| true` and `; true` launder; `&& true` does
#: NOT (a failing left side still propagates), so it is deliberately excluded.
_RC_LAUNDERED = re.compile(rf"(?:\|\||;)\s*{_TRUE_WORD}\s*$", re.I)
#: SHORT CIRCUIT — a constant-true on the LEFT of `||` means the right side, the part that
#: mentions the tool, may never run at all. This is `true || samtools`: the audit's headline
#: bypass, which passed every rule here and was rated `functional`, the strongest class.
_SHORT_CIRCUITED = re.compile(rf"^\s*{_TRUE_WORD}\s*\|\|", re.I)
#: PIPED — a TOP-LEVEL `|` (never `||`). A shell pipeline exits with its LAST stage's
#: status, so anything piped into `head`/`grep`/`tail` reports THAT command's rc and
#: discards the tool's. Unlike the three shapes above this is not a cheat anyone writes
#: on purpose, which is exactly why it is dangerous: it is what you write to keep the
#: output short, and `exomiser --help 2>&1 | head -20` exits 0 in a stock debian that
#: has no exomiser at all.
#:
#: TOP-LEVEL is the whole difficulty. A pipe inside `$( )`, backticks, quotes or a
#: `( )` subshell does NOT launder the outer status — and this codebase's OWN generated
#: conda probe contains three of them (`$(sed -nE 's|...|\1|p' "$f" | sort -u)`), so
#: blanket-matching `|` refuses the system's own honest evidence — a neat demonstration
#: of the module docstring's thesis: a string rule cannot win this game. So this stays
#: deliberately narrow — strip every nested span first, then look at what is left — and
#: the load-bearing check remains the control-image experiment, which needs to parse
#: nothing.
_PIPED = re.compile(r"(?<!\|)\|(?!\|)")
#: Spans whose contents are not top-level: quoted strings, command substitutions,
#: backticks, and parenthesised subshells. Innermost-first, applied repeatedly.
_NESTED_SPAN = re.compile(r"'[^']*'|\"[^\"]*\"|\$\([^()]*\)|`[^`]*`|\([^()]*\)")


def _top_level(ex: str) -> str:
    """`ex` with every nested span blanked out, so only top-level operators remain."""
    prev = None
    while prev != ex:
        prev, ex = ex, _NESTED_SPAN.sub(" ", ex)
    return ex


def _first_joint(ex: str) -> Optional[tuple[str, int]]:
    """The first top-level operator that joins two commands in `ex` (`&&`, `||`, `;`, `|`)
    and the position after it; None when `ex` is one command. A redirect (`2>&1`, `>|`)
    joins nothing."""
    quote, depth, i = "", 0, 0
    while i < len(ex):
        ch = ex[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 1
            elif ch == quote:
                quote = ""
        elif ch == "\\":
            i += 1
        elif ch in "'\"":
            quote = ch
        elif ch in "({":
            depth += 1
        elif ch in ")}":
            depth = max(0, depth - 1)
        elif depth == 0:
            if ex[i:i + 2] in ("&&", "||"):
                return ex[i:i + 2], i + 2
            if ch in ";\n":
                return ";", i + 1
            if ch == "|" and ex[i - 1:i] != ">":
                return "|", i + 1
        i += 1
    return None


def _past_echoes(ex: str) -> str:
    """`ex` from its first command that is not an `echo` or `printf` handing on to the next
    one (`&&`, `;`, a pipe): what is left once the lines that only write a small input are
    set aside. An echo on the left of `||` is not set aside: when it succeeds, nothing after
    it runs."""
    rest = ex.strip()
    while _BARE_ECHO.match(rest):
        joint = _first_joint(rest)
        if joint is None or joint[0] == "||":
            break
        rest = rest[joint[1]:].strip()
    return rest


# probe verbs that prove SOMETHING even when no tool token is known (e.g. an
# authored file's `test -f {path}`), so the shape rule has a positive anchor.
_PROBE_HINTS = ("command -v", "which ", "--version", "-version", "version",
                "test -f", "test -e", "import ", "-e1", "rscript", "perl -m")


def _tool_tokens(tool: str, aliases: Iterable[str] = ()) -> set[str]:
    """The tool plus its conda-prefix-stripped forms — mirrors evidence.r_namespace
    (r-ape→ape, bioconductor-deseq2→deseq2, python-foo→foo, perl-bio-x→bio-x) — plus
    the structural `aliases` the install primitive declared (a run-by-path repo's
    entrypoint file), which name the same artifact by another handle."""
    toks = {tool, *aliases}
    for pre in ("r-", "bioconductor-", "python-", "perl-"):
        if tool.lower().startswith(pre):
            toks.add(tool[len(pre):])
    return {t for t in toks if t}


def _references_tool(evidence: str, tool: str, aliases: Iterable[str] = ()) -> bool:
    """Does `evidence` invoke `tool` (or one of its `aliases`) as a word-boundary
    token? Boundary = the adjacent char is not an alphanumeric continuation (so `cat`
    does NOT match inside `concatenate`), with a perl `-M` exception (`-MBio::DB::HTS`
    glues the module to a capital letter, which is legitimate)."""
    low = evidence.lower()
    for t in _tool_tokens(tool, aliases):
        tl = t.lower()
        idx = low.find(tl)
        while idx != -1:
            before = low[idx - 1] if idx > 0 else " "
            after = low[idx + len(tl)] if idx + len(tl) < len(low) else " "
            left_ok = (not before.isalnum()) or low[max(0, idx - 2):idx] == "-m"
            right_ok = not after.isalnum()
            if left_ok and right_ok:
                return True
            idx = low.find(tl, idx + 1)
    return False


#: What an evidence command did in the shipped image — TWO states, read off the command's
#: structure, so it is DISCLOSURE: the ENV report says one of two sentences and nothing gates
#: on it (a string cannot tell what a command does at runtime; the gate is the control image).
#:   ran    the tool EXECUTED: it is the command word of a simple command that is not a file
#:          inspector or a PATH lookup; or an interpreter runs its module (`-m`), its script,
#:          its jar, or loads it and then calls something.
#:   found  everything else that passes the shape check: a PATH or package-metadata lookup, a
#:          file read that names it, a load with nothing after it, a mention inside a string.
#: "ran on data" is a sentence only a proven pipeline says; the ENV report says "ran".
EVIDENCE_RAN = "ran"
EVIDENCE_FOUND = "found"
EVIDENCE_KINDS = (EVIDENCE_RAN, EVIDENCE_FOUND)

#: Output plumbing — pipes into text filters and redirects that shape a command's OUTPUT and
#: say nothing about what it does; stripped before the segments are read.
_PLUMBING = re.compile(
    r"\s*(\|\s*(cat|head|tail|grep|sed|awk|tr|cut|wc|sort|uniq)\b[^|]*"
    r"|\d?>>?\s*/dev/null|\d?>&\d|2>&1)", re.I)


def _strip_plumbing(ev: str) -> str:
    prev = None
    out = ev
    while prev != out:
        prev, out = out, _PLUMBING.sub(" ", out)
    return out.strip()


#: Commands that read files and never run a program of their own: a segment whose command
#: word is one of these looks AT the tool without running it.
_INSPECTORS = frozenset({
    "grep", "egrep", "fgrep", "zgrep", "test", "[", "ls", "cat", "find", "stat", "file", "head",
    "tail", "wc", "readlink", "realpath", "strings", "md5sum", "sha256sum", "unzip", "tar", "zcat",
    "du", "echo", "printf", "true", "basename", "dirname",
})
#: PATH and shell-builtin lookups: they resolve a name, they run nothing.
_PATH_LOOKUPS = frozenset({"command", "which", "type", "hash", "whereis", "where"})
_INTERPRETERS = frozenset({"rscript", "r", "perl", "ruby", "node", "julia", "java", "bash", "sh", "zsh",
                           "dash"})
_PYTHON_RE = re.compile(r"^python[\d.]*$")


def _is_interpreter(base: str) -> bool:
    return base in _INTERPRETERS or bool(_PYTHON_RE.fullmatch(base))
#: Code that looks a package UP (its metadata, its version attribute) rather than running it.
_METADATA_LOOKUP = re.compile(
    r"installed\.packages\s*\(|importlib\.metadata|pkg_resources\.get_distribution|conda-meta|"
    r"\b_m\.version\s*\(|packageVersion\s*\(|__version__|find_spec\s*\(", re.I)
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
#: A load statement, in the three languages the tiers write evidence in.
_LOAD_STMT = re.compile(
    r"(?:\bfrom\s+[\w.]+\s+import\s+[\w.,\s*()]+|\bimport\s+[\w.,\s]+"
    r"|\b(?:library|require|requirenamespace|suppress(?:package(?:startup)?)?messages)\s*\([^)]*\)"
    r"|\buse\s+[\w:]+)", re.I)
#: Calls that print, convert or exit — after a load, these alone leave a load-only probe.
_INERT_CALLS = re.compile(
    r"\b(?:print|cat|message|paste0?|sprintf|format|str|len|type|q|quit|exit|sys\.exit|"
    r"as\.integer|length|nchar|repr|invisible|stopifnot|assert|sessionInfo|Sys\.time|"
    r"Sys\.getenv|getwd|R\.version|version)\s*\(", re.I)
_SHELL_WRAP = re.compile(r"^\s*(?:bash|sh|zsh|dash)\s+(?:-[a-z]+\s+)*?-[a-z]*c\s+([\"'])(.*)\1\s*$", re.S)


def _unwrap_shell(ev: str) -> str:
    """The command inside a `bash -c "…"` wrapper, else `ev` itself."""
    m = _SHELL_WRAP.fullmatch(ev.strip())
    return m.group(2) if m else ev


def _segments(ev: str) -> list[str]:
    """The command segments of `ev`, split on `;`, `|` and `&` OUTSIDE quotes — an escaped
    pipe inside a grep pattern is part of the pattern, not a pipe."""
    out, cur, quote = [], [], ""
    for ch in ev:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch in ";|&":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [s for s in out if s.strip()]


def _semicolon_segments(ex: str) -> list[str]:
    """Top-level `;`-separated segments: a `;` inside quotes, backticks, `( )` or `{ }` stays
    where it is. `&&` and `||` carry a status and are not a boundary here."""
    out, cur, quote, depth = [], [], "", 0
    for ch in ex:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
            cur.append(ch)
        elif ch in "({":
            depth += 1
            cur.append(ch)
        elif ch in ")}":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == ";" and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [s for s in out if s.strip()]


def _command_word_of(seg: str) -> str:
    """The segment's command word, lower-cased and stripped of its directory — through
    `core_data.default_step_tool`, the one reading the run primitives use, so `time bwa`,
    `env FOO=1 bwa` and `VAR=x bwa` all read as bwa."""
    from agent.models.core_data import default_step_tool
    cmd = default_step_tool(seg)
    return cmd.rsplit("/", 1)[-1].lower() if cmd else ""


def _interpreter_runs(args: list[str], toks: set[str]) -> bool:
    """Does an interpreter invocation RUN the tool: `-m <module>`, a `-jar`/`-cp` path or a
    script operand naming it, or inline code (`-c` / `-e`) that uses it outside a string —
    a load followed by a call, or a direct use? A mention only inside a string (a path
    handed to `open(`, a grep pattern) and a metadata lookup are not a run."""
    code: list[str] = []
    i = 0
    while i < len(args):
        a, low = args[i], args[i].lower()
        if low in ("-m", "-jar", "-cp", "-classpath") and i + 1 < len(args):
            if any(t in args[i + 1].lower() for t in toks):
                return True
            i += 2
            continue
        if low in ("-c", "-e") and i + 1 < len(args):
            code.append(args[i + 1])
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        if not code and any(t in low for t in toks):
            return True                     # the script the interpreter runs names the tool
        i += 1
    if not code:
        return False
    text = " ".join(code)
    if _METADATA_LOOKUP.search(text):
        return False
    nostr = _QUOTED.sub("''", text)
    ident = re.compile(r"(?<![\w.])(?:" + "|".join(re.escape(t) for t in sorted(toks)) + r")(?![\w])", re.I)
    if not ident.search(nostr):
        return False                        # named only inside a string, or not at all
    residue = _LOAD_STMT.sub(" ", nostr)
    if ident.search(residue):
        return True                         # called, dereferenced or passed as an argument
    residue = _INERT_CALLS.sub(" ", residue)
    return bool(re.search(r"[\w.$:]+\s*\(", residue))


def evidence_kind(evidence: str, tool: str = "", aliases: Iterable[str] = ()) -> str:
    """`ran` or `found` — see EVIDENCE_KINDS. Disclosure only; nothing gates on it.

    Comments are dropped, a `bash -c` wrapper opened, output plumbing stripped, then each
    segment's command word is read: a PATH lookup or a file inspector proves nothing ran; the
    tool (or a command the package ships, `aliases`) as the command word is a run; an
    interpreter is a run when `_interpreter_runs` says so of the tool or of a Python module
    the package installs (also among `aliases`). With no tool token to anchor on,
    any segment whose command word is neither a lookup nor an inspector counts as a run."""
    from agent.models.core_data import _SHELL_PRELUDE
    raw = (evidence or "").strip()
    if not raw:
        return EVIDENCE_FOUND
    ev = _strip_plumbing(_unwrap_shell(_COMMENT.sub(" ", raw)))
    toks = {t.lower() for t in _tool_tokens(tool, aliases)} if tool else set()
    for seg in _segments(ev):
        base = _command_word_of(seg)
        if not base or base in _PATH_LOOKUPS or base in _INSPECTORS or base in _SHELL_PRELUDE:
            continue
        if not toks or _references_tool(base, tool, aliases):
            return EVIDENCE_RAN         # the tool (or a name it ships) is the command word
        if _is_interpreter(base):
            try:
                words = shlex.split(seg)
            except ValueError:
                words = seg.split()
            idx = next((i for i, w in enumerate(words) if w.rsplit("/", 1)[-1].lower() == base), None)
            if _interpreter_runs(words[idx + 1:] if idx is not None else words, toks):
                return EVIDENCE_RAN
    return EVIDENCE_FOUND


def _discards_tool_status(ex: str, tool: str, aliases: Iterable[str] = ()) -> Optional[str]:
    """`tool … > f 2>&1; grep P f` — the `;` throws the tool's exit status away, so a tool
    that crashed or exited non-zero AFTER printing the pattern passes all the same (a crash
    banner has matched a grep). Refused when a segment before the last runs the tool, the
    last segment only inspects, and nothing reads `$?`. Returns the reason, or None."""
    if not tool or "$?" in ex:
        return None
    segs = _semicolon_segments(_unwrap_shell(ex))
    if len(segs) < 2:
        return None
    last = _command_word_of(segs[-1])
    if last not in _INSPECTORS:
        return None
    if not any(evidence_kind(s, tool, aliases) == EVIDENCE_RAN for s in segs[:-1]):
        return None
    return (f"evidence {ex!r} runs the tool, then `;`, then `{last}` reads what it printed — the "
            f"`;` discards the tool's own exit status, so a tool that crashed or exited non-zero "
            f"after printing the pattern passes all the same. Make the status count: "
            f"`tool … > /tmp/out.txt 2>&1 && grep -q PATTERN /tmp/out.txt`; for a tool that exits "
            f"non-zero when run bare, keep its status and test it: "
            f"`tool … > /tmp/out.txt 2>&1; rc=$?; grep -q PATTERN /tmp/out.txt && [ \"$rc\" -eq 1 ]`")


#: A tool that died: the signatures a shell or a runtime prints when a process is killed by a
#: signal. In a check's captured output they mean the tool did not run, whatever the exit code.
_CRASH_SIGNATURE = re.compile(
    r"Illegal instruction|Segmentation fault|Bus error|core dumped|Aborted \(core|\bKilled\b", re.I)
#: The runner's own timeout line (agent/skills/_proc.py) and the `timeout(1)` exit code.
_TIMED_OUT = re.compile(r"timed out after \d+\s*s|command timed out", re.I)
TIMEOUT_RC = 124

#: A PATH lookup of one name, with nothing after it but its own output thrown away.
_LOOKUP_ENDING = re.compile(
    r"(?:command\s+-v|which|type|hash)\s+(?:'[^']*'|[\w./+-]+)(?:\s*(?:\d?>>?\s*/dev/null|2>&1))*")


def lookup_ending(check: str) -> tuple[str, str]:
    """`(before, lookup)` for a check that ends by falling back to a PATH lookup
    (`bwa --help || bwa -h || command -v bwa`): what comes before its last `||`, and the
    lookup. `("", "")` for any other check.

    Read as one command such a check names the tool as a command word, so it reads as a
    run, yet it passes when the tool only sits on PATH. Whoever runs it runs `before`
    first, asks the lookup only when `lookup_may_answer`, and records the one that passed."""
    head, sep, tail = (check or "").rpartition("||")
    # Nothing follows the lookup, so no quote, `( )` or `{ }` closes after it: this `||`
    # is at the top of the command.
    if not sep or not head.strip() or not _LOOKUP_ENDING.fullmatch(tail.strip()):
        return "", ""
    return head.strip(), tail.strip()


def lookup_may_answer(rc, out: str = "") -> bool:
    """May a check's ending lookup answer for it, after what comes before it ended `rc`
    having printed `out`? Only when the tool started and ended by itself (it knows none of
    the flags tried). Not when the shell could not start it (126, 127: no such program, not
    executable, its interpreter or loader missing), when a signal killed it (129 to 192),
    when the check timed out or never ran (124, 125, no status), or when what it printed
    carries a crash signature (a wrapper that ends 1 after the program it starts was
    killed): a tool that cannot run is not validated by being on PATH."""
    return (isinstance(rc, int) and (0 < rc < TIMEOUT_RC or rc > 192)
            and not _CRASH_SIGNATURE.search(out or ""))



#: Writes into the image's own tree, or a package install, inside an evidence command. The
#: shipped image must run the tool as it is: a patch applied at evidence time proves the patched
#: container, not the image. A tool's ordinary output under /tmp, /var/tmp, /dev or a relative
#: path is not a write into the image.
_SYSTEM_PATH = r"(?:/(?:usr|opt|etc|lib|lib64|bin|sbin|srv|var/lib)/\S*|\S*(?:site|dist)-packages/\S*)"
_IMAGE_REDIRECT = re.compile(r"(?:^|[^\w>])\d?>>?\s*(" + _SYSTEM_PATH + r")")
_IMAGE_COPY = re.compile(r"\b(?:tee|cp|mv|install|ln)\b[^;&|\n]*?\s(" + _SYSTEM_PATH + r")(?=\s*(?:$|[;&|)\n]))")
_PKG_INSTALL = re.compile(r"\b(?:(?:pip3?|pipx|conda|mamba|micromamba|apt(?:-get)?|apk|yum|dnf|npm|cargo|gem|cpanm?)"
                          r"(?:\s+-{1,2}[\w=.-]+)*\s+install\b|uv\s+(?:pip\s+)?(?:install|sync)\b)")


def image_mutation(evidence: str) -> str:
    """The fragment of an evidence command that writes into the image or installs a package,
    or '' when it does neither."""
    ex = evidence or ""
    for rx in (_IMAGE_REDIRECT, _IMAGE_COPY, _PKG_INSTALL):
        m = rx.search(ex)
        if m:
            return m.group(0).strip()
    return ""


def evidence_shape_violation(evidence: str, tool: str = "",
                             aliases: Iterable[str] = (), *,
                             require_tool_token: bool = True) -> Optional[str]:
    """Return a reason string if `evidence` is a cheat shape, else None. Public so
    a face (MCP/CLI) can pre-flight an agent-authored evidence before a build.
    `aliases` are the other structural names of the same artifact (a run-by-path
    repo's entrypoint file, the commands a package ships, the Python modules it installs)
    that satisfy the token rule beside `tool`. `require_tool_token=False` skips that one
    clause, for a caller that applies it later with the names read off the built image.

    DEFENSE IN DEPTH, NOT THE DEFENSE. This reads a string, and a string rule cannot win
    against a string author — the audit walked through the previous version with four
    one-liners. The load-bearing check is the EXPERIMENT in
    `freeze_from_image._evidence_discriminates`: run the same evidence in a control image
    that lacks the tool and require it to FAIL there. What survives here is the cheap part
    — the shapes catchable with no container, before a build is attempted.

    Known and accepted residue: a token quoted as a mere string operand (`[ -n "samtools" ]`)
    still reads as an invocation. Distinguishing an executed token from a quoted one needs a
    shell parser, and the experiment catches it for free. Stating the gap beats pretending
    the regex closed it."""
    ev = (evidence or "").strip()
    if not ev:
        return "evidence is empty — nothing was checked"
    # Analyse the EXECUTED text: what the shell would actually run. (Only for analysis —
    # the command runs verbatim.) A `#` inside a quoted string is stripped too, which can
    # cost a false refusal on an unusual evidence; a loud, fixable refusal is the right
    # side to err on when the alternative is reading a comment as proof.
    ex = _COMMENT.sub(" ", ev).strip()
    if not ex:
        return f"evidence {ev!r} is entirely a comment — the shell would run nothing"
    if _CONST_TRUE.fullmatch(ex):
        return f"evidence {ev!r} is a constant-true cheat — it passes without exercising the tool"
    if sc := _SHORT_CIRCUITED.match(ex):
        return (f"evidence {ev!r} begins with a constant-true short-circuit "
                f"({sc.group(0).strip()!r}) — everything after `||` is skipped when it "
                f"succeeds, so the part naming the tool never runs")
    if _RC_LAUNDERED.search(ex):
        return (f"evidence {ev!r} ends by forcing exit 0 — the recorded `passed` would be "
                f"true whatever the tool did, so the check cannot fail and proves nothing")
    if what := image_mutation(ex):
        return (f"evidence {ev!r} modifies the image before running the tool ({what!r}): a patch "
                f"applied at evidence time proves the patched container, not the image, and the "
                f"shipped image must run the tool as it is. If the image needs the fix, build it in "
                f"(build_env_from_authors_recipe with a patch, or a Dockerfile layer) and freeze that; "
                f"if the tool cannot run on this host as shipped (an x86-only stack under emulation), "
                f"say so — the proof belongs to the locus that can run it")
    # A pipeline that ENDS in the tool (`printf … | tool -`) exits with the tool's own
    # status: nothing is laundered, so it is not this shape.
    _last = _PIPED.split(_top_level(ex))[-1]
    _last_stage = (_last.split() or ["?"])[0]
    if (_PIPED.search(_top_level(ex)) and "pipefail" not in ex
            and not (tool and _references_tool(_command_word_of(_last), tool, aliases))):
        # The FOURTH laundering shape, and the one a careful agent reaches for by
        # accident: a shell pipeline exits with its LAST stage's status, so
        # `exomiser --help | head -20` is rc=0 even in an image with no exomiser
        # at all (unpiped it is rc=127). Trimming output is a completely
        # reasonable thing to want; `head` is not a cheat, it is a convenience
        # that silently disables the check. So name the honest ways to keep it —
        # and name the ACTUAL last stage, never a hardcoded `head`/`grep`
        # templated from someone else's command.
        #
        # The remedy matters as much as the ruling: "redirect instead:
        # `... > /dev/null`" is a trap for the exact class of tool this repo
        # installs — most bioinformatics CLIs print their banner/usage to STDERR
        # and exit non-zero when bare, so that advice produces a second failure
        # whose message then blames the image. The capture-to-file idiom is the
        # one that survives both: the redirect order `> file 2>&1` is
        # load-bearing (`2>&1 > file` duplicates stderr to the terminal FIRST
        # and leaves the file empty).
        return (f"evidence {ev!r} pipes into another command, and a pipeline exits with "
                f"its LAST stage's status — so the recorded `passed` reports "
                f"`{_last_stage}`, not the tool. It would pass in an image without the "
                f"tool at all. Two honest shapes: capture then check, with the tool's own "
                f"status kept — `tool ... > /tmp/out.txt 2>&1 && grep -q PATTERN /tmp/out.txt` "
                f"(that redirect ORDER matters: most bioinformatics CLIs print to stderr, and "
                f"`2>&1 > file` leaves the file empty; a tool that exits non-zero when run bare "
                f"keeps its status with `rc=$?` and tests it) — or keep the pipe and make it "
                f"honest: `set -o pipefail; ...` (the tool's own exit code then counts)")
    if tool and (why := _discards_tool_status(ex, tool, aliases)):
        return why
    if _BARE_ECHO.match(ex) and "$(" not in ex and "`" not in ex:
        # `printf … > in.fa && tool in.fa` writes a small input and runs the tool on it: the
        # rule is about what is left once such lines are set aside, and that must run the tool.
        rest = _past_echoes(ex)
        if (_BARE_ECHO.match(rest)
                or (require_tool_token and evidence_kind(rest, tool, aliases) != EVIDENCE_RAN)):
            return f"evidence {ev!r} only echoes a string — it never invokes the tool"
    if tool:
        if require_tool_token and not _references_tool(ex, tool, aliases):
            others = [a for a in aliases if a and a != tool]
            also = f" (nor its entrypoint {', '.join(repr(a) for a in others)})" if others else ""
            return (f"evidence {ev!r} never references the tool token {tool!r}{also} as a "
                    f"word-boundary invocation — it cannot prove {tool!r} is present")
        return None
    # no tool token (e.g. an authored file): require a recognizable presence probe
    if not any(h in ex.lower() for h in _PROBE_HINTS):
        return f"evidence {ev!r} has no recognizable presence probe and no tool token to anchor on"
    return None


# ---------------------------------------------------------------------------
# CONTRACT COVERAGE — the third state.
#
# A gate answers a binary question (violations or none) over a domain with THREE
# states: checked-and-good, checked-and-bad, and NOTHING TO CHECK. With no way to
# say the third, every clause whose subject is absent returns "no violations" —
# absence reads as compliance, and a green badge can rest on clauses that never
# looked at anything.
#
# So every clause reports WHAT IT SAW alongside whether it objected:
#
#   CHECKED         the clause examined >= 1 real observation. Its silence is evidence.
#   NOT_APPLICABLE  the precondition is genuinely absent and that absence is ITSELF a
#                   fact — no accelerator was claimed, the artifact is not gated, no
#                   synthesized step exists. Nothing was skipped; there was nothing to
#                   check, and saying so is honest.
#   UNOBSERVED      the clause found nothing to look at but its subject SHOULD exist.
#                   The honesty hole: silence here is NOT evidence.
#
# This GATES NOTHING. It changes no build's pass/fail.
# What it changes is what a passing record is allowed to imply: freeze
# returns `degraded` instead of `proven` when the green rests on unobserved clauses,
# and ENV.html prints the coverage line under "How this was verified". The distinction
# between NOT_APPLICABLE and UNOBSERVED is the entire point; collapsing them back into
# one "didn't run" bucket would restore the defect this exists to fix.
# ---------------------------------------------------------------------------

from dataclasses import dataclass, field  # noqa: E402  (kept beside its users)

CHECKED = "checked"
NOT_APPLICABLE = "not_applicable"
UNOBSERVED = "unobserved"

COVERAGE_STATUSES = (CHECKED, NOT_APPLICABLE, UNOBSERVED)

#: What a clause establishes when it passes — which tells a reader what an UNOBSERVED
#: verdict on it actually costs them.
ASSURANCE = "assurance"    # we PROVED something about the artifact (it built, it ran, policy holds)
DISCLOSURE = "disclosure"  # we RECORDED something about it (what shipped, what it calls itself)


@dataclass(frozen=True)
class ClauseCoverage:
    """What one contract clause actually looked at. Disclosure, never a gate."""
    clause: str
    """The clause's own name (`VALIDATED_IN_IMAGE`, `POLICY_CLEAN.accelerator`, …)."""
    covers: tuple
    """The invariant-id prefixes whose violations this clause accounts for — the JOIN
    between the two halves of a BuildContract, and the thing that keeps them in step.
    Mostly the clause name itself, but not always: the accelerator clause emits `I12.*`
    and the license clause `I13.*`, so a name-prefix convention would have been a rule
    with silent exceptions. Stated explicitly and LINTED (a violation whose invariant no
    clause covers fails the test suite), so adding a clause without its coverage entry —
    the exact way this disclosure would rot back into nothing — is a build break."""
    status: str
    """One of COVERAGE_STATUSES."""
    observations: int
    """How many real things the clause examined. 0 for NOT_APPLICABLE and UNOBSERVED."""
    detail: str
    """One human-readable line: what was examined, or why there was nothing to examine."""
    establishes: str = ASSURANCE
    """ASSURANCE or DISCLOSURE. An UNOBSERVED assurance clause means we proved less than
    the badge implies; an UNOBSERVED disclosure clause means the record SAYS less. Both
    matter, they are not the same complaint, and the difference is worth one field."""


@dataclass(frozen=True)
class BuildContract:
    """The full result of evaluating the Layer-1 contract: what it objected to AND
    what it managed to look at. `check_build` returns only the first half (its
    signature is load-bearing across ~8 call sites); anything that RENDERS or REPORTS
    the contract should take the whole thing, so the report can never claim more
    coverage than the check had."""
    violations: list[dict] = field(default_factory=list)
    coverage: list[ClauseCoverage] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when nothing objected. NOT the same as "fully observed" — read
        `unobserved` for that. Keeping them separate is the point."""
        return not self.violations

    @property
    def unobserved(self) -> list[ClauseCoverage]:
        return [c for c in self.coverage if c.status == UNOBSERVED]

    @property
    def checked(self) -> list[ClauseCoverage]:
        return [c for c in self.coverage if c.status == CHECKED]

    @property
    def not_applicable(self) -> list[ClauseCoverage]:
        return [c for c in self.coverage if c.status == NOT_APPLICABLE]

    @property
    def observations(self) -> int:
        return sum(c.observations for c in self.coverage)

    def summary(self) -> str:
        """The one-line coverage disclosure that goes under a green badge, e.g.
        "3 clause(s) checked on 8 real observation(s) · 3 not applicable ·
         1 UNOBSERVED (WELL_FORMED.shipped_binaries)"."""
        parts = [f"{len(self.checked)} clause(s) checked on {self.observations} real observation(s)"]
        if self.not_applicable:
            parts.append(f"{len(self.not_applicable)} not applicable")
        if self.unobserved:
            parts.append(f"{len(self.unobserved)} UNOBSERVED "
                         f"({', '.join(c.clause for c in self.unobserved)})")
        return " · ".join(parts)

    def as_dict(self) -> dict:
        """JSON-able form for an outcome payload / a rendered report."""
        return {
            "summary": self.summary(),
            "fully_observed": not self.unobserved,
            "observations": self.observations,
            "clauses": [{"clause": c.clause, "status": c.status, "establishes": c.establishes,
                         "covers": list(c.covers),
                         "observations": c.observations, "detail": c.detail}
                        for c in self.coverage],
        }


def coverage_disclosure(contract: BuildContract) -> dict:
    """The coverage fields to merge into a freeze's outcome payload — one definition, so
    the two freeze paths (`freeze` and `freeze_from_image`) disclose identically.

    THE CALLER BRANCHES, THIS DOES NOT. A helper that returned the outcome function
    itself would be invisible to `scripts/extract_outcomes.py`, which harvests the
    decision surface by reading the literal helper NAME and its constant code at each
    call site — the exact anti-pattern `outcomes.py` documents. So the shared part is the
    payload; the call site writes an explicit `if contract.unobserved: degraded(...) else
    proven(...)` with literal codes, and the harvested model stays complete.

    THE DEGRADE RULE (`contract.unobserved`) IS STRUCTURAL, NOT HEURISTIC, deliberately.
    It fires on "this clause had nothing to look at" — a fact about the record. It does
    NOT fire on evidence that only finds the tool, even though that is the commonest
    real weakness: `evidence_kind` is a string reader that classifies the correct
    artifact and the known-broken one identically, so driving the primary outcome tag
    off it would put a known-unreliable signal in the load-bearing position. The kind
    stays an advisory and a line in the coverage detail."""
    if contract.violations:
        raise AssertionError(
            "coverage_disclosure called on a contract with violations — the caller must "
            "refuse first; a green tag must never be derived from a failing contract")
    payload = {"contract_coverage": contract.as_dict()}
    if contract.unobserved:
        # Split by what the gap costs: an ASSURANCE gap needs action, a DISCLOSURE gap
        # (no shipped_binaries to describe) is the common, expected case.
        assurance = [c for c in contract.unobserved if c.establishes == ASSURANCE]
        disclosure = [c for c in contract.unobserved if c.establishes != ASSURANCE]
        lines = [f"the honesty contract PASSED and the env is registered and shippable. "
                 f"`degraded` is a coverage tag, not a failure: {len(contract.unobserved)} "
                 f"clause(s) had nothing to examine."]
        if assurance:
            lines.append(
                "PROVES LESS than a fully-observed record (assurance): "
                + ", ".join(c.clause for c in assurance)
                + ". Re-freeze with `evidence={tool: <command that RUNS the tool>}` to "
                  "close the evidence gap.")
        if disclosure:
            lines.append(
                "SAYS less, but proves the same (disclosure): "
                + ", ".join(c.clause for c in disclosure)
                + ". The record carries nothing for these to examine; what the image "
                  "proves is unchanged.")
        payload["coverage_advisory"] = " ".join(lines)
    return payload


# ---------------------------------------------------------------------------
# POLICY — accelerator honesty (I12) and the license firewall (I13).
#
# Each clause returns (coverage, violations) from ONE walk. The coverage verdict is
# decided at the SAME early-return that decides whether to check — deliberately, so
# the two can't drift: a separate `coverage_of(result)` function would be a second
# copy of every precondition, which is the exact defect class this codebase keeps
# paying for (audit RC2: one truth in N places, drifting in N-1).
# ---------------------------------------------------------------------------

#: I12 is answered by TWO clauses, so each must name the EXACT ids it owns rather than
#: claim the whole `I12.` prefix — the `_VII_COVERS` discipline. A broad prefix on both
#: makes every accelerator violation claimed twice, and the anti-drift lint reads a
#: doubly-owned invariant as ownership by nobody in particular.
_ACCEL_STRUCTURAL_COVERS = (
    "I12.mps_dev_only",
    "I12.accel_toolkit_version_required",
    "I12.runtime_verified_needs_probe",
    "I12.runtime_verified_needs_driver",
    "I12.runtime_probe_not_captured",
    "I12.runtime_probe_incomplete",
    "I12.runtime_probe_failed",
)
_ACCEL_OBSERVED_COVERS = (
    "I12.accel_absent_from_image",
    "I12.accel_type_mismatch",
    "I12.accel_version_mismatch",
)


def _clause_accelerator(acc: Any) -> tuple[ClauseCoverage, list[dict]]:
    """I12, first half — is the accelerator claim internally well-formed?

    Everything this clause reads is written by the same agent that writes the claim,
    so it cannot tell a true block from a well-typed false one. That is not a flaw in
    it — a structural check is worth having — but alone it compares a record against
    itself. `_clause_accelerator_observed` is the half that opens the image."""
    v: list[dict] = []
    if not isinstance(acc, dict) or (acc.get("type") or "none") == "none":
        return (ClauseCoverage("POLICY_CLEAN.accelerator", _ACCEL_STRUCTURAL_COVERS, NOT_APPLICABLE, 0,
                               "no accelerator claimed — I12 has nothing to check, "
                               "and the artifact claims no GPU capability"), v)
    atype = acc.get("type")
    cov = ClauseCoverage("POLICY_CLEAN.accelerator", _ACCEL_STRUCTURAL_COVERS, CHECKED, 1,
                         f"accelerator.type={atype} — checked for toolkit/driver/runtime honesty")
    if atype == "mps":
        if not acc.get("dev_only"):
            v.append({"invariant": "I12.mps_dev_only", "where": "accelerator",
                      "message": "accelerator.type=mps must set dev_only=true — Metal/MPS does "
                                 "not survive containerization to the shipped linux image, so it "
                                 "can never be a property of the deliverable."})
        return (cov, v)
    if not (acc.get("toolkit_version") or "").strip():
        v.append({"invariant": "I12.accel_toolkit_version_required", "where": "accelerator",
                  "message": f"accelerator.type={atype} requires toolkit_version (the CUDA/ROCm "
                             f"toolkit baked into the image) — host-driver compatibility depends on it."})
    if (acc.get("runtime") or "build_only") == "runtime_verified":
        probe = acc.get("runtime_probe")
        if not probe or (isinstance(probe, str) and not probe.strip()):
            v.append({"invariant": "I12.runtime_verified_needs_probe", "where": "accelerator",
                      "message": f"accelerator.runtime=runtime_verified claims a kernel ran on a real "
                                 f"{atype} device, but no runtime_probe is recorded — without a GPU "
                                 f"runner this must stay runtime=build_only."})
        elif not isinstance(probe, dict):
            # A STRING here is the whole defect. `runtime_probe` is documented as "the
            # proof", has no producer anywhere in this codebase, and is reachable only
            # by typing it into patch_pipeline — so the strongest claim in the
            # accelerator vocabulary was satisfiable by writing a sentence. Worse, the
            # system cannot even produce the thing being claimed: `--gpus` and
            # apptainer's `--nv` appear nowhere in it, so no container this system
            # starts has ever had a device visible to it.
            v.append({
                "invariant": "I12.runtime_probe_not_captured", "where": "accelerator",
                "message": f"accelerator.runtime_probe is a hand-written string "
                           f"({str(probe)[:60]!r}), and a sentence is not evidence that a kernel "
                           f"ran on a {atype} device. It must be a CAPTURED record — "
                           f"{{command, returncode, output, locus}} — produced by actually "
                           f"running the probe where the device is. No producer of one exists "
                           f"yet, so today the honest setting is runtime=build_only: the image "
                           f"carries the toolkit, and execution on hardware was not verified."})
        else:
            missing = [k for k in ("command", "returncode", "locus") if k not in probe]
            if missing:
                v.append({
                    "invariant": "I12.runtime_probe_incomplete", "where": "accelerator",
                    "message": f"accelerator.runtime_probe is a captured record but omits "
                               f"{', '.join(missing)} — a probe that does not say what ran, "
                               f"whether it succeeded, and WHERE cannot distinguish a real "
                               f"{atype} device from a CPU fallback."})
            elif probe.get("returncode") not in (0, "0"):
                v.append({
                    "invariant": "I12.runtime_probe_failed", "where": "accelerator",
                    "message": f"accelerator.runtime=runtime_verified, but the recorded probe "
                               f"exited {probe.get('returncode')!r} — evidence that exists and "
                               f"says FAILED cannot be read as verification."})
        if not (acc.get("min_driver_version") or "").strip():
            v.append({"invariant": "I12.runtime_verified_needs_driver", "where": "accelerator",
                      "message": f"accelerator.runtime=runtime_verified for {atype} must record "
                                 f"min_driver_version (the host-driver floor the image needs)."})
    return (cov, v)


def _accel_version_agrees(claimed: str, observed: str) -> bool:
    """Does a claimed toolkit version agree with the one read off the image?

    Deliberately a PREFIX test on dot-components, not equality. The image states its
    version at whatever precision its packaging chose — nvidia's ENV says `12.4.1`,
    the toolkit directory it ships alongside says `12.4`, conda says `12.4` — and all
    three describe one toolkit. A record claiming `12.4` over an image reporting
    `12.4.1` is accurate, and refusing it would train callers to copy whatever string
    silences the gate, which is how a check stops being read.

    What it must still catch is a DIFFERENT toolkit: 11.8 vs 12.4, or 99.9 vs
    anything. Component-wise prefix does exactly that, and `12.4` vs `12.40` stays a
    mismatch because the comparison is per-component, never per-character.
    """
    c = [x for x in (claimed or "").strip().split(".") if x]
    o = [x for x in (observed or "").strip().split(".") if x]
    if not c or not o:
        return True                       # nothing to disagree about; handled by caller
    n = min(len(c), len(o))
    return c[:n] == o[:n]


def _clause_accelerator_observed(acc: Any, observed: Any) -> tuple[ClauseCoverage, list[dict]]:
    """I12, second half — the accelerator CLAIM against the shipped image.

    `_clause_accelerator` above checks that an accelerator block is internally
    well-formed: a cuda claim carries some toolkit_version, a runtime_verified claim
    carries some probe string. Every one of those fields is written by the same agent
    that writes the claim, so the whole clause compares a record against itself. On an
    arm64 Mac with no NVIDIA hardware in the building, a record reading
    `type: cuda, toolkit_version: 99.9, runtime: runtime_verified,
    runtime_probe: "yes there is definitely a gpu"` cleared the contract over a
    pyfaidx image that has never contained a line of CUDA — and the coverage line said
    "checked for toolkit/driver/runtime honesty", one observation. It had observed
    nothing; it had re-read the claim.

    This clause is the observation. `image_accelerator` is captured by the producer at
    freeze (locus.image_accelerator, which opens the image) and compared here — two
    fields, separate provenance, exactly as BUILT.platform compares `image_arch`
    against `platform`. Re-deriving it inside the contract would be the I5 laundering
    shape, a value checked against itself, and would put a `docker run` per env inside
    `list_installed_pipelines`.

    Kept SEPARATE from the structural clause rather than folded into it because the
    two can be true and false independently, and a single status could not say which
    half was missing: a record can be perfectly well-formed and describe an image that
    does not exist as described.
    """
    v: list[dict] = []
    claimed_type = (acc or {}).get("type") if isinstance(acc, dict) else None
    claimed_type = (claimed_type or "none").strip().lower()

    if claimed_type in ("", "none"):
        # "No claim to compare" is true of the COMPARISON and must not stand in for
        # "nothing to say about this image", which is a different sentence: an image
        # whose package list carries a whole CUDA runtime can sit under a record
        # that claims no accelerator. NOT_APPLICABLE means "the precondition is
        # genuinely absent AND that absence is itself a fact"; an uncaptured
        # `image_accelerator` is a fact about our INPUTS, and rendering it as one
        # about the artifact ("claims no GPU capability") misleads the reader who
        # opens the page to decide whether to request a GPU node.
        #
        # Under-claiming is NOT a violation and must never become one — the harmful
        # direction is claiming a GPU you do not have, which is what the allocation is
        # spent on. So this reports and does not refuse.
        if isinstance(observed, dict) and observed.get("resolved"):
            obs_t = (observed.get("type") or "").strip().lower()
            if obs_t and obs_t != "none":
                obs_v = (observed.get("version") or "").strip()
                return (ClauseCoverage(
                    "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
                    f"no accelerator claimed, but the shipped image carries "
                    f"{obs_t}{(' ' + obs_v) if obs_v else ''} "
                    f"({observed.get('source') or 'the image'}). Not a violation — "
                    f"under-claiming costs nobody an allocation — but the toolkit is "
                    f"there and the record now says so"), v)
            return (ClauseCoverage(
                "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
                "no accelerator claimed, and the shipped image was opened and carries "
                "no accelerator toolkit — claim and image agree"), v)
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, NOT_APPLICABLE, 0,
            "no accelerator claimed and nothing opened the image — there is neither a "
            "claim to check nor an observation to report"), v)

    if claimed_type == "mps":
        # Metal never survives containerization; _clause_accelerator forces dev_only
        # for it. There is nothing to find in a linux image and its absence is not a
        # finding — looking would manufacture a violation out of the expected case.
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, NOT_APPLICABLE, 0,
            "accelerator.type=mps is dev-only by I12 and is not a property of the "
            "shipped linux image — there is nothing in the image to observe"), v)

    if not isinstance(observed, dict) or not observed.get("resolved"):
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, UNOBSERVED, 0,
            f"no image_accelerator recorded — nothing opened the image to check whether "
            f"the claimed {claimed_type} toolkit is actually in it, so "
            f"`toolkit_version: {(acc or {}).get('toolkit_version') or '?'}` is the "
            f"caller's word repeated back rather than a fact about the artifact"), v)

    obs_type = (observed.get("type") or "").strip().lower()
    obs_ver = (observed.get("version") or "").strip()
    claimed_ver = ((acc or {}).get("toolkit_version") or "").strip()
    src = observed.get("source") or "the image"

    if obs_type == "none":
        v.append({
            "invariant": "I12.accel_absent_from_image", "where": "accelerator",
            "message": f"the record claims accelerator.type={claimed_type}"
                       f"{f' (toolkit {claimed_ver})' if claimed_ver else ''}, but the shipped "
                       f"image contains no accelerator toolkit at all — {src}. A GPU claim is "
                       f"the one thing a user cannot check before committing the allocation, so "
                       f"it may not rest on the caller's say-so. Three ways out, and which one "
                       f"is right depends on a fact only you can check: (1) if the image has no "
                       f"GPU support, declare accelerator.type=none — that is then TRUE; (2) if "
                       f"it should have and doesn't, ship one that does (build FROM a cuda/rocm "
                       f"base, or install the toolkit into the env); (3) if the toolkit IS in "
                       f"the image but somewhere the probe does not search — vendor tarballs "
                       f"routinely bundle libcuda*/libcublas* in a TOOL-LOCAL lib/ dir rather "
                       f"than a standard prefix — then this refusal is a gap in the probe, not "
                       f"a defect in your record. Say so; do NOT resolve it by declaring "
                       f"type=none, which would put a false statement in the artifact to get "
                       f"past a check."})
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
            f"the image was opened and carries no accelerator toolkit, against a "
            f"{claimed_type} claim"), v)

    if obs_type != claimed_type:
        v.append({
            "invariant": "I12.accel_type_mismatch", "where": "accelerator",
            "message": f"the record claims accelerator.type={claimed_type} but the shipped "
                       f"image carries {obs_type} ({src}). These are different vendors' "
                       f"toolchains and a binary built against one does not run on the other."})
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
            f"the image carries {obs_type}, the record claims {claimed_type}"), v)

    if claimed_ver and obs_ver and not _accel_version_agrees(claimed_ver, obs_ver):
        v.append({
            "invariant": "I12.accel_version_mismatch", "where": "accelerator",
            "message": f"the record claims {claimed_type} toolkit {claimed_ver} but the shipped "
                       f"image carries {obs_ver} ({src}). Host-driver compatibility is decided "
                       f"by the toolkit actually in the image, so the wrong number here sends a "
                       f"user to provision the wrong driver floor."})
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
            f"the image carries {claimed_type} {obs_ver}, the record claims {claimed_ver}"), v)

    if claimed_ver and not obs_ver:
        # The toolkit is there and is the right vendor, but no source in the image
        # states a version without being interpreted (nvcc-only images). The type is
        # confirmed; the number is not. Saying so beats both a silent pass and a
        # refusal of something that is probably right.
        return (ClauseCoverage(
            "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
            f"the image really does carry a {claimed_type} toolkit ({src}), but states no "
            f"version that can be read without interpreting prose — the claimed "
            f"{claimed_ver} is unconfirmed"), v)

    return (ClauseCoverage(
        "POLICY_CLEAN.accelerator_observed", _ACCEL_OBSERVED_COVERS, CHECKED, 1,
        f"the image really does carry {obs_type}"
        f"{f' {obs_ver}' if obs_ver else ''}, the accelerator the record claims ({src})"), v)


def _clause_provenance(result: dict) -> tuple[ClauseCoverage, list[dict]]:
    """PROVENANCE_CLEAN — the firewall around the synthesis tier (agent-as-generator).
    A synthesized install must carry a full audit trail INTO the recipe: every
    sub-command tagged EXTRACTED (lifted verbatim from a named repo file, with that
    file's sha256) or AGENT_AUTHORED. The authoritative grounding ran at authoring
    (synth_build re-verified every command against the live repo fetch); this is the
    defense-in-depth that refuses a synthesized recipe which reached the build
    WITHOUT its provenance — a hand-injected or bug-dropped record — so nothing
    untraceable to the tool's own files can ship. Structural (no network)."""
    v: list[dict] = []
    synthesized = 0
    examined = 0
    for st in result.get("longtail_steps") or []:
        if not isinstance(st, dict):
            continue
        prov = st.get("provenance") or {}
        if prov.get("source") != "synthesized":
            continue
        synthesized += 1
        cmds = prov.get("commands") or []
        examined += len(cmds)
        if not cmds:
            v.append({"invariant": "PROVENANCE_CLEAN.synthesized_empty",
                      "where": f"longtail[{st.get('purpose','?')}]",
                      "message": "a synthesized install carries no command provenance — its audit "
                                 "trail was lost; refusing to ship an untraceable recipe."})
            continue
        for i, c in enumerate(cmds):
            cp = (c or {}).get("provenance") or {}
            src = cp.get("source")
            if src not in ("extracted", "agent_authored"):
                v.append({"invariant": "PROVENANCE_CLEAN.untagged_command",
                          "where": f"longtail[{st.get('purpose','?')}].commands[{i}]",
                          "message": f"synthesized command {i} has provenance source {src!r} — only "
                                     f"'extracted' or 'agent_authored' may ship (it is untraceable)."})
            elif src == "extracted" and not (cp.get("origin_file") and cp.get("origin_sha256")):
                v.append({"invariant": "PROVENANCE_CLEAN.extraction_unanchored",
                          "where": f"longtail[{st.get('purpose','?')}].commands[{i}]",
                          "message": f"synthesized command {i} claims EXTRACTED but names no "
                                     f"origin_file + origin_sha256 — an extraction must anchor to the "
                                     f"file it was lifted from."})
    if not synthesized:
        return (ClauseCoverage("PROVENANCE_CLEAN", ("PROVENANCE_CLEAN",), NOT_APPLICABLE, 0,
                               "no synthesized (agent-generated) install step — every install "
                               "command came from a packaged tier, so there is no audit trail "
                               "to demand"), v)
    return (ClauseCoverage("PROVENANCE_CLEAN", ("PROVENANCE_CLEAN",), CHECKED, examined,
                           f"{examined} command(s) across {synthesized} synthesized step(s) "
                           f"checked for EXTRACTED/AGENT_AUTHORED provenance"), v)


def _clause_license(result: dict) -> tuple[ClauseCoverage, list[dict]]:
    """I13 — license-gated artifacts must not be marked redistributable and must
    name their license(s). The procedural firewall against republishing a gated
    artifact (cellranger, dorado, AlphaFold params, …).

    Reads gatedness through `core_data.record_is_gated`, which also honours the `gated`
    key a record on disk may carry.

    TWO WAYS TO BE GATED, and both arm the clause. `license_gated` is the agent's
    DECLARATION, and `redistributable` is derived from it (`not gated`,
    freeze_tools.py) — so if the declaration alone armed this clause, an agent that
    simply never mentions a licence would get `redistributable: true` and an
    unexamined NOT_APPLICABLE: self-certification arming its own firewall, a claim
    standing in for an observation.

    The second way is OBSERVED: the SBOM carries the licence read out of each
    package's `conda-meta/*.json` IN THE SHIPPED IMAGE, and a package whose licence
    asserts a restriction makes the artifact gated as a matter of fact, whatever the
    record declares. bioconda ships `novoalign` ("Commercial (requires license for use)")
    and `sentieon`, both with a BioContainer the resolver will happily recommend adopting
    by digest. An observation cannot be un-said by an assertion — the same rule I3 applies
    to a failed validation — so it ARMS the clause rather than adding a parallel one, and
    the two requirements below are then identical either way.

    Coverage is reported honestly: `unrecognized` licences are counted and named in the
    detail line, because this clause can only speak for the packages whose licence it
    could read AND recognise. pip/dist-info packages carry no licence in the scan at all."""
    v: list[dict] = []
    observed = _core_data.restricted_packages(result)
    declared = _core_data.record_is_gated(result)
    pkgs = [p for p in (result.get("resolved_packages") or []) if isinstance(p, dict)]
    unknown = _core_data.unrecognized_packages(result)
    # what this clause can and cannot speak for — appended to whichever verdict follows,
    # so "nothing restricted" is never read as "every licence was understood".
    reach = (f"{len(pkgs) - len(unknown)}/{len(pkgs)} package licences recognised"
             + (f"; {len(unknown)} unrecognised ("
                + ", ".join(p["name"] for p in unknown[:5])
                + (f", and {len(unknown) - 5} more" if len(unknown) > 5 else "") + ")"
                if unknown else "")) if pkgs else "no conda/pip closure to read licences from"

    if not (declared or observed):
        return (ClauseCoverage("POLICY_CLEAN.license", ("I13",), NOT_APPLICABLE, len(pkgs),
                               "not license-gated: nothing declared it and no package's own "
                               f"licence asserts a restriction — {reach}"), v)

    why = ("declared license_gated=true" if declared and not observed else
           "OBSERVED in the shipped image: " + ", ".join(
               f"{p['name']} {p['version']} — {p['license']!r}" for p in observed[:4]))
    cov = ClauseCoverage("POLICY_CLEAN.license", ("I13",), CHECKED, max(1, len(observed)),
                         f"license-gated ({why}) — checked that it is marked "
                         f"non-redistributable and names its license(s); {reach}")
    if result.get("redistributable", True):
        v.append({"invariant": "I13.gated_not_redistributable", "where": "redistributable",
                  "message": (
                      "license_gated=true requires redistributable=false — a gated tool's "
                      "image must never be marked redistributable."
                      if declared and not observed else
                      f"redistributable=true contradicts the shipped image's own package "
                      f"metadata ({why}). Re-freeze with gated=True + licenses=[…]; that "
                      f"sets redistributable=false and keeps the image out of any registry "
                      f"push. If the licence genuinely permits redistribution, it still has "
                      f"to be DECLARED — this artifact cannot claim it by default.")})
    if not (result.get("licenses") or []):
        v.append({"invariant": "I13.gated_license_recorded", "where": "licenses",
                  "message": "license_gated=true requires at least one entry in licenses[] naming "
                             "the license/terms the artifact is bound by."
                             + ("" if declared and not observed else
                                f" Gatedness here was OBSERVED, not declared ({why}).")})
    return (cov, v)


# ---------------------------------------------------------------------------
# The contract.
# ---------------------------------------------------------------------------

#: The `control` verdicts a producer writes onto a verification record — the result of
#: re-running that evidence in a digest-pinned image that LACKS the tool. Named here
#: because the serve side reads them and the two producers write them
#: (`env_build.verify_in_image`, `freeze_from_image._probe_tools`); three spellings of
#: "discriminating" across three files is how this codebase's defects start.
CONTROL_DISCRIMINATING = "discriminating"   # failed without the tool — the pass means something
CONTROL_VACUOUS = "vacuous"                 # passed without the tool — it proves nothing
CONTROL_UNCHECKED = "unchecked"             # the experiment could not be run — absence, not a pass

#: The invariant ids the base VALIDATED_IN_IMAGE clause accounts for. Spelled out rather
#: than left as the `VALIDATED_IN_IMAGE` prefix because `.discriminates` below is a
#: SEPARATE clause under the same prefix, and the coverage lint requires every emitted id
#: to be claimed by exactly one clause.
_VII_COVERS = ("VALIDATED_IN_IMAGE.no_evidence",
               "VALIDATED_IN_IMAGE.evidence_shape",
               "VALIDATED_IN_IMAGE.evidence_passed",
               "VALIDATED_IN_IMAGE.tool_crashed")


#: THE LAYER-1 ROSTER, AS DATA — the counterpart of `agent/skills/invariants.py` for
#: Layer 2. `install_pipeline_brief` and the reports read this roster rather than
#: hand-writing the list, and `tests/test_invariant_registry.py` asserts every clause
#: `check_build` emits is claimed by an entry here, so a fifth guarantee cannot appear
#: without this roster learning about it.
LAYER1_GUARANTEES: tuple[tuple[str, str], ...] = (
    ("BUILT",
     "the env image + image_digest, recorded as the local Docker daemon reported them at "
     "freeze, and the image is the architecture the record claims (a digest naming NO architecture is a manifest "
     "list — two machines pulling it ship different bytes — and is refused)"),
    ("VALIDATED_IN_IMAGE",
     "every tool's evidence command re-runs green INSIDE the shipped image AND "
     "discriminates — it references the tool as a real token, is not a constant-true "
     "short-circuit or rc-laundered, and on the agent-authored path must FAIL in a "
     "digest-pinned control image that lacks the tool. Because install==ship, the bytes "
     "validated are the bytes that run on HPC"),
    ("POLICY_CLEAN",
     "I12 accelerator honesty (cuda/rocm need toolkit_version; mps is dev_only; "
     "runtime_verified needs a CAPTURED probe + min_driver_version) checked BOTH for "
     "well-formedness and against the toolkit actually read off the shipped image, plus "
     "I13 license firewall (gated => redistributable:false AND licenses[] recorded)"),
    ("PROVENANCE_CLEAN",
     "the firewall around the SYNTHESIS tier (agent-as-generator): a synthesized install "
     "must carry its audit trail into the recipe — every sub-command tagged `extracted` "
     "(lifted verbatim from a named repo file, anchored by that file's sha256) or "
     "`agent_authored`. NOT_APPLICABLE when no step was synthesized"),
    ("WELL_FORMED",
     "every sub-record with a declared model parses — today `shipped_binaries[]` against "
     "ShippedBinary. Asserted at BOTH ends: on write (EnvCache.register) and on serve "
     "(check_build), because a gate only at the producer grandfathers in everything "
     "frozen before it existed"),
)
#: This roster exists so no guarantee can refuse while being written down nowhere: a
#: clause that is enforced but named in no steering document leaves every hand-written
#: summary of the Layer-1 contract wrong (the I5/I10 rot, at Layer 1), and the registry
#: lint makes that omission impossible.


# --- What a guarantee is worth over ONE record ------------------------------
# The roster above says what each guarantee MEANS. That is a property of the
# contract, identical for every env. This says what it came to over a PARTICULAR
# record, which is the only thing a reader actually wants to know.
#
# No renderer writes its own prose for this: a hand-written per-build-method
# paragraph, emitted unconditionally, asserts "every requested tool re-ran green"
# whatever the record holds, and can sit directly above a generated coverage
# table marking those same clauses `unobserved` or `n/a` — and the prose is the
# half a human reads first. Rounding an absent observation up into "passed" is
# the one thing this module exists to prevent, so a renderer asks here, and the
# answer comes off the same walk the gate ran.
ESTABLISHED = "established"                  # every contributing clause checked, none failed
PARTLY_ESTABLISHED = "partly_established"    # some checked, some had nothing to look at
NOT_ESTABLISHED = "not_established"          # nothing was observed — silence, not evidence
GUARANTEE_NOT_APPLICABLE = "not_applicable"  # precondition genuinely absent; itself a fact
FAILED = "failed"                            # a contributing clause objected

GUARANTEE_VERDICTS = (ESTABLISHED, PARTLY_ESTABLISHED, NOT_ESTABLISHED,
                      GUARANTEE_NOT_APPLICABLE, FAILED)


def _violation_hits(clause: ClauseCoverage, failed_ids: set) -> bool:
    """True when one of `failed_ids` is a violation this clause accounts for.

    Matched through `covers`, never by name similarity: the accelerator clause
    emits `I12.*` and the license clause `I13.*`, so a name-prefix convention
    would be a rule with silent exceptions. Both prefix directions are tried
    because a violation may be recorded at the family (`I12`) or at the specific
    failure (`I12.accel_absent_from_image`)."""
    for fid in failed_ids:
        for c in (*(clause.covers or ()), clause.clause):
            if fid == c or fid.startswith(c + ".") or c.startswith(fid + "."):
                return True
    return False


def guarantee_verdicts(contract: BuildContract) -> list[dict]:
    """One row per Layer-1 guarantee: what it means, and what this record earned.

    THE ONLY reading of "did guarantee X hold for this env". Renderers call it;
    none of them re-derives it, because two derivations of one question is how
    the ENV report's prose and the coverage table beneath it came to disagree.

    Each row: `{guarantee, statement, verdict, clauses[], failed_clauses[],
    observations, checked[], unobserved[], not_applicable[]}`. `verdict` is one
    of GUARANTEE_VERDICTS — five states, because the four that are not
    `established` are four genuinely different things and a boolean flattens all
    of them into the wrong one.
    """
    failed_ids = {v.get("invariant", "") for v in contract.violations
                  if isinstance(v, dict) and v.get("invariant")}
    rows: list[dict] = []
    for name, statement in LAYER1_GUARANTEES:
        mine = [c for c in contract.coverage
                if c.clause == name or c.clause.startswith(name + ".")]
        failed = [c.clause for c in mine if _violation_hits(c, failed_ids)]
        checked = [c for c in mine if c.status == CHECKED]
        unobs = [c for c in mine if c.status == UNOBSERVED]
        na = [c for c in mine if c.status == NOT_APPLICABLE]
        if failed:
            verdict = FAILED
        elif not mine:
            # The registry lint makes this near-impossible, but a guarantee with
            # no clause must READ as unestablished rather than quietly vanish
            # from the list of things the reader was promised.
            verdict = NOT_ESTABLISHED
        elif checked and not unobs:
            verdict = ESTABLISHED
        elif checked:
            verdict = PARTLY_ESTABLISHED
        elif unobs:
            verdict = NOT_ESTABLISHED
        else:
            verdict = GUARANTEE_NOT_APPLICABLE
        rows.append({
            "guarantee": name,
            "statement": statement,
            "verdict": verdict,
            "clauses": [c.clause for c in mine],
            "failed_clauses": failed,
            "observations": sum(c.observations for c in mine),
            "checked": [c.clause for c in checked],
            "unobserved": [c.clause for c in unobs],
            "not_applicable": [c.clause for c in na],
            # WHY it is not established, in the clause's own words. Without this a
            # reader gets a verdict and no reason, and has to go find the coverage
            # table to learn that (say) no evidence was run in the image at all —
            # which is the single most important thing that page can tell them.
            "notes": [c.detail for c in mine
                      if c.status != CHECKED or c.clause in failed],
        })
    return rows


def check_build(result: dict) -> list[dict]:
    """The container-native Layer-1 honesty contract over a BuildResult dict.
    Returns a list of violations (empty == honest). EnvBuild.run() calls this and
    refuses (success=False) on any violation.

    THE GATE. Use `evaluate_build` instead when you are going to REPORT the result:
    this returns only what the contract objected to, and a reader that sees `[]` and
    prints "verified" cannot tell a clause that checked three things from a clause
    that checked nothing.
    """
    return evaluate_build(result).violations


def evaluate_build(result: dict) -> BuildContract:
    """The contract in full: violations AND per-clause coverage, from one walk.

    Expects:
      image, image_digest        — the shipped artifact handles (BUILT)
      verifications: list of      — the in-image evidence outcomes + their shapes
        {label, tool, check, passed}  (VALIDATED_IN_IMAGE)
      accelerator, license_gated, — policy fields (POLICY_CLEAN)
        licenses, redistributable
    """
    violations: list[dict] = []
    coverage: list[ClauseCoverage] = []

    # -- WELL_FORMED -----------------------------------------------------
    # Layer-1's shape-sanity clause, asserted here (the SERVING question) as well
    # as at EnvCache.register (the WRITING question),
    # because a gate only at the producer leaves every record frozen before it
    # existed grandfathered in. A record whose sub-records don't
    # conform cannot be READ, so it cannot be honestly rendered or served: every
    # consumer that asks EnvCache.lookup_verified (run_command, stage_apptainer_image,
    # build_pipeline) refuses it and names this clause, and it is re-earned by a
    # re-freeze rather than a backfill ([[feedback-existing-installs-not-precious]]).
    for key, reader, model in (("shipped_binaries", _core_data.shipped_binaries, "ShippedBinary"),
                               ("tool_identities", _core_data.tool_identities, "ToolIdentity")):
        try:
            parsed = reader(result)
        except Exception as e:
            coverage.append(ClauseCoverage(f"WELL_FORMED.{key}", (f"WELL_FORMED.{key}",), CHECKED,
                                           len(result.get(key) or []),
                                           f"{key} present but does not parse", DISCLOSURE))
            violations.append({"invariant": f"WELL_FORMED.{key}", "where": key,
                               "message": f"{key} does not conform to the declared {model} shape, "
                                          f"so its contents cannot be read without guessing: {e}"})
            continue
        if parsed:
            coverage.append(ClauseCoverage(f"WELL_FORMED.{key}", (f"WELL_FORMED.{key}",), CHECKED, len(parsed),
                                           f"{len(parsed)} {key} record(s) parsed against {model}",
                                           DISCLOSURE))
        elif key in result:
            # The producer wrote an empty list: this image has nothing of that kind
            # (no agent-built binary in an adopted or packages-only image). The
            # precondition is absent and that absence is itself a fact — NOT_APPLICABLE.
            coverage.append(ClauseCoverage(
                f"WELL_FORMED.{key}", (f"WELL_FORMED.{key}",), NOT_APPLICABLE, 0,
                f"{key} recorded as empty — this image ships none, a fact the producer "
                f"stated", DISCLOSURE))
        else:
            # NOT a violation — a record may legitimately predate the field. But it is
            # NOT compliance either: nothing was validated, so nothing may be implied.
            coverage.append(ClauseCoverage(
                f"WELL_FORMED.{key}", (f"WELL_FORMED.{key}",), UNOBSERVED, 0,
                f"no {key} recorded — the shape check had nothing to validate, so this "
                f"record discloses nothing about {key}", DISCLOSURE))

    # -- BUILT -----------------------------------------------------------
    # The image existing is the structural anchor that stands in for the per-step
    # re-anchoring invariants (agent/skills/invariants.py): every RUN
    # (each with its inline sha256/commit/bake anchor) returned 0, else there is
    # no image. We assert the handles resolve.
    #
    # BUILT can never be UNOBSERVED: both handles are mandatory, so their ABSENCE is
    # the violation rather than a gap in coverage. (This is the shape every clause
    # would ideally have — nothing to check is impossible when the subject is required.)
    built_seen = 0
    if not (result.get("image") or "").strip():
        violations.append({"invariant": "BUILT.image_present", "where": "image",
                           "message": "no shipped image tag — the build did not produce an artifact "
                                      "(a failed RUN fails `docker build`; nothing to ship)."})
    else:
        built_seen += 1
    if not (result.get("image_digest") or "").strip():
        violations.append({"invariant": "BUILT.image_digest_resolved", "where": "image_digest",
                           "message": "image has no content id (docker image inspect returned no Id) — "
                                      "the artifact isn't present in the local daemon."})
    else:
        built_seen += 1
    coverage.append(ClauseCoverage("BUILT", ("BUILT",), CHECKED, built_seen,
                                   f"{built_seen}/2 shipped-artifact handle(s) (image, image_digest) "
                                   f"recorded, as the daemon reported them at freeze"))

    # -- BUILT.platform ---------------------------------------------------
    # Does the artifact actually HAVE the architecture the record says it shipped?
    #
    # `platform` is the caller's REQUEST, echoed onto the record, and until this clause
    # nothing ever compared it to the artifact. Neither did anything else that looks
    # like it did: `validation_locus` is `detect_locus(REQUEST)`, i.e. the request
    # compared against the local daemon — so a record could state its architecture
    # three times over without one of those statements being an observation. Measured
    # on a real arm64 freeze (G3 phase 6): `resolve_biocontainer` takes no platform
    # argument at all, so an arm64 adopt binds bioconda's amd64-only image, and the
    # refusal that followed named the WRONG CAUSE — "the tool is not provably
    # present/runnable in what we ship", when samtools is present and fine and the
    # only thing wrong is that no arm64 build of that image exists.
    #
    # THE OBSERVATION IS THE PRODUCER'S; this clause only COMPARES. freeze reads
    # `.Architecture` off the shipped image and writes `image_arch`; here we hold it
    # against `platform`. Those are two different fields — one an observation of the
    # artifact, one the request — so the comparison means something. (An anchor
    # written and compared against itself moments later proves nothing.)
    # Re-deriving the arch here would also put a `docker image
    # inspect` per env inside `list_installed_pipelines`, which re-earns every
    # record's contract on every call.
    recorded_arch = _locus.target_arch(result.get("platform") or "")
    observed = result.get("image_arch")
    if observed is None:
        # Three-state, like every other clause here: a record written before freeze
        # captured this proves nothing about its architecture either way, and saying
        # so is not the same as failing it. Re-earned by a re-freeze, never a backfill
        # ([[feedback-existing-installs-not-precious]]).
        coverage.append(ClauseCoverage(
            "BUILT.platform", ("BUILT.platform",), UNOBSERVED, 0,
            f"no image_arch recorded — nothing read the architecture off the shipped "
            f"image, so `platform: {result.get('platform') or '?'}` is the request "
            f"repeated back rather than a fact about the artifact"))
    elif not observed:
        # NOT "we could not tell". An empty `.Architecture` on an image that inspects
        # fine means the digest resolves to a MANIFEST LIST / OCI index — a menu of
        # per-arch images, not one image's bytes. `multiqc` in this corpus pins one:
        # a single digest serving an amd64 child and an arm64 child, recorded as
        # `platform: linux/amd64`. Two machines pulling that digest ship different
        # binaries, which is the one thing a content-addressed artifact may not do.
        violations.append({
            "invariant": "BUILT.platform_pinned", "where": "image_digest",
            "message": "the recorded image_digest names no architecture — it resolves to a "
                       "manifest list / OCI index, which addresses a MENU of per-arch images "
                       "rather than one image's bytes, so two machines pulling this digest can "
                       "ship different binaries. Record the per-architecture child digest for "
                       "the platform actually validated (docker manifest inspect <ref> lists "
                       "them) instead of the index digest."})
        coverage.append(ClauseCoverage(
            "BUILT.platform", ("BUILT.platform",), CHECKED, 1,
            "the recorded digest resolves to a manifest index, so it names no architecture"))
    elif recorded_arch and observed != recorded_arch:
        violations.append({
            "invariant": "BUILT.platform_matches", "where": "platform",
            "message": f"record claims platform '{result.get('platform')}' ({recorded_arch}) but the "
                       f"shipped image is {observed} — the artifact does not have the architecture "
                       f"this record advertises, and an HPC target that honours it will get bytes it "
                       f"cannot run. On the adopt path this is the usual shape: bioconda publishes "
                       f"linux-64 biocontainers only, so an arm64 request binds an amd64 image. Ask "
                       f"for the architecture the artifact really is, or take the container-native "
                       f"build path, which builds FOR the requested platform and does produce a "
                       f"genuine arm64 image."})
        coverage.append(ClauseCoverage(
            "BUILT.platform", ("BUILT.platform",), CHECKED, 1,
            f"the shipped image is {observed}; the record claims {recorded_arch}"))
    elif not recorded_arch:
        violations.append({
            "invariant": "BUILT.platform_matches", "where": "platform",
            "message": f"the shipped image is {observed}, but the record's platform "
                       f"'{result.get('platform')}' is not a spelling this system recognises "
                       f"(agent/skills/locus.py:_ARCH_TOKENS), so the claim cannot be checked "
                       f"against the artifact at all."})
        coverage.append(ClauseCoverage(
            "BUILT.platform", ("BUILT.platform",), CHECKED, 1,
            f"the shipped image is {observed}; the recorded platform is unreadable"))
    else:
        coverage.append(ClauseCoverage(
            "BUILT.platform", ("BUILT.platform",), CHECKED, 1,
            f"the shipped image really is {observed}, the architecture the record claims"))

    # -- VALIDATED_IN_IMAGE ----------------------------------------------
    # Every declared tool's evidence must (a) have a non-cheat shape and (b) have
    # PASSED when re-run in the shipped image. (a) is the carried I2 knowledge;
    # (b) is validated==shipped — strictly stronger than the host verify.
    verifications = [v for v in (result.get("verifications") or []) if isinstance(v, dict)]
    if not verifications:
        coverage.append(ClauseCoverage("VALIDATED_IN_IMAGE", _VII_COVERS, UNOBSERVED, 0,
                                       "no evidence was run in the shipped image"))
        violations.append({"invariant": "VALIDATED_IN_IMAGE.no_evidence", "where": "verifications",
                           "message": "the build declared no tool evidence — an env with nothing "
                                      "proven in the shipped image is an unverified claim."})
    else:
        # What each check did is DISCLOSURE, never a gate (see evidence_kind): it stops
        # "5 tools validated" from reading as "5 tools were run" when all five checks are
        # PATH lookups — the commonest shape in this repo's records. A structural reading
        # of the command text, said as one.
        kinds = [evidence_kind(v.get("check", ""), v.get("tool", ""), v.get("tool_aliases") or ())
                 for v in verifications]
        ran = sum(1 for k in kinds if k == EVIDENCE_RAN)
        coverage.append(ClauseCoverage(
            "VALIDATED_IN_IMAGE", _VII_COVERS, CHECKED, len(verifications),
            f"{len(verifications)} evidence command(s) re-run in the shipped image; by the "
            f"command text, {ran} of them run the tool and {len(kinds) - ran} only find it present"))
    for ver in verifications:
        label = ver.get("label", "?")
        shape = evidence_shape_violation(ver.get("check", ""), ver.get("tool", ""),
                                         ver.get("tool_aliases") or ())
        if shape:
            violations.append({"invariant": "VALIDATED_IN_IMAGE.evidence_shape",
                               "where": f"verifications[{label}]",
                               "message": f"{label}: {shape}"})
        _out = str(ver.get("out") or "").strip()
        crash = _CRASH_SIGNATURE.search(_out)
        if ver.get("passed") and crash:
            # The tool DIED and the check passed anyway: a capture-then-check grep matched
            # the crash banner (the path it names is in the banner). A pass over a dead
            # process is the one outcome this clause exists to refuse.
            violations.append({"invariant": "VALIDATED_IN_IMAGE.tool_crashed",
                               "where": f"verifications[{label}]",
                               "message": f"{label}: evidence {ver.get('check','')!r} passed, but the "
                                          f"captured output carries a crash signature "
                                          f"({crash.group(0)!r}) — the tool died, and the check "
                                          f"passed only because what it read matched the crash "
                                          f"banner. The tool's own exit status must decide: "
                                          f"`tool … > /tmp/out.txt 2>&1 && grep -q PATTERN "
                                          f"/tmp/out.txt`. Captured output begins: {_out[:200]!r}"})
        if not ver.get("passed"):
            # SAY WHAT THE RECORD SAYS. "The tool is not provably present/runnable
            # in what we ship", stated unconditionally, can sit over a verification
            # record whose own `out` field, four keys away, holds the tool's version
            # banner — the tool RAN and the evidence command's capture was broken,
            # so a reader acting on that diagnosis re-checks the image (a dead end)
            # when the correct action was in the shell line. When the run captured
            # output, the refusal points at the command and quotes the disproof
            # instead of asserting its opposite.
            if ver.get("rc") == TIMEOUT_RC or _TIMED_OUT.search(_out):
                # Not a wrong command and not a missing tool: the tool did not FINISH in
                # the time the check was given. A JVM, a TensorFlow import under emulation
                # or a module that loads a dataset can take minutes to answer `--help`.
                limit = ver.get("timeout_s")
                diag = (f"— the check TIMED OUT{f' after {limit} s' if limit else ''} (rc={TIMEOUT_RC}): "
                        f"the tool did not finish, which says nothing about whether it is "
                        f"present. Give it longer with `evidence_timeout_s` (up to 1800) on "
                        f"freeze_from_image / build_env_from_authors_recipe, or probe something "
                        f"that answers faster than this command. Captured output begins: "
                        f"{_out[:200]!r}")
            elif crash:
                diag = (f"— the tool DIED ({crash.group(0)!r}): a binary this host cannot execute "
                        f"(an x86-only build under emulation, a CPU feature the image assumes), "
                        f"not a wrong command. The proof belongs to a locus that can run it, or to "
                        f"a release built for this architecture. Captured output begins: "
                        f"{_out[:200]!r}")
            elif _out:
                diag = (f"— but the run CAPTURED OUTPUT, so something executed and "
                        f"printed. Suspect the evidence COMMAND (redirect order — "
                        f"`2>&1 > file` leaves the file empty; a grep pattern that "
                        f"doesn't match; a tool that exits non-zero when bare), not "
                        f"the image. Captured output begins: {_out[:200]!r}")
            else:
                diag = ("and nothing was captured on stdout/stderr — the tool is "
                        "not provably present/runnable in what we ship.")
            violations.append({"invariant": "VALIDATED_IN_IMAGE.evidence_passed",
                               "where": f"verifications[{label}]",
                               "message": f"{label}: evidence {ver.get('check','')!r} did not pass "
                                          f"(rc={ver.get('rc')}) in the shipped image {diag}"})

    # -- VALIDATED_IN_IMAGE.discriminates --------------------------------
    # THE SERVE-SIDE HALF of the control experiment. The two producers re-run each
    # PASSING evidence in a digest-pinned image that lacks the tool and refuse to
    # register when it passes there too. That gate lives at the WRITER, and a
    # writer-only gate grandfathers every record written before it existed.
    #
    # This function is PURE — it cannot run a container, so it cannot re-run the
    # experiment. It can only report who asked. That asymmetry decides both verdicts:
    #
    #   vacuous            VIOLATION. The record states IN ITS OWN BYTES that its
    #                      evidence passes without the tool. Refusing that needs no
    #                      container, and the writer's refusal is not a reason for the
    #                      reader to stay silent.
    #   absent/unchecked   UNOBSERVED, never a violation. "Nobody asked" is not "it
    #                      failed": refusing here would condemn correct records over
    #                      missing data, and passing silently is the defect being
    #                      fixed. The third state is the only honest answer, and it
    #                      costs the record its `proven` tag and prints the gap.
    #
    # A re-freeze earns it back ([[feedback-existing-installs-not-precious]]). There is
    # deliberately NO backfill: a `control` field written without running the control
    # is the anchor-laundering I5 already paid for once.
    # `unasked` is the COMPLEMENT of a closed set of verdicts, not a match on the two
    # spellings we happen to know ("unchecked", absent). An unrecognized verdict from a
    # future producer must land in the gap, not sail through as if it had been asked.
    _ASKED = (CONTROL_DISCRIMINATING, CONTROL_VACUOUS)
    passing = [v for v in verifications if v.get("passed")]
    vacuous = [v for v in passing if v.get("control") == CONTROL_VACUOUS]
    asked = [v for v in passing if v.get("control") in _ASKED]
    unasked = [v for v in passing if v.get("control") not in _ASKED]
    for ver in vacuous:
        label = ver.get("label", "?")
        violations.append({
            "invariant": "VALIDATED_IN_IMAGE.vacuous_evidence",
            "where": f"verifications[{label}]",
            "message": f"{label}: evidence {ver.get('check','')!r} is recorded as VACUOUS — it "
                       f"exits 0 in a control image that does NOT contain the tool "
                       f"({ver.get('control_note') or 'no note recorded'}), so its pass in the "
                       f"shipped image proves nothing about the shipped image. Re-freeze with "
                       f"evidence that runs the tool."})
    _disc = "VALIDATED_IN_IMAGE.discriminates"
    _disc_covers = ("VALIDATED_IN_IMAGE.vacuous_evidence",)
    if vacuous:
        # It looked and it OBJECTED — CHECKED, even if other evidence went unasked. A
        # clause that raised a violation must never report that it declined to look.
        coverage.append(ClauseCoverage(
            _disc, _disc_covers, CHECKED, len(asked),
            f"{len(asked)} of {len(passing)} passing evidence command(s) were re-run in a "
            f"control image without the tool, and {len(vacuous)} passed there too (VACUOUS)"))
    elif passing and not unasked:
        coverage.append(ClauseCoverage(
            _disc, _disc_covers, CHECKED, len(asked),
            f"all {len(asked)} passing evidence command(s) FAILED in a control image without "
            f"the tool, so each pass in the shipped image is about the shipped image"))
    elif not passing:
        # NOT `NOT_APPLICABLE`, though the producers do write `control: "not_applicable"`
        # on an individual failing verification. That is a different question: theirs is
        # "was a control run owed for THIS evidence?" (no — paying to learn why a failure
        # failed buys nothing); this clause's is "did we establish that this IMAGE's
        # evidence discriminates?" — and the answer is no, we established nothing.
        #
        # NOT_APPLICABLE would mean the absence is itself a FACT about the artifact, the
        # way "claims no GPU" is. An artifact with no passing evidence is not a fact, it
        # is a broken artifact, and the attestation proves the difference matters: a
        # NOT_APPLICABLE clause earns a place in `honesty_contract`, so an adopt record
        # with no evidence at all would have claimed a validation guarantee — the exact
        # thing L4's roundtrip test exists to forbid.
        coverage.append(ClauseCoverage(
            _disc, _disc_covers, UNOBSERVED, 0,
            "no evidence passed in the shipped image, so nothing here establishes that "
            "its evidence can tell this image from one without the tool"))
    else:
        coverage.append(ClauseCoverage(
            _disc, _disc_covers, UNOBSERVED, 0,
            f"{len(unasked)} of {len(passing)} passing evidence command(s) were never re-run in "
            f"a control image lacking the tool "
            f"({', '.join(sorted((v.get('label') or '?') for v in unasked))}) — so nothing here "
            f"distinguishes this image from an image without the tool. A re-freeze runs the "
            f"control experiment; pass `evidence={{tool: command}}` with it if the default "
            f"probe is presence-only, since a presence probe is what tends to leave this "
            f"unasked in the first place"))

    # -- POLICY_CLEAN + PROVENANCE_CLEAN ---------------------------------
    # PROVENANCE_CLEAN is the firewall around the synthesis tier: a synthesized
    # (agent-as-generator) install must carry its provenance into the recipe, so
    # nothing untraceable to the tool's own files ships.
    for cov, viol in (_clause_accelerator(result.get("accelerator")),
                      _clause_accelerator_observed(result.get("accelerator"),
                                                   result.get("image_accelerator")),
                      _clause_license(result),
                      _clause_provenance(result)):
        coverage.append(cov)
        violations.extend(viol)

    return BuildContract(violations=violations, coverage=coverage)


# There is deliberately NO separate adopt-mode contract: an adopted BioContainer
# answers the same `check_build` as a built env. Skipping VALIDATED_IN_IMAGE because
# "the biocontainer's contents are trusted by their published manifest digest" answers
# the wrong question — nobody suspects bioconda of lying about its own bytes; the real
# risk is that WE bind the WRONG image (a mulled tag resolving to a package set that
# doesn't contain the tool), and only running evidence in the image can catch that, at
# ~0.25s per tool against an image freeze already pulled to read its SBOM. freeze()
# generates the same presence evidence the build path uses and runs it in the adopted
# image. Anything that needs "is this record an adopt?" should read `record["mode"]`.
