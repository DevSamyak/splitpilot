#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

case "$(uname -s)" in
  Darwin) platform=macos ;;
  Linux) platform=linux ;;
  *) echo "Use macOS or Linux to build the stylesheet." >&2; exit 1 ;;
esac
case "$(uname -m)" in
  arm64|aarch64) arch=arm64 ;;
  x86_64) arch=x64 ;;
  *) echo "Unsupported CPU architecture." >&2; exit 1 ;;
esac

mkdir -p assets/.tools static/css
cli="assets/.tools/tailwindcss-4.3.5-$platform-$arch"
plugin="assets/.tools/daisyui-5.8.3.mjs"

download() {
  local temporary
  temporary=$(mktemp "$2.XXXXXX")
  if curl --fail --silent --show-error --location --retry 2 "$1" --output "$temporary"; then
    mv "$temporary" "$2"
  else
    rm -f "$temporary"
    return 1
  fi
}

if [[ ! -x "$cli" ]]; then
  download "https://github.com/tailwindlabs/tailwindcss/releases/download/v4.3.5/tailwindcss-$platform-$arch" "$cli"
  chmod +x "$cli"
fi
if [[ ! -f "$plugin" ]]; then
  download "https://github.com/saadeghi/daisyui/releases/download/v5.8.3/daisyui.mjs" "$plugin"
fi
"$cli" -i assets/input.css -o static/css/app.css --minify "$@"
