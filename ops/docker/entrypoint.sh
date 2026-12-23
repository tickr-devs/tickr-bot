#!/bin/sh
# Tickr container entrypoint. Loads the owner's env file with `set -a; . file`, so neither Tickr
# code nor the image holds the values: the file is mounted read-only at run time and only its path is in the container's environment.
# TICKR_ENV_FILE unset: nothing is loaded.
# TICKR_ENV_ONLY set (the chart feed, the nightly fetch): only the comma-separated variable NAMES it lists are taken from
# the file, each read in a subshell that sources the file and prints that one variable (the
# file's own output and errors are discarded: they could carry a value). Empty: nothing is read.
# An unset or empty value is not exported, so the reader names it as missing.
# $(...) strips trailing newlines from a value; env files hold one-line values only.
# TICKR_ENV_FILE set but not readable (and something to load): refuse to start.
# TICKR_KEY_FILE set (the jobs that trade or watch, once broker keys are entered on the site): the
# key the credentials worker handed over (docs/broker-keys.md), loaded after the env file so it
# wins. No such file means no key is connected: said, and the job's own checks refuse.
set -eu
if [ -n "${TICKR_ENV_FILE:-}" ]; then
  if [ -n "${TICKR_ENV_ONLY+set}" ]; then
    names=$(printf '%s' "$TICKR_ENV_ONLY" | tr ',' ' ')
    set -f
    for name in $names; do
      case "$name" in
        [A-Za-z_]*) ;;
        *) echo "entrypoint: TICKR_ENV_ONLY holds a name that is not a variable name" >&2; exit 2 ;;
      esac
      case "$name" in
        *[!A-Za-z0-9_]*) echo "entrypoint: TICKR_ENV_ONLY holds a name that is not a variable name" >&2; exit 2 ;;
      esac
      if [ ! -r "$TICKR_ENV_FILE" ]; then
        echo "entrypoint: env file $TICKR_ENV_FILE is not readable by uid $(id -u)" >&2
        exit 2
      fi
      # $name is expanded before the file runs, so the file cannot change which variable is read.
      value=$(set +eu
              eval ". \"\$TICKR_ENV_FILE\" >/dev/null 2>&1 </dev/null; printf '%s' \"\${$name-}\"") \
        || value=""
      if [ -n "$value" ]; then
        export "$name=$value"
      fi
    done
    set +f
    unset names name value
  else
    if [ ! -r "$TICKR_ENV_FILE" ]; then
      echo "entrypoint: env file $TICKR_ENV_FILE is not readable by uid $(id -u)" >&2
      exit 2
    fi
    set -a
    . "$TICKR_ENV_FILE"
    set +a
  fi
fi
if [ -n "${TICKR_KEY_FILE:-}" ]; then
  if [ -e "$TICKR_KEY_FILE" ]; then
    if [ ! -r "$TICKR_KEY_FILE" ]; then
      echo "entrypoint: key file $TICKR_KEY_FILE is not readable by uid $(id -u)" >&2
      exit 2
    fi
    set -a
    . "$TICKR_KEY_FILE"
    set +a
  else
    echo "entrypoint: no broker key was handed over ($TICKR_KEY_FILE is missing)" >&2
  fi
fi
exec "$@"
