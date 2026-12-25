#!/bin/bash
# Shared macOS codesigning helpers for Siada desktop bundles and nested helpers.
#
# Environment variables:
#   SIADA_CODESIGN_IDENTITY      Certificate name or SHA-1 hash; unset or "-" uses ad-hoc signing.
#   SIADA_CODESIGN_KEYCHAIN      Optional keychain path passed via --keychain.
#   SIADA_CODESIGN_TIMESTAMP     "auto" (default), "none", or "apple".
#   SIADA_CODESIGN_REQUIRE_CERT  When "true", fail if SIADA_CODESIGN_IDENTITY is unset or "-".

siada_codesign_identity() {
  local id="${SIADA_CODESIGN_IDENTITY:-}"
  if [[ -z "$id" || "$id" == "-" ]]; then
    printf '%s\n' "-"
  else
    printf '%s\n' "$id"
  fi
}

siada_codesign_is_adhoc() {
  [[ "$(siada_codesign_identity)" == "-" ]]
}

siada_codesign_require_cert_if_needed() {
  if [[ "${SIADA_CODESIGN_REQUIRE_CERT:-false}" == "true" ]] && siada_codesign_is_adhoc; then
    printf 'Error: SIADA_CODESIGN_REQUIRE_CERT=true requires a non-adhoc SIADA_CODESIGN_IDENTITY.\n' >&2
    return 1
  fi
}

# Detect whether the selected signing identity is an Apple-issued distribution/development
# certificate (which supports Apple's TSA) vs a self-signed or private CA certificate.
siada_codesign_is_apple_issued() {
  local id="$1"
  local cert_pem=""
  local subject=""
  local issuer=""
  local find_args=(find-certificate -c "$id" -p)
  if [[ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]]; then
    find_args+=("$SIADA_CODESIGN_KEYCHAIN")
  fi

  # When an explicit 40-hex SHA-1 hash is provided, fall back to name lookup via find-identity.
  if [[ "$id" =~ ^[0-9A-Fa-f]{40}$ ]]; then
    local id_args=(find-identity -p codesigning)
    if [[ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]]; then
      id_args+=("$SIADA_CODESIGN_KEYCHAIN")
    fi
    local matched_name
    matched_name="$(security "${id_args[@]}" 2>/dev/null | awk -v h="$id" '!found && toupper($2) == toupper(h) { sub(/^[^"]*"/, ""); sub(/"[^"]*$/, ""); print; found = 1 }')"
    if [[ -n "$matched_name" ]]; then
      find_args=(find-certificate -c "$matched_name" -p)
      if [[ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]]; then
        find_args+=("$SIADA_CODESIGN_KEYCHAIN")
      fi
    fi
  fi

  cert_pem="$(security "${find_args[@]}" 2>/dev/null || true)"
  if [[ -n "$cert_pem" ]]; then
    subject="$(printf '%s\n' "$cert_pem" | openssl x509 -noout -subject 2>/dev/null || true)"
    issuer="$(printf '%s\n' "$cert_pem" | openssl x509 -noout -issuer 2>/dev/null || true)"
    if [[ -n "$subject" && -n "$issuer" ]]; then
      # Self-signed certificates have identical subject and issuer.
      if [[ "${subject#*=}" == "${issuer#*=}" ]]; then
        return 1
      fi
      if [[ "$issuer" == *"Apple Worldwide Developer Relations"* || "$issuer" == *"Developer ID Certification Authority"* ]]; then
        return 0
      fi
      return 1
    fi
  fi

  # Fallback heuristic if certificate lookup fails (e.g. mocked codesign in tests).
  case "$id" in
    "Developer ID Application:"*|"Apple Distribution:"*|"Apple Development:"*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

siada_codesign_timestamp_flag() {
  local mode="${SIADA_CODESIGN_TIMESTAMP:-auto}"
  case "$mode" in
    none)
      printf '%s\n' "--timestamp=none"
      ;;
    apple)
      printf '%s\n' "--timestamp"
      ;;
    auto)
      local id
      id="$(siada_codesign_identity)"
      if [[ "$id" == "-" ]]; then
        printf '%s\n' ""
      elif siada_codesign_is_apple_issued "$id"; then
        printf '%s\n' "--timestamp"
      else
        printf '%s\n' "--timestamp=none"
      fi
      ;;
    *)
      printf 'Error: Invalid SIADA_CODESIGN_TIMESTAMP=%s (expected auto, none, or apple).\n' "$mode" >&2
      return 1
      ;;
  esac
}

siada_codesign_cert_sha1() {
  local id="$1"
  if [[ "$id" =~ ^[0-9A-Fa-f]{40}$ ]]; then
    printf '%s\n' "$id" | tr '[:lower:]' '[:upper:]'
    return 0
  fi
  local find_args=(find-certificate -c "$id" -Z)
  if [[ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]]; then
    find_args+=("$SIADA_CODESIGN_KEYCHAIN")
  fi
  local meta
  meta="$(security "${find_args[@]}" 2>/dev/null || true)"
  printf '%s\n' "$meta" | awk '!found && /^SHA-1 hash:/ { print toupper($3); found = 1 }'
}

