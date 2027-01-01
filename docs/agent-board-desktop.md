# Agent Board desktop

A compact macOS menu-bar app for the existing local Agent Board. It shows a
scrollable thread list with projects, status, search, filters, and Claude and
CodeX actions. Open terminals, All threads, and Today default to latest activity.

Each identified thread shows its last conversation activity, a star, and a snooze
clock. Stars move threads above ordinary entries. Snooze offers 15 minutes,
one hour, three hours, tomorrow at 9am, or a local date and time.

Future snoozes move to the bottom. If their terminal closes, they remain in
All threads until the reminder is due, then return to Open terminals and Today
with a **Reminder due** label and their actual terminal status. This does not
launch a terminal. Due reminders appear above starred threads until dismissed
or snoozed again. Preferences survive app restarts; reminders refresh with the
board while it is running and appear on reopening if their time has passed.
Completed and archived tasks do not resurface as reminders.

## Project Tracker

When the local Project Tracker CLI is installed at
`~/repos/project-tracker/.venv/bin/project-tracker`, the desktop companion
reads the signed-in workspace and local conversation links in the background.
The regular web viewer and relay do not enable this integration.

When no project is selected, the row shows the innermost working folder
for that conversation, or the repository name at its root. Hover to see the
path. The project chooser keeps that path visible while you choose a Tracker
space and optional folder. Linking replaces the folder label with the project.

After a save, the board checks for the confirmed project immediately. While
visible, it also checks for local conversation links once a second. A confirmed
change can update the label without waiting for a full board refresh. Updates
pause while you're editing or using the chooser and resume when you finish.

Click a project name to switch between linked projects or **Link project**
to choose a work item. Repo matches are suggestions. Creating a project or
item shares the entered name and work title with Project Tracker. The conversation
link stays private. Creation and linking are separate operations, so check for
existing work before retrying an interrupted save.

A selection applies to this conversation on this Mac until another selection
or a later accepted checkpoint on linked work. A single project appears
automatically. With multiple projects and no clear choice, use **Choose project**.
Hover for the repository or search by its name. **Filters → Project** includes
**Unlinked**. **Include previous projects** expands search and filtering to
earlier links. When Tracker is unavailable, rows fall back to working folders.

## Install and run

From a checkout with the Python package available:

```sh
python3 scripts/install_desktop.py --open
python3 scripts/install_desktop.py --check
```

The installer builds and locally signs `~/Applications/Agent Board.app`.
It records the checkout and Python interpreter in the app bundle, so keep that
checkout in place. Updating a running native executable requires quitting and
reopening the app. Backend-only changes can use **Restart Connection**.

The app starts a private loopback server. Its port is saved in
`~/Library/Application Support/Agent Board/desktop-port`; logs are written to
`~/Library/Logs/Agent Board/desktop.log`. A busy saved port produces an error
rather than attaching to another process. Quit stops the private server;
closing the window only hides it. The menu-bar icon restores it. The menu also
provides pinning, Spaces, reload, Terminal access, and Open in Browser.

## Opening and renaming sessions

Click a thread name or its current provider button to focus its verified
Terminal tab. A different provider uses the existing conversation handoff.
Closed sessions can be resumed with normal permissions. Terminal automation
may require macOS consent; **Enable Terminal Access…** requests it.

The pencil opens an inline name editor: Enter saves; Escape cancels. A rename
updates the board, provider naming metadata, and the verified Terminal tab's
custom title. CodeX uses its native naming API and reads the result back.
Claude appends a native title record without rewriting history; a running
Claude process can retain its old internal title until reload. Partial
synchronization failures are reported without discarding the saved board name.

Missing local history is labeled **History missing**. Those entries cannot
transfer context to another provider; saved task entries remain intact.

## Automatic terminal identification

New local Agent Board and codex-browse sessions use CodeX's `--no-daemon`
option. Each worker stays attached to its terminal rather than joining the
shared background server. Existing running sessions are not migrated.

For direct `codex` commands, source `shell/codex-inline.zsh` from `.zshrc`.
New local interactive shells then apply the same behavior for new, resumed,
and forked sessions. Explicit remote connections, noninteractive commands, and
existing SSH behavior are preserved. Already-open shells retain the functions
they previously loaded.

Session-start and user-prompt hooks record validated session, process-start,
and TTY evidence. Detection checks the live process and transcript writer;
background events and subagents cannot select a thread. Hooks record the last
foreground interaction, not silent UI selection. Multiple cached user writers
therefore remain uncertain even when a previous interaction was recorded.

Unidentified live terminals remain visible with their repo and TTY. They can
be focused after fresh process verification, but cannot be renamed or handed
off until the conversation is identified. Fork-source command arguments are
never treated as the current conversation ID.

## Verification

The desktop UI was exercised locally for scrolling, filters, scope changes,
repo labels, latest-first sorting, and pencil editing/cancellation. Provider
renaming is tested with isolated metadata and API fixtures; real user threads
are not renamed as test data. Automated coverage includes stale process IDs,
subagents, ambiguous writers, missing history, HTTP mutation guards, backend
shutdown, shell arguments, and rename synchronization failures.

## Sorting and numeric priority

Filters and Sort are separate buttons beside search. Latest updated remains
the default. Enter an optional priority number in each identified thread's
`#` field; decimals such as `0.1` work, and clearing the field removes the number.
Choose **Sort → Priority number** for lower numbers first, or reverse the
direction for higher numbers first. Unnumbered threads stay last within each
reminder group. Due reminders remain first and future snoozes remain last;
explicit numeric sorting takes precedence over stars. Editing priority does
not change the thread's conversation activity time.

## Session folders

Rows show the repository, innermost conversation folder, and current provider
(Claude or CodeX). Hover the folder to see the full saved path. At the repository
root the duplicate folder label is omitted.

Reopening an ordinary thread after restarting the board uses its saved session
folder, including nested paths such as `team-operations/clients/krafton`.
Switching providers uses the same folder. If you explicitly move a task into a
list linked to another working directory, that list's destination applies.
