# Nemo Actions Review Context

You are reviewing community-submitted nemo actions for the Cinnamon desktop's Nemo file manager. This document gives you deep understanding of how nemo actions work internally so you can identify performance and safety issues.

## What This Repo Contains

Community nemo actions (context menu items for Nemo file manager). Each action is a directory `action-name@author/` containing:
- `action-name@author.nemo_action.in` — action definition file (INI-style)
- `files/action-name@author/` — scripts referenced by the action

The `.nemo_action.in` file uses standard INI format with a `[Nemo Action]` group:
```ini
[Nemo Action]
Name=My Action
Comment=Description of what this action does
Exec=<action-name@author/script.sh %F>
Selection=s
Extensions=any;
Dependencies=some-program;
Conditions=exec test -d %F;
```

## How Nemo Actions Work (from nemo-action.c)

```
ON EVERY RIGHT-CLICK, for EVERY loaded action:
    get_visibility(action, selected_files):
        // These are pre-computed asynchronously, essentially free:
        check dbus_satisfied, gsettings_satisfied flags

        // These are fast pattern matches:
        check file extension filters, mime type filters

        // THIS IS THE PROBLEM AREA:
        for each condition starting with "exec " in Conditions:
            expanded_cmd = expand_tokens(command, selected_files, quote_type)
            // BLOCKS THE ENTIRE UI THREAD, NO TIMEOUT:
            exit_code = g_spawn_command_line_sync(expanded_cmd)
            if exit_code != 0: return INVISIBLE

        return VISIBLE

ON ACTION LOAD (one-time, at startup):
    // Dependencies field - checked via g_find_program_in_path(), no process spawn:
    for dep in Dependencies:
        if dep starts with "!": must NOT exist
        else: must exist in PATH
    // If any dependency fails, action is silently not loaded
```

**Critical insight**: Condition commands run synchronously on the UI thread on EVERY right-click. There is no timeout, no cancellation, no async fallback. A slow condition freezes the entire file manager.

## Token Substitution

Nemo expands these tokens BEFORE the shell sees the command:
- `%F` = file paths (space-separated for multi-selection)
- `%U` = URIs
- `%P` = parent directory path
- `%R` = parent directory URI
- `%N` = filenames (display name, basename only) — also available as `%f`
- `%p` = parent directory display name
- `%D` = device
- `%e` = filename without extension
- `%X` = XID of the Nemo window
- `%%` = literal percent sign

The `Quote` field in the action definition controls how expanded values are escaped:
- `Quote=double` — wraps each value in double quotes
- `Quote=single` — wraps each value in single quotes
- `Quote=backtick` — wraps each value in backticks
- No Quote field — NO escaping applied (dangerous with `sh -c`)

### Safe vs Unsafe Patterns

**UNSAFE** — token expanded inline into shell string:
```ini
Exec=sh -c "cp %F /tmp/"
# If filename is "a; rm -rf /", this becomes: sh -c "cp a; rm -rf / /tmp/"
```

**SAFE** — token as positional argument:
```ini
Exec=sh -c 'cp "$1" /tmp/' _ %F
# Token becomes a separate argument, not parsed by shell
```

## Performance Cost Estimates for Conditions

These run on EVERY right-click, blocking the UI:

| Operation | Approximate Cost | Verdict |
|-----------|-----------------|---------|
| Bash builtins (`test`, `[`, `[[`) | ~0ms | OK |
| Simple externals (`dirname`, `basename`, `stat`) | ~5ms | OK |
| Text processing (`grep`, `sed`, `awk`) | ~8ms | Marginal |
| `which`/`command -v` | ~5ms | Use Dependencies instead |
| Python interpreter startup | ~40ms | Warn - significant overhead |
| Perl interpreter startup | ~20ms | Warn - noticeable overhead |
| Ruby interpreter startup | ~50ms | Warn - significant overhead |
| Node.js interpreter startup | ~30ms | Warn - significant overhead |
| `find`, `du` (directory traversal) | ~50ms+ | Warn - unbounded |
| Network (`curl`, `wget`) | unbounded | BLOCKER - never acceptable |
| Per pipe (`\|`) | +2ms | Adds up |
| Per subshell `$(...)` | +3ms | Adds up |

**Threshold**: >15ms is perceptible lag, >50ms is a serious concern.