siada_codesign_cache_key() {
  if siada_codesign_is_adhoc; then
    printf 'adhoc\n'
  else
    local id sha1
    id="$(siada_codesign_identity)"
    sha1="$(siada_codesign_cert_sha1 "$id")"
    printf 'id=%s|sha1=%s|ts=%s\n' "$id" "${sha1:-unknown}" "$(siada_codesign_timestamp_flag)"
  fi
}

siada_codesign_target() {
  local target="$1"
  shift
  local id
  id="$(siada_codesign_identity)"
  local flags=(--force --sign "$id")

  if [[ "$id" != "-" ]]; then
    local ts_flag
    ts_flag="$(siada_codesign_timestamp_flag)"
    # Hardened Runtime enforces Team ID library validation; self-signed certificates
    # have no Apple Team ID, so enabling --options runtime causes dyld to reject
    # intra-bundle frameworks and embedded Python dylibs.
    if siada_codesign_is_apple_issued "$id"; then
      flags+=(--options runtime)
    fi
    if [[ -n "$ts_flag" ]]; then
      flags+=("$ts_flag")
    fi
    if [[ -n "${SIADA_CODESIGN_KEYCHAIN:-}" ]]; then
      flags+=(--keychain "$SIADA_CODESIGN_KEYCHAIN")
    fi
  fi

  if [[ $# -gt 0 ]]; then
    codesign "${flags[@]}" "$@" "$target"
  else
    codesign "${flags[@]}" "$target"
  fi
}

siada_codesign_has_entitlements() {
  local target="$1"
  local output
  output="$(codesign -d --entitlements - "$target" 2>/dev/null || true)"
  [[ "$output" == *"<dict>"* || "$output" == *"[Dict]"* ]]
}

# Re-sign a macOS .framework bundle inside-out so all nested dylibs, helper executables,
# and the framework binary share the same signing identity as the enclosing app.
siada_codesign_framework() {
  local framework="$1"
  local fw_name
  fw_name="$(basename "$framework" .framework)"
  local version_dir="$framework/Versions/Current"
  if [[ -L "$version_dir" ]]; then
    version_dir="$framework/Versions/$(readlink "$version_dir")"
  elif [[ ! -d "$version_dir" ]]; then
    version_dir="$framework"
  fi
  local main_binary="$version_dir/$fw_name"

  while IFS= read -r -d '' item; do
    if [[ "$item" == "$main_binary" ]]; then
      continue
    fi
    if file -b "$item" | grep -q "Mach-O"; then
      if siada_codesign_has_entitlements "$item"; then
        siada_codesign_target "$item" --preserve-metadata=entitlements
      else
        siada_codesign_target "$item"
      fi
    fi
  done < <(find "$version_dir" -type f -print0)

  if siada_codesign_has_entitlements "$framework"; then
    siada_codesign_target "$framework" --preserve-metadata=entitlements
  else
    siada_codesign_target "$framework"
  fi
}

siada_codesign_leaf_authority() {
  local target="$1"
  local meta
  meta="$(codesign -dvv "$target" 2>&1 || true)"
  printf '%s\n' "$meta" | awk -F= '!found && /^Authority=/{print $2; found = 1}'
}

# Verify bundle integrity and, when signed with a certificate, ensure every nested
# framework, helper app, and helper executable matches the outer app's authority.
siada_codesign_verify_bundle() {
  local app_path="$1"
  local contents="$app_path/Contents"

  codesign --verify --strict "$app_path"
  if [[ -d "$contents/Helpers/NotchNotes.app" ]]; then
    codesign --verify --deep --strict "$contents/Helpers/NotchNotes.app"
  fi
  if [[ -e "$contents/Helpers/siada-dictation-helper" ]]; then
    codesign --verify --strict "$contents/Helpers/siada-dictation-helper"
  fi
  if [[ -d "$contents/Helpers/Siada Voice.app" ]]; then
    codesign --verify --deep --strict "$contents/Helpers/Siada Voice.app"
  fi

  if siada_codesign_is_adhoc; then
    return 0
  fi

  codesign --verify --deep --strict "$app_path"

  local expected_authority
  expected_authority="$(siada_codesign_leaf_authority "$app_path")"
  if [[ -z "$expected_authority" ]]; then
    printf 'Error: Signed bundle %s has no Authority (unexpected ad-hoc signature).\n' "$app_path" >&2
    return 1
  fi

  local component auth
  for component in \
    "$contents/Frameworks/"*.framework \
    "$contents/Frameworks/"*.app \
    "$contents/Helpers/"*; do
    [[ -e "$component" ]] || continue
    auth="$(siada_codesign_leaf_authority "$component")"
    if [[ "$auth" != "$expected_authority" ]]; then
      printf 'Error: Signing authority mismatch on %s: got "%s", expected "%s".\n' \
        "$component" "$auth" "$expected_authority" >&2
      return 1
    fi
  done
}
