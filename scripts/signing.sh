#!/bin/bash
# Sourced by build-app.sh. Use an existing identity in an unlocked keychain.
# Never change the keychain search list, import a key or modify trust settings.
select_signer() {
    sign_args=(--force --options runtime --timestamp=none --sign -)
    signing_team=
    if [[ -z ${SMARTDISK_DEVELOPER_ID+x} && -z ${SMARTDISK_SIGN_KEYCHAIN+x} ]]; then
        echo "Development build with an ad hoc signature." >&2
        return
    fi

    local wanted=${SMARTDISK_DEVELOPER_ID:-} keychain=${SMARTDISK_SIGN_KEYCHAIN:-}
    if [[ -z $wanted ]]; then
        echo "Set SMARTDISK_DEVELOPER_ID to an exact Developer ID Application name or certificate SHA-1." >&2
        return 1
    fi
    local identities
    if [[ -n $keychain ]]; then
        [[ $keychain = /* && -f $keychain ]] || {
            echo "SMARTDISK_SIGN_KEYCHAIN must point to an existing keychain by absolute path." >&2
            return 1
        }
        identities=$(/usr/bin/security find-identity -v -p codesigning "$keychain") || return 1
    else
        identities=$(/usr/bin/security find-identity -v -p codesigning) || return 1
    fi
    select_identity "$wanted" "$identities" || return 1
    if [[ -n $keychain ]]; then sign_args+=(--keychain "$keychain"); fi
    echo "Developer ID build for team $signing_team." >&2
}

select_identity() {
    local wanted=$1 identities=$2 candidate hash= name= selected=
    local pattern='^[[:space:]]*[0-9]+\)[[:space:]]+([A-Fa-f0-9]{40})[[:space:]]+"(Developer ID Application: .+ \(([A-Z0-9]{10})\))"'
    while IFS= read -r candidate; do
        [[ $candidate =~ $pattern ]] || continue
        hash=${BASH_REMATCH[1]}
        name=${BASH_REMATCH[2]}
        [[ $name == "$wanted" || $hash == "$wanted" ]] || continue
        if [[ -n $selected && $hash != "$selected" ]]; then
            echo "Ambiguous Developer ID. Specify a single certificate by SHA-1." >&2
            return 1
        fi
        selected=$hash
        signing_team=${BASH_REMATCH[3]}
    done <<<"$identities"
    if [[ -z $selected || -z $signing_team ]]; then
        echo "No matching valid Developer ID Application identity. Check 'security find-identity -v -p codesigning'." >&2
        return 1
    fi
    sign_args=(--force --options runtime --timestamp --sign "$selected")
}

sign_component() {
    local file=$1 identifier=$2
    /usr/bin/codesign "${sign_args[@]}" --identifier "$identifier" "$file"
}

verify_component() {
    local file=$1 identifier=$2 rule="identifier \"$2\""
    if [[ -n $signing_team ]]; then
        rule+=" and anchor apple generic and certificate 1[field.1.2.840.113635.100.6.2.6] exists"
        rule+=" and certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
        rule+=" and certificate leaf[subject.OU] = \"$signing_team\""
        local details
        details=$(/usr/bin/codesign -dvvv "$file" 2>&1) || return 1
        if ! grep -q '^Timestamp=' <<<"$details" || ! grep -q '(runtime)' <<<"$details"; then
            echo "Missing secure timestamp or hardened runtime for $identifier." >&2
            return 1
        fi
    fi
    /usr/bin/codesign --verify --strict -R="$rule" "$file"
}