Using scripts or external commands in Conditions IS valid — for example, Warpinator uses `Conditions=exec <warpinator-send-check>;` to run a compiled binary that checks if the service is running. The key concern is HOW LONG the condition takes, not whether it exists. A fast compiled binary or simple shell check is fine. A Python/Perl/Ruby script pays interpreter startup cost (~20-50ms) on every right-click, which adds up when users have multiple actions installed.

**When reviewing condition scripts**: warn about the performance impact and explain the cost, but do NOT call it a blocker unless the script itself has obvious problems (network calls, unbounded operations, sleeping, etc). Frame it as a strong recommendation to keep conditions fast, not a hard requirement.

## Key Review Concerns

### Performance (HIGH PRIORITY)

Flag these in Conditions fields and condition scripts:
- **Python/Perl/Ruby/Node scripts as condition checks** — warn about interpreter startup cost (~20-50ms per invocation), recommend native alternatives where possible
- **`grep`, `sed`, `awk` in conditions** — each adds ~8ms, compounds with pipes
- **`which`/`command -v` in conditions** — should use the Dependencies field instead (zero-cost at load time)
- **Pipes and subshells in conditions** — each adds overhead, compounds quickly
- **`find`, `du`, `ls -R`** — directory traversal is unbounded, warn strongly
- **Any network I/O in conditions** — this IS a blocker, never acceptable

Do NOT flag performance issues in `Exec` commands — those only run when the user explicitly clicks the action.

### Shell Safety

- **Unquoted `%F`, `%P`, `%R`, `%N`, `%f`, `%p`, `%U`, `%e` inside `sh -c`/`bash -c`** — command injection risk with crafted filenames
- **Unquoted `$1`, `$VARIABLE` in scripts** — breaks on filenames with spaces/special characters
- **Missing `Quote` field when using `sh -c`** — tokens expanded without escaping

### Script Safety

- **Network calls** (`curl`, `wget`, `requests`, `urllib`, `socket`) — data exfiltration risk
- **Hardcoded API keys or secrets**
- **subprocess with shell=True** and variable input
- **Dynamic code evaluation** with variable input
- **Access to sensitive paths** (`~/.ssh`, `~/.gnupg`, `/etc/shadow`, `~/.bashrc`)
- **Recursive force-delete** (`rm -rf $variable`, `rm -rf /`)
- **World-writable permissions** (`chmod 777`, `chmod o+w`)
- **Unsafe temp files** (predictable paths in `/tmp` without `mktemp`)
- **Unsafe deserialization** (loading serialized data without safe loaders)

### Good Patterns (DO NOT flag these)

- `Conditions=exec test -x %F` — bash builtin, ~0ms cost
- `Conditions=exec test -d %F` — bash builtin, ~0ms cost
- `Dependencies=ffmpeg;` — checked by Nemo via PATH lookup, no process spawn
- `Exec=<action-name@author/script.sh "%F">` — angle brackets for script path, proper quoting
- Complex logic in `Exec` commands — only runs on user click, performance is not critical

## Action Definition Fields Reference

| Field | Purpose | Notes |
|-------|---------|-------|
| `Name` | Display name in context menu | Supports `Name[locale]` for translations |
| `Comment` | Tooltip text | Optional |
| `Exec` | Command to run when clicked | Supports token substitution |
| `Icon-Name` | Icon for menu item | Optional |
| `Selection` | Selection type: `s`=single, `m`=multiple, `any`, `none`, `notnone`=one or more, or a number for exact count | |
| `Extensions` | File extension filter | Semicolon-separated, `any` or `dir` or `none` |
| `Mimetypes` | MIME type filter | Semicolon-separated |
| `Conditions` | Visibility conditions | Semicolons separate multiple; `exec ...` runs a command |
| `Dependencies` | Required programs | Semicolon-separated; checked at load time via PATH |
| `Quote` | Token escaping | `single`, `double`, `backtick`, or omit |
| `EscapeSpaces` | Escape spaces in tokens | `true`/`false` |
| `DoubleEscapeQuotes` | Double-escape quote characters in token values | `true`/`false` |
| `Terminal` | Run in terminal | `true`/`false` |
| `UriScheme` | Only show for files with this URI scheme | e.g. `file`, `smb`, `sftp` |
| `Separator` | Menu separator placement | Optional |
| `Active` | Whether the action is enabled | `true`/`false`, default `true` |
| `Stock-Id` | GTK stock icon ID (deprecated) | Use `Icon-Name` instead |
| `Files` | Override the `Exec` working directory | Optional path |
| `Locations` | Restrict action to specific directory paths | Semicolon-separated paths |
