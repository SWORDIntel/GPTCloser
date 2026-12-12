#!/usr/bin/env bash
# Fetch a ChatGPT/Codex .deb from OpenAI's public apt repo and extract only what
# gptcloser needs (never the whole ~1.6 GB installed tree).
#
#   tools/fetch_bundle.sh [OUTDIR]            # newest build in the repo
#   VERSION=26.1209.21633 tools/fetch_bundle.sh
#
# Writes OUTDIR/app.asar, OUTDIR/version (runtime), OUTDIR/linux-package-metadata.json
# and OUTDIR/info.json. Nothing upstream is redistributed: the bundle stays local.
set -euo pipefail

REPO_URL="${REPO_URL:-https://persistent.oaistatic.com/codex-app-prod/linux/deb}"
SUITE="${SUITE:-stable}"
COMPONENT="${COMPONENT:-main}"
ARCH="${ARCH:-amd64}"
VERSION="${VERSION:-}"
OUTDIR="${1:-bundle}"
UA="Debian APT-HTTP/1.3 (gptcloser)"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

index="$REPO_URL/dists/$SUITE/$COMPONENT/binary-$ARCH/Packages"
echo "index  $index"
curl -fsSL -A "$UA" -o "$work/Packages" "$index"

# stanzas -> "version<TAB>filename<TAB>sha256" for package chatgpt
awk '
  /^Package:/  { pkg = $2 }
  /^Version:/  { ver = $2 }
  /^Filename:/ { file = $2 }
  /^SHA256:/   { if (pkg == "chatgpt") print ver "\t" file "\t" $2 }
' "$work/Packages" > "$work/list"
[ -s "$work/list" ] || { echo "error: no chatgpt stanza in $index" >&2; exit 1; }

if [ -n "$VERSION" ]; then
  line="$(awk -F'\t' -v v="$VERSION" '$1 == v' "$work/list" | head -1)"
  [ -n "$line" ] || { echo "error: version $VERSION is not in the repo index" >&2; exit 1; }
else
  line="$(sort -V -k1,1 "$work/list" | tail -1)"
fi
ver="$(cut -f1 <<<"$line")"
file="$(cut -f2 <<<"$line")"
sha="$(cut -f3 <<<"$line")"
echo "resolved chatgpt $ver"

curl -fsSL -A "$UA" -o "$work/pkg.deb" "$REPO_URL/$file"
echo "$sha  $work/pkg.deb" | sha256sum -c --quiet - \
  || { echo "error: downloaded package does not match the index SHA256" >&2; exit 1; }

mkdir -p "$OUTDIR"
dpkg-deb --fsys-tarfile "$work/pkg.deb" | tar -x -C "$OUTDIR" \
  ./usr/lib/chatgpt/resources/app.asar \
  ./usr/lib/chatgpt/version \
  ./usr/lib/chatgpt/resources/linux-package-metadata.json
mv "$OUTDIR/usr/lib/chatgpt/resources/app.asar" "$OUTDIR/app.asar"
mv "$OUTDIR/usr/lib/chatgpt/resources/linux-package-metadata.json" "$OUTDIR/"
mv "$OUTDIR/usr/lib/chatgpt/version" "$OUTDIR/version"
rm -rf "$OUTDIR/usr"

python3 - "$OUTDIR" "$ver" "$sha" "$file" <<'PY'
import hashlib, json, pathlib, sys
outdir, version, deb_sha, filename = sys.argv[1:5]
asar = pathlib.Path(outdir, "app.asar")
info = {
    "version": version,
    "deb": filename,
    "deb_sha256": deb_sha,
    "asar_bytes": asar.stat().st_size,
    "asar_sha256": hashlib.sha256(asar.read_bytes()).hexdigest(),
}
pathlib.Path(outdir, "info.json").write_text(json.dumps(info, indent=2) + "\n")
print(f"asar   {asar} ({info['asar_bytes']:,} bytes)")
print(f"sha256 {info['asar_sha256'][:16]}…")
PY
