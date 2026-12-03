#!/bin/sh
# Notisbook installer (macOS Apple silicon and Linux glibc, arm64/x86_64).
#
#   curl -LsSf https://github.com/ROM-mm/Notisbook/releases/latest/download/install.sh | sh
#
# Installs the Notisbook wheel with `uv tool` (Python 3.12, no source builds)
# and the bundled storage package into ~/.local/share/notisbook/notislake, after
# checking the SHA-256 of every downloaded file. Your data folder is never touched.
#
#   --version <X.Y.Z>   NOTISBOOK_VERSION       release to install (default: latest)
#   --uninstall                                 remove Notisbook; keeps your data (lake, catalog, notebooks, preferences)
#   -h, --help                                  show this help
#
# NOTISBOOK_INSTALL_FROM=<dir> reads the assets from a local folder (same file
# names as a release) instead of GitHub; used to test without a published release.
set -eu

REPO="ROM-mm/Notisbook"
UV_PINNED_VERSION="0.10.8"
UV_MIN_VERSION="0.8.4"
GLIBC_MIN_VERSION="2.28"
PYTHON_VERSION="3.12"

say() { printf '%s\n' "$*"; }
warn() { printf 'notisbook install: warning: %s\n' "$*" >&2; }
err() {
  printf 'notisbook install: %s\n' "$*" >&2
  exit 1
}
need() { command -v "$1" >/dev/null 2>&1 || err "needs \`$1\`; install it and retry"; }

usage() {
  cat <<'EOF'
Notisbook installer (macOS Apple silicon and Linux glibc, arm64/x86_64).

  curl -LsSf https://github.com/ROM-mm/Notisbook/releases/latest/download/install.sh | sh

Installs the Notisbook wheel with `uv tool` (Python 3.12, no source builds)
and the bundled storage package into ~/.local/share/notisbook/notislake, after
checking the SHA-256 of every downloaded file. Your data folder is never touched.

  --version <X.Y.Z>   NOTISBOOK_VERSION       release to install (default: latest)
  --uninstall                                 remove Notisbook; keeps your data (lake, catalog, notebooks, preferences)
  -h, --help                                  show this help

NOTISBOOK_INSTALL_FROM=<dir> reads the assets from a local folder (same file
names as a release) instead of GitHub; used to test without a published release.
EOF
}

fetch() {
  # fetch <url-or-name> <dest>: HTTPS download, or a copy from NOTISBOOK_INSTALL_FROM.
  if [ -n "$install_from" ]; then
    [ -f "$install_from/$1" ] || return 1
    cp "$install_from/$1" "$2"
  elif command -v curl >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -fsSL --retry 3 -o "$2" "$base/$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$2" "$base/$1"
  else
    err "needs curl or wget"
  fi
}

download_stdout() {
  # download_stdout <url>: HTTPS body on stdout with curl, or wget when curl is absent.
  # The wget branch has no --https-only (BusyBox wget rejects it); every caller passes a literal
  # https:// URL, so only curl's redirect restriction (--proto '=https') is missing there.
  if command -v curl >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -fsSL "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O - "$1"
  else
    err "needs curl or wget"
  fi
}

latest_version() {
  # Follows the "latest" redirect; falls back to the API. No jq needed.
  url="https://github.com/$REPO/releases/latest"
  tag=""
  if command -v curl >/dev/null 2>&1; then
    tag="$(curl --proto '=https' --tlsv1.2 -fsSLI -o /dev/null -w '%{url_effective}' "$url" 2>/dev/null |
      sed -n 's|.*/releases/tag/v\([0-9][0-9.]*\)$|\1|p')" || tag=""
    if [ -z "$tag" ]; then
      tag="$(curl --proto '=https' --tlsv1.2 -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null |
        sed -n 's/.*"tag_name": *"v\([0-9][0-9.]*\)".*/\1/p' | head -n 1)" || tag=""
    fi
  elif command -v wget >/dev/null 2>&1; then
    tag="$(wget -q --max-redirect=5 -S -O /dev/null "$url" 2>&1 |
      sed -n 's|.*Location: .*/releases/tag/v\([0-9][0-9.]*\)\r*$|\1|p' | tail -n 1)" || tag=""
  else
    err "needs curl or wget"
  fi
  [ -n "$tag" ] || err "cannot determine the latest release; pass --version X.Y.Z"
  printf '%s\n' "$tag"
}

