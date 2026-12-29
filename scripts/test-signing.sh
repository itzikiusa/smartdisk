#!/bin/bash
# Use synthetic security(1) listings. No private keys or trust changes.
set -euo pipefail
source "$(dirname "$0")/signing.sh"
unset SMARTDISK_DEVELOPER_ID SMARTDISK_SIGN_KEYCHAIN
select_signer
[[ -z "$signing_team" && "${sign_args[*]}" == *"--sign -" ]]
reject() {
    if "$@" 2>/dev/null; then
        echo "Unexpected signing identity accepted" >&2
        exit 1
    fi
}
name="Developer ID Application: Sample Developer (AB01234567)"
first="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
second="BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
listing=" 1) $first \"$name\"
 2) $second \"Sample Developer\"
    2 valid identities found"
select_identity "$name" "$listing"
[[ $signing_team == AB01234567 && "${sign_args[*]}" == "--force --options runtime --timestamp --sign $first" ]]
reject select_identity "$second" "$listing"
reject select_identity "Developer ID Application:" "$listing"
reject select_identity "-" "$listing"
reject select_identity "$name" ""
listing=" 1) $first \"$name\"
 2) $second \"$name\""
reject select_identity "$name" "$listing"
select_identity "$second" "$listing"
[[ $signing_team == AB01234567 && "${sign_args[*]}" == *"--sign $second" ]]
SMARTDISK_DEVELOPER_ID="" reject select_signer
SMARTDISK_DEVELOPER_ID="$name" SMARTDISK_SIGN_KEYCHAIN=missing reject select_signer
echo "Signing selection checks passed."
