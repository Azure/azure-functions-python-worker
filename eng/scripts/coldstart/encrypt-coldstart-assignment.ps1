# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

function New-ColdstartAssignmentKey {
    return ,([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
}

function ConvertFrom-ColdstartAssignmentKey([string]$EncodedKey) {
    # SecretsUtility.ToKeyBytes interprets a 64-character value as hex.
    # The benchmark requires 256-bit keys in either representation.
    try {
        $bytes = if ($EncodedKey.Length -eq 64) {
            [Convert]::FromHexString($EncodedKey)
        } else {
            [Convert]::FromBase64String($EncodedKey)
        }
    } catch {
        throw 'Invalid assignment key encoding; expected 32 bytes in hex or base64.'
    }
    if ($bytes.Count -ne 32) {
        throw 'Invalid assignment key length; expected 32 bytes.'
    }
    return ,([byte[]]$bytes)
}

function Protect-ColdstartAssignmentContext([string]$ContextJson, [byte[]]$Key) {
    if ($Key.Length -ne 32 -or [string]::IsNullOrWhiteSpace($ContextJson)) {
        throw 'Assignment encryption requires a nonempty context and a 32-byte key.'
    }
    $aes = [Security.Cryptography.Aes]::Create()
    $plain = [Text.Encoding]::UTF8.GetBytes($ContextJson)
    try {
        $aes.Key = $Key
        $aes.GenerateIV()
        $cipher = $aes.EncryptCbc($plain, $aes.IV, [Security.Cryptography.PaddingMode]::PKCS7)
        $hash = [Security.Cryptography.SHA256]::HashData($Key)
        # Host EncryptionHelper's unsigned format (not an authentication tag).
        return '{0}.{1}.{2}' -f [Convert]::ToBase64String($aes.IV),
            [Convert]::ToBase64String($cipher), [Convert]::ToBase64String($hash)
    } finally {
        [Array]::Clear($plain)
        $aes.Dispose()
    }
}