# Prints the platform key shared with the backend (platform_support.host_platform):
# darwin-arm64 | linux-arm64 | linux-x86_64.
detect_platform() {
  os="$(uname -s)"
  machine="$(uname -m)"
  case "$os" in
    Darwin)
      # A shell running under Rosetta reports x86_64 on Apple silicon.
      if [ "$machine" = "x86_64" ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = "1" ]; then
        machine="arm64"
      fi
      case "$machine" in
        arm64 | aarch64) echo "darwin-arm64" ;;
        x86_64) err "Notisbook supports Apple silicon only (detected x86_64)" ;;
        *) err "unsupported CPU architecture: $machine" ;;
      esac
      ;;
    Linux)
      require_glibc
      case "$machine" in
        aarch64 | arm64) echo "linux-arm64" ;;
        x86_64 | amd64) echo "linux-x86_64" ;;
        *) err "unsupported CPU architecture: $machine (supported: arm64/aarch64 and x86_64 on Linux, arm64 on macOS)" ;;
      esac
      ;;
    *) err "unsupported system: $os (supported: macOS on Apple silicon, Linux glibc on arm64/x86_64)" ;;
  esac
}

# `getconf GNU_LIBC_VERSION` only succeeds on glibc (musl rejects the variable), so it is
# the positive test; `ldd --version` is read just to name musl in the error.
require_glibc() {
  glibc="$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}')" || glibc=""
  if [ -z "$glibc" ]; then
    if ldd --version 2>&1 | grep -qi musl; then
      err "this Linux uses musl (Alpine); Notisbook needs glibc $GLIBC_MIN_VERSION or newer"
    fi
    err "could not confirm glibc; Notisbook needs a glibc $GLIBC_MIN_VERSION or newer Linux (musl/Alpine is not supported)"
  fi
  version_ge "$glibc" "$GLIBC_MIN_VERSION" ||
    err "glibc $glibc is too old; Notisbook needs glibc $GLIBC_MIN_VERSION or newer"
}

# Prints macos | debian | fedora | generic; only used to pick package hints.
detect_family() {
  platform="$1"
  case "$platform" in
    darwin-*)
      echo macos
      return 0
      ;;
  esac
  ids=""
  if [ -r /etc/os-release ]; then
    # Subshell: os-release must not leak variables into this script.
    ids="$( (. /etc/os-release && printf '%s %s' "${ID:-}" "${ID_LIKE:-}") 2>/dev/null)" || ids=""
  fi
  for id in $ids; do
    case "$id" in
      debian | ubuntu | linuxmint | pop | raspbian) echo debian; return 0 ;;
    esac
  done
  for id in $ids; do
    case "$id" in
      fedora | rhel | centos | rocky | almalinux) echo fedora; return 0 ;;
    esac
  done
  echo generic
}

# Checks the commands the installer needs before any download. Never runs a package
# manager or sudo: it prints the command for the family and exits.
check_prereqs() {
  family="$1"
  missing=""
  pkgs=""
  for cmd in tar gzip; do
    command -v "$cmd" >/dev/null 2>&1 || {
      missing="$missing $cmd"
      pkgs="$pkgs $cmd"
    }
  done
  # One downloader is enough (fetch, latest_version and ensure_uv accept curl or wget).
  if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    missing="$missing curl-or-wget"
    pkgs="$pkgs curl"
  fi
  if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
    missing="$missing sha256sum"
    pkgs="$pkgs coreutils"
  fi
  [ -n "$missing" ] || return 0
  printf 'notisbook install: missing required commands:%s\n' "$missing" >&2
  case "$family" in
    debian) printf 'Install them with:\n  sudo apt-get update && sudo apt-get install -y%s ca-certificates\nthen run the installer again.\n' "$pkgs" >&2 ;;
    fedora) printf 'Install them with:\n  sudo dnf install -y%s\nthen run the installer again.\n' "$pkgs" >&2 ;;
    *) printf 'Install them with your package manager and run the installer again.\n' >&2 ;;
  esac
  exit 1
}

