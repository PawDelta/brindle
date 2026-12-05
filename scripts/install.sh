#!/bin/sh
# Install brindle: curl -fsSL https://getbrindle.io/install | sh
#
# Installs uv (if missing) and tmux (with Homebrew on macOS; prints the
# command elsewhere), then brindle itself with `uv tool install`, then runs
# `brindle doctor`. Safe to run again: it upgrades brindle in place.
# BRINDLE_VERSION=<version> pins a released version (https://pypi.org/project/brindle/#history).
set -eu

# The PATH the user's shell has, before this script adds to its own copy:
# the "not on your PATH" note at the end is about this one.
user_path="$PATH"
installed_uv=no

say() { printf '%s\n' "$*"; }
step() { printf '\033[32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!\033[0m %s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

case "$(uname -s)" in
  Darwin) os=mac ;;
  Linux) os=linux ;;
  *) say "brindle runs on macOS and Linux (on Windows, use WSL)."; exit 1 ;;
esac

if ! have uv; then
  step "installing uv (Python tool installer, https://docs.astral.sh/uv)"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  installed_uv=yes
  PATH="$HOME/.local/bin:$PATH"
  export PATH
fi

if ! have tmux; then
  if [ "$os" = mac ]; then
    if have brew; then
      step "installing tmux"
      brew install tmux
    else
      warn 'tmux is missing. Install Homebrew (https://brew.sh), then run `brew install tmux`, or use the Mac app, which bundles tmux.'
    fi
  elif have apt-get; then
    warn "tmux is missing. Install it with: sudo apt install tmux"
  elif have dnf; then
    warn "tmux is missing. Install it with: sudo dnf install -y tmux"
  else
    warn "tmux is missing: brindle runs every agent in a tmux window. Install it with your package manager."
  fi
fi

git_ready=yes
git_path="$(command -v git || true)"
if [ "$os" = mac ]; then
  # The macOS system Git shim opens an install dialog if the tools are absent.
  if [ -z "$git_path" ] || { [ "$git_path" = /usr/bin/git ] && ! xcode-select -p >/dev/null 2>&1; }; then
    warn "Git needs Apple's Command Line Developer Tools. Run: xcode-select --install"
    git_ready=no
  fi
elif [ -z "$git_path" ]; then
  warn "Git is missing. Install it with your package manager."
  git_ready=no
fi

spec="brindle"
[ -n "${BRINDLE_VERSION:-}" ] && spec="brindle==$BRINDLE_VERSION"
# BRINDLE_SOURCE=/path/to/checkout installs that instead of PyPI (scripts/smoke_install.sh).
[ -n "${BRINDLE_SOURCE:-}" ] && spec="$BRINDLE_SOURCE"
step "installing $spec"
# Below 3.15 until loro (a dependency) ships wheels for it: uv otherwise picks the
# newest CPython and builds loro from source, which needs Rust and a C linker.
uv tool install --upgrade --python '>=3.11,<3.15' "$spec"

bin_dir="$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")"
case ":$PATH:" in
  *":$bin_dir:"*) ;;
  *) PATH="$bin_dir:$PATH"; export PATH ;;
esac
on_user_path=yes
case ":$user_path:" in
  *":$bin_dir:"*) ;;
  *) on_user_path=no ;;
esac

if ! have claude; then
  warn "Claude Code isn't installed; the supervisor runs on it by default (or pass --supervisor codex / agy):"
  say "    curl -fsSL https://claude.ai/install.sh | bash"
  say "  (or: npm install -g @anthropic-ai/claude-code)"
fi

say ""
doctor_ready=no
if BRINDLE_PROBE=1 brindle doctor; then
  doctor_ready=yes
fi
say ""
step "brindle $(BRINDLE_PROBE=1 brindle --version 2>/dev/null | cut -d' ' -f2) is installed."
if [ "$doctor_ready" = yes ] && [ "$git_ready" = yes ]; then
  say "Next:"
  say "    cd your/repo"
  say "    brindle init     # detects your setup and test commands"
  say "    brindle          # opens the supervisor; tell it what to build"
else
  warn 'Fix the blocking problems above, then run `brindle doctor` again.'
fi

if [ "$on_user_path" = no ]; then
  say ""
  if [ "$bin_dir" = "$HOME/.local/bin" ] && [ -f "$HOME/.local/bin/env" ]; then
    warn "$bin_dir isn't on this terminal's PATH yet, so \`brindle\` isn't found here."
    [ "$installed_uv" = yes ] &&
      say "  uv added a line to ~/.bashrc, ~/.profile and ~/.zshrc that puts it there in new terminals."
    say "Open a new terminal, or run: source ~/.local/bin/env"
  else
    warn "$bin_dir isn't on your PATH yet, so \`brindle\` isn't found here."
    say "Run \`uv tool update-shell\`, then open a new terminal."
  fi
fi
