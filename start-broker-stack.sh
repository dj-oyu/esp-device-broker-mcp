# shellcheck shell=bash
# Start the broker and the read-only Web Console (webui), in that order. Remote MCP access is
# handled outside this script (mcp-node-agent -> mcp-gateway). The Linux build has no GUI.
#
#   . ./start-broker-stack.sh --exe /path/to/esp-broker --profile /path/to/device.local.toml
#
# Same options as start-broker.sh, and sourced the same way (". ./...", not "./..."), so the
# broker's run tokens stay in this prompt for your clients. This is the Linux counterpart of
# Start-BrokerStack.ps1.
#
# 1. start-broker.sh starts the authenticated broker in the background and waits until it is idle.
# 2. `esp-broker webui --config <profile>` runs in the background. It gets no BROKER_* or
#    OPENAI_* variables and reads only the files named in the profile. Without [webui] it prints
#    webui_config_missing and exits; the broker is unaffected. Its output goes to webui.log next
#    to broker.log.
#
# Nothing here stops an existing process; stop each with the "kill" command printed for it. See
# WEB-UI.md for its one-time setup.

if [ -z "${BASH_VERSION-}" ]; then
    echo 'start-broker-stack.sh needs bash.' >&2
    return 2 2>/dev/null || exit 2
fi
if ! (return 0 2>/dev/null); then
    echo 'Source this script instead of running it:  . ./start-broker-stack.sh --exe ... --profile ...' >&2
    exit 2
fi

# $1 = subcommand (webui). Uses the variables the broker script leaves behind.
_broker_start_helper() {
    local subcommand=$1 log="$_BROKER_LOG_DIR/$1.log" name pid
    local drop=()
    # The helpers must not inherit any run token or API key from this prompt.
    while IFS= read -r name; do
        case $name in BROKER_* | OPENAI_*) drop+=(-u "$name") ;; esac
    done < <(compgen -e)
    (umask 077 && : >>"$log") || { echo "Cannot create the log $log." >&2; return 1; }
    (cd -- "$_BROKER_PROFILE_DIR" && exec env "${drop[@]}" "$_BROKER_EXE" "$subcommand" --config "$_BROKER_PROFILE") \
        </dev/null >>"$log" 2>&1 &
    pid=$!
    sleep 1
    if kill -0 "$pid" 2>/dev/null; then
        echo "The $subcommand is running (pid $pid, log $log). Stop it with: kill $pid"
    else
        echo "The $subcommand exited; this is expected without its table in the profile. Last log lines ($log):"
        tail -n 5 -- "$log"
    fi
}

_broker_start_stack() {
    local here
    here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || return 1
    # 1. Broker (refuses if one is already listening; nothing is stopped or changed then).
    # shellcheck source=start-broker.sh
    . "$here/start-broker.sh" "$@" || return $?
    # 2. Web Console.
    _broker_start_helper webui
    echo 'Closing this prompt ends the broker and the web UI; device jobs are unaffected by the web UI.'
}

_broker_start_stack "$@"