# Verifies a checksum file in the current directory with whichever tool exists.
sums_check() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "$1"
  else
    shasum -a 256 -c "$1"
  fi
}

# True when /usr/lib/jvm or the java in PATH (symlinks resolved, as the backend does) is a
# JDK (major 17 or 21): a dir with bin/java and a readable release file.
has_system_jdk() {
  jdk_path_java="$(command -v java 2>/dev/null || true)"
  [ -z "$jdk_path_java" ] || jdk_path_java="$(readlink -f "$jdk_path_java" 2>/dev/null || true)"
  set -- /usr/lib/jvm/*/release
  case "$jdk_path_java" in
    */bin/java) set -- "$@" "${jdk_path_java%/bin/java}/release" ;;
  esac
  for jdk_rel in "$@"; do
    [ -f "$jdk_rel" ] && [ -r "$jdk_rel" ] || continue
    [ -x "${jdk_rel%/release}/bin/java" ] || continue
    case "$(sed -n 's/^JAVA_VERSION="\([0-9]*\).*/\1/p' "$jdk_rel" | head -n 1)" in
      17|21) return 0 ;;
    esac
  done
  return 1
}

# Spark needs a JDK; only a hint on Linux, never blocks the install.
hint_java() {
  [ "$1" = "macos" ] && return 0
  # On Linux the Spark backend uses a valid JAVA_HOME, else the JDKs under /usr/lib/jvm.
  [ -n "${JAVA_HOME:-}" ] && [ -x "$JAVA_HOME/bin/java" ] && return 0
  has_system_jdk && return 0
  say ""
  if command -v java >/dev/null 2>&1; then
    say "Note: the Spark runtime needs a JDK 17 (Spark 3.x and 4.x) or 21 (Spark 4.x only). The java in your"
    say "  PATH is not one of those and JAVA_HOME is unset or invalid. Install one, or point"
    say "  JAVA_HOME at one (add it to your shell profile; it must be a JDK, not just a JRE):"
    say '  export JAVA_HOME="$(dirname "$(dirname "$(readlink -f "$(command -v java)")")")"'
    return 0
  fi
  say "Note: the Spark runtime needs a JDK 17 (Spark 3.x and 4.x) or 21 (Spark 4.x only), and none was found (no java in PATH, none in /usr/lib/jvm)."
  case "$1" in
    debian) say "  Install it with: sudo apt-get install -y openjdk-17-jdk" ;;
    fedora) say "  Install it with: sudo dnf install -y java-17-openjdk-devel" ;;
    *) say "  Install a JDK 17 (or 21 for Spark 4.x) with your package manager." ;;
  esac
}

# Prints the file names listed in SHA256SUMS that match the regex, one per line.
sums_names() {
  awk '{ n = $2; sub(/^\*/, "", n); print n }' "$2" | grep -E "$1" || true
}

version_ge() {
  # version_ge <found> <minimum>: true when found >= minimum (numeric X.Y.Z compare).
  awk -v a="$1" -v b="$2" 'BEGIN {
    na = split(a, x, "."); nb = split(b, y, ".")
    for (i = 1; i <= 3; i++) {
      xv = (i <= na) ? x[i] + 0 : 0; yv = (i <= nb) ? y[i] + 0 : 0
      if (xv > yv) exit 0
      if (xv < yv) exit 1
    }
    exit 0 }'
}

ensure_uv() {
  if ! command -v uv >/dev/null 2>&1; then
    say "Installing uv $UV_PINNED_VERSION..."
    uv_dir="${HOME:?HOME is not set}/.local/bin"
    download_stdout "https://astral.sh/uv/$UV_PINNED_VERSION/install.sh" |
      env UV_NO_MODIFY_PATH=1 UV_INSTALL_DIR="$uv_dir" sh >/dev/null ||
      err "could not install uv $UV_PINNED_VERSION"
    PATH="$uv_dir:$PATH"
    export PATH
  fi
  found="$(uv --version 2>/dev/null | awk '{print $2}')"
  [ -n "$found" ] || err "could not read the version of uv"
  version_ge "$found" "$UV_MIN_VERSION" ||
    err "uv $found is too old; Notisbook needs uv $UV_MIN_VERSION or newer (run \`uv self update\`)"
}

# The directory where `uv tool` puts executables.
uv_bin_dir() { uv tool dir --bin 2>/dev/null || echo "${HOME}/.local/bin"; }

# The uv tool executable only: a notisbook found elsewhere in PATH is not ours.
notisbook_bin() {
  candidate="$(uv_bin_dir)/notisbook"
  if [ -x "$candidate" ]; then
    echo "$candidate"
  fi
}

dist_dir() {
  # A relative XDG_DATA_HOME is ignored, as in binary.py.
  case "${XDG_DATA_HOME:-}" in
    /*) data_home="$XDG_DATA_HOME" ;;
    *) data_home="${HOME:?HOME is not set}/.local/share" ;;
  esac
  echo "$data_home/notisbook/notislake"
}

# Never edits the shell profile: it only tells the user how to reach the binary, per family.
warn_path() {
  path_family="${1:-generic}"
  bindir="$(uv_bin_dir)"
  path_missing=0
  case ":${user_path:-$PATH}:" in
    *":$bindir:"*) return 0 ;;
  esac
  path_missing=1
  say ""
  # The fedora/debian texts assume the default folder; any other bindir gets the generic advice.
  [ "$bindir" = "$HOME/.local/bin" ] || path_family=generic
  case "${SHELL:-}" in
    */bash | bash)
      # Terminal.app opens a login shell, which reads ~/.bash_profile and not ~/.bashrc.
      if [ "${1:-}" = "macos" ]; then rc_file="~/.bash_profile"; else rc_file="~/.bashrc"; fi
      ;;
    */zsh | zsh) rc_file="~/.zshrc" ;;
    *) rc_file="your shell profile (e.g. ~/.bashrc or ~/.zshrc)" ;;
  esac
  say "$bindir is not in this terminal's PATH. To use notisbook now, run:"
  say "  export PATH=\"$bindir:\$PATH\""
  say "To make it permanent, add that line to $rc_file."
  case "$path_family" in
    # Explicit empty branch: without it fedora would fall into *) and get the update-shell hint.
    fedora) ;;
    debian)
      # Debian's ~/.profile adds ~/.local/bin only at login, and only if the folder already existed.
      say "On Debian/Ubuntu, new logins also pick it up from ~/.profile (on a desktop, log out and back in)."
      ;;
    *)
      # Absolute path: the user's PATH may lack uv when ensure_uv installed it here.
      say "Or run: \"$(command -v uv || echo uv)\" tool update-shell"
      ;;
  esac
}

warn_brew() {
  brew_note=""
  command -v brew >/dev/null 2>&1 || return 0
  prefix="$(brew --prefix 2>/dev/null)" || return 0
  [ -n "$prefix" ] && [ -e "$prefix/bin/notisbook" ] || return 0
  warn "a Homebrew copy of notisbook exists at $prefix/bin/notisbook and may shadow this install."
  warn "remove it with: brew uninstall notisbook && brew untap rom-mm/tap"
  # Kept for the final block: the screen clear there would erase the warning above.
  brew_note="a Homebrew copy of notisbook exists at $prefix/bin/notisbook and may shadow this install; remove it with: brew uninstall notisbook && brew untap rom-mm/tap"
}

do_uninstall() {
  need uv
  bin="$(notisbook_bin)"
  # Versions that ship the `uninstall` command do the full cleanup; older ones fall back to the steps below.
  if [ -n "$bin" ] && "$bin" uninstall --help 2>&1 | grep -q -- '--yes'; then
    exec "$bin" uninstall --yes
  fi
  if [ -n "$bin" ]; then
    "$bin" --stop-running || err "could not stop the running Notisbook; stop it and retry"
  fi
  if uv tool list 2>/dev/null | grep -q '^notisbook '; then
    uv tool uninstall notisbook || err "uv could not uninstall notisbook"
  else
    say "notisbook is not installed as a uv tool."
  fi
  dist="$(dist_dir)"
  if [ -d "$dist" ]; then
    rm -rf "$dist"
    rmdir "$(dirname "$dist")" 2>/dev/null || true
    say "Removed $dist."
  fi
  say "Notisbook was uninstalled. Your data was kept in ${NOTISBOOK_HOME:-$HOME/.notisbook}."
  warn "the cleanup was partial: this version cannot remove the Spark/DuckDB environments (envs/), the Jupyter kernels or the Docker container."
  warn "for a full cleanup, reinstall the latest Notisbook, run \`notisbook uninstall\`, or delete those folders yourself."
}

do_install() {
  # The user's PATH before ensure_uv prepends the uv directory; warn_path checks this one.
  user_path="$PATH"
  need uname
  need awk
  platform="$(detect_platform)"
  family="$(detect_family "$platform")"
  check_prereqs "$family"
  ensure_uv

  tmp="$(mktemp -d 2>/dev/null || mktemp -d -t notisbook)"
  # INT/TERM must also end the script (a handler that only cleans lets it keep going); EXIT cleans again, harmlessly.
  trap 'rm -rf "$tmp"' EXIT
  trap 'rm -rf "$tmp"; exit 130' INT
  trap 'rm -rf "$tmp"; exit 143' TERM

  if [ -n "$install_from" ]; then
    [ -d "$install_from" ] || err "NOTISBOOK_INSTALL_FROM is not a directory: $install_from"
    base=""
    fetch SHA256SUMS "$tmp/SHA256SUMS" || err "SHA256SUMS not found in $install_from"
    if [ -z "$version" ]; then
      wheels="$(sums_names '^notisbook-[0-9][^-]*-py3-none-any\.whl$' "$tmp/SHA256SUMS")"
      [ -n "$wheels" ] || err "no notisbook wheel listed in $install_from/SHA256SUMS"
      [ "$(printf '%s\n' "$wheels" | wc -l)" -eq 1 ] || err "several wheels listed in SHA256SUMS; pass --version X.Y.Z"
      version="$(printf '%s\n' "$wheels" | sed -n 's/^notisbook-\([^-]*\)-py3-none-any\.whl$/\1/p')"
    fi
  else
    if [ -z "$version" ]; then
      version="$(latest_version)"
    fi
    base="https://github.com/$REPO/releases/download/v$version"
    say "Downloading Notisbook $version..."
    fetch SHA256SUMS "$tmp/SHA256SUMS" || err "cannot download SHA256SUMS for $version"
  fi

  wheel="notisbook-$version-py3-none-any.whl"
  constraints="constraints-$version.txt"
  storage="$(sums_names "^notisbook-storage-.*-$platform\\.tar\\.gz\$" "$tmp/SHA256SUMS" | head -n 1)"
  [ -n "$storage" ] || err "SHA256SUMS lists no storage package for $platform"

  : >"$tmp/SHA256SUMS.selected"
  for name in "$wheel" "$constraints" "$storage"; do
    awk -v n="$name" '{ f = $2; sub(/^\*/, "", f); if (f == n) print }' "$tmp/SHA256SUMS" >>"$tmp/SHA256SUMS.selected"
    grep -q "[ *]$name\$" "$tmp/SHA256SUMS.selected" || err "$name is not listed in SHA256SUMS"
    fetch "$name" "$tmp/$name" || err "cannot get $name"
  done
  (cd "$tmp" && sums_check SHA256SUMS.selected >/dev/null 2>&1) ||
    err "checksum mismatch; the download is corrupt or was tampered with. Nothing was installed."

  warn_brew

  say "Stopping any running Notisbook..."
  uvx --from "$tmp/$wheel" -c "$tmp/$constraints" --python "$PYTHON_VERSION" --managed-python --no-build \
    notisbook --stop-running </dev/null || err "could not stop the running Notisbook; nothing was changed"

  # First install = no tool before this point and not launched by `notisbook update`; set before the tool exists.
  fresh=0
  if [ -z "$(notisbook_bin)" ] && [ -z "${NOTISBOOK_UPDATING:-}" ]; then
    fresh=1
  fi

  say "Installing Notisbook $version..."
  uv tool install --force --python "$PYTHON_VERSION" --managed-python --no-build \
    -c "$tmp/$constraints" "$tmp/$wheel" </dev/null || err "uv could not install the Notisbook wheel"

  dist="$(dist_dir)"
  mkdir -p "$dist"
  cp "$tmp/$storage" "$dist/.$storage.tmp"
  mv -f "$dist/.$storage.tmp" "$dist/$storage"
  # Also drops tarballs left by releases that shipped the previous engine (notislake-*).
  for old in "$dist"/notisbook-storage-*.tar.gz "$dist"/notislake-*.tar.gz; do
    [ -e "$old" ] || continue
    [ "$old" = "$dist/$storage" ] || rm -f "$old"
  done

  bin="$(notisbook_bin)"
  [ -n "$bin" ] || err "the notisbook executable was not found after installing"
  env -u NOTISBOOK_STORAGE_DIST "$bin" --check-storage || err "the storage package check failed"

  runtimes_failed=0
  samples_failed=0
  runtimes_note=""
  if [ "$fresh" = 1 ]; then
    say "Installing default runtimes (may take several minutes)..."
    # A runtime failure must not fail the install (set -e): the user can add them in the app.
    if ! "$bin" --install-default-runtimes </dev/null; then
      runtimes_failed=1
      warn "could not install all default runtimes; install them in Settings › Runtimes"
    fi
    # --if-missing: an existing notebooks folder is never touched. A failure must not fail the install.
    seed_rc=0
    "$bin" --seed-samples --if-missing </dev/null || seed_rc=$?
    # 130 = Ctrl+C during the copy: the user gave up, so stop instead of warning about a failure.
    [ "$seed_rc" -eq 130 ] && exit 130
    if [ "$seed_rc" -ne 0 ]; then
      samples_failed=1
      warn "could not copy the sample notebooks; the app still works without them"
    fi
  elif [ -z "${NOTISBOOK_UPDATING:-}" ]; then
    # Kept for the final block: the screen clear below would erase it.
    runtimes_note="Default runtimes are installed only on the first install; add them in Settings › Runtimes."
  fi

  # Outside the fresh block: runs on install and on update, so the bundled Dockerfile follows the release.
  integrations_failed=0
  integrations_rc=0
  "$bin" --sync-integrations </dev/null || integrations_rc=$?
  # 130 = Ctrl+C during the sync: the user gave up, so stop instead of warning about a failure.
  [ "$integrations_rc" -eq 130 ] && exit 130
  if [ "$integrations_rc" -ne 0 ]; then
    integrations_failed=1
    warn "could not sync the integrations folder; the app still works without it"
  fi

  # Clear only on a terminal and only when nothing failed: the runtime, samples and integrations warnings must stay on screen.
  if [ -t 1 ] && [ "$runtimes_failed" = 0 ] && [ "$samples_failed" = 0 ] && [ "$integrations_failed" = 0 ]; then
    # Home + erase display only: the scrollback must survive, so avoid the tool that also erases it.
    printf '\033[H\033[2J'
  fi

  say ""
  say "Notisbook $("$bin" --version 2>/dev/null || echo "$version") installed"
  say "  binary   $bin"
  say ""
  say "Runtimes"
  # A failed summary is cosmetic: warn and carry on.
  "$bin" --runtimes-summary </dev/null || warn "could not list the installed runtimes"
  [ -z "$runtimes_note" ] || say "  $runtimes_note"
  [ -z "$brew_note" ] || warn "$brew_note"
  warn_path "$family"
  hint_java "$family"
  say ""
  if [ "$path_missing" = "1" ]; then
    say "To start: notisbook (after updating PATH, or run: \"$bin\")"
  else
    say "To start: notisbook"
  fi
}

main() {
  version="${NOTISBOOK_VERSION:-}"
  install_from="${NOTISBOOK_INSTALL_FROM:-}"
  uninstall=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --version)
        [ $# -ge 2 ] || err "--version needs a value"
        version="$2"
        shift 2
        ;;
      --uninstall)
        uninstall=1
        shift
        ;;
      -h | --help)
        usage
        exit 0
        ;;
      *) err "unknown option $1 (see --help)" ;;
    esac
  done
  version="${version#v}"
  case "$version" in
    *[!0-9A-Za-z.+-]*) err "invalid version: $version" ;;
  esac

  if [ "$uninstall" = "1" ]; then
    do_uninstall
  else
    do_install
  fi
}

main "$@"
